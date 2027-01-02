"""A student's upload (M3-D, "Upload"): private to them, charged to their
quota, stored in a blob, and quarantined until its scan accepts it.

The order keeps a committed document from ever pointing at a missing object
(design, "Physical storage and its races"): claim the blob and commit; write
the object, always; then reference the blob and insert the document in one
transaction. A blob object is never deleted here: another document may share
it, and the sweeper removes the ones nothing references.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from app.application.common.uow import ContentUnitOfWorkFactory
from app.application.content.upload import (
    DuplicateContentError,
    IdempotencyKeyReusedError,
    InvalidUploadRequestError,
    UploadedBody,
    UploadError,
    UploadResult,
    UploadStorageUnavailableError,
    derive_asset_id,
    detect_mime_type,
    storage_uri_for,
    store_object,
    validate_file_name,
    validate_idempotency_key,
)
from app.domain.content.asset import ContentAsset
from app.domain.content.blob import ContentBlob
from app.domain.content.enums import AssetStatus
from app.domain.content.storage import (
    ObjectNotFoundError,
    ObjectStorage,
    ObjectStorageError,
    ObjectStorageUnavailableError,
)
from app.events.event_bus import EventBus

# A claim is lost only if the sweeper takes the row between claim and
# reference, which needs the write to outlast the claim.
_ATTEMPTS = 3


class UploadQuotaExceededError(UploadError):
    """Decided only by the caller's own usage."""

    status_code = 429
    code = "QUOTA_EXCEEDED"


def _key_of_a_deleted_document() -> IdempotencyKeyReusedError:
    return IdempotencyKeyReusedError("this Idempotency-Key was used for a document that has since been deleted")


def _quota_exceeded() -> UploadQuotaExceededError:
    return UploadQuotaExceededError("your upload limit is reached")


