"""content_blobs (M3-D): reading a row, the claim and reference steps of an
upload, and the sweep of rows nothing references (design, "Physical storage
and its races"). Nothing here commits."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import case, delete, exists, null, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.content.blob import ContentBlob, blob_object_key
from app.infrastructure.db.models.content import ContentAssetModel, ContentBlobModel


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

    async def release(self, tenant_id: str, blob_id: str, *, until: datetime) -> None:
        """A document stopped referencing the row. If none is left, it goes back
        to pending with a claim to ``until``: the sweeper waits that long, and
        an upload of the same bytes can still take it over."""
        active = (
            ContentBlobModel.id == blob_id,
            ContentBlobModel.tenant_id == tenant_id,
            ContentBlobModel.state == "active",
        )
        if (await self._session.execute(select(ContentBlobModel.id).where(*active).with_for_update())).first() is None:
            return
        # A second statement, as in mark_deleting: an upload that committed
        # while this one waited for the lock is visible to it.
        referenced = await self._session.scalar(
            select(ContentAssetModel.id)
            .where(ContentAssetModel.tenant_id == tenant_id, ContentAssetModel.blob_id == blob_id)
            .limit(1)
        )
        if referenced is not None:
            return
        await self._session.execute(
            update(ContentBlobModel)
            .where(*active)
            .values(state="pending", claimed_until=until, updated_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )

    async def sweepable(self, *, now: datetime, limit: int) -> list[tuple[str, str]]:
        """(tenant_id, blob_id) of rows that may be swept: those left deleting,
        and those with no live claim, none with a document. A candidate only:
        ``mark_deleting`` decides."""
        referenced = exists().where(
            ContentAssetModel.tenant_id == ContentBlobModel.tenant_id, ContentAssetModel.blob_id == ContentBlobModel.id
        )
        statement = (
            select(ContentBlobModel.tenant_id, ContentBlobModel.id)
            .where(~referenced, or_(ContentBlobModel.state == "deleting", _unclaimed(now)))
            .order_by(ContentBlobModel.updated_at, ContentBlobModel.id)
            .limit(limit)
        )
        return [(row.tenant_id, row.id) for row in await self._session.execute(statement)]

    async def mark_deleting(self, tenant_id: str, blob_id: str, *, now: datetime) -> str | None:
        """The object key to delete, with the row marked deleting; None if the
        row is claimed, referenced or gone. Commit before deleting the object."""
        locked = (
            await self._session.execute(
                select(ContentBlobModel.state, ContentBlobModel.object_key)
                .where(
                    ContentBlobModel.id == blob_id,
                    ContentBlobModel.tenant_id == tenant_id,
                    or_(ContentBlobModel.state == "deleting", _unclaimed(now)),
                )
                .with_for_update()
            )
        ).one_or_none()
        if locked is None:
            return None
        # A second statement, on purpose: an upload that committed while this
        # one waited for the lock is visible to it, but not to the statement
        # that did the waiting. It covers rows already deleting too: nothing
        # should reference one, and if something does, its object is kept.
        referenced = await self._session.scalar(
            select(ContentAssetModel.id)
            .where(ContentAssetModel.tenant_id == tenant_id, ContentAssetModel.blob_id == blob_id)
            .limit(1)
        )
        if referenced is not None:
            return None
        # updated_at orders the sweep, so a row whose object keeps failing to
        # delete goes to the back and doesn't crowd out the rest.
        await self._session.execute(
            update(ContentBlobModel)
            .where(ContentBlobModel.id == blob_id, ContentBlobModel.tenant_id == tenant_id)
            .values(state="deleting", claimed_until=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        return locked.object_key

    async def remove(self, tenant_id: str, blob_id: str) -> None:
        """Drops a deleting row, once its object is gone."""
        await self._session.execute(
            delete(ContentBlobModel)
            .where(
                ContentBlobModel.id == blob_id,
                ContentBlobModel.tenant_id == tenant_id,
                ContentBlobModel.state == "deleting",
            )
            .execution_options(synchronize_session=False)
        )


def _unclaimed(now: datetime):
    return or_(ContentBlobModel.claimed_until.is_(None), ContentBlobModel.claimed_until < now)
