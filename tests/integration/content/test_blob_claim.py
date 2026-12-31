"""Claiming and referencing a blob (M3-D, "Physical storage and its races").
Races are proven on PostgreSQL in pg_smoke."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.db.session import SessionLocal
from app.domain.content.blob import ContentBlob, blob_object_key
from app.infrastructure.content.blob_repository import SqlAlchemyBlobRepository
from app.infrastructure.db.models.content import ContentBlobModel
from tests.integration.content.test_classification import world


def later(hours: int = 1) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def new_sha() -> str:
    return uuid4().hex + uuid4().hex


async def claim(tenant_id: str, sha: str, *, until: datetime | None = None) -> ContentBlob:
    async with SessionLocal() as session:
        blob = await SqlAlchemyBlobRepository(session).claim(
            tenant_id=tenant_id, sha256=sha, size_bytes=10, mime_type="application/pdf", claimed_until=until or later()
        )
        await session.commit()
    return blob


async def activate(tenant_id: str, blob_id: str) -> bool:
    async with SessionLocal() as session:
        activated = await SqlAlchemyBlobRepository(session).activate(tenant_id, blob_id)
        await session.commit()
    return activated


async def stored(blob_id: str) -> ContentBlobModel:
    async with SessionLocal() as session:
        return (await session.execute(select(ContentBlobModel).where(ContentBlobModel.id == blob_id))).scalar_one()


async def set_state(blob_id: str, **values) -> None:
    async with SessionLocal() as session:
        await session.execute(update(ContentBlobModel).where(ContentBlobModel.id == blob_id).values(**values))
        await session.commit()


@pytest.mark.asyncio
async def test_a_first_claim_creates_a_pending_row_with_its_own_key():
    w, sha = await world(), new_sha()

    blob = await claim(w["tenant"], sha)

    assert blob.state == "pending"
    assert blob.object_key == blob_object_key(w["tenant"], sha, blob.generation)
    assert (await stored(blob.id)).claimed_until is not None


@pytest.mark.asyncio
async def test_claiming_the_same_bytes_again_returns_the_row_and_extends_its_claim():
    w, sha = await world(), new_sha()
    first = await claim(w["tenant"], sha, until=later(1))
    before = (await stored(first.id)).claimed_until

    second = await claim(w["tenant"], sha, until=later(5))

    assert (second.id, second.object_key) == (first.id, first.object_key)
    assert (await stored(first.id)).claimed_until > before


@pytest.mark.asyncio
async def test_each_tenant_has_its_own_blob_for_the_same_bytes():
    mine, theirs, sha = await world(), await world(), new_sha()

    a, b = await claim(mine["tenant"], sha), await claim(theirs["tenant"], sha)

    assert a.id != b.id and a.object_key != b.object_key


@pytest.mark.asyncio
async def test_an_active_row_is_claimed_without_a_deadline():
    w, sha = await world(), new_sha()
    first = await claim(w["tenant"], sha)
    assert await activate(w["tenant"], first.id)

    again = await claim(w["tenant"], sha)

    assert (again.id, again.state) == (first.id, "active")
    assert (await stored(first.id)).claimed_until is None


@pytest.mark.asyncio
async def test_a_row_being_deleted_is_not_reused_or_referenced():
    w, sha = await world(), new_sha()
    old = await claim(w["tenant"], sha)
    await set_state(old.id, state="deleting")

    assert not await activate(w["tenant"], old.id)
    fresh = await claim(w["tenant"], sha)

    assert fresh.id != old.id and fresh.object_key != old.object_key


@pytest.mark.asyncio
async def test_another_tenant_cannot_reference_a_blob():
    mine, theirs, sha = await world(), await world(), new_sha()
    blob = await claim(mine["tenant"], sha)

    assert not await activate(theirs["tenant"], blob.id)
    assert (await stored(blob.id)).state == "pending"
