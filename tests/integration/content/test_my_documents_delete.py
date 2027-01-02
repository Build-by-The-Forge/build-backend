"""DELETE /content/my-documents/{id} through the real app (G-32)."""

from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.application.content.access import ContentNotFoundError
from app.application.content.asset_commands import RevokeContentAssetCommand
from app.application.content.asset_handlers import RevokeContentAssetHandler
from app.application.content.job_commands import CreateIngestionJobCommand, ReprocessAssetCommand
from app.application.content.job_handlers import CreateIngestionJobHandler, ReprocessAssetHandler, queue_accepted_upload
from app.bootstrap.container import sqlalchemy_content_uow
from app.db.session import SessionLocal
from app.domain.client_safe import ClientSafeError
from app.domain.content.enums import IngestionStatus
from app.infrastructure.db.models.content import (
    ContentAssetModel,
    ContentBlobModel,
    ContentDeletionModel,
    ContentIngestionJobModel,
    ContentScopeAssignmentModel,
    ContentUploadUsageModel,
)
from tests.integration.content.test_my_documents_api import campus, pdf, stored, upload  # noqa: F401
from tests.integration.content.test_my_documents_failures import failed
from tests.integration.content.uploads import BUCKET


def delete(client, who, asset_id: str):
    return client.delete(f"/content/my-documents/{asset_id}", headers=who)


async def one(model, *where):
    async with SessionLocal() as session:
        return (await session.execute(select(model).where(*where))).scalar_one()


async def many(model, *where) -> list:
    async with SessionLocal() as session:
        return list((await session.execute(select(model).where(*where))).scalars().all())


async def asset_of(asset_id: str):
    return await one(ContentAssetModel, ContentAssetModel.id == asset_id)


def uploaded(client, who, body: bytes | None = None, **kwargs) -> str:
    created = upload(client, who, body or pdf(), **kwargs)
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


