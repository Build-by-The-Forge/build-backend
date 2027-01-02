"""Migration 0034 on real PostgreSQL: one deletion per document, of a document
that exists, finished exactly when it has a completion time."""

from uuid import uuid4

import pytest

from pg_smoke.test_migration_0030 import REFUSED, _run, _world

pytestmark = pytest.mark.asyncio(loop_scope="session")

_INSERT = (
    "INSERT INTO content_deletions (id, tenant_id, asset_id, source_id, requested_by) VALUES (:id, :tenant, :asset, :source, :by)"
)


async def _deletion(w, **changes: str) -> str:
    row = str(uuid4())
    await _run(_INSERT, id=row, **{"tenant": w["tenant"], "asset": w["asset"], "source": w["source"], "by": w["user"], **changes})
    return row


async def test_a_new_row_is_pending_and_a_document_has_only_one():
    w = await _world()
    row = await _deletion(w)

    with pytest.raises(REFUSED):
        await _deletion(w)
    await _run("UPDATE content_deletions SET state = 'done', completed_at = now() WHERE id = :id", id=row)


async def test_what_it_refuses():
    w = await _world()
    with pytest.raises(REFUSED):
        await _deletion(w, asset=str(uuid4()))
    row = await _deletion(w)
    for change in ("state = 'done'", "completed_at = now()", "state = 'lost'", "attempts = -1"):
        with pytest.raises(REFUSED):
            await _run(f"UPDATE content_deletions SET {change} WHERE id = :id", id=row)
