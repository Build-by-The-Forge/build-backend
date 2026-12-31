"""The tenant-wide duplicate lookup is for shared material. It never matches a
student's own document, however many students hold the same bytes."""

from uuid import uuid4

import pytest

from app.db.session import SessionLocal
from app.infrastructure.content.asset_repositories import SqlAlchemyContentAssetRepository
from app.infrastructure.db.models.content import ContentAssetModel
from tests.integration.content.test_classification import NOW, world


async def add(w: dict, sha: str, source: str, *, owner: str | None = None, status: str = "active") -> str:
    asset_id = str(uuid4())
    async with SessionLocal() as session:
        session.add(
            ContentAssetModel(
                id=asset_id,
                source_id=w[source],
                tenant_id=w["tenant"],
                file_name="f.pdf",
                mime_type="application/pdf",
                file_size_bytes=1,
                content_sha256=sha,
                storage_uri="k",
                status=status,
                ingestion_status="ready",
                created_by=w["operator"],
                created_by_email="op@example.com",
                ownership_class="personal" if owner else "unclassified",
                owner_user_id=w[owner] if owner else None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.commit()
    return asset_id


async def lookup(w: dict, sha: str):
    async with SessionLocal() as session:
        return await SqlAlchemyContentAssetRepository(session).get_asset_by_hash(sha, w["tenant"])


@pytest.mark.asyncio
async def test_students_copies_are_neither_matched_nor_counted():
    w = await world()
    sha = uuid4().hex + uuid4().hex
    await add(w, sha, "private_source", owner="student")
    await add(w, sha, "source", owner="operator")

    assert await lookup(w, sha) is None

    shared = await add(w, sha, "source")
    assert (await lookup(w, sha)).id == shared


@pytest.mark.asyncio
async def test_a_deleted_shared_document_is_not_a_duplicate():
    w = await world()
    sha = uuid4().hex + uuid4().hex
    await add(w, sha, "source", status="deleted")

    assert await lookup(w, sha) is None
