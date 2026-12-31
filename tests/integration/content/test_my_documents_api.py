"""/content/my-documents through the real app: a student's own documents,
private to them (M3-D)."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from app.api.content import my_documents
from app.core.config import settings
from app.core.dependencies import get_unit_of_work
from app.main import app
from tests.integration.assessment.test_attempt_api import headers
from tests.integration.assessment.test_question_api import register_and_authenticate, seed_tenant_context
from tests.integration.content.test_content_source_api import add_membership

pytestmark = pytest.mark.real_scanning  # so a new document stays quarantined

FIELDS = {
    "id", "source_id", "title", "mime_type", "size_bytes", "content_sha256", "ownership", "knowledge_scope", "ingestion",
    "course_id", "level", "semester", "document_type", "publication", "created_at", "updated_at",
}  # fmt: skip


def pdf() -> bytes:
    return b"%PDF-1.7\n" + uuid4().hex.encode() * 8


@pytest.fixture(autouse=True)
def stored(monkeypatch, managed_storage):
    monkeypatch.setattr(my_documents.upload_service, "_storage_factory", lambda: managed_storage)
    return managed_storage


async def member(client, tenant_id: str, slug: str, role: str) -> dict[str, str]:
    user_id, token = await register_and_authenticate(client, f"docs-{role}-{uuid4()}@example.com")
    await add_membership(user_id, tenant_id, role)
    return headers(token, slug)


@pytest.fixture
async def campus(client):
    admin_id, admin_token = await register_and_authenticate(client, f"docs-admin-{uuid4()}@example.com")
    tenant_id, slug, _, _ = await seed_tenant_context(admin_id, "admin")
    return {
        "admin": headers(admin_token, slug),
        "ada": await member(client, tenant_id, slug, "student"),
        "bayo": await member(client, tenant_id, slug, "student"),
        "lecturer": await member(client, tenant_id, slug, "lecturer"),
    }


def upload(client, who, body: bytes, *, key: str | None = None, name: str = "notes.pdf"):
    sent = dict(who)
    if key != "":
        sent["Idempotency-Key"] = key or f"k-{uuid4().hex}"
    return client.post("/content/my-documents", params={"file_name": name}, headers=sent, content=body)


@pytest.mark.asyncio
async def test_a_student_uploads_lists_and_reads_their_document(client, campus):
    body = pdf()

    created = upload(client, campus["ada"], body, key="first")
    replayed = upload(client, campus["ada"], body, key="first")

    assert created.status_code == 201, created.text
    document = created.json()["data"]
    assert set(document) == FIELDS
    assert (document["title"], document["size_bytes"], document["mime_type"]) == ("notes.pdf", len(body), "application/pdf")
    assert (document["ownership"], document["knowledge_scope"]) == ("personal", "personal")
    assert document["ingestion"] == {
        "status": "quarantined",
        "retry_available": False,
        "failure_code": None,
        "failure_message": None,
    }
    assert document["publication"] == {"status": "private", "audience": None}
    assert replayed.status_code == 200 and replayed.json()["data"]["id"] == document["id"]
    listed = client.get("/content/my-documents", headers=campus["ada"]).json()
    assert [item["id"] for item in listed["data"]] == [document["id"]]
    assert listed["meta"]["pagination"] == {"total": 1, "limit": 50, "offset": 0}
    one = client.get(f"/content/my-documents/{document['id']}", headers=campus["ada"])
    assert one.status_code == 200 and one.json()["data"] == document


@pytest.mark.asyncio
async def test_nobody_else_reaches_it_and_the_same_file_tells_them_nothing(client, campus):
    body = pdf()
    first = upload(client, campus["ada"], body).json()["data"]

    other = upload(client, campus["bayo"], body)

    # A classmate with the same file gets an ordinary new document.
    assert other.status_code == 201, other.text
    theirs = other.json()["data"]
    assert theirs["id"] != first["id"] and first["id"] not in other.text
    missing = client.get(f"/content/my-documents/{uuid4()}", headers=campus["bayo"])
    hidden = client.get(f"/content/my-documents/{first['id']}", headers=campus["bayo"])
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json()["error"] == missing.json()["error"]
    listed = client.get("/content/my-documents", headers=campus["bayo"]).json()["data"]
    assert [item["id"] for item in listed] == [theirs["id"]]
    # Nor do staff, on their own routes or the student's.
    assert client.get(f"/content/assets/{first['id']}", headers=campus["admin"]).status_code == 404
    assert client.get(f"/content/my-documents/{first['id']}", headers=campus["admin"]).status_code == 404
    assert client.get("/content/my-documents", headers=campus["lecturer"]).status_code == 403


@pytest.mark.asyncio
async def test_the_same_bytes_again_names_only_their_own_document(client, campus):
    body = pdf()
    first = upload(client, campus["ada"], body).json()["data"]

    again = upload(client, campus["ada"], body)

    assert again.status_code == 409
    assert again.json()["error"]["code"] == "DUPLICATE_CONTENT"
    assert again.json()["error"]["details"] == {"existing_asset_id": first["id"]}


@pytest.mark.asyncio
async def test_refusals_use_the_contracts_codes(client, campus, monkeypatch):
    ada = campus["ada"]

    def code(response):
        return response.status_code, response.json()["error"]["code"]

    assert code(upload(client, ada, pdf(), key="")) == (422, "VALIDATION_FAILED")
    misnamed = upload(client, ada, pdf(), name="a/b.pdf")
    assert code(misnamed) == (422, "VALIDATION_FAILED")
    assert [field["field"] for field in misnamed.json()["error"]["details"]["fields"]] == ["query.file_name"]
    assert code(upload(client, ada, b"")) == (400, "EMPTY_UPLOAD")
    assert code(upload(client, ada, b"plain words", name="notes.txt")) == (415, "UNSUPPORTED_MEDIA_TYPE")
    monkeypatch.setattr(settings, "max_upload_bytes", 1024)
    assert code(upload(client, ada, b"%PDF-1.7\n" + b"x" * 2000)) == (413, "UPLOAD_TOO_LARGE")
    assert client.get("/content/my-documents", headers=ada).json()["data"] == []


@pytest.mark.asyncio
async def test_a_student_over_their_allowance_is_told_only_that(client, campus, monkeypatch):
    monkeypatch.setattr(settings, "content_student_uploads_per_day", 1)
    assert upload(client, campus["ada"], pdf()).status_code == 201

    refused = upload(client, campus["ada"], pdf())

    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "QUOTA_EXCEEDED")
    assert upload(client, campus["bayo"], pdf()).status_code == 201  # each student's own


@pytest.mark.asyncio
async def test_upload_requests_are_rate_limited_per_student(client, campus):
    for _ in range(20):
        assert upload(client, campus["ada"], b"").status_code == 400

    limited = upload(client, campus["ada"], b"")

    assert (limited.status_code, limited.json()["error"]["code"]) == (429, "RATE_LIMITED")
    assert int(limited.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_the_list_is_newest_first_paged_and_empty_under_a_shelf_filter(client, campus):
    ada = campus["ada"]
    ids = [upload(client, ada, pdf()).json()["data"]["id"] for _ in range(3)]

    page = client.get("/content/my-documents", params={"limit": 2, "offset": 1}, headers=ada).json()

    assert [item["id"] for item in page["data"]] == [ids[1], ids[0]]
    assert page["meta"]["pagination"] == {"total": 3, "limit": 2, "offset": 1}
    # No document has a level or course yet, so none matches.
    for params in ({"level": 200}, {"course_id": "c-1"}):
        assert client.get("/content/my-documents", params=params, headers=ada).json()["data"] == []
    assert client.get("/content/my-documents", params={"level": 150}, headers=ada).status_code == 422


@pytest.mark.asyncio
async def test_no_database_connection_is_held_while_the_file_arrives(client, campus, monkeypatch):
    sessions, held_open = [], []
    unit_of_work = app.dependency_overrides.get(get_unit_of_work, get_unit_of_work)

    async def recording():
        async with asynccontextmanager(unit_of_work)() as uow:
            sessions.append(uow.session)
            yield uow

    receive = my_documents.received_upload

    @asynccontextmanager
    async def received(request, **limits):
        held_open.extend(session.in_transaction() for session in sessions)
        async with receive(request, **limits) as body:
            yield body

    monkeypatch.setitem(app.dependency_overrides, get_unit_of_work, recording)
    monkeypatch.setattr(my_documents, "received_upload", received)

    assert upload(client, campus["ada"], pdf()).status_code == 201
    assert held_open and not any(held_open)


@pytest.mark.asyncio
async def test_a_student_cant_hold_many_uploads_open_at_once(client, campus, monkeypatch):
    for _ in range(4):  # each finished upload gives its place back
        assert upload(client, campus["ada"], pdf()).status_code == 201
    assert not my_documents._in_flight
    monkeypatch.setattr(my_documents, "_MAX_IN_FLIGHT", 0)

    limited = upload(client, campus["ada"], pdf())

    assert (limited.status_code, limited.json()["error"]["code"]) == (429, "RATE_LIMITED")
