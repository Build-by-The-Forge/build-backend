"""The contract's ``Document``: a student's view of their own file."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from app.domain.content.asset import ContentAsset


class Ingestion(BaseModel):
    status: str
    retry_available: bool = False
    failure_code: str | None = None
    failure_message: str | None = None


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

    @classmethod
    def from_domain(cls, asset: ContentAsset) -> Document:
        return cls(
            id=asset.id,
            source_id=asset.source_id,
            title=asset.file_name,
            mime_type=asset.mime_type,
            size_bytes=asset.file_size_bytes,
            content_sha256=asset.content_sha256,
            ingestion=Ingestion(status=asset.ingestion_status.value),
            created_at=asset.created_at,
            updated_at=asset.updated_at,
        )
