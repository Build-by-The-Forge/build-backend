"""A student's personal source (M3-D): private, owned, and out of reach of
every staff route. Concurrency is proven on PostgreSQL in pg_smoke."""

from uuid import uuid4

import pytest

from app.db.session import SessionLocal
from app.domain.client_safe import ClientSafeError
from app.domain.content.enums import AuthorityLevel, ContentSourceType, VisibilityScope
from app.domain.content.source import ContentSource
from app.infrastructure.content.unit_of_work import ContentUnitOfWork


def private_source(tenant_id: str | None, owner_user_id: str | None, **changes) -> ContentSource:
    values = {
        "code": f"MY-{uuid4().hex}",
        "name": "My documents",
        "source_type": ContentSourceType.COURSE_MATERIAL,
        "authority_level": AuthorityLevel.USER_PROVIDED,
        "visibility": VisibilityScope.PRIVATE,
        "created_by": owner_user_id or "someone",
        "created_by_email": "student@example.com",
        "tenant_id": tenant_id,
        "owner_user_id": owner_user_id,
    }
    return ContentSource.create(**(values | changes))


@pytest.mark.parametrize(
    ("owner", "changes"),
    [(None, {}), ("student", {"visibility": VisibilityScope.TENANT}), ("student", {"tenant_id": None})],
)
def test_only_a_private_source_has_an_owner_and_it_belongs_to_a_tenant(owner, changes):
    with pytest.raises(ClientSafeError):
        private_source("tenant", owner, **changes)


@pytest.mark.asyncio
async def test_a_private_source_is_stored_and_read_back_with_its_owner():
    tenant, owner = str(uuid4()), str(uuid4())
    source = private_source(tenant, owner)
    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            await uow.sources.save_source(source)

    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            found = await uow.sources.get_source_by_id(source.id)

    assert (found.visibility, found.owner_user_id, found.tenant_id) == (VisibilityScope.PRIVATE, owner, tenant)
    assert not found.is_accessible_by(tenant_id=tenant)