class StudentDocumentUploadService:
    def __init__(
        self,
        *,
        uow_factory: ContentUnitOfWorkFactory,
        storage_factory: Callable[[], ObjectStorage],
        bucket: Callable[[], str],
        uploads_per_day: Callable[[], int],
        stored_bytes_limit: Callable[[], int],
        claim_seconds: Callable[[], int],
        event_bus: EventBus | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._storage_factory = storage_factory
        self._bucket = bucket
        self._uploads_per_day = uploads_per_day
        self._stored_bytes_limit = stored_bytes_limit
        self._claim_seconds = claim_seconds
        self._event_bus = event_bus or EventBus()

    async def upload(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_email: str,
        file_name: str | None,
        idempotency_key: str | None,
        body: UploadedBody,
    ) -> UploadResult:
        key = validate_idempotency_key(idempotency_key)
        name = validate_file_name(file_name)
        if body.size_bytes == 0:
            raise InvalidUploadRequestError("the upload is empty", code="EMPTY_UPLOAD")
        mime_type = detect_mime_type(body.head, name)

        async with self._uow_factory() as uow:
            source = await uow.sources.ensure_personal_source(tenant_id=tenant_id, user_id=user_id, user_email=user_email)
        # The student's own source makes the id theirs: two students' keys can't collide.
        asset_id = derive_asset_id(tenant_id, source.id, key)

        async with self._uow_factory() as uow:
            existing = await uow.assets.get_asset_by_id(asset_id)
            existing_blob = None
            if existing is not None and existing.blob_id is not None:
                existing_blob = await uow.blobs.get(tenant_id, existing.blob_id)
            own = None if existing is not None else await uow.assets.get_personal_asset_by_hash(body.sha256, tenant_id, user_id)
        if existing is not None:
            return await self._replay(existing, existing_blob, body)
        if own is not None:
            raise DuplicateContentError(own.id)  # the student's own, never anyone else's

        # Before anything is written: a student over a limit costs no storage.
        async with self._uow_factory() as uow:
            allowed = await uow.quota.allows(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                size_bytes=body.size_bytes,
                day=datetime.now(timezone.utc).date(),
                uploads_per_day=self._uploads_per_day(),
                stored_bytes_limit=self._stored_bytes_limit(),
            )
        if not allowed:
            return await self._over_quota(asset_id, tenant_id, user_id, body)

        storage = self._storage()
        for _ in range(_ATTEMPTS):
            async with self._uow_factory() as uow:  # the claim commits before the write
                blob = await uow.blobs.claim(
                    tenant_id=tenant_id,
                    sha256=body.sha256,
                    size_bytes=body.size_bytes,
                    mime_type=mime_type,
                    claimed_until=datetime.now(timezone.utc) + timedelta(seconds=self._claim_seconds()),
                )
            # Always written, even if the row already had its object: the same
            # work whether or not anyone else holds these bytes (G-25).
            await store_object(storage, blob.object_key, body, mime_type)
            asset = ContentAsset.create(
                source_id=source.id,
                tenant_id=tenant_id,
                file_name=name,
                mime_type=mime_type,
                file_size_bytes=body.size_bytes,
                content_sha256=body.sha256,
                storage_uri=storage_uri_for(self._bucket(), blob.object_key),
                created_by=user_id,
                created_by_email=user_email,
                metadata={"upload": {"detected_mime_type": mime_type}},
                asset_id=asset_id,
                blob_id=blob.id,
                ownership_class="personal",
                owner_user_id=user_id,
            )
            events = asset.pull_events()
            try:
                saved = await self._reference(asset, blob)
            except IntegrityError:
                committed = await self._committed(asset_id, tenant_id, user_id, body)
                if committed is None:
                    raise UploadError("the upload could not be recorded") from None
                return committed
            except UploadQuotaExceededError:
                return await self._over_quota(asset_id, tenant_id, user_id, body)
            if saved is not None:
                if events:
                    self._event_bus.publish_all(events)
                return UploadResult(saved, created=True)
        raise UploadStorageUnavailableError("the upload could not be stored; retry")

    async def _reference(self, asset: ContentAsset, blob: ContentBlob) -> ContentAsset | None:
        """The blob reference, the quota charge and the document, together.
        None, with nothing written, if the sweeper took the blob."""
        assert asset.tenant_id is not None and asset.owner_user_id is not None
        async with self._uow_factory() as uow:
            if not await uow.blobs.activate(asset.tenant_id, blob.id):
                return None
            charged = await uow.quota.charge(
                tenant_id=asset.tenant_id,
                owner_user_id=asset.owner_user_id,
                size_bytes=asset.file_size_bytes,
                day=datetime.now(timezone.utc).date(),
                uploads_per_day=self._uploads_per_day(),
                stored_bytes_limit=self._stored_bytes_limit(),
            )
            if not charged:
                raise _quota_exceeded()  # rolls the reference back
            return await uow.assets.insert_asset(asset)

    async def _over_quota(self, asset_id: str, tenant_id: str, user_id: str, body: UploadedBody) -> UploadResult:
        """Another of this student's requests may have taken the last of the
        allowance with this very upload."""
        committed = await self._committed(asset_id, tenant_id, user_id, body)
        if committed is None:
            raise _quota_exceeded()
        return committed

    async def _committed(self, asset_id: str, tenant_id: str, user_id: str, body: UploadedBody) -> UploadResult | None:
        """What another of this student's requests committed first, under the
        same key or with the same bytes. None if neither: decided by what was
        committed, not by the error."""
        async with self._uow_factory() as uow:
            winner = await uow.assets.get_asset_by_id(asset_id)
            own = None if winner is not None else await uow.assets.get_personal_asset_by_hash(body.sha256, tenant_id, user_id)
        if winner is not None:
            if winner.status is AssetStatus.DELETED:
                raise _key_of_a_deleted_document()
            if winner.content_sha256 == body.sha256:
                return UploadResult(winner, created=False)
            raise IdempotencyKeyReusedError("this Idempotency-Key was already used for different content")
        if own is not None:
            raise DuplicateContentError(own.id)  # the student's own, never anyone else's
        return None

    async def _replay(self, existing: ContentAsset, blob: ContentBlob | None, body: UploadedBody) -> UploadResult:
        if existing.content_sha256 != body.sha256:
            raise IdempotencyKeyReusedError("this Idempotency-Key was already used for different content")
        if existing.status is AssetStatus.DELETED:
            # A replay must not bring a deleted document back, or answer with it.
            raise _key_of_a_deleted_document()
        if blob is None:
            return UploadResult(existing, created=False)
        storage = self._storage()
        try:
            await storage.head(blob.object_key)
        except ObjectNotFoundError:
            # The document exists but its object does not: heal it from the identical bytes.
            await store_object(storage, blob.object_key, body, existing.mime_type)
        except ObjectStorageUnavailableError as exc:
            raise UploadStorageUnavailableError("object storage is unavailable; retry later") from exc
        except ObjectStorageError as exc:
            raise UploadError("object storage failed", code="OBJECT_STORAGE_FAILURE") from exc
        return UploadResult(existing, created=False)

    def _storage(self) -> ObjectStorage:
        try:
            return self._storage_factory()
        except ObjectStorageError as exc:
            raise UploadError("object storage is not configured", code="OBJECT_STORAGE_NOT_CONFIGURED") from exc
