"""A document's ownership is set when it is inserted, survives later saves, and
a student's personal source holds only that student's documents."""

from uuid import uuid4

import pytest

from app.db.session import SessionLocal
from app.domain.client_safe import ClientSafeError
from app.domain.content.asset import ContentAsset
from app.infrastructure.content.unit_of_work import ContentUnitOfWork
from app.infrastructure.db.models.content import ContentAssetModel
from tests.integration.content.test_classification import world


def document(w: dict, source: str, **ownership) -> ContentAsset:
    return ContentAsset.create(
        source_id=w[source],
        tenant_id=w["tenant"],
        file_name="f.pdf",
        mime_type="application/pdf",
        file_size_bytes=1,
        content_sha256=uuid4().hex + uuid4().hex,
        storage_uri="k",
        created_by=w["student"],
        created_by_email="st@example.com",
        **ownership,
    )


async def insert(asset: ContentAsset) -> None:
    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            await uow.assets.insert_asset(asset)


async def stored(asset_id: str) -> ContentAssetModel:
    async with SessionLocal() as session:
        return await session.get(ContentAssetModel, asset_id)


@pytest.mark.parametrize("ownership", [{"ownership_class": "personal"}, {"owner_user_id": "someone"}])
def test_a_personal_document_and_an_owner_go_together(ownership):
    w = {"tenant": "t", "student": "s", "source": "src"}
    with pytest.raises(ClientSafeError):
        document(w, "source", **ownership)


@pytest.mark.asyncio
async def test_ownership_is_stored_and_a_later_save_does_not_change_it():
    w = await world()
    asset = document(w, "private_source", ownership_class="personal", owner_user_id=w["student"])
    await insert(asset)

    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            found = await uow.assets.get_asset_by_id(asset.id)
            assert (found.ownership_class, found.owner_user_id) == ("personal", w["student"])
            found.ownership_class, found.owner_user_id = "unclassified", None
            await uow.assets.save_asset(found)

    row = await stored(asset.id)
    assert (row.ownership_class, row.owner_user_id) == ("personal", w["student"])


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "operator"])
async def test_a_students_source_takes_only_their_own_documents(owner):
    w = await world()
    ownership = {"ownership_class": "personal", "owner_user_id": w[owner]} if owner else {}

    with pytest.raises(ClientSafeError):
        await insert(document(w, "private_source", **ownership))


@pytest.mark.asyncio
async def test_the_own_copy_lookup_never_returns_another_students_document():
    w = await world()
    asset = document(w, "private_source", ownership_class="personal", owner_user_id=w["student"])
    await insert(asset)

    async with SessionLocal() as session:
        async with ContentUnitOfWork(session) as uow:
            mine = await uow.assets.get_personal_asset_by_hash(asset.content_sha256, w["tenant"], w["student"])
            theirs = await uow.assets.get_personal_asset_by_hash(asset.content_sha256, w["tenant"], w["operator"])

    assert (mine.id, theirs) == (asset.id, None)
