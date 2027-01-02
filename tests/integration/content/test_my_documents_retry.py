"""POST /content/my-documents/{id}/retry through the real app (G-12)."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.session import SessionLocal
from app.infrastructure.db.models.content import ContentAssetModel, ContentIngestionJobModel
from tests.integration.content.test_my_documents_api import campus, pdf, stored, upload  # noqa: F401
from tests.integration.content.test_my_documents_failures import failed


async def scanned_and_failed(client, who, **failure) -> str:
    """A document the scan accepted whose processing then failed."""
    asset_id = upload(client, who, pdf()).json()["data"]["id"]
    await failed(asset_id, **{"code": "AI_TASK_TIMEOUT", "retryable": True, **failure})
    return asset_id


def retry(client, who, asset_id: str):
    return client.post(f"/content/my-documents/{asset_id}/retry", headers=who)


async def runs(asset_id: str) -> list[tuple[int, str]]:
    model = ContentIngestionJobModel
    async with SessionLocal() as session:
        rows = await session.execute(
            select(model.run_number, model.status).where(model.asset_id == asset_id).order_by(model.run_number)
        )
    return [tuple(row) for row in rows.all()]


async def failed_asset(asset_id: str) -> None:
    async with SessionLocal() as session:
        async with session.begin():
            model = (await session.execute(select(ContentAssetModel).where(ContentAssetModel.id == asset_id))).scalar_one()
            model.ingestion_status = "failed"


@pytest.mark.asyncio
async def test_a_student_retries_a_failed_document(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = await scanned_and_failed(client, ada)

    retried = retry(client, ada, asset_id)
    again = retry(client, ada, asset_id)

    assert retried.status_code == 200, retried.text
    assert retried.json()["data"]["ingestion"] == {
        "status": "queued",
        "retry_available": False,
        "failure_code": None,
        "failure_message": None,
    }
    # A repeat while it runs answers with the document and starts nothing.
    assert again.status_code == 200 and again.json()["data"]["id"] == asset_id
    assert await runs(asset_id) == [(1, "failed"), (2, "queued")]


@pytest.mark.asyncio
async def test_only_a_failure_that_offers_a_retry_can_be_retried(client, campus):  # noqa: F811
    ada = campus["ada"]
    unprocessed = upload(client, ada, pdf()).json()["data"]["id"]
    final = await scanned_and_failed(client, ada, code="PDF_ENCRYPTED", retryable=False)
    still_automatic = await scanned_and_failed(client, ada, attempts=1)

    for asset_id in (unprocessed, final, still_automatic):
        refused = retry(client, ada, asset_id)
        assert (refused.status_code, refused.json()["error"]["code"]) == (409, "INGESTION_NOT_RETRYABLE"), refused.text

    assert await runs(final) == [(1, "failed")]


@pytest.mark.asyncio
async def test_nobody_else_can_retry_it(client, campus):  # noqa: F811
    asset_id = await scanned_and_failed(client, campus["ada"])

    missing = retry(client, campus["bayo"], str(uuid4()))
    theirs = retry(client, campus["bayo"], asset_id)

    assert theirs.status_code == missing.status_code == 404
    assert theirs.json()["error"] == missing.json()["error"]
    assert retry(client, campus["admin"], asset_id).status_code == 404
    assert retry(client, campus["lecturer"], asset_id).status_code == 403
    assert await runs(asset_id) == [(1, "failed")]


@pytest.mark.asyncio
async def test_retries_of_one_document_are_limited_each_day(client, campus, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "content_document_retries_per_day", 1)
    ada = campus["ada"]
    asset_id = await scanned_and_failed(client, ada)
    other = await scanned_and_failed(client, ada)
    assert retry(client, ada, asset_id).status_code == 200
    async with SessionLocal() as session:
        async with session.begin():
            model = ContentIngestionJobModel
            second = (await session.execute(select(model).where(model.asset_id == asset_id, model.run_number == 2))).scalar_one()
            second.status, second.is_retryable, second.attempt_count = "failed", True, second.max_attempts
    await failed_asset(asset_id)

    offered = [client.get(f"/content/my-documents/{i}", headers=ada).json()["data"]["ingestion"] for i in (asset_id, other)]
    assert [each["retry_available"] for each in offered] == [False, True]  # not offered once used up
    limited = retry(client, ada, asset_id)

    assert (limited.status_code, limited.json()["error"]["code"]) == (429, "RATE_LIMITED")
    assert 1 <= int(limited.headers["retry-after"]) <= 86_400
    assert retry(client, ada, other).status_code == 200  # each document's own


@pytest.mark.asyncio
async def test_a_revoked_document_is_not_processed_again(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = await scanned_and_failed(client, ada)
    async with SessionLocal() as session:
        async with session.begin():
            model = (await session.execute(select(ContentAssetModel).where(ContentAssetModel.id == asset_id))).scalar_one()
            model.status = "revoked"

    assert retry(client, ada, asset_id).status_code == 404
    assert await runs(asset_id) == [(1, "failed")]


@pytest.mark.asyncio
async def test_a_long_request_id_is_cut_to_fit(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = await scanned_and_failed(client, ada)

    assert retry(client, {**ada, "X-Request-ID": "r" * 128}, asset_id).status_code == 200

    model = ContentIngestionJobModel
    async with SessionLocal() as session:
        run = await session.execute(select(model.correlation_id).where(model.asset_id == asset_id, model.run_number == 2))
    assert run.scalar_one() == "r" * 100
