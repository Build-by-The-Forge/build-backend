"""What happens when a student's upload passes its scan (G-38)."""

import pytest
from sqlalchemy import select

from app.application.content.job_handlers import queue_accepted_upload
from app.bootstrap.container import sqlalchemy_content_uow
from app.core.config import settings
from app.db.session import SessionLocal
from app.infrastructure.content.scope_assignments import SqlAlchemyScopeAssignmentRepository
from app.infrastructure.db.models.content import ContentScopeAssignmentModel
from tests.integration.content.test_classification import world
from tests.integration.content.test_student_upload import pdf, send, service
from tests.integration.content.uploads import InMemoryStorage


async def uploaded(w) -> str:
    """A student's document the stand-in scanner has already accepted."""
    return (await send(service(InMemoryStorage()), w, pdf())).asset.id


async def assignments(asset_id: str) -> list[tuple[str, int, bool]]:
    model = ContentScopeAssignmentModel
    async with SessionLocal() as session:
        rows = await session.execute(
            select(model.scope, model.version, model.lowers).where(model.asset_id == asset_id).order_by(model.version)
        )
    return [tuple(row) for row in rows.all()]


@pytest.mark.asyncio
async def test_a_new_documents_first_scope_is_not_a_lowering():
    w = await world()
    asset_id = await uploaded(w)

    async with sqlalchemy_content_uow() as uow:
        for _ in range(2):  # only the first of these can be new
            await uow.scope_assignments.enqueue(
                tenant_id=w["tenant"],
                asset_id=asset_id,
                scope="personal",
                reason="test",
                decided_by=w["student"],
                new_document=True,
            )

    assert await assignments(asset_id) == [("personal", 1, False), ("personal", 2, True)]
    async with SessionLocal() as session:
        pending = await SqlAlchemyScopeAssignmentRepository(session).pending_lowerings(w["tenant"])
    assert pending == {asset_id}  # from the second


@pytest.mark.asyncio
async def test_an_accepted_upload_gets_its_job_and_its_personal_scope(monkeypatch):
    w = await world()
    monkeypatch.setattr(settings, "object_storage_bucket", "build-documents")
    asset_id = await uploaded(w)

    async with sqlalchemy_content_uow() as uow:
        job = await queue_accepted_upload(uow, asset_id, bucket="build-documents")

    assert job is not None and (job.status.value, job.created_by) == ("queued", w["student"])
    async with sqlalchemy_content_uow() as uow:
        assert (await uow.assets.get_asset_by_id(asset_id)).ingestion_status.value == "queued"
    assert await assignments(asset_id) == [("personal", 1, False)]


@pytest.mark.asyncio
async def test_a_staff_document_is_not_queued_by_its_scan():
    w = await world()

    async with sqlalchemy_content_uow() as uow:
        assert await queue_accepted_upload(uow, w["assets"][0], bucket="build-documents") is None

    assert await assignments(w["assets"][0]) == []
