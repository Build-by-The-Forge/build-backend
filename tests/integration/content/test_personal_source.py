"""A student's personal source (M3-D): private, owned, and out of reach of
every staff route. Concurrency is proven on PostgreSQL in pg_smoke."""

import hashlib
import io
from uuid import uuid4

import pytest

from app.application.content.access import ContentNotFoundError
from app.application.content.upload import ContentAssetUploadService, UploadedBody, UploadSourceNotFoundError
from app.bootstrap.container import sqlalchemy_content_uow
from app.db.session import SessionLocal
from app.domain.client_safe import ClientSafeError
from app.domain.content.enums import AuthorityLevel, ContentSourceType, VisibilityScope
from app.domain.content.source import ContentSource
from app.infrastructure.content.unit_of_work import ContentUnitOfWork
from tests.integration.assessment.test_attempt_api import headers
from tests.integration.assessment.test_question_api import register_and_authenticate, seed_tenant_context
from tests.integration.content.test_classification import world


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
        private_source(**({"tenant_id": "tenant", "owner_user_id": owner} | changes))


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


@pytest.mark.asyncio
async def test_staff_uploads_cannot_target_a_personal_source_or_version_its_documents():
    w = await world()

    def no_storage():
        raise AssertionError("refused before storage is needed")

    service = ContentAssetUploadService(uow_factory=sqlalchemy_content_uow, storage_factory=no_storage, bucket=lambda: "b")
    data = b"%PDF-1.7\nstaff notes"
    request = {
        "tenant_id": w["tenant"],
        "user_id": w["operator"],
        "user_email": "op@example.com",
        "file_name": "notes.pdf",
        "idempotency_key": f"k-{uuid4().hex}",
        "body": UploadedBody(file=io.BytesIO(data), size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), head=data),
    }

    with pytest.raises(UploadSourceNotFoundError):
        await service.upload(source_id=w["private_source"], **request)
    with pytest.raises(ContentNotFoundError):
        await service.upload_version(parent_asset_id=w["in_private_source"], **request)


async def ensure(tenant_id: str, user_id: str) -> ContentSource:
    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            return await uow.sources.ensure_personal_source(
                tenant_id=tenant_id, user_id=user_id, user_email="student@example.com"
            )


@pytest.mark.asyncio
async def test_a_students_source_is_created_once_and_then_found():
    tenant, student = str(uuid4()), str(uuid4())

    first, second = await ensure(tenant, student), await ensure(tenant, student)

    assert first.id == second.id
    assert (first.visibility, first.owner_user_id, first.tenant_id) == (VisibilityScope.PRIVATE, student, tenant)
    assert first.authority_level == AuthorityLevel.USER_PROVIDED


@pytest.mark.asyncio
async def test_each_student_and_each_tenant_gets_its_own_source():
    tenant, other_tenant, student, other_student = (str(uuid4()) for _ in range(4))

    sources = [await ensure(tenant, student), await ensure(tenant, other_student), await ensure(other_tenant, student)]

    assert len({source.id for source in sources}) == 3
    assert len({source.code for source in sources}) == 3
