"""What a student does to their own document after uploading it (M3-D).

Every action takes the document's row lock first, so two requests about one
document are handled one after the other.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone

from app.application.common.uow import ContentUnitOfWorkFactory, ContentUnitOfWorkPort
from app.application.content.job_commands import ReprocessAssetCommand
from app.application.content.job_handlers import ReprocessAssetHandler
from app.application.content.read_policy import UNREADABLE_STATUSES
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import IngestionStatus
from app.domain.content.job import ContentIngestionJob
from app.events.base import DomainEvent
from app.events.event_bus import EventBus


class DocumentNotFoundError(Exception):
    """Not the caller's own document, whatever the reason."""


class DocumentNotRetryableError(Exception):
    """There is no failure here that another try could fix."""


class RetryLimitReachedError(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("retry limit reached")
        self.retry_after = retry_after


async def lock_own_document(uow: ContentUnitOfWorkPort, tenant_id: str, user_id: str, asset_id: str) -> ContentAsset:
    asset = await uow.assets.lock_asset(asset_id)
    if asset is None or (asset.tenant_id, asset.ownership_class, asset.owner_user_id) != (tenant_id, "personal", user_id):
        raise DocumentNotFoundError
    if asset.status.value in UNREADABLE_STATUSES:  # revoked or deleted
        raise DocumentNotFoundError
    return asset


# A new run can be queued between locking the runs and locking the document.
_LOCK_ATTEMPTS = 5


class StudentDocumentDeletionService:
    def __init__(
        self,
        *,
        uow_factory: ContentUnitOfWorkFactory,
        blob_grace_seconds: Callable[[], int],
        event_bus: EventBus | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._blob_grace_seconds = blob_grace_seconds
        self._event_bus = event_bus or EventBus()

    async def delete(self, *, tenant_id: str, user_id: str, asset_id: str) -> None:
        """Deletes the caller's document in one transaction. Once it commits
        the document can't be listed, opened, retrieved or newly cited; the AI
        service's copy of its index is removed by the worker."""
        for _ in range(_LOCK_ATTEMPTS):
            async with self._uow_factory() as uow:
                # Runs before the document: the order the worker takes them in.
                jobs = await uow.jobs.lock_jobs_for_asset(asset_id)
                asset = await lock_own_document(uow, tenant_id, user_id, asset_id)
                _, total = await uow.jobs.list_jobs_for_asset(asset_id, limit=1)
                if total != len(jobs):
                    continue  # leaving the block releases the locks
                events = await self._delete(uow, asset, jobs, user_id)
            self._event_bus.publish_all(events)
            return
        raise RuntimeError("the document's runs kept changing while it was being deleted")

    async def _delete(
        self, uow: ContentUnitOfWorkPort, asset: ContentAsset, jobs: list[ContentIngestionJob], user_id: str
    ) -> list[DomainEvent]:
        assert asset.tenant_id is not None
        blob_id = asset.blob_id
        asset.delete()
        events = asset.pull_events()
        for job in jobs:
            if job.cancel_for_deletion():
                events.extend(job.pull_events())
                await uow.jobs.save_job(job)
        await uow.assets.save_asset(asset)

        # A lowering: every retrieving call denies the document until the AI
        # service holds it. The outbox row then removes the index itself.
        await uow.scope_assignments.enqueue(
            tenant_id=asset.tenant_id, asset_id=asset.id, scope="unknown", reason="deleted by owner", decided_by=user_id
        )
        await uow.deletions.withdraw_publications(asset.tenant_id, asset.id, ended_by=user_id)
        await uow.deletions.enqueue(tenant_id=asset.tenant_id, asset_id=asset.id, source_id=asset.source_id, requested_by=user_id)

        # The blob before the quota row: the order an upload locks them in.
        if blob_id is not None:
            until = datetime.now(timezone.utc) + timedelta(seconds=self._blob_grace_seconds())
            await uow.blobs.release(asset.tenant_id, blob_id, until=until)
        await uow.quota.release(tenant_id=asset.tenant_id, owner_user_id=user_id, size_bytes=asset.file_size_bytes)
        return events


class StudentDocumentRetryService:
    def __init__(
        self,
        *,
        uow_factory: ContentUnitOfWorkFactory,
        bucket: Callable[[], str],
        retries_per_day: Callable[[], int],
        event_bus: EventBus | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._uow_factory = uow_factory
        self._bucket = bucket
        self._retries_per_day = retries_per_day
        self._event_bus = event_bus or EventBus()
        self._clock = clock

    async def used_up(self, user_id: str, asset_ids: set[str]) -> set[str]:
        """Which of these the owner has no retries left for today."""
        if not asset_ids:
            return set()
        midnight = datetime.combine(self._clock().date(), time.min, tzinfo=timezone.utc)
        async with self._uow_factory() as uow:
            return {asset_id for asset_id in asset_ids if await self._limit_reached(uow, user_id, asset_id, midnight)}

    async def _limit_reached(self, uow: ContentUnitOfWorkPort, user_id: str, asset_id: str, midnight: datetime) -> bool:
        # The day's retries are the runs the owner started for this document.
        return await uow.jobs.count_reruns(asset_id, created_by=user_id, since=midnight) >= self._retries_per_day()

    async def retry(self, *, tenant_id: str, user_id: str, asset_id: str, correlation_id: str | None = None) -> None:
        """Starts a new run of a failed document. While an earlier retry is
        still under way this does nothing."""
        async with self._uow_factory() as uow:
            await lock_own_document(uow, tenant_id, user_id, asset_id)
            job = await uow.jobs.get_latest_job_for_asset(asset_id)
            if job is None:
                raise DocumentNotRetryableError
            running = job.status not in (IngestionStatus.READY, IngestionStatus.FAILED) or job.retries_automatically
            if running and job.run_number > 1:
                return
            if not job.owner_may_retry:
                raise DocumentNotRetryableError

            now = self._clock()
            midnight = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
            if await self._limit_reached(uow, user_id, asset_id, midnight):
                raise RetryLimitReachedError(int((midnight + timedelta(days=1) - now).total_seconds()))

            await ReprocessAssetHandler(uow, self._event_bus, bucket=self._bucket()).handle(
                ReprocessAssetCommand(asset_id=asset_id, tenant_id=tenant_id, created_by=user_id, correlation_id=correlation_id)
            )
