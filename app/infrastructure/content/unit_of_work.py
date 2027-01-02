from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.content.asset_repositories import (
    SqlAlchemyContentAssetRepository,
)
from app.infrastructure.content.blob_repository import SqlAlchemyBlobRepository
from app.infrastructure.content.deletions import SqlAlchemyDocumentDeletionRepository
from app.infrastructure.content.job_repositories import (
    SqlAlchemyContentIngestionJobRepository,
    SqlAlchemyIngestionEventRepository,
)
from app.infrastructure.content.repositories import SqlAlchemyContentSourceRepository
from app.infrastructure.content.scan_repository import SqlAlchemyScanRepository
from app.infrastructure.content.scope_assignments import SqlAlchemyScopeAssignmentRepository
from app.infrastructure.content.upload_quota import SqlAlchemyUploadQuota
from app.infrastructure.unit_of_work import UnitOfWork


class ContentUnitOfWork(UnitOfWork):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.sources = SqlAlchemyContentSourceRepository(session)
        self.assets = SqlAlchemyContentAssetRepository(session)
        self.jobs = SqlAlchemyContentIngestionJobRepository(session)
        self.ingestion_events = SqlAlchemyIngestionEventRepository(session)
        self.scans = SqlAlchemyScanRepository(session)
        self.scope_assignments = SqlAlchemyScopeAssignmentRepository(session)
        self.blobs = SqlAlchemyBlobRepository(session)
        self.quota = SqlAlchemyUploadQuota(session)
        self.deletions = SqlAlchemyDocumentDeletionRepository(session)


@asynccontextmanager
async def content_unit_of_work(
    session: AsyncSession,
) -> AsyncIterator[ContentUnitOfWork]:
    async with ContentUnitOfWork(session) as uow:
        yield uow