@pytest.mark.asyncio
async def test_a_deleted_document_is_gone_from_every_read(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id, kept = uploaded(client, ada), uploaded(client, ada)

    deleted = delete(client, ada, asset_id)

    assert (deleted.status_code, deleted.json()["data"]) == (200, {}), deleted.text
    assert client.get(f"/content/my-documents/{asset_id}", headers=ada).status_code == 404
    listed = client.get("/content/my-documents", headers=ada).json()
    assert [item["id"] for item in listed["data"]] == [kept]
    assert listed["meta"]["pagination"]["total"] == 1
    assert client.post(f"/content/my-documents/{asset_id}/retry", headers=ada).status_code == 404
    repeated = delete(client, ada, asset_id)
    assert (repeated.status_code, repeated.json()["error"]["code"]) == (404, "RESOURCE_NOT_FOUND")


@pytest.mark.asyncio
async def test_one_transaction_releases_everything_it_held(client, campus):  # noqa: F811
    ada = campus["ada"]
    body = pdf()
    asset_id = uploaded(client, ada, body)
    asset = await asset_of(asset_id)
    usage = ContentUploadUsageModel.owner_user_id == asset.owner_user_id

    assert delete(client, ada, asset_id).status_code == 200

    gone = await asset_of(asset_id)
    assert (gone.status, gone.blob_id) == ("deleted", None)
    used = await one(ContentUploadUsageModel, usage)
    assert (used.stored_bytes, used.uploads_on_day) == (0, 1)
    # The bytes wait out a grace period before the sweeper may take them.
    blob = await one(ContentBlobModel, ContentBlobModel.id == asset.blob_id)
    assert blob.state == "pending" and blob.claimed_until is not None
    # Denied to every retrieval at once, and queued for removal.
    (latest,) = sorted(
        await many(ContentScopeAssignmentModel, ContentScopeAssignmentModel.asset_id == asset_id), key=lambda row: -row.version
    )[:1]
    assert (latest.scope, latest.lowers, latest.state) == ("unknown", True, "pending")
    (queued,) = await many(ContentDeletionModel, ContentDeletionModel.asset_id == asset_id)
    assert (queued.state, queued.attempts, queued.source_id) == ("pending", 0, asset.source_id)


@pytest.mark.asyncio
async def test_its_runs_end_and_none_can_be_queued_again(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = uploaded(client, ada)
    await failed(asset_id, code="AI_TASK_TIMEOUT", retryable=True, attempts=1)
    async with sqlalchemy_content_uow() as uow:
        await queue_accepted_upload(uow, asset_id, bucket=BUCKET)

    assert delete(client, ada, asset_id).status_code == 200

    runs = await many(ContentIngestionJobModel, ContentIngestionJobModel.asset_id == asset_id)
    assert runs and {(run.status, run.is_retryable) for run in runs} == {("failed", False)}
    # A scan that finishes after the deletion queues nothing.
    async with sqlalchemy_content_uow() as uow:
        assert await queue_accepted_upload(uow, asset_id, bucket=BUCKET) is None
    assert len(await many(ContentIngestionJobModel, ContentIngestionJobModel.asset_id == asset_id)) == len(runs)


@pytest.mark.asyncio
async def test_a_replayed_upload_doesnt_bring_it_back_but_a_new_one_works(client, campus):  # noqa: F811
    ada = campus["ada"]
    body = pdf()
    first = uploaded(client, ada, body, key="once")
    assert delete(client, ada, first).status_code == 200

    replayed = upload(client, ada, body, key="once")
    again = upload(client, ada, body, key="twice")

    assert (replayed.status_code, replayed.json()["error"]["code"]) == (409, "IDEMPOTENCY_KEY_REUSED")
    assert again.status_code == 201 and again.json()["data"]["id"] != first


@pytest.mark.asyncio
async def test_nobody_else_can_delete_it(client, campus):  # noqa: F811
    asset_id = uploaded(client, campus["ada"])

    missing = delete(client, campus["bayo"], str(uuid4()))
    theirs = delete(client, campus["bayo"], asset_id)

    assert theirs.status_code == missing.status_code == 404
    assert theirs.json()["error"] == missing.json()["error"]
    assert delete(client, campus["admin"], asset_id).status_code == 404
    assert delete(client, campus["lecturer"], asset_id).status_code == 403
    assert (await asset_of(asset_id)).status == "active"


@pytest.mark.asyncio
async def test_a_classmates_copy_of_the_same_file_is_untouched(client, campus):  # noqa: F811
    body = pdf()
    mine, theirs = uploaded(client, campus["ada"], body), uploaded(client, campus["bayo"], body)
    blob_id = (await asset_of(theirs)).blob_id

    assert delete(client, campus["ada"], mine).status_code == 200

    assert (await asset_of(theirs)).blob_id == blob_id
    blob = await one(ContentBlobModel, ContentBlobModel.id == blob_id)
    assert (blob.state, blob.claimed_until) == ("active", None)
    assert client.get(f"/content/my-documents/{theirs}", headers=campus["bayo"]).status_code == 200


@pytest.mark.asyncio
async def test_released_bytes_never_go_below_nothing(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = uploaded(client, ada)
    owner = (await asset_of(asset_id)).owner_user_id
    async with SessionLocal() as session, session.begin():
        usage = ContentUploadUsageModel
        await session.execute(update(usage).where(usage.owner_user_id == owner).values(stored_bytes=1))

    assert delete(client, ada, asset_id).status_code == 200

    assert (await one(ContentUploadUsageModel, ContentUploadUsageModel.owner_user_id == owner)).stored_bytes == 0


@pytest.mark.asyncio
async def test_no_staff_action_brings_it_back(client, campus):  # noqa: F811
    ada = campus["ada"]
    asset_id = uploaded(client, ada)
    tenant, owner = (asset := await asset_of(asset_id)).tenant_id, asset.owner_user_id
    assert delete(client, ada, asset_id).status_code == 200

    of_it = {"asset_id": asset_id, "tenant_id": tenant, "created_by": owner}
    actions = [
        (lambda uow: ReprocessAssetHandler(uow, bucket=BUCKET), ReprocessAssetCommand(**of_it), ClientSafeError),
        (lambda uow: CreateIngestionJobHandler(uow, bucket=BUCKET), CreateIngestionJobCommand(**of_it), ClientSafeError),
        (
            RevokeContentAssetHandler,
            RevokeContentAssetCommand(asset_id=asset_id, reason="withdrawn", revoked_by=owner, tenant_id=tenant),
            ContentNotFoundError,
        ),
    ]
    for handler, command, refusal in actions:
        with pytest.raises(refusal):
            async with sqlalchemy_content_uow() as uow:
                await handler(uow).handle(command)

    gone = await asset_of(asset_id)
    assert (gone.status, gone.blob_id) == ("deleted", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["revoked", "deleted"])
async def test_a_copy_read_earlier_cant_write_a_removed_document_back(client, campus, ending):  # noqa: F811
    ada = campus["ada"]
    asset_id = uploaded(client, ada)
    async with sqlalchemy_content_uow() as uow:
        earlier = await uow.assets.get_asset_by_id(asset_id)  # as a dispatch holds it across the AI call
    if ending == "deleted":
        assert delete(client, ada, asset_id).status_code == 200
    else:
        command = RevokeContentAssetCommand(
            asset_id=asset_id, reason="withdrawn", revoked_by=earlier.owner_user_id, tenant_id=earlier.tenant_id
        )
        async with sqlalchemy_content_uow() as uow:
            await RevokeContentAssetHandler(uow).handle(command)

    earlier.update_ingestion_status(IngestionStatus.QUEUED)
    async with sqlalchemy_content_uow() as uow:
        await uow.assets.save_asset(earlier)

    gone = await asset_of(asset_id)
    assert (gone.status, gone.ingestion_status) == (ending, "queued")
    assert (gone.blob_id is None) == (ending == "deleted")
