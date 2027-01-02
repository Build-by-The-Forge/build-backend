from __future__ import annotations

from app.application.common.uow import ContentUnitOfWorkPort
from app.application.content.access import ContentNotFoundError, ensure_tenant_may_write
from app.application.content.asset_commands import (
    FindAssetByHashQuery,
    GetContentAssetQuery,
    ListContentAssetsQuery,
    RevokeContentAssetCommand,
)
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import AssetStatus
from app.events.event_bus import EventBus


class RevokeContentAssetHandler:
    def __init__(self, uow: ContentUnitOfWorkPort, event_bus: EventBus | None = None) -> None:
        self._uow = uow
        self._event_bus = event_bus

    async def handle(self, cmd: RevokeContentAssetCommand) -> ContentAsset:
        # Locked: saving a copy read before a deletion would bring the document back.
        asset = await self._uow.assets.lock_asset(cmd.asset_id)
        if asset is None or asset.status is AssetStatus.DELETED:
            raise ContentNotFoundError("asset not found")
        # Another tenant's asset is not found (it was a 403 that confirmed it
        # exists); platform assets are not revocable from a tenant (PR 3a).
        ensure_tenant_may_write(asset.tenant_id, cmd.tenant_id, what="asset")

        asset.revoke(cmd.reason)
        events = asset.pull_events()
        saved = await self._uow.assets.save_asset(asset)
        # A document the AI service may hold as institutional is lowered in
        # this transaction: from its commit it's in every retrieving call's
        # denied_assets, until the AI service acknowledges (M3-D PR 5).
        outbox = getattr(self._uow, "scope_assignments", None)
        if outbox is not None and asset.tenant_id is not None:
            if await outbox.latest_scope(asset.tenant_id, asset.id) == "institutional":
                await outbox.enqueue(
                    tenant_id=asset.tenant_id,
                    asset_id=asset.id,
                    scope="unknown",
                    reason="revoked",
                    decided_by=cmd.revoked_by,
                )

        if self._event_bus and events:
            self._event_bus.publish_all(events)

        return saved


class GetContentAssetHandler:
    def __init__(self, uow: ContentUnitOfWorkPort) -> None:
        self._uow = uow

    async def handle(self, query: GetContentAssetQuery) -> ContentAsset | None:
        asset = await self._uow.assets.get_asset_by_id(query.asset_id)
        if asset is None:
            return None
        if query.tenant_id is not None and asset.tenant_id is not None and asset.tenant_id != query.tenant_id:
            return None
        return asset


class FindAssetByHashHandler:
    def __init__(self, uow: ContentUnitOfWorkPort) -> None:
        self._uow = uow

    async def handle(self, query: FindAssetByHashQuery) -> ContentAsset | None:
        return await self._uow.assets.get_asset_by_hash(query.content_sha256, query.tenant_id)


class ListContentAssetsHandler:
    def __init__(self, uow: ContentUnitOfWorkPort) -> None:
        self._uow = uow

    async def handle(self, query: ListContentAssetsQuery) -> tuple[list[ContentAsset], int]:
        return await self._uow.assets.list_assets(
            tenant_id=query.tenant_id,
            source_id=query.source_id,
            status=query.status,
            ingestion_status=query.ingestion_status,
            include_platform=query.include_platform,
            limit=query.limit,
            offset=query.offset,
        )
