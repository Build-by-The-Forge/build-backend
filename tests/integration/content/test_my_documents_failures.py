"""What a student is told when their document fails to process (G-12)."""

from datetime import datetime, timezone

import pytest

from app.bootstrap.container import sqlalchemy_content_uow
from app.domain.content.enums import IngestionStatus
from app.domain.content.job import ContentIngestionJob
from tests.integration.content.test_my_documents_api import campus, pdf, stored, upload  # noqa: F401

pytestmark = pytest.mark.real_scanning


async def failed(asset_id: str, *, code: str, retryable: bool, attempts: int = 3, run: int = 1) -> None:
    """The document's latest run, ended in a failure."""
    async with sqlalchemy_content_uow() as uow:
        asset = await uow.assets.get_asset_by_id(asset_id)
        job = ContentIngestionJob.create(
            asset_id=asset.id,
            source_id=asset.source_id,
            tenant_id=asset.tenant_id,
            created_by=asset.created_by,
            run_number=run,
        )
        job.status = IngestionStatus.FAILED
        job.error_code = code
        job.is_retryable = retryable
        job.attempt_count = attempts
        job.completed_at = datetime.now(timezone.utc)
        await uow.jobs.save_job(job)
        asset.update_ingestion_status(IngestionStatus.FAILED, error_code=code, error_message="internal words")
        await uow.assets.save_asset(asset)


def ingestion(client, who, asset_id: str) -> dict:
    return client.get(f"/content/my-documents/{asset_id}", headers=who).json()["data"]["ingestion"]


@pytest.mark.asyncio
async def test_a_failure_says_why_in_the_allowed_words(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = upload(client, ada, pdf()).json()["data"]["id"]
    await failed(asset_id, code="PDF_ENCRYPTED", retryable=False, attempts=1)

    expected = {
        "status": "failed",
        "retry_available": False,
        "failure_code": "PDF_ENCRYPTED",
        "failure_message": "The document is password-protected. Remove the password and upload it again.",
    }
    assert ingestion(client, ada, asset_id) == expected
    assert client.get("/content/my-documents", headers=ada).json()["data"][0]["ingestion"] == expected


@pytest.mark.asyncio
async def test_a_retry_is_offered_once_the_workers_own_attempts_are_used_up(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = upload(client, ada, pdf()).json()["data"]["id"]
    await failed(asset_id, code="AI_TASK_TIMEOUT", retryable=True)

    assert ingestion(client, ada, asset_id)["retry_available"] is True


@pytest.mark.asyncio
async def test_a_failure_the_worker_will_retry_reads_as_waiting(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = upload(client, ada, pdf()).json()["data"]["id"]
    await failed(asset_id, code="AI_TASK_TIMEOUT", retryable=True, attempts=1)

    assert ingestion(client, ada, asset_id) == {
        "status": "queued",
        "retry_available": False,
        "failure_code": None,
        "failure_message": None,
    }


@pytest.mark.asyncio
async def test_the_latest_run_is_the_one_reported(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = upload(client, ada, pdf()).json()["data"]["id"]
    await failed(asset_id, code="AI_TASK_TIMEOUT", retryable=True)
    await failed(asset_id, code="EXTRACTION_EMPTY", retryable=False, run=2)

    assert ingestion(client, ada, asset_id)["failure_code"] == "EXTRACTION_EMPTY"
