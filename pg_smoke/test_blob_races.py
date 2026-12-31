"""Uploads and the blob sweeper racing on real PostgreSQL (M3-D): an upload
can't lose its object. Either it referenced first and the sweeper sees that,
or it finds the row deleting and gets a key of its own."""

import asyncio
from datetime import datetime, timezone

import pytest

from app.db.session import SessionLocal
from app.infrastructure.content.blob_repository import SqlAlchemyBlobRepository
from tests.integration.content.test_blob_claim import activate, claim, later, new_sha
from tests.integration.content.test_blob_sweeper import document, tomorrow
from tests.integration.content.test_classification import world

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def mark(tenant_id: str, blob_id: str, now: datetime) -> str | None:
    async with SessionLocal() as session:
        key = await SqlAlchemyBlobRepository(session).mark_deleting(tenant_id, blob_id, now=now)
        await session.commit()
    return key


async def test_racing_uploads_of_the_same_bytes_share_one_row():
    w, sha = await world(), new_sha()

    blobs = await asyncio.gather(*(claim(w["tenant"], sha) for _ in range(8)))

    assert len({blob.id for blob in blobs}) == 1
    assert len({blob.object_key for blob in blobs}) == 1


async def test_a_sweeper_waiting_on_an_upload_sees_its_document():
    w = await world()
    blob = await claim(w["tenant"], new_sha())
    assert await activate(w["tenant"], blob.id)  # no document yet: sweepable

    async with SessionLocal() as upload:
        assert await SqlAlchemyBlobRepository(upload).activate(w["tenant"], blob.id)
        sweeper = asyncio.create_task(mark(w["tenant"], blob.id, datetime.now(timezone.utc)))
        await asyncio.sleep(0.5)
        assert not sweeper.done()  # waiting on the upload's row lock
        upload.add(document(w, blob.id))
        await upload.flush()
        await upload.commit()

    assert await sweeper is None


async def test_an_upload_waiting_on_the_sweeper_gets_a_new_key():
    w, sha = await world(), new_sha()
    old = await claim(w["tenant"], sha, until=later(1))

    async with SessionLocal() as sweeping:
        key = await SqlAlchemyBlobRepository(sweeping).mark_deleting(w["tenant"], old.id, now=tomorrow())
        assert key == old.object_key
        uploader = asyncio.create_task(claim(w["tenant"], sha))
        await asyncio.sleep(0.5)
        assert not uploader.done()  # waiting to learn whether the old row stays live
        await sweeping.commit()

    fresh = await uploader
    assert fresh.id != old.id and fresh.object_key != old.object_key
    assert not await activate(w["tenant"], old.id)
