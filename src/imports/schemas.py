"""Wire models of uploads and imports (docs/api.md#documents-and-review)."""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import RequestModel, UtcTimestamp
from src.imports.core.stages import ImportStage

# ISO 639-1, as the extraction contract takes it.
Language = Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")]


class UploadForm(RequestModel):
    """The fields sent with the file. Both are hints for the extraction."""

    account_id: UUID | None = None
    language: Language | None = None


class ImportAccepted(BaseModel):
    """The import made for an upload, which waits in the queue."""

    import_id: UUID
    stage: ImportStage


class ImportProgress(BaseModel):
    chunks_saved: int = Field(
        description="The chunks of the current extraction attempt saved so far."
    )


class Import(BaseModel):
    id: UUID
    stage: ImportStage
    account_id: UUID | None
    language: str | None
    original_filename: str
    size_bytes: int
    duplicate_of_id: UUID | None = Field(
        description="The owner's earliest import of the same file, if any."
    )
    failure_reason: str | None
    failure_detail: str | None = Field(
        description="What the owner can do about the failure."
    )
    queued_at: UtcTimestamp
    file_url: str
    progress: ImportProgress


class ImportFilters(RequestModel):
    """The query string of the import list. A filter left out matches every import."""

    account_id: UUID | None = None
    stage: ImportStage | None = None
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None
