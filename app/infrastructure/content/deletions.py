"""What deleting a document writes beside the document itself (G-32): its
publication ends, and a ``content_deletions`` row asks the AI service to
remove the index. The row is written in the deleting transaction and stays
pending until the AI service confirms. It is kept: it's the durable record of
the deletion (tenant, asset, source), with nothing of the content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models.content import ContentDeletionModel, ContentPublicationModel


@dataclass(frozen=True, slots=True)
class PendingDeletion:
    id: str
    tenant_id: str
    asset_id: str
    attempts: int


class SqlAlchemyDocumentDeletionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def withdraw_publications(self, tenant_id: str, asset_id: str, *, ended_by: str) -> None:
        await self._session.execute(
            update(ContentPublicationModel)
            .where(
                ContentPublicationModel.tenant_id == tenant_id,
                ContentPublicationModel.asset_id == asset_id,
                ContentPublicationModel.state.in_(("requested", "published")),
            )
            .values(state="withdrawn", hidden_at=None, ended_at=datetime.now(timezone.utc), ended_by=ended_by)
            .execution_options(synchronize_session=False)
        )

    async def enqueue(self, *, tenant_id: str, asset_id: str, source_id: str, requested_by: str) -> None:
        now = datetime.now(timezone.utc)
        self._session.add(
            ContentDeletionModel(
                id=str(uuid4()),
                tenant_id=tenant_id,
                asset_id=asset_id,
                source_id=source_id,
                requested_by=requested_by,
                created_at=now,
                state="pending",
                attempts=0,
                next_attempt_at=now,
            )
        )
        await self._session.flush()

    async def claim_due(self, excluded_ids: set[str]) -> PendingDeletion | None:
        """The oldest pending row that is due, locked so no other dispatcher
        takes it in this transaction."""
        statement = (
            select(ContentDeletionModel)
            .where(
                ContentDeletionModel.state == "pending",
                ContentDeletionModel.next_attempt_at <= datetime.now(timezone.utc),
            )
            .order_by(ContentDeletionModel.next_attempt_at.asc(), ContentDeletionModel.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if excluded_ids:
            statement = statement.where(ContentDeletionModel.id.not_in(excluded_ids))
        model = (await self._session.execute(statement)).scalar_one_or_none()
        if model is None:
            return None
        return PendingDeletion(id=model.id, tenant_id=model.tenant_id, asset_id=model.asset_id, attempts=model.attempts)

    async def complete(self, deletion: PendingDeletion) -> None:
        await self._session.execute(
            update(ContentDeletionModel)
            .where(ContentDeletionModel.id == deletion.id, ContentDeletionModel.state == "pending")
            .values(state="done", completed_at=datetime.now(timezone.utc), last_error_code=None)
        )

    async def record_failure(self, deletion: PendingDeletion, error_code: str, delay_seconds: int) -> None:
        """Still pending: retried after the delay. Nothing is assumed removed."""
        await self._session.execute(
            update(ContentDeletionModel)
            .where(ContentDeletionModel.id == deletion.id, ContentDeletionModel.state == "pending")
            .values(
                attempts=ContentDeletionModel.attempts + 1,
                last_error_code=error_code[:64],
                next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=delay_seconds),
            )
        )

    async def backlog(self) -> tuple[int, datetime | None]:
        """(pending count, oldest created_at) for the age alerts."""
        statement = select(func.count(ContentDeletionModel.id), func.min(ContentDeletionModel.created_at)).where(
            ContentDeletionModel.state == "pending"
        )
        count, oldest = (await self._session.execute(statement)).one()
        return int(count), oldest
