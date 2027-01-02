"""A student's own documents (M3-D): upload, list, get, retry and delete.

Private to their owner: reads go through the one read policy, narrowed to the
caller's own personal documents, so anything else is a 404.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import JSONResponse

from app.api.content.document_schemas import Document
from app.api.content.reading import Caller, read_service, reading
from app.api.content.upload_body import received_upload
from app.application.content.read_policy import Reader
from app.application.content.student_documents import (
    DocumentNotFoundError,
    DocumentNotRetryableError,
    RetryLimitReachedError,
    StudentDocumentDeletionService,
    StudentDocumentRetryService,
)
from app.application.content.student_upload import StudentDocumentUploadService
from app.application.content.upload import DuplicateContentError, UploadError
from app.bootstrap.container import build_container, shared_auth_throttle
from app.core.authorization import Permission
from app.core.config import settings
from app.core.dependencies import release_connection
from app.core.exceptions import RateLimitedError, error_response, public_message
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import IngestionStatus

router = APIRouter(prefix="/my-documents", tags=["my-documents"])
upload_service = build_container().get(StudentDocumentUploadService)
retry_service = build_container().get(StudentDocumentRetryService)
deletion_service = build_container().get(StudentDocumentDeletionService)
throttle = shared_auth_throttle()

# The service's codes that the contract states otherwise.
_CONTRACT_CODES = {
    "INVALID_IDEMPOTENCY_KEY": (422, "VALIDATION_FAILED"),
    "INVALID_FILE_NAME": (422, "VALIDATION_FAILED"),
    "OBJECT_STORAGE_NOT_CONFIGURED": (503, "SERVICE_UNAVAILABLE"),
    "OBJECT_STORAGE_FAILURE": (500, "INTERNAL_ERROR"),
    "UPLOAD_FAILED": (500, "INTERNAL_ERROR"),
}


# Bodies held at once per student in this process: each costs memory and disk.
_MAX_IN_FLIGHT = 3
_in_flight: Counter[str] = Counter()


@contextmanager
def _one_of_the_students_uploads(user_id: str) -> Iterator[None]:
    if _in_flight[user_id] >= _MAX_IN_FLIGHT:
        raise RateLimitedError(5)
    _in_flight[user_id] += 1
    try:
        yield
    finally:
        _in_flight[user_id] -= 1
        if not _in_flight[user_id]:
            del _in_flight[user_id]


# The request fields a refusal names, as the contract's validation errors do.
_REFUSED_FIELDS = {
    "INVALID_IDEMPOTENCY_KEY": "header.Idempotency-Key",
    "INVALID_FILE_NAME": "query.file_name",
}


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


async def _documents(reader: Reader, assets: list[ContentAsset]) -> list[Document]:
    failed = {asset.id for asset in assets if asset.ingestion_status is IngestionStatus.FAILED}
    jobs = await read_service.latest_jobs(reader, failed)
    used_up = await retry_service.used_up(reader.user_id, {asset_id for asset_id, job in jobs.items() if job.owner_may_retry})
    return [Document.from_domain(asset, jobs.get(asset.id), retries_left=asset.id not in used_up) for asset in assets]


def _not_found(request: Request) -> JSONResponse:
    return error_response(request, status.HTTP_404_NOT_FOUND, "RESOURCE_NOT_FOUND", "Resource not found")


async def _one_document(request: Request, reader: Reader, asset_id: str) -> JSONResponse:
    asset = await read_service.get_own_document(reader, asset_id)
    if asset is None:
        return _not_found(request)
    (document,) = await _documents(reader, [asset])
    return _success(request, document, status.HTTP_200_OK)


def _success(request: Request, document: Document, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "success": True,
            "data": document.model_dump(mode="json"),
            "error": None,
            "meta": {"request_id": _request_id(request)},
        },
    )


def _refused(request: Request, exc: UploadError) -> JSONResponse:
    if isinstance(exc, DuplicateContentError):
        # Only ever the caller's own document: the service never names another's.
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "success": False,
                "data": None,
                "error": {
                    "code": exc.code,
                    "message": "you have already uploaded this file",
                    "details": {"existing_asset_id": exc.existing_asset_id},
                },
                "meta": {"request_id": _request_id(request)},
            },
        )
    status_code, code = _CONTRACT_CODES.get(exc.code, (exc.status_code, exc.code))
    headers = {"Retry-After": "5"} if status_code == status.HTTP_503_SERVICE_UNAVAILABLE else None
    details: dict[str, object] | None = None
    if exc.code in _REFUSED_FIELDS:
        details = {"fields": [{"field": _REFUSED_FIELDS[exc.code], "code": "invalid", "message": public_message(exc)}]}
    return error_response(request, status_code, code, public_message(exc), details=details, headers=headers)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(release_connection)])
async def upload_my_document(
    request: Request,
    file_name: str | None = Query(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: Caller = Depends(reading(Permission.CONTENT_DOCUMENT_OWN)),
) -> JSONResponse:
    """Upload a private document as the raw request body. The same
    ``Idempotency-Key`` and bytes return the original document (200)."""
    context = caller.context
    await throttle.document_upload(context.user_id)  # before the body is read
    try:
        with _one_of_the_students_uploads(context.user_id):
            async with received_upload(
                request,
                max_bytes=settings.max_upload_bytes,
                timeout_seconds=settings.upload_read_timeout_seconds,
            ) as body:
                result = await upload_service.upload(
                    tenant_id=context.tenant_id,
                    user_id=context.user_id,
                    user_email=f"{context.user_id}@build.internal",
                    file_name=file_name,
                    idempotency_key=idempotency_key,
                    body=body,
                )
    except UploadError as exc:
        return _refused(request, exc)
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    # A replayed upload can answer with a document that has since failed.
    (document,) = await _documents(caller.reader, [result.asset])
    return _success(request, document, status_code)


@router.get("")
async def list_my_documents(
    request: Request,
    level: int | None = Query(default=None, ge=100, le=600, multiple_of=100),
    course_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2147483647),
    caller: Caller = Depends(reading(Permission.CONTENT_DOCUMENT_OWN)),
) -> JSONResponse:
    """Newest first, then by id. ``level`` and ``course_id`` match the shelf
    form, and an unfilled document matches no filter: none can be filled in
    yet, so a filtered list is empty."""
    if level is None and course_id is None:
        assets, total = await read_service.list_own_documents(caller.reader, limit=limit, offset=offset)
    else:
        assets, total = [], 0
    return JSONResponse(
        content={
            "success": True,
            "data": [document.model_dump(mode="json") for document in await _documents(caller.reader, assets)],
            "error": None,
            "meta": {"request_id": _request_id(request), "pagination": {"total": total, "limit": limit, "offset": offset}},
        }
    )


@router.get("/{asset_id}")
async def get_my_document(
    asset_id: str,
    request: Request,
    caller: Caller = Depends(reading(Permission.CONTENT_DOCUMENT_OWN)),
) -> JSONResponse:
    return await _one_document(request, caller.reader, asset_id)


@router.delete("/{asset_id}")
async def delete_my_document(
    asset_id: str,
    request: Request,
    caller: Caller = Depends(reading(Permission.CONTENT_DOCUMENT_OWN)),
) -> JSONResponse:
    """Delete the caller's document. A repeat after success is a 404."""
    if await read_service.get_own_document(caller.reader, asset_id) is None:
        return _not_found(request)
    try:
        await deletion_service.delete(tenant_id=caller.context.tenant_id, user_id=caller.context.user_id, asset_id=asset_id)
    except DocumentNotFoundError:
        return _not_found(request)
    return JSONResponse(content={"success": True, "data": {}, "error": None, "meta": {"request_id": _request_id(request)}})


@router.post("/{asset_id}/retry")
async def retry_my_document(
    asset_id: str,
    request: Request,
    caller: Caller = Depends(reading(Permission.CONTENT_DOCUMENT_OWN)),
) -> JSONResponse:
    """Process a failed document again, when ``ingestion.retry_available``."""
    context = caller.context
    try:
        await retry_service.retry(
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            asset_id=asset_id,
            correlation_id=_request_id(request),
        )
    except DocumentNotFoundError:
        return _not_found(request)
    except DocumentNotRetryableError:
        return error_response(request, status.HTTP_409_CONFLICT, "INGESTION_NOT_RETRYABLE", "This document can't be retried.")
    except RetryLimitReachedError as exc:
        raise RateLimitedError(exc.retry_after) from exc
    return await _one_document(request, caller.reader, asset_id)
