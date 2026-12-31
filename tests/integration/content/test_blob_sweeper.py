"""Sweeping blobs nothing references (M3-D): never one that is claimed or
referenced, and a crash or a storage failure resumes from ``deleting``."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.session import SessionLocal
from app.domain.content.storage import ObjectStorageUnavailableError
from app.infrastructure.content.blob_repository import SqlAlchemyBlobRepository
from app.infrastructure.content.blob_sweeper import sweep_blobs
from app.infrastructure.db.models.content import ContentAssetModel, ContentBlobModel
from tests.integration.content.test_blob_claim import activate, claim, later, new_sha, set_state
from tests.integration.content.test_classification import NOW, world
from tests.integration.content.uploads import InMemoryStorage


async def exists(blob_id: str) -> bool:
    async with SessionLocal() as session:
        return await session.scalar(select(ContentBlobModel.id).where(ContentBlobModel.id == blob_id)) is not None


def document(w: dict, blob_id: str) -> ContentAssetModel:
    return ContentAssetModel(
        id=str(uuid4()),
        source_id=w["source"],
        tenant_id=w["tenant"],
        blob_id=blob_id,
        file_name="f.pdf",
        mime_type="application/pdf",
        file_size_bytes=10,
        content_sha256=uuid4().hex + uuid4().hex,
        storage_uri="k",
        created_by=w["operator"],
        created_by_email="op@example.com",
        created_at=NOW,
        updated_at=NOW,
    )


async def reference(w: dict, blob_id: str) -> None:
    async with SessionLocal() as session:
        session.add(document(w, blob_id))
        await session.commit()


async def touched(blob_id: str) -> datetime:
    async with SessionLocal() as session:
        return await session.scalar(select(ContentBlobModel.updated_at).where(ContentBlobModel.id == blob_id))


def tomorrow() -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=1)


@pytest.mark.asyncio
async def test_an_abandoned_claim_is_swept_once_it_expires():
    w, storage = await world(), InMemoryStorage()
    blob = await claim(w["tenant"], new_sha(), until=later(1))
    storage.objects[blob.object_key] = b"bytes"

    await sweep_blobs(storage, limit=10_000)
    assert await exists(blob.id) and blob.object_key in storage.objects

    await sweep_blobs(storage, limit=10_000, now=tomorrow())
    assert not await exists(blob.id) and blob.object_key not in storage.objects


@pytest.mark.asyncio
async def test_a_referenced_blob_is_never_swept():
    w, storage = await world(), InMemoryStorage()
    blob = await claim(w["tenant"], new_sha())
    assert await activate(w["tenant"], blob.id)
    await reference(w, blob.id)
    storage.objects[blob.object_key] = b"bytes"

    await sweep_blobs(storage, limit=10_000, now=tomorrow())

    assert await exists(blob.id) and blob.object_key in storage.objects


@pytest.mark.asyncio
async def test_an_active_blob_with_no_document_left_is_swept():
    w, storage = await world(), InMemoryStorage()
    blob = await claim(w["tenant"], new_sha())
    assert await activate(w["tenant"], blob.id)
    storage.objects[blob.object_key] = b"bytes"

    await sweep_blobs(storage, limit=10_000)

    assert not await exists(blob.id) and blob.object_key not in storage.objects


@pytest.mark.asyncio
async def test_a_row_left_deleting_by_a_crash_is_finished():
    w, storage = await world(), InMemoryStorage()
    blob = await claim(w["tenant"], new_sha())
    await set_state(blob.id, state="deleting", claimed_until=None)

    await sweep_blobs(storage, limit=10_000)

    assert not await exists(blob.id)


@pytest.mark.asyncio
async def test_a_storage_failure_keeps_the_row_for_the_next_pass():
    class Unavailable(InMemoryStorage):
        async def delete(self, key):
            raise ObjectStorageUnavailableError("down")

    w = await world()
    blob = await claim(w["tenant"], new_sha())
    assert await activate(w["tenant"], blob.id)

    await sweep_blobs(Unavailable(), limit=10_000)
    assert await exists(blob.id)
    first = await touched(blob.id)
    await sweep_blobs(Unavailable(), limit=10_000, now=tomorrow())
    assert await touched(blob.id) > first

    await sweep_blobs(InMemoryStorage(), limit=10_000)
    assert not await exists(blob.id)


@pytest.mark.asyncio
async def test_a_referenced_row_left_deleting_keeps_its_object():
    w, storage = await world(), InMemoryStorage()
    blob = await claim(w["tenant"], new_sha())
    assert await activate(w["tenant"], blob.id)
    await reference(w, blob.id)
    await set_state(blob.id, state="deleting")
    storage.objects[blob.object_key] = b"bytes"

    await sweep_blobs(storage, limit=10_000, now=tomorrow())

    assert await exists(blob.id) and blob.object_key in storage.objects


@pytest.mark.asyncio
async def test_a_claimed_row_cannot_be_marked_deleting():
    w = await world()
    blob = await claim(w["tenant"], new_sha(), until=later(1))

    async with SessionLocal() as session:
        marked = await SqlAlchemyBlobRepository(session).mark_deleting(w["tenant"], blob.id, now=datetime.now(timezone.utc))
        await session.commit()

    assert marked is None
