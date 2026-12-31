"""A student's personal source (M3-D): private, owned, and out of reach of
every staff route. Concurrency is proven on PostgreSQL in pg_smoke."""

from uuid import uuid4

import pytest

from app.db.session import SessionLocal
from app.domain.client_safe import ClientSafeError
from app.domain.content.enums import AuthorityLevel, ContentSourceType, VisibilityScope
from app.domain.content.source import ContentSource
from app.infrastructure.content.unit_of_work import ContentUnitOfWork
from tests.integration.assessment.test_attempt_api import headers
from tests.integration.assessment.test_question_api import register_and_authenticate, seed_tenant_context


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


async def save(source: ContentSource) -> str:
    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            await uow.sources.save_source(source)
    return source.id


@pytest.mark.asyncio
async def test_no_staff_source_route_reaches_a_personal_source(client):
    admin_id, token = await register_and_authenticate(client, f"ps-admin-{uuid4()}@example.com")
    tenant_id, slug, _, _ = await seed_tenant_context(admin_id, "admin")
    admin = headers(token, slug)
    student_id, _ = await register_and_authenticate(client, f"ps-student-{uuid4()}@example.com")
    source_id = await save(private_source(tenant_id, student_id))

    listed = client.get("/content/sources", headers=admin, params={"limit": 100}).json()
    assert source_id not in [item["id"] for item in listed["data"]]
    assert listed["meta"]["total"] == len(listed["data"])

    reason = {"reason": "tidying"}
    responses = [
        client.get(f"/content/sources/{source_id}", headers=admin),
        client.patch(f"/content/sources/{source_id}", headers=admin, json={"name": "Renamed"}),
        client.post(f"/content/sources/{source_id}/deprecate", headers=admin, json=reason),
        client.post(f"/content/sources/{source_id}/revoke", headers=admin, json=reason),
        client.post(f"/content/sources/{source_id}/activate", headers=admin, json=reason),
    ]
    assert [response.status_code for response in responses] == [404] * 5


@pytest.mark.asyncio
async def test_staff_cannot_create_a_private_source(client):
    admin_id, token = await register_and_authenticate(client, f"ps-admin-{uuid4()}@example.com")
    _, slug, _, _ = await seed_tenant_context(admin_id, "admin")

    response = client.post(
        "/content/sources",
        headers=headers(token, slug),
        json={
            "code": f"PRIV-{uuid4().hex[:8]}",
            "name": "Not a staff thing",
            "source_type": "course_material",
            "authority_level": "user_provided",
            "visibility": "private",
        },
    )

    assert response.status_code == 409
