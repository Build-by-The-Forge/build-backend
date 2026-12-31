"""content_blobs (M3-D): reading a row, and the claim and reference steps of
an upload (design, "Physical storage and its races"). Nothing here commits."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import case, null, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.content.blob import ContentBlob, blob_object_key
from app.infrastructure.db.models.content import ContentBlobModel


class SqlAlchemyBlobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tenant_id: str, blob_id: str) -> ContentBlob | None:
        """The tenant's blob, or None: another tenant's row is never returned."""
        statement = select(ContentBlobModel).where(ContentBlobModel.id == blob_id, ContentBlobModel.tenant_id == tenant_id)
        model = (await self._session.execute(statement)).scalar_one_or_none()
        if model is None:
            return None
        return ContentBlob(
            id=model.id,
            tenant_id=model.tenant_id,
            content_sha256=model.content_sha256,
            generation=model.generation,
            object_key=model.object_key,
            state=model.state,
        )

    async def claim(
        self, *, tenant_id: str, sha256: str, size_bytes: int, mime_type: str, claimed_until: datetime
    ) -> ContentBlob:
        """The tenant's live row for these bytes, created if there is none. A
        pending row's claim runs to ``claimed_until``, which keeps the sweeper
        off it while its object is written. Commit this on its own, before
        writing: the sweeper must be able to see the claim."""
        generation = str(uuid4())
        now = datetime.now(timezone.utc)
        insert = postgresql_insert if self._session.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = (
            insert(ContentBlobModel)
            .values(
                id=str(uuid4()),
                tenant_id=tenant_id,
                content_sha256=sha256,
                size_bytes=size_bytes,
                mime_type=mime_type,
                generation=generation,
                object_key=blob_object_key(tenant_id, sha256, generation),
                state="pending",
                claimed_until=claimed_until,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "content_sha256"],
                index_where=text("state <> 'deleting'"),
                # An active row holds no claim (ck_content_blobs_active_claim).
                set_={
                    "claimed_until": case((ContentBlobModel.state == "pending", claimed_until), else_=null()),
                    "updated_at": now,
                },
            )
            .returning(ContentBlobModel.id, ContentBlobModel.generation, ContentBlobModel.object_key, ContentBlobModel.state)
        )
        row = (await self._session.execute(statement)).one()
        return ContentBlob(
            id=row.id,
            tenant_id=tenant_id,
            content_sha256=sha256,
            generation=row.generation,
            object_key=row.object_key,
            state=row.state,
        )

    async def activate(self, tenant_id: str, blob_id: str) -> bool:
        """Marks a claimed row referenced and locks it until the caller's
        transaction ends, which must insert the document in that transaction.
        False when the sweeper took the row: claim again, for a new key."""
        result = await self._session.execute(
            update(ContentBlobModel)
            .where(
                ContentBlobModel.id == blob_id,
                ContentBlobModel.tenant_id == tenant_id,
                ContentBlobModel.state != "deleting",
            )
            .values(state="active", claimed_until=None, updated_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1
