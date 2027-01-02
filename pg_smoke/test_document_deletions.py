"""Document deletion on real PostgreSQL (G-32): delivery to the AI service,
and the races a deletion has with other requests."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

import app.worker as worker
from app.api.ai import pending_lowerings
from app.application.content import job_handlers
from app.application.content.job_commands import ReprocessAssetCommand
from app.application.content.job_handlers import ReprocessAssetHandler
from app.application.content.student_documents import (
    DocumentNotFoundError,
    StudentDocumentDeletionService,
    StudentDocumentRetryService,
)
from app.bootstrap.container import sqlalchemy_content_uow
from app.db.session import SessionLocal
from app.infrastructure.content.deletions import SqlAlchemyDocumentDeletionRepository
from app.infrastructure.content.scope_gateway import HttpAssetDeletionGateway
from app.infrastructure.db.models.content import (
    ContentAssetModel,
    ContentBlobModel,
    ContentDeletionModel,
    ContentIngestionJobModel,
)
from app.infrastructure.security.service_signature import ServiceKeys
from tests.integration.content.test_classification import world
from tests.integration.content.test_my_documents_failures import failed
from tests.integration.content.test_student_upload import pdf, send, service
from tests.integration.content.uploads import BUCKET, InMemoryStorage
from tests.scan_stand_in import scanner_accepts_new_documents

pytestmark = pytest.mark.asyncio(loop_scope="session")


def deletions() -> StudentDocumentDeletionService:
    return StudentDocumentDeletionService(uow_factory=sqlalchemy_content_uow, blob_grace_seconds=lambda: 3600)


async def delete(w, asset_id: str, user: str = "student") -> None:
    await deletions().delete(tenant_id=w["tenant"], user_id=w[user], asset_id=asset_id)


def ai_service(answer):
    """A stand-in AI service: ``answer(body) -> httpx.Response``. Records what it was sent."""
    sent: list[tuple[str, dict]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        return answer(body)

    gateway = HttpAssetDeletionGateway(
        base_url="http://ai-service.internal",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        keys=ServiceKeys(current="test-backend-to-ai-secret-for-deletion-tests-001"),
    )
    return gateway, sent


def removed(body) -> httpx.Response:
    return httpx.Response(200, json={"asset_id": body["asset_id"], "removed_chunks": 3})


async def outbox(tenant_id: str) -> list[tuple[str, int, str | None]]:
    model = ContentDeletionModel
    async with SessionLocal() as session:
        result = await session.execute(
            select(model.state, model.attempts, model.last_error_code).where(model.tenant_id == tenant_id)
        )
        return [tuple(row) for row in result.all()]


async def only_this_tenant(monkeypatch, tenant_id: str) -> None:
    # Other tests leave pending rows; deliver only this world's.
    original = SqlAlchemyDocumentDeletionRepository.claim_due

    async def claim_due(self, excluded_ids):
        model = ContentDeletionModel
        async with SessionLocal() as session:
            others = set(
                (await session.execute(select(model.id).where(model.tenant_id != tenant_id, model.state == "pending"))).scalars()
            )
        return await original(self, set(excluded_ids) | others)

    monkeypatch.setattr(SqlAlchemyDocumentDeletionRepository, "claim_due", claim_due)


async def deleted_document(monkeypatch) -> tuple[dict, str]:
    w = await world()
    await only_this_tenant(monkeypatch, w["tenant"])
    asset_id = (await send(service(InMemoryStorage()), w, pdf())).asset.id
    await delete(w, asset_id)
    return w, asset_id


async def test_a_confirmed_deletion_is_done_and_not_sent_again(monkeypatch):
    w, asset_id = await deleted_document(monkeypatch)
    # Denied to retrieval from the deleting commit, before the AI service hears.
    assert await pending_lowerings(w["tenant"]) == frozenset({asset_id})
    gateway, sent = ai_service(removed)
    monkeypatch.setattr(worker, "_deletion_gateway", lambda: gateway)

    await worker.run_deletion_pass()
    await worker.run_deletion_pass()

    assert sent == [("/v1/ingest/asset-deletions", {"asset_id": asset_id})]
    assert await outbox(w["tenant"]) == [("done", 0, None)]


@pytest.mark.parametrize(
    "answer",
    [
        lambda body: httpx.Response(503, json={"detail": "down"}),
        lambda body: httpx.Response(404, json={"detail": "Not Found"}),
        lambda body: httpx.Response(200, json={"asset_id": "another", "removed_chunks": 0}),
        lambda body: httpx.Response(200, text="not json"),
    ],
    ids=["unavailable", "not-deployed", "other-asset", "unreadable"],
)
async def test_anything_but_a_confirmation_leaves_it_pending_with_backoff(monkeypatch, answer):
    w, _ = await deleted_document(monkeypatch)
    gateway, sent = ai_service(answer)
    monkeypatch.setattr(worker, "_deletion_gateway", lambda: gateway)

    await worker.run_deletion_pass()
    await worker.run_deletion_pass()  # not due again yet: not re-sent

    assert len(sent) == 1
    ((state, attempts, code),) = await outbox(w["tenant"])
    assert (state, attempts) == ("pending", 1) and code.startswith("AI_SERVICE_")


async def test_two_requests_to_delete_one_document_delete_it_once():
    w = await world()
    asset_id = (await send(service(InMemoryStorage()), w, pdf())).asset.id

    outcomes = await asyncio.gather(delete(w, asset_id), delete(w, asset_id), return_exceptions=True)

    assert sorted(type(outcome).__name__ for outcome in outcomes) == [DocumentNotFoundError.__name__, "NoneType"]
    assert await outbox(w["tenant"]) == [("pending", 0, None)]


async def test_deleting_the_last_copy_while_the_same_bytes_arrive_keeps_them():
    storage = InMemoryStorage()
    for _ in range(5):
        w = await world()
        body = pdf()
        first = (await send(service(storage), w, body)).asset.id

        _, second = await asyncio.gather(delete(w, first), send(service(storage), w, body, user="operator"))

        async with SessionLocal() as session:
            asset = await session.get(ContentAssetModel, second.asset.id)
            blob = await session.get(ContentBlobModel, asset.blob_id)
        # The surviving document's bytes are referenced: never left for the sweeper.
        assert blob is not None and blob.state == "active"
        assert await storage.head(blob.object_key)


async def scanned_document(monkeypatch) -> tuple[dict, str]:
    scanner_accepts_new_documents(monkeypatch)
    w = await world()
    return w, (await send(service(InMemoryStorage()), w, pdf())).asset.id


async def runs(asset_id: str) -> list[tuple[int, str]]:
    model = ContentIngestionJobModel
    async with SessionLocal() as session:
        result = await session.execute(
            select(model.run_number, model.status).where(model.asset_id == asset_id).order_by(model.run_number)
        )
        return [tuple(row) for row in result.all()]


async def test_a_deletion_cant_slip_between_a_staff_reprocess_reading_and_saving(monkeypatch):
    w, asset_id = await scanned_document(monkeypatch)
    original = job_handlers.require_scanned
    deleting: list[asyncio.Task] = []

    async def delete_meanwhile(uow, asset):
        # The handler has read the document and not yet written anything.
        deleting.append(asyncio.create_task(delete(w, asset_id)))
        done, _ = await asyncio.wait(deleting, timeout=1)
        assert not done  # the read holds the document's lock
        await original(uow, asset)

    monkeypatch.setattr(job_handlers, "require_scanned", delete_meanwhile)
    async with sqlalchemy_content_uow() as uow:
        command = ReprocessAssetCommand(asset_id=asset_id, tenant_id=w["tenant"], created_by=w["student"])
        await ReprocessAssetHandler(uow, bucket=BUCKET).handle(command)
    await asyncio.wait_for(deleting[0], timeout=10)

    async with SessionLocal() as session:
        assert (await session.get(ContentAssetModel, asset_id)).status == "deleted"
    assert await runs(asset_id) == [(1, "failed")]  # the reprocess's run was ended with it


async def test_two_retries_at_once_start_one_run(monkeypatch):
    w, asset_id = await scanned_document(monkeypatch)
    await failed(asset_id, code="AI_TASK_TIMEOUT", retryable=True)
    retries = StudentDocumentRetryService(uow_factory=sqlalchemy_content_uow, bucket=lambda: BUCKET, retries_per_day=lambda: 10)

    await asyncio.gather(*(retries.retry(tenant_id=w["tenant"], user_id=w["student"], asset_id=asset_id) for _ in range(2)))

    assert await runs(asset_id) == [(1, "failed"), (2, "queued")]
