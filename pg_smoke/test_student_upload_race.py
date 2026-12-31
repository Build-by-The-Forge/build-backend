"""A student's uploads racing on real PostgreSQL (M3-D): one document and one
charge per student and file, however the requests interleave."""

import asyncio

import pytest

from app.application.content.student_upload import AlreadyUploadedError
from tests.integration.content.test_classification import world
from tests.integration.content.test_student_upload import documents, pdf, send, service, usage
from tests.integration.content.uploads import InMemoryStorage

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_one_file_under_many_keys_becomes_one_document_charged_once():
    w, data = await world(), pdf()
    uploads = service(InMemoryStorage())

    results = await asyncio.gather(*(send(uploads, w, data) for _ in range(6)), return_exceptions=True)

    created = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, AlreadyUploadedError)]
    assert (len(created), len(refused)) == (1, 5), results
    assert {r.existing_asset_id for r in refused} == {created[0].asset.id}
    assert await documents(w, data) == 1
    assert await usage(w) == (1, len(data))


async def test_one_key_sent_many_times_becomes_one_document():
    w, data = await world(), pdf()
    uploads = service(InMemoryStorage())

    results = await asyncio.gather(*(send(uploads, w, data, key="retry") for _ in range(6)))

    assert len({r.asset.id for r in results}) == 1
    assert sum(r.created for r in results) == 1
    assert await usage(w) == (1, len(data))


async def test_two_students_racing_with_one_file_both_succeed():
    w, data = await world(), pdf()
    storage = InMemoryStorage()
    uploads = service(storage)

    mine, theirs = await asyncio.gather(send(uploads, w, data), send(uploads, w, data, user="operator"))

    assert mine.created and theirs.created
    assert mine.asset.blob_id == theirs.asset.blob_id and len(storage.objects) == 1


async def test_a_retry_racing_for_the_last_slot_returns_the_document():
    w, data = await world(), pdf()
    uploads = service(InMemoryStorage(), per_day=1)

    results = await asyncio.gather(*(send(uploads, w, data, key="retry") for _ in range(4)))

    assert len({r.asset.id for r in results}) == 1
    assert await usage(w) == (1, len(data))
