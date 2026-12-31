"""A student's upload (M3-D), against the real schema and an in-memory object
store. Concurrency is proven on PostgreSQL in pg_smoke."""

import hashlib
import io
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from app.application.content.read_policy import Reader
from app.application.content.student_upload import (
    StudentDocumentUploadService,
    UploadQuotaExceededError,
)
from app.application.content.upload import (
    SIGNATURE_BYTES,
    DuplicateContentError,
    IdempotencyKeyReusedError,
    InvalidUploadRequestError,
    UnsupportedUploadTypeError,
    UploadedBody,
)
from app.bootstrap.container import sqlalchemy_content_uow
from app.db.session import SessionLocal
from app.domain.content.enums import IngestionStatus, VisibilityScope
from app.infrastructure.content.read_policy_sql import content_read_port
from app.infrastructure.db.models.content import (
    ContentAssetModel,
    ContentBlobModel,
    ContentScanModel,
    ContentSourceModel,
    ContentUploadUsageModel,
)
from tests.integration.content.test_classification import world
from tests.integration.content.uploads import BUCKET, InMemoryStorage


def body_of(data: bytes) -> UploadedBody:
    return UploadedBody(
        file=io.BytesIO(data), size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), head=data[:SIGNATURE_BYTES]
    )


def pdf() -> bytes:
    return b"%PDF-1.7\n" + uuid4().hex.encode() * 4


def service(storage: InMemoryStorage, *, per_day: int = 50, stored: int = 10_000_000) -> StudentDocumentUploadService:
    return StudentDocumentUploadService(
        uow_factory=sqlalchemy_content_uow,
        storage_factory=lambda: storage,
        bucket=lambda: BUCKET,
        uploads_per_day=lambda: per_day,
        stored_bytes_limit=lambda: stored,
        claim_seconds=lambda: 3600,
    )


async def send(uploads, w, data: bytes, *, user: str = "student", key: str | None = None, name: str = "notes.pdf"):
    return await uploads.upload(
        tenant_id=w["tenant"],
        user_id=w[user],
        user_email=f"{w[user]}@build.internal",
        file_name=name,
        idempotency_key=key or f"k-{uuid4().hex}",
        body=body_of(data),
    )


async def row(model, *where):
    async with SessionLocal() as session:
        return (await session.execute(select(model).where(*where))).scalar_one()


async def count(model, *where) -> int:
    async with SessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where))


async def usage(w, user: str = "student") -> tuple[int, int]:
    found = await row(
        ContentUploadUsageModel,
        ContentUploadUsageModel.tenant_id == w["tenant"],
        ContentUploadUsageModel.owner_user_id == w[user],
    )
    return found.uploads_on_day, found.stored_bytes


async def documents(w, data: bytes) -> int:
    return await count(
        ContentAssetModel,
        ContentAssetModel.tenant_id == w["tenant"],
        ContentAssetModel.content_sha256 == hashlib.sha256(data).hexdigest(),
    )


@pytest.mark.real_scanning  # the stand-in scanner would accept it at once
@pytest.mark.asyncio
async def test_an_upload_is_private_quarantined_stored_and_charged():
    w, storage, data = await world(), InMemoryStorage(), pdf()

    result = await send(service(storage), w, data)

    assert result.created
    asset = await row(ContentAssetModel, ContentAssetModel.id == result.asset.id)
    blob = await row(ContentBlobModel, ContentBlobModel.id == asset.blob_id)
    source = await row(ContentSourceModel, ContentSourceModel.id == asset.source_id)
    assert (asset.ownership_class, asset.owner_user_id) == ("personal", w["student"])
    assert asset.ingestion_status == IngestionStatus.QUARANTINED.value
    assert asset.storage_uri == f"s3://{BUCKET}/{blob.object_key}"
    assert (blob.state, storage.objects[blob.object_key]) == ("active", data)
    assert (source.visibility, source.owner_user_id) == (VisibilityScope.PRIVATE.value, w["student"])
    assert (await row(ContentScanModel, ContentScanModel.asset_id == asset.id)).verdict == "pending"
    assert await usage(w) == (1, len(data))


@pytest.mark.asyncio
async def test_only_the_student_can_read_what_they_uploaded():
    w = await world()
    asset_id = (await send(service(InMemoryStorage()), w, pdf())).asset.id

    async with content_read_port() as port:
        mine = await port.readable_asset_ids(Reader(w["tenant"], w["student"], manages_shared=False), {asset_id})
        staff = await port.readable_asset_ids(Reader(w["tenant"], w["operator"], manages_shared=True), {asset_id})

    assert (mine, staff) == ({asset_id}, set())


@pytest.mark.asyncio
async def test_a_replay_returns_the_same_document_charges_nothing_and_heals_its_object():
    w, storage, data = await world(), InMemoryStorage(), pdf()
    uploads = service(storage)
    first = await send(uploads, w, data, key="one")
    storage.objects.clear()

    again = await send(uploads, w, data, key="one")

    assert (again.asset.id, again.created) == (first.asset.id, False)
    assert list(storage.objects.values()) == [data]
    assert await usage(w) == (1, len(data))


@pytest.mark.asyncio
async def test_a_key_reused_for_other_bytes_is_refused():
    w = await world()
    uploads = service(InMemoryStorage())
    await send(uploads, w, pdf(), key="one")

    with pytest.raises(IdempotencyKeyReusedError):
        await send(uploads, w, pdf(), key="one")


