"""Uploads racing at a quota limit on real PostgreSQL (M3-D ruling 6): the
row lock decides, so exactly the allowed number is charged."""

import asyncio
from datetime import date

import pytest

from tests.integration.content.test_classification import world
from tests.integration.content.test_upload_quota import TODAY, charge, usage

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_exactly_the_daily_allowance_succeeds_when_uploads_race():
    w = await world()

    charged = await asyncio.gather(*(charge(w, per_day=5, limit=10_000) for _ in range(12)))

    assert sum(charged) == 5
    assert await usage(w) == (TODAY, 5, 500)


async def test_racing_uploads_never_pass_the_stored_bytes_limit():
    w = await world()

    charged = await asyncio.gather(*(charge(w, size=300, per_day=100, limit=1000) for _ in range(12)))

    assert sum(charged) == 3
    assert await usage(w) == (TODAY, 3, 900)


async def test_uploads_racing_across_midnight_keep_the_newer_day():
    w = await world()
    yesterday = date.fromordinal(TODAY.toordinal() - 1)

    charged = await asyncio.gather(*(charge(w, day=day, per_day=100, limit=10_000) for day in [TODAY, yesterday] * 4))

    assert all(charged)
    recorded_day, _, stored = await usage(w)
    assert (recorded_day, stored) == (TODAY, 800)
