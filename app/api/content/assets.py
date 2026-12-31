from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import JSONResponse

from app.api.content.asset_schemas import (
    ContentAssetResponse,
    ContentAssetRevokeRequest,
)
from app.api.content.reader_view import asset_view
from app.api.content.reading import Caller, read_service, reading
from app.api.content.upload_body import received_upload
from app.application.content.access import ContentAccessError, ContentNotFoundError
from app.application.content.asset_service import ContentAssetService
from app.application.content.upload import (
    ContentAssetUploadService,
    DuplicateContentError,
    UploadedBody,
    UploadError,
    UploadResult,
)
from app.bootstrap.container import build_container
from app.core.authorization import Permission, authorization
from app.core.config import settings
from app.core.dependencies import release_connection, require_permission
from app.core.exceptions import error_response, public_message
from app.core.tenant_context import TenantContext
from app.domain.content.enums import AssetStatus, IngestionStatus

router = APIRouter(prefix="", tags=["content-assets"])
service = build_container().get(ContentAssetService)
upload_service = build_container().get(ContentAssetUploadService)


def _access_refused(exc: ContentAccessError) -> JSONResponse:
    """A refused write, by class: 404 for content outside the caller's
    tenant, 403 for platform content (app/application/content/access.py)."""
    return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": public_message(exc)}})


@router.post(
    "/sources/{source_id}/assets/upload",
    status_code=status.HTTP_201_CREATED,
    response_model=ContentAssetResponse,
    dependencies=[Depends(release_connection)],
)
async def upload_asset(
    source_id: str,
    request: Request,
    file_name: str | None = Query(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_UPLOAD)),
) -> JSONResponse:
    """Upload a document as the raw request body (docs/p3-1-pr2-upload-design.md).

    ``file_name`` (percent-encoded query parameter) is a display name only.
    Size, SHA-256 and type come from the bytes; the Content-Type header
    decides nothing. ``Idempotency-Key`` is required: the same key and bytes
    return the original asset (200).
    """
    context = caller.context
    return await _receive_upload(
        request,
        caller,
        lambda body: upload_service.upload(
            source_id=source_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            user_email=f"{context.user_id}@build.internal",
            file_name=file_name,
            idempotency_key=idempotency_key,
            body=body,
            correlation_id=getattr(request.state, "request_id", None),
        ),
    )


@router.post(
    "/assets/{asset_id}/versions/upload",
    status_code=status.HTTP_201_CREATED,
    response_model=ContentAssetResponse,
    dependencies=[Depends(release_connection)],
)
async def upload_asset_version(
    asset_id: str,
    request: Request,
    file_name: str | None = Query(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_UPLOAD)),
) -> JSONResponse:
    """A new version of an asset from uploaded bytes (P3-1 PR 3b, design
    section 9). The asset must be the caller's tenant's current version; it
    stays current until the new version is recorded. A retry with the same
    ``Idempotency-Key`` and bytes returns the same version (200) and never
    supersedes twice."""
    context = caller.context
    if not await read_service.may_read_asset(caller.reader, asset_id):
        # Reported exactly as a missing asset, before the body is read.
        return _access_refused(ContentNotFoundError("asset not found"))
    return await _receive_upload(
        request,
        caller,
        lambda body: upload_service.upload_version(
            parent_asset_id=asset_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            user_email=f"{context.user_id}@build.internal",
            file_name=file_name,
            idempotency_key=idempotency_key,
            body=body,
            correlation_id=getattr(request.state, "request_id", None),
        ),
    )


async def _receive_upload(
    request: Request, caller: Caller, store: Callable[[UploadedBody], Awaitable[UploadResult]]
) -> JSONResponse:
    """Stream the body, run ``store`` on it, and answer as the upload
    contract says: 201 created, 200 replayed, typed errors by class."""
    try:
        async with received_upload(
            request,
            max_bytes=settings.max_upload_bytes,
            timeout_seconds=settings.upload_read_timeout_seconds,
        ) as body:
            result = await store(body)
    except ContentAccessError as exc:
        return _access_refused(exc)
    except UploadError as exc:
        error: dict[str, object] = {"code": exc.code, "message": public_message(exc)}
        # The existing asset is named only to a caller who may read it.
        if (
            isinstance(exc, DuplicateContentError)
            and authorization.can(caller.context, Permission.CONTENT_ASSET_READ)
            and await read_service.may_read_asset(caller.reader, exc.existing_asset_id)
        ):
            error["existing_asset_id"] = exc.existing_asset_id
        headers = {"Retry-After": "5"} if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE else None
        return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=headers)

    data = ContentAssetResponse.from_domain(result.asset).model_dump(mode="json")
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return JSONResponse(
        status_code=status_code,
        content={
            "success": True,
            "data": data,
            "error": None,
            "meta": {"request_id": getattr(request.state, "request_id", None)},
        },
    )


