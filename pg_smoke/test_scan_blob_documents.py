"""A student's upload, whose bytes live in a shared blob, is scanned and
released from quarantine like any other document. On PostgreSQL: the worker's
scan pass needs it."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

import app.worker as worker
from app.db.session import SessionLocal
from app.infrastructure.content.clamav import Verdict
from app.infrastructure.db.models.content import ContentAssetModel, ContentIngestionJobModel, ContentScanModel
from tests.integration.content.test_classification import world
from tests.integration.content.test_student_upload import pdf, send, service
from tests.integration.content.uploads import InMemoryStorage

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.real_scanning]


class Scanner:
    def __init__(self, clean: bool) -> None:
        self.clean, self.scanned = clean, []

    async def scan(self, data: bytes) -> Verdict:
        self.scanned.append(data)
        return Verdict(self.clean, None if self.clean else "Eicar-Test-Signature", "ClamAV 1.4.1", "27450")


@pytest.mark.parametrize(("clean", "expected"), [(True, ("queued", "accepted")), (False, ("rejected", "rejected"))])
async def test_a_students_upload_reaches_a_scan_verdict(monkeypatch, clean, expected):
    w, storage, data, scanner = await world(), InMemoryStorage(), pdf(), Scanner(clean)
    monkeypatch.setattr(worker.settings, "object_storage_bucket", "build-documents")
    asset_id = (await send(service(storage), w, data)).asset.id
    async with SessionLocal() as session, session.begin():  # only this scan is due
        await session.execute(
            update(ContentScanModel)
            .where(ContentScanModel.asset_id != asset_id, ContentScanModel.verdict == "pending")
            .values(next_attempt_at=datetime.now(timezone.utc) + timedelta(days=1), lease_until=None)
        )
    monkeypatch.setattr(worker, "_scanner", lambda: scanner)
    monkeypatch.setattr(worker, "_scan_storage", lambda: storage)

    await worker.run_scan_pass()

    async with SessionLocal() as session:
        status = await session.scalar(select(ContentAssetModel.ingestion_status).where(ContentAssetModel.id == asset_id))
        verdict = await session.scalar(select(ContentScanModel.verdict).where(ContentScanModel.asset_id == asset_id))
    assert scanner.scanned == [data]
    assert (status, verdict) == expected
    async with SessionLocal() as session:
        jobs = await session.scalar(
            select(func.count()).select_from(ContentIngestionJobModel).where(ContentIngestionJobModel.asset_id == asset_id)
        )
    assert jobs == (1 if clean else 0)


async def test_a_deleted_document_is_skipped_rather_than_stalling_the_queue(monkeypatch):
    w, storage, scanner = await world(), InMemoryStorage(), Scanner(True)
    asset_id = (await send(service(storage), w, pdf())).asset.id
    async with SessionLocal() as session, session.begin():
        await session.execute(update(ContentAssetModel).where(ContentAssetModel.id == asset_id).values(status="deleted"))
        await session.execute(
            update(ContentScanModel)
            .where(ContentScanModel.asset_id != asset_id, ContentScanModel.verdict == "pending")
            .values(next_attempt_at=datetime.now(timezone.utc) + timedelta(days=1), lease_until=None)
        )
    monkeypatch.setattr(worker, "_scanner", lambda: scanner)
    monkeypatch.setattr(worker, "_scan_storage", lambda: storage)

    await worker.run_scan_pass()

    assert scanner.scanned == []


async def test_a_verdict_that_cant_be_saved_is_tried_again_later(monkeypatch):
    w, storage = await world(), InMemoryStorage()
    monkeypatch.setattr(worker.settings, "object_storage_bucket", "build-documents")
    asset_id = (await send(service(storage), w, pdf())).asset.id
    async with SessionLocal() as session, session.begin():
        await session.execute(
            update(ContentScanModel)
            .where(ContentScanModel.asset_id != asset_id, ContentScanModel.verdict == "pending")
            .values(next_attempt_at=datetime.now(timezone.utc) + timedelta(days=1), lease_until=None)
        )
    monkeypatch.setattr(worker, "_scanner", lambda: Scanner(True))
    monkeypatch.setattr(worker, "_scan_storage", lambda: storage)

    async def broken(*args, **kwargs):
        raise RuntimeError("queuing is broken")

    monkeypatch.setattr(worker, "queue_accepted_upload", broken)

    await worker.run_scan_pass()

    async with SessionLocal() as session:
        status = await session.scalar(select(ContentAssetModel.ingestion_status).where(ContentAssetModel.id == asset_id))
        verdict, next_attempt = (
            await session.execute(
                select(ContentScanModel.verdict, ContentScanModel.next_attempt_at).where(ContentScanModel.asset_id == asset_id)
            )
        ).one()
    assert (status, verdict) == ("quarantined", "pending")
    assert next_attempt > datetime.now(timezone.utc)
