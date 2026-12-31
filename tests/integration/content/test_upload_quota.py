"""The upload quota charges within both limits and never past them (M3-D
ruling 6). Concurrency is proven on PostgreSQL in pg_smoke."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.db.session import SessionLocal
from app.infrastructure.content.upload_quota import SqlAlchemyUploadQuota
from app.infrastructure.db.models.content import ContentUploadUsageModel
from tests.integration.content.test_classification import world

TODAY = date(2026, 3, 10)


async def charge(w, *, size=100, day=TODAY, per_day=3, limit=1000, owner="student") -> bool:
    async with SessionLocal() as session:
        charged = await SqlAlchemyUploadQuota(session).charge(
            tenant_id=w["tenant"],
            owner_user_id=w[owner],
            size_bytes=size,
            day=day,
            uploads_per_day=per_day,
            stored_bytes_limit=limit,
        )
        await session.commit()
    return charged


async def usage(w, owner="student") -> tuple[date, int, int]:
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(ContentUploadUsageModel).where(
                    ContentUploadUsageModel.tenant_id == w["tenant"],
                    ContentUploadUsageModel.owner_user_id == w[owner],
                )
            )
        ).scalar_one()
    return row.usage_day, row.uploads_on_day, row.stored_bytes


@pytest.mark.asyncio
async def test_the_daily_count_stops_at_its_limit_and_a_refusal_charges_nothing():
    w = await world()

    assert [await charge(w) for _ in range(4)] == [True, True, True, False]
    assert await usage(w) == (TODAY, 3, 300)


@pytest.mark.asyncio
async def test_stored_bytes_may_reach_the_limit_but_not_pass_it():
    w = await world()

    assert await charge(w, size=600, limit=1000)
    assert not await charge(w, size=401, limit=1000)
    assert await charge(w, size=400, limit=1000)
    assert await usage(w) == (TODAY, 2, 1000)


@pytest.mark.asyncio
async def test_a_later_day_restarts_the_count_and_keeps_the_stored_bytes():
    w = await world()
    for _ in range(3):
        assert await charge(w)

    tomorrow = TODAY + timedelta(days=1)
    assert await charge(w, day=tomorrow)
    assert await usage(w) == (tomorrow, 1, 400)


@pytest.mark.asyncio
async def test_a_caller_still_on_the_previous_day_cannot_reset_the_count():
    w = await world()
    for _ in range(3):
        assert await charge(w)

    assert not await charge(w, day=TODAY - timedelta(days=1))
    assert await usage(w) == (TODAY, 3, 300)


@pytest.mark.asyncio
async def test_one_students_usage_is_not_anothers():
    w = await world()
    for _ in range(3):
        assert await charge(w)

    assert await charge(w, owner="operator")
    assert await usage(w, owner="operator") == (TODAY, 1, 100)


@pytest.mark.asyncio
async def test_an_upload_larger_than_the_whole_allowance_is_refused_first_time():
    w = await world()

    assert not await charge(w, size=1001, limit=1000)
    assert await usage(w) == (TODAY, 0, 0)


@pytest.mark.asyncio
async def test_a_negative_size_is_rejected():
    w = await world()

    with pytest.raises(ValueError):
        await charge(w, size=-1)