@router.get(
    "/assets/{asset_id}",
    response_model=ContentAssetResponse,
)
async def get_asset(
    asset_id: str,
    request: Request,
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_READ)),
) -> JSONResponse:
    context = caller.context
    readable = await read_service.may_read_asset(caller.reader, asset_id)
    asset = await service.get_asset(asset_id=asset_id, tenant_id=context.tenant_id) if readable else None
    if asset is None:
        return error_response(request, status.HTTP_404_NOT_FOUND, "RESOURCE_NOT_FOUND", "asset not found")

    resp_data = asset_view(ContentAssetResponse.from_domain(asset).model_dump(mode="json"), context)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": resp_data,
            "error": None,
            "meta": {"request_id": getattr(request.state, "request_id", None)},
        },
    )


@router.get("/sources/{source_id}/assets")
async def list_source_assets(
    source_id: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_READ)),
) -> JSONResponse:
    context = caller.context
    assets, total = await read_service.list_assets(caller.reader, source_id=source_id, limit=limit, offset=offset)
    items = [asset_view(ContentAssetResponse.from_domain(a).model_dump(mode="json"), context) for a in assets]
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": items,
            "error": None,
            "meta": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "request_id": getattr(request.state, "request_id", None),
            },
        },
    )


@router.get("/assets")
async def list_all_assets(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    ingestion_filter: str | None = Query(default=None, alias="ingestion_status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_READ)),
) -> JSONResponse:
    context = caller.context
    st = AssetStatus(status_filter) if status_filter else None
    ing_st = IngestionStatus(ingestion_filter) if ingestion_filter else None

    assets, total = await read_service.list_assets(caller.reader, status=st, ingestion_status=ing_st, limit=limit, offset=offset)
    items = [asset_view(ContentAssetResponse.from_domain(a).model_dump(mode="json"), context) for a in assets]
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": items,
            "error": None,
            "meta": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "request_id": getattr(request.state, "request_id", None),
            },
        },
    )


@router.post(
    "/assets/{asset_id}/revoke",
    response_model=ContentAssetResponse,
)
async def revoke_asset(
    asset_id: str,
    payload: ContentAssetRevokeRequest,
    request: Request,
    caller: Caller = Depends(reading(Permission.CONTENT_ASSET_UPLOAD)),
) -> JSONResponse:
    context = caller.context
    try:
        if not await read_service.may_read_asset(caller.reader, asset_id):
            raise ContentNotFoundError("asset not found")
        revoked = await service.revoke_asset(
            asset_id=asset_id,
            reason=payload.reason,
            revoked_by=context.user_id,
            tenant_id=context.tenant_id,
        )
    except ContentAccessError as exc:
        return _access_refused(exc)
    except ValueError as exc:
        msg = str(exc).lower()
        status_code = (
            status.HTTP_404_NOT_FOUND
            if "does not exist" in msg
            else (status.HTTP_403_FORBIDDEN if "permission denied" in msg else status.HTTP_400_BAD_REQUEST)
        )
        return JSONResponse(
            status_code=status_code,
            content={"error": {"code": "REVOCATION_FAILED", "message": public_message(exc)}},
        )

    resp_data = ContentAssetResponse.from_domain(revoked).model_dump(mode="json")
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": resp_data,
            "error": None,
            "meta": {"request_id": getattr(request.state, "request_id", None)},
        },
    )


# Retired routes (P3-1 PR 3b, design section 8). They answer 410 to any
# request without reading its body: nothing is validated, persisted or
# forwarded, so a client-supplied storage location can no longer become an
# asset. They stay registered for one release so a stale client gets this
# answer instead of a 404 or 405.
REGISTRATION_RETIRED = {
    "error": {
        "code": "ASSET_REGISTRATION_RETIRED",
        "message": "asset registration is retired: upload the document's bytes with "
        "POST /content/sources/{source_id}/assets/upload",
    }
}
VERSION_RETIRED = {
    "error": {
        "code": "ASSET_VERSION_RETIRED",
        "message": "this version route is retired: upload the new version's bytes with "
        "POST /content/assets/{asset_id}/versions/upload",
    }
}


@router.post("/sources/{source_id}/assets", status_code=status.HTTP_410_GONE)
async def register_asset(
    source_id: str,
    context: TenantContext = Depends(require_permission(Permission.CONTENT_ASSET_UPLOAD)),
) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_410_GONE, content=REGISTRATION_RETIRED)


@router.post("/assets/{asset_id}/version", status_code=status.HTTP_410_GONE)
async def create_asset_version(
    asset_id: str,
    context: TenantContext = Depends(require_permission(Permission.CONTENT_ASSET_UPLOAD)),
) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_410_GONE, content=VERSION_RETIRED)
