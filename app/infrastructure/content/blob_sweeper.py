"""Deletes blobs that no document references (M3-D). Each step commits on its
own, so a crash resumes from the row left ``deleting``."""

from __future__ import annotations

from datetime import datetime, timezone

import structlog

from app.db.session import SessionLocal
from app.domain.content.storage import ObjectNotFoundError, ObjectStorage, ObjectStorageError
from app.infrastructure.content.blob_repository import SqlAlchemyBlobRepository

logger = structlog.get_logger(__name__)


async def sweep_blobs(storage: ObjectStorage, *, limit: int = 100, now: datetime | None = None) -> int:
    """Returns how many blobs were removed. One whose object can't be deleted
    stays ``deleting`` for the next pass."""
    now = now or datetime.now(timezone.utc)
    async with SessionLocal() as session:
        candidates = await SqlAlchemyBlobRepository(session).sweepable(now=now, limit=limit)
    removed = 0
    for tenant_id, blob_id in candidates:
        async with SessionLocal() as session:
            object_key = await SqlAlchemyBlobRepository(session).mark_deleting(tenant_id, blob_id, now=now)
            await session.commit()
        if object_key is None:
            continue
        try:
            await storage.delete(object_key)
        except ObjectNotFoundError:
            pass
        except ObjectStorageError as exc:
            logger.warning("content_blob_delete_failed", blob_id=blob_id, exception_type=type(exc).__name__)
            continue
        async with SessionLocal() as session:
            await SqlAlchemyBlobRepository(session).remove(tenant_id, blob_id)
            await session.commit()
        removed += 1
    return removed
