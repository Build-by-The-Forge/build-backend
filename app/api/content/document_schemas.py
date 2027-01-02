"""The contract's ``Document``: a student's view of their own file."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, field_validator

from app.domain.content.ai_report import public_failure_message, safe_error_code
from app.domain.content.asset import ContentAsset
from app.domain.content.enums import IngestionStatus
from app.domain.content.job import ContentIngestionJob


class Ingestion(BaseModel):
    status: str
    retry_available: bool = False
    failure_code: str | None = None
    failure_message: str | None = None

    @classmethod
    def from_domain(cls, asset: ContentAsset, job: ContentIngestionJob | None, *, retries_left: bool = True) -> Ingestion:
        """``job`` is the document's latest run; only a failure needs it."""
        failed = asset.ingestion_status is IngestionStatus.FAILED
        if not failed or job is None or job.status is not IngestionStatus.FAILED:
            return cls(status=asset.ingestion_status.value)
        if job.retries_automatically:
            # Another attempt is coming without the student doing anything.
            return cls(status=IngestionStatus.QUEUED.value)
        code = safe_error_code(job.error_code)
        return cls(
            status=IngestionStatus.FAILED.value,
            retry_available=job.owner_may_retry and retries_left,
            failure_code=code,
            failure_message=public_failure_message(code),
        )


class Publication(BaseModel):
    status: str = "private"
    audience: str | None = None


class Document(BaseModel):
    id: str
    source_id: str
    title: str
    mime_type: str
    size_bytes: int
    content_sha256: str
    ownership: str = "personal"
    knowledge_scope: str = "personal"
    ingestion: Ingestion
    # The shelf form: empty until the student can fill it in.
    course_id: str | None = None
    level: int | None = None
    semester: int | None = None
    document_type: str | None = None
    publication: Publication = Publication()
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def stated_in_utc(cls, value: datetime) -> datetime:
        """Times are stored as UTC; a driver may hand one back without saying so."""
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    @classmethod
    def from_domain(cls, asset: ContentAsset, job: ContentIngestionJob | None = None, *, retries_left: bool = True) -> Document:
        return cls(
            id=asset.id,
            source_id=asset.source_id,
            title=asset.file_name,
            mime_type=asset.mime_type,
            size_bytes=asset.file_size_bytes,
            content_sha256=asset.content_sha256,
            ingestion=Ingestion.from_domain(asset, job, retries_left=retries_left),
            created_at=asset.created_at,
            updated_at=asset.updated_at,
        )