@pytest.mark.asyncio
async def test_the_same_bytes_again_name_the_students_own_document():
    w, data = await world(), pdf()
    uploads = service(InMemoryStorage())
    first = await send(uploads, w, data)

    with pytest.raises(DuplicateContentError) as refused:
        await send(uploads, w, data)

    assert refused.value.existing_asset_id == first.asset.id


@pytest.mark.asyncio
async def test_two_students_with_one_file_each_get_their_own_document_and_share_its_blob():
    class Counting(InMemoryStorage):
        puts = 0

        async def put(self, key, data, **kwargs):
            self.puts += 1
            return await super().put(key, data, **kwargs)

    w, storage, data = await world(), Counting(), pdf()
    uploads = service(storage)

    mine = await send(uploads, w, data)
    theirs = await send(uploads, w, data, user="operator")

    assert mine.created and theirs.created and mine.asset.id != theirs.asset.id
    assert mine.asset.source_id != theirs.asset.source_id
    assert mine.asset.blob_id == theirs.asset.blob_id and len(storage.objects) == 1
    # Written both times: the same work whether or not anyone else holds the bytes (G-25).
    assert storage.puts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("limits", [{"per_day": 1}, {"stored": 200}])
async def test_an_upload_past_either_limit_leaves_no_document(limits):
    w = await world()
    uploads = service(InMemoryStorage(), **limits)
    await send(uploads, w, pdf())
    over = pdf()

    with pytest.raises(UploadQuotaExceededError):
        await send(uploads, w, over)

    assert await documents(w, over) == 0
    assert (await usage(w))[0] == 1
    sha = hashlib.sha256(over).hexdigest()
    async with SessionLocal() as session:  # refused before anything was claimed
        claimed = await session.scalar(
            select(ContentBlobModel.id).where(ContentBlobModel.tenant_id == w["tenant"], ContentBlobModel.content_sha256 == sha)
        )
    assert claimed is None


@pytest.mark.asyncio
async def test_a_blob_swept_during_the_write_is_replaced_by_a_new_one():
    class SweptOnFirstPut(InMemoryStorage):
        keys: list[str] = []

        async def put(self, key, data, **kwargs):
            stored = await super().put(key, data, **kwargs)
            self.keys.append(key)
            if len(self.keys) == 1:
                async with SessionLocal() as session:
                    await session.execute(
                        update(ContentBlobModel)
                        .where(ContentBlobModel.object_key == key)
                        .values(state="deleting", claimed_until=None)
                    )
                    await session.commit()
                await self.delete(key)
            return stored

    w, storage, data = await world(), SweptOnFirstPut(), pdf()

    result = await send(service(storage), w, data)

    blob = await row(ContentBlobModel, ContentBlobModel.id == result.asset.blob_id)
    assert blob.object_key == storage.keys[1] != storage.keys[0]
    assert storage.objects[blob.object_key] == data
    assert await usage(w) == (1, len(data))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "name", "error"),
    [(b"", "a.pdf", InvalidUploadRequestError), (b"plain text", "a.txt", UnsupportedUploadTypeError)],
)
async def test_an_empty_or_unsupported_file_is_refused_before_anything_is_written(data, name, error):
    w = await world()

    with pytest.raises(error):
        await send(service(InMemoryStorage()), w, data, name=name)

    assert await count(ContentBlobModel, ContentBlobModel.tenant_id == w["tenant"]) == 0


class OvertakenOnFirstPut(InMemoryStorage):
    """While the first request is still writing, another runs to completion."""

    def __init__(self) -> None:
        super().__init__()
        self.overtake = None

    async def put(self, key, data, **kwargs):
        stored = await super().put(key, data, **kwargs)
        if self.overtake is not None:
            overtake, self.overtake = self.overtake, None
            await overtake()
        return stored


@pytest.mark.asyncio
async def test_losing_the_last_slot_to_the_same_request_still_returns_the_document():
    w, data, storage = await world(), pdf(), OvertakenOnFirstPut()
    uploads = service(storage, per_day=1)
    won = []

    async def overtake():
        won.append(await send(uploads, w, data, key="one"))

    storage.overtake = overtake

    result = await send(uploads, w, data, key="one")

    assert (result.asset.id, result.created) == (won[0].asset.id, False)
    assert await usage(w) == (1, len(data))


@pytest.mark.asyncio
async def test_losing_the_last_slot_to_the_same_file_names_that_document():
    w, data, storage = await world(), pdf(), OvertakenOnFirstPut()
    uploads = service(storage, per_day=1)
    won = []

    async def overtake():
        won.append(await send(uploads, w, data))

    storage.overtake = overtake

    with pytest.raises(DuplicateContentError) as refused:
        await send(uploads, w, data)

    assert refused.value.existing_asset_id == won[0].asset.id


@pytest.mark.asyncio
async def test_a_student_over_their_limit_writes_nothing():
    w, storage = await world(), InMemoryStorage()
    uploads = service(storage, per_day=1)
    await send(uploads, w, pdf())
    written = dict(storage.objects)

    with pytest.raises(UploadQuotaExceededError):
        await send(uploads, w, pdf())

    assert storage.objects == written
