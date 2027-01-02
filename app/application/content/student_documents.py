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
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import IngestionStatus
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
    return asset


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

            # The day's retries are the runs the owner started for this document.
            now = self._clock()
            midnight = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
            if await uow.jobs.count_reruns(asset_id, created_by=user_id, since=midnight) >= self._retries_per_day():
                raise RetryLimitReachedError(int((midnight + timedelta(days=1) - now).total_seconds()))

            await ReprocessAssetHandler(uow, self._event_bus, bucket=self._bucket()).handle(
                ReprocessAssetCommand(asset_id=asset_id, tenant_id=tenant_id, created_by=user_id, correlation_id=correlation_id)
            )
