"""A student's first uploads racing on real PostgreSQL (M3-D): one personal
source, whoever wins the unique index."""

import asyncio

import pytest
from sqlalchemy import func, select

from app.db.session import SessionLocal
from app.infrastructure.db.models.content import ContentSourceModel
from tests.integration.content.test_classification import world
from tests.integration.content.test_personal_source import ensure

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_racing_first_uploads_get_one_personal_source():
    w = await world()

    sources = await asyncio.gather(*(ensure(w["tenant"], w["operator"]) for _ in range(8)))

    assert len({source.id for source in sources}) == 1
    async with SessionLocal() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ContentSourceModel)
            .where(ContentSourceModel.tenant_id == w["tenant"], ContentSourceModel.owner_user_id == w["operator"])
        )
    assert count == 1
