"""A student's document across the real stack (M3-D): upload, clamd, the
queued job, the real AI service and back. It becomes ready for its owner and
stays out of everyone's answers."""

import time
import uuid

from boundary.conftest import pdf_document
from boundary.test_scope_boundary import READY_TIMEOUT, served


def test_m3d_a_students_upload_becomes_ready_and_stays_private(ai, backend, tenant_a):
    marker = uuid.uuid4().hex
    student = tenant_a.h("student")
    created = backend.post(
        "/content/my-documents",
        params={"file_name": "notes.pdf"},
        content=pdf_document(marker),
        headers=student | {"Idempotency-Key": f"boundary-{uuid.uuid4().hex}", "Content-Type": "application/octet-stream"},
    )
    assert created.status_code == 201, created.text
    document = created.json()["data"]
    assert document["ingestion"]["status"] == "quarantined", document

    # Nobody asks for processing: the scan's acceptance queues it.
    deadline = time.time() + READY_TIMEOUT
    status = document["ingestion"]["status"]
    while status not in ("ready", "failed", "rejected") and time.time() < deadline:
        time.sleep(1)
        current = backend.get(f"/content/my-documents/{document['id']}", headers=student)
        assert current.status_code == 200, current.text
        status = current.json()["data"]["ingestion"]["status"]
    assert status == "ready", current.text

    assert not served(ai, tenant_a, document["id"], marker)
    assert backend.get(f"/content/assets/{document['id']}", headers=tenant_a.h("lecturer")).status_code == 404
