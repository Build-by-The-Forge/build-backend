from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.content.enums import IngestionStatus
from app.domain.content.ingestion_event import IngestionEventRecord
from app.domain.content.job import CallbackOutcome, ContentIngestionJob
from app.domain.repositories.content_job import ContentIngestionJobRepository
from app.infrastructure.content.job_mappers import (
    content_job_model_to_domain,
    content_job_to_model,
)
from app.infrastructure.db.models.content import (
    ContentIngestionEventModel,
    ContentIngestionJobModel,
)

# Statuses in which a job is finished. Any other is active, and a document
# has at most one active job (ux_content_ingestion_jobs_active_asset).
INACTIVE_JOB_STATUSES = (IngestionStatus.READY.value, IngestionStatus.FAILED.value)


def is_active_job_conflict(exc: IntegrityError) -> bool:
    """True when a write was refused because the document already has an
    active job: the index on PostgreSQL, its column on SQLite."""
    message = str(exc.orig)
    return (
        "ux_content_ingestion_jobs_active_asset" in message
        or message.strip() == "UNIQUE constraint failed: content_ingestion_jobs.asset_id"
    )


class SqlAlchemyContentIngestionJobRepository(ContentIngestionJobRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_job(self, job: ContentIngestionJob) -> ContentIngestionJob:
        stmt = select(ContentIngestionJobModel).where(ContentIngestionJobModel.id == job.id)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()

        if model is None:
            model = content_job_to_model(job)
            self._session.add(model)
        else:
            model = content_job_to_model(job, model)

        await self._session.flush()
        return content_job_model_to_domain(model)

    async def get_job_by_id(self, job_id: str) -> ContentIngestionJob | None:
        stmt = select(ContentIngestionJobModel).where(ContentIngestionJobModel.id == job_id)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def get_job_for_update(self, job_id: str) -> ContentIngestionJob | None:
        # SELECT ... FOR UPDATE on PostgreSQL; SQLite ignores the lock.
        stmt = select(ContentIngestionJobModel).where(ContentIngestionJobModel.id == job_id).with_for_update()
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def get_latest_job_for_asset(self, asset_id: str) -> ContentIngestionJob | None:
        stmt = (
            select(ContentIngestionJobModel)
            .where(ContentIngestionJobModel.asset_id == asset_id)
            .order_by(
                ContentIngestionJobModel.run_number.desc(),
                ContentIngestionJobModel.created_at.desc(),
            )
            .limit(1)
        )
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def lock_jobs_for_asset(self, asset_id: str) -> list[ContentIngestionJob]:
        # In id order, so two lockers of one document's jobs can't deadlock.
        stmt = (
            select(ContentIngestionJobModel)
            .where(ContentIngestionJobModel.asset_id == asset_id)
            .order_by(ContentIngestionJobModel.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_job_model_to_domain(model) for model in models]

    async def count_reruns(self, asset_id: str, *, created_by: str, since: datetime) -> int:
        stmt = select(func.count()).where(
            ContentIngestionJobModel.asset_id == asset_id,
            ContentIngestionJobModel.run_number > 1,
            ContentIngestionJobModel.created_by == created_by,
            ContentIngestionJobModel.created_at >= since,
        )
        return int((await self._session.execute(stmt)).scalar_one())

    async def list_jobs_for_asset(self, asset_id: str, limit: int = 50, offset: int = 0) -> tuple[list[ContentIngestionJob], int]:
        base = select(ContentIngestionJobModel).where(ContentIngestionJobModel.asset_id == asset_id)
        count_stmt = select(func.count()).select_from(base.subquery())
        total = (await self._session.execute(count_stmt)).scalar_one()

        stmt = (
            base.order_by(
                ContentIngestionJobModel.run_number.desc(),
                ContentIngestionJobModel.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_job_model_to_domain(m) for m in models], total

    async def list_pending_jobs(self, tenant_id: str | None = None, limit: int = 50) -> list[ContentIngestionJob]:
        now = datetime.now(timezone.utc)
        stmt = select(ContentIngestionJobModel).where(
            or_(
                ContentIngestionJobModel.status == IngestionStatus.QUEUED.value,
                (
                    (ContentIngestionJobModel.status == IngestionStatus.FAILED.value)
                    & (ContentIngestionJobModel.is_retryable.is_(True))
                    & (ContentIngestionJobModel.next_retry_at <= now)
                ),
            )
        )
        if tenant_id is not None:
            stmt = stmt.where(ContentIngestionJobModel.tenant_id == tenant_id)

        stmt = stmt.order_by(ContentIngestionJobModel.created_at.asc()).limit(limit)
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_job_model_to_domain(m) for m in models]

    async def claim_next_due_dispatch(self, excluded_ids: set[str]) -> ContentIngestionJob | None:
        stmt = (
            select(ContentIngestionJobModel)
            .where(
                ContentIngestionJobModel.status == IngestionStatus.QUEUED.value,
                or_(
                    ContentIngestionJobModel.next_retry_at.is_(None),
                    ContentIngestionJobModel.next_retry_at <= func.now(),
                ),
            )
            .order_by(ContentIngestionJobModel.created_at.asc(), ContentIngestionJobModel.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if excluded_ids:
            stmt = stmt.where(ContentIngestionJobModel.id.not_in(excluded_ids))
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def claim_next_retryable_failure(self, excluded_ids: set[str]) -> ContentIngestionJob | None:
        # A failure whose document already has an active run (a reprocess,
        # say) isn't retried: a document has one active job at a time.
        other = aliased(ContentIngestionJobModel)
        active_run = (
            select(other.id)
            .where(
                other.asset_id == ContentIngestionJobModel.asset_id,
                other.status.not_in(INACTIVE_JOB_STATUSES),
            )
            .exists()
        )
        stmt = (
            select(ContentIngestionJobModel)
            .where(
                ContentIngestionJobModel.status == IngestionStatus.FAILED.value,
                ContentIngestionJobModel.is_retryable.is_(True),
                ContentIngestionJobModel.attempt_count < ContentIngestionJobModel.max_attempts,
                ~active_run,
            )
            .order_by(ContentIngestionJobModel.updated_at.asc(), ContentIngestionJobModel.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if excluded_ids:
            stmt = stmt.where(ContentIngestionJobModel.id.not_in(excluded_ids))
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def claim_next_overdue_job(
        self,
        excluded_ids: set[str],
        processing_seconds: int,
        stage_seconds: int,
        max_in_flight_seconds: int,
    ) -> ContentIngestionJob | None:
        if min(processing_seconds, stage_seconds, max_in_flight_seconds) < 1:
            raise ValueError("recovery deadlines must be at least 1 second")
        now = datetime.now(timezone.utc)
        later_stages = (
            IngestionStatus.EXTRACTED.value,
            IngestionStatus.CHUNKED.value,
            IngestionStatus.INDEXED.value,
        )
        due = or_(
            and_(
                ContentIngestionJobModel.status == IngestionStatus.PROCESSING.value,
                ContentIngestionJobModel.updated_at <= now - timedelta(seconds=processing_seconds),
            ),
            and_(
                ContentIngestionJobModel.status.in_(later_stages),
                ContentIngestionJobModel.updated_at <= now - timedelta(seconds=stage_seconds),
            ),
            and_(
                ContentIngestionJobModel.last_dispatched_at.is_not(None),
                ContentIngestionJobModel.last_dispatched_at <= now - timedelta(seconds=max_in_flight_seconds),
            ),
        )
        stmt = (
            select(ContentIngestionJobModel)
            .where(
                ContentIngestionJobModel.status.in_(
                    (
                        IngestionStatus.PROCESSING.value,
                        IngestionStatus.EXTRACTED.value,
                        IngestionStatus.CHUNKED.value,
                        IngestionStatus.INDEXED.value,
                    )
                ),
                due,
            )
            .order_by(ContentIngestionJobModel.updated_at.asc(), ContentIngestionJobModel.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if excluded_ids:
            stmt = stmt.where(ContentIngestionJobModel.id.not_in(excluded_ids))
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return content_job_model_to_domain(model) if model else None

    async def list_jobs(
        self,
        tenant_id: str | None = None,
        asset_id: str | None = None,
        source_id: str | None = None,
        status: IngestionStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ContentIngestionJob], int]:
        stmt = select(ContentIngestionJobModel)

        if tenant_id is not None:
            stmt = stmt.where(
                or_(
                    ContentIngestionJobModel.tenant_id == tenant_id,
                    ContentIngestionJobModel.tenant_id.is_(None),
                )
            )
        if asset_id is not None:
            stmt = stmt.where(ContentIngestionJobModel.asset_id == asset_id)
        if source_id is not None:
            stmt = stmt.where(ContentIngestionJobModel.source_id == source_id)
        if status is not None:
            stmt = stmt.where(ContentIngestionJobModel.status == status.value)

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await self._session.execute(count_stmt)).scalar_one()

        stmt = stmt.order_by(ContentIngestionJobModel.created_at.desc()).limit(limit).offset(offset)
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_job_model_to_domain(m) for m in models], total


class SqlAlchemyIngestionEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, event_id: str) -> IngestionEventRecord | None:
        model = await self._session.get(ContentIngestionEventModel, event_id)
        if model is None:
            return None
        return IngestionEventRecord(
            event_id=model.event_id,
            job_id=model.job_id,
            tenant_id=model.tenant_id,
            run_number=model.run_number,
            attempt_count=model.attempt_count,
            external_task_id=model.external_task_id,
            event_type=model.event_type,
            stage=model.stage,
            payload_sha256=model.payload_sha256,
            outcome=CallbackOutcome(model.outcome),
            received_at=model.received_at,
        )

    async def add(self, record: IngestionEventRecord) -> None:
        self._session.add(
            ContentIngestionEventModel(
                event_id=record.event_id,
                job_id=record.job_id,
                tenant_id=record.tenant_id,
                run_number=record.run_number,
                attempt_count=record.attempt_count,
                external_task_id=record.external_task_id,
                event_type=record.event_type,
                stage=record.stage,
                payload_sha256=record.payload_sha256,
                outcome=record.outcome.value,
                received_at=record.received_at,
            )
        )
        await self._session.flush()
