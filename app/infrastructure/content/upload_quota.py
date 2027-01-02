"""A student's upload quota in a tenant (M3-D ruling 6).

One row per (tenant, owner) is checked and charged by a single conditional
UPDATE, in the caller's transaction: the transaction that references the
blob. Uploads racing at a limit queue on that row, so exactly the allowed
number succeeds, and a refused upload leaves no document.

The charge is the document's own size, even when another student holds the
same bytes: a smaller charge would tell the student that someone else does.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models.content import ContentUploadUsageModel as Usage


class SqlAlchemyUploadQuota:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def allows(
        self, *, tenant_id: str, owner_user_id: str, size_bytes: int, day: date, uploads_per_day: int, stored_bytes_limit: int
    ) -> bool:
        """Whether ``charge`` would accept this now. It reserves nothing: it only
        keeps a student who is already over a limit from writing an object."""
        usage = (
            await self._session.execute(
                select(Usage.usage_day, Usage.uploads_on_day, Usage.stored_bytes).where(
                    Usage.tenant_id == tenant_id, Usage.owner_user_id == owner_user_id
                )
            )
        ).first()
        counted, stored = (0, 0) if usage is None else (0 if usage.usage_day < day else usage.uploads_on_day, usage.stored_bytes)
        return counted < uploads_per_day and stored + size_bytes <= stored_bytes_limit

    async def charge(
        self, *, tenant_id: str, owner_user_id: str, size_bytes: int, day: date, uploads_per_day: int, stored_bytes_limit: int
    ) -> bool:
        """Charges one upload of ``size_bytes`` made on ``day``. False, with
        nothing charged, if it would pass either limit. Commits nothing."""
        if size_bytes < 0:
            raise ValueError("an upload's size can't be negative")
        insert = postgresql_insert if self._session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await self._session.execute(
            insert(Usage)
            .values(tenant_id=tenant_id, owner_user_id=owner_user_id, usage_day=day)
            .on_conflict_do_nothing(index_elements=["tenant_id", "owner_user_id"])
        )
        # The count restarts on a later day only. A caller whose clock is still
        # on the previous day adds to the newer count instead of resetting it.
        new_day = Usage.usage_day < day
        counted = case((new_day, 0), else_=Usage.uploads_on_day)
        result = await self._session.execute(
            update(Usage)
            .where(
                Usage.tenant_id == tenant_id,
                Usage.owner_user_id == owner_user_id,
                counted < uploads_per_day,
                Usage.stored_bytes + size_bytes <= stored_bytes_limit,
            )
            .values(
                uploads_on_day=counted + 1,
                usage_day=case((new_day, day), else_=Usage.usage_day),
                stored_bytes=Usage.stored_bytes + size_bytes,
            )
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def release(self, *, tenant_id: str, owner_user_id: str, size_bytes: int) -> None:
        """Gives back a deleted document's bytes. The day's upload count stays:
        deleting doesn't buy more uploads. Commits nothing."""
        await self._session.execute(
            update(Usage)
            .where(Usage.tenant_id == tenant_id, Usage.owner_user_id == owner_user_id)
            .values(stored_bytes=case((Usage.stored_bytes > size_bytes, Usage.stored_bytes - size_bytes), else_=0))
            .execution_options(synchronize_session=False)
        )
