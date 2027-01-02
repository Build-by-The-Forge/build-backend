"""What deleting a document does to it and to its runs (G-32)."""

import pytest

from app.domain.content.asset import ContentAsset
from app.domain.content.enums import AssetStatus, IngestionStatus
from app.domain.content.job import ContentIngestionJob


def document() -> ContentAsset:
    return ContentAsset.create(
        source_id="src-1",
        tenant_id="t-1",
        file_name="notes.pdf",
        mime_type="application/pdf",
        file_size_bytes=10,
        content_sha256="a" * 64,
        storage_uri="s3://b/k",
        created_by="u-1",
        created_by_email="u-1@build.internal",
        blob_id="blob-1",
        ownership_class="personal",
        owner_user_id="u-1",
    )


def job(status: IngestionStatus, *, retryable: bool = False) -> ContentIngestionJob:
    run = ContentIngestionJob.create(asset_id="a-1", source_id="src-1", tenant_id="t-1", created_by="u-1")
    run.status = status
    run.is_retryable = retryable
    run.pull_events()
    return run


def test_a_deleted_document_releases_its_bytes_and_says_only_which_it_was():
    asset = document()
    asset.pull_events()

    asset.delete()
    asset.delete()

    assert (asset.status, asset.blob_id) == (AssetStatus.DELETED, None)
    (event,) = asset.pull_events()
    assert event.event_type == "content.document.deleted"
    assert event.payload == {"tenant_id": "t-1", "asset_id": asset.id, "source_id": "src-1"}


@pytest.mark.parametrize(
    "status",
    [IngestionStatus.UPLOADED, IngestionStatus.QUEUED, IngestionStatus.PROCESSING, IngestionStatus.INDEXED],
)
def test_an_unfinished_run_ends_for_good(status):
    run = job(status)

    assert run.cancel_for_deletion() is True

    assert (run.status, run.error_code, run.is_retryable) == (IngestionStatus.FAILED, "DOCUMENT_DELETED", False)
    assert not run.retries_automatically and not run.owner_may_retry


def test_a_failed_run_is_never_retried_and_a_finished_one_is_left_alone():
    failed, ready = job(IngestionStatus.FAILED, retryable=True), job(IngestionStatus.READY)

    assert failed.cancel_for_deletion() is True and not failed.is_retryable
    assert failed.cancel_for_deletion() is False
    assert ready.cancel_for_deletion() is False and ready.status is IngestionStatus.READY
