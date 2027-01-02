from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.client_safe import ClientSafeError
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import AssetStatus, IngestionStatus
from app.domain.repositories.content_asset import ContentAssetRepository
from app.infrastructure.content.asset_mappers import (
    content_asset_model_to_domain,
    content_asset_to_model,
)
from app.infrastructure.content.scan_repository import SqlAlchemyScanRepository
from app.infrastructure.db.models.content import ContentAssetModel, ContentSourceModel


class SqlAlchemyContentAssetRepository(ContentAssetRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_asset(self, asset: ContentAsset) -> ContentAsset:
        stmt = select(ContentAssetModel).where(ContentAssetModel.id == asset.id)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()

        if model is None:
            model = content_asset_to_model(asset)
            self._session.add(model)
        else:
            # Nothing returns a document to active. A caller holding a copy read
            # before it was revoked or deleted (a dispatch, a callback) saves its
            # own changes, not the old status or blob reference.
            stored = (model.status, model.blob_id)
            model = content_asset_to_model(asset, model)
            if stored[0] != AssetStatus.ACTIVE.value and asset.status is AssetStatus.ACTIVE:
                model.status, model.blob_id = stored

        await self._session.flush()
        return content_asset_model_to_domain(model)

    async def insert_asset(self, asset: ContentAsset) -> ContentAsset:
        # Never a select-then-update: a concurrent insert of the same id must
        # reach the database and fail on its primary key (P3-1 PR 2 uploads).
        model = content_asset_to_model(asset)
        # Nothing opens a document before its scan accepts it (M3-D ruling
        # 7): it's quarantined, with a pending scan, in this transaction.
        model.ingestion_status = IngestionStatus.QUARANTINED.value
        owner = await self._session.scalar(
            select(ContentSourceModel.owner_user_id).where(ContentSourceModel.id == model.source_id)
        )
        if owner is not None and (model.ownership_class != "personal" or model.owner_user_id != owner):
            raise ClientSafeError("a document in a student's personal source must be recorded as theirs")
        self._session.add(model)
        await self._session.flush()
        if model.tenant_id is not None:
            await SqlAlchemyScanRepository(self._session).create_pending(model.tenant_id, model.id)
            await self._session.refresh(model, ["ingestion_status"])
        return content_asset_model_to_domain(model)

    async def supersede_if_active(self, asset_id: str) -> bool:
        # A conditional UPDATE, never read-then-write: a concurrent
        # transaction superseding the same row waits on its lock, then finds
        # it no longer active and matches nothing.
        result = await self._session.execute(
            update(ContentAssetModel)
            .where(ContentAssetModel.id == asset_id, ContentAssetModel.status == AssetStatus.ACTIVE.value)
            .values(status=AssetStatus.SUPERSEDED.value, updated_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def get_asset_by_id(self, asset_id: str) -> ContentAsset | None:
        stmt = select(ContentAssetModel).where(ContentAssetModel.id == asset_id)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return content_asset_model_to_domain(model) if model else None

    async def lock_asset(self, asset_id: str) -> ContentAsset | None:
        # SELECT ... FOR UPDATE on PostgreSQL; SQLite ignores the lock. A copy
        # already loaded is refreshed: it may predate the lock.
        stmt = (
            select(ContentAssetModel)
            .where(ContentAssetModel.id == asset_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return content_asset_model_to_domain(model) if model else None

    async def get_assets_by_ids(self, asset_ids: set[str]) -> list[ContentAsset]:
        if not asset_ids:
            return []
        stmt = select(ContentAssetModel).where(ContentAssetModel.id.in_(asset_ids))
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_asset_model_to_domain(model) for model in models]

    async def get_asset_by_hash(self, content_sha256: str, tenant_id: str | None = None) -> ContentAsset | None:
        clean_sha = content_sha256.strip().lower()
        if tenant_id is None:
            stmt = select(ContentAssetModel).where(
                ContentAssetModel.content_sha256 == clean_sha,
                ContentAssetModel.tenant_id.is_(None),
            )
        else:
            stmt = select(ContentAssetModel).where(
                ContentAssetModel.content_sha256 == clean_sha,
                ContentAssetModel.tenant_id == tenant_id,
            )
        # Shared material only: a match on a student's document would tell the
        # caller that somebody holds that file, and several may hold it. These
        # are the rows uq_content_assets_tenant_hash keeps unique.
        stmt = stmt.where(ContentAssetModel.ownership_class != "personal", ContentAssetModel.status != "deleted")
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return content_asset_model_to_domain(model) if model else None

    async def get_personal_asset_by_hash(self, content_sha256: str, tenant_id: str, owner_user_id: str) -> ContentAsset | None:
        """This student's own document with these bytes, never anyone else's.
        ux_content_assets_personal_hash keeps it to one."""
        statement = select(ContentAssetModel).where(
            ContentAssetModel.tenant_id == tenant_id,
            ContentAssetModel.owner_user_id == owner_user_id,
            ContentAssetModel.content_sha256 == content_sha256.strip().lower(),
            ContentAssetModel.ownership_class == "personal",
            ContentAssetModel.status != "deleted",
        )
        model = (await self._session.execute(statement)).scalar_one_or_none()
        return content_asset_model_to_domain(model) if model else None

    async def list_assets_by_source(self, source_id: str, limit: int = 50, offset: int = 0) -> tuple[list[ContentAsset], int]:
        base = select(ContentAssetModel).where(ContentAssetModel.source_id == source_id)
        count_stmt = select(func.count()).select_from(base.subquery())
        total = (await self._session.execute(count_stmt)).scalar_one()

        stmt = (
            base.order_by(
                ContentAssetModel.asset_version.desc(),
                ContentAssetModel.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_asset_model_to_domain(m) for m in models], total

    async def list_assets(
        self,
        tenant_id: str | None = None,
        source_id: str | None = None,
        status: AssetStatus | None = None,
        ingestion_status: IngestionStatus | None = None,
        include_platform: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ContentAsset], int]:
        stmt = select(ContentAssetModel)

        if tenant_id is not None:
            if include_platform:
                stmt = stmt.where(
                    or_(
                        ContentAssetModel.tenant_id == tenant_id,
                        ContentAssetModel.tenant_id.is_(None),
                    )
                )
            else:
                stmt = stmt.where(ContentAssetModel.tenant_id == tenant_id)
        else:
            if not include_platform:
                stmt = stmt.where(ContentAssetModel.tenant_id.is_not(None))

        if source_id is not None:
            stmt = stmt.where(ContentAssetModel.source_id == source_id)
        if status is not None:
            stmt = stmt.where(ContentAssetModel.status == status.value)
        if ingestion_status is not None:
            stmt = stmt.where(ContentAssetModel.ingestion_status == ingestion_status.value)

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await self._session.execute(count_stmt)).scalar_one()

        stmt = stmt.order_by(ContentAssetModel.created_at.desc()).limit(limit).offset(offset)
        models = (await self._session.execute(stmt)).scalars().all()
        return [content_asset_model_to_domain(m) for m in models], total
