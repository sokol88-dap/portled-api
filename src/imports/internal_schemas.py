"""Wire models of the internal job API, as docs/contracts/document-extraction-v1.yaml
defines them. The contract tests check that the two agree."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from pydantic_core import PydanticCustomError

from src.api.schemas import RequestModel, UtcTimestamp
from src.common.errors import DUPLICATE_JOB_TYPE
from src.imports.repository import JobType

type InferenceLocation = Literal["local", "external"]


def _each_once(job_types: list[JobType]) -> list[JobType]:
    if len(set(job_types)) != len(job_types):
        raise PydanticCustomError(DUPLICATE_JOB_TYPE, "Name each job type once.")
    return job_types


class ExtractorInfo(RequestModel):
    """The claiming instance and the versions its results would come from."""

    instance_id: Annotated[
        str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    ]
    extractor_version: Annotated[str, StringConstraints(max_length=64)]
    reader_version: Annotated[str, StringConstraints(max_length=32)]
    chunking_version: Annotated[str, StringConstraints(max_length=32)]
    schema_version: Literal["1"]
    instruction_version: Annotated[str, StringConstraints(max_length=32)]
    model_identifier: Annotated[str, StringConstraints(max_length=128)]
    inference_location: InferenceLocation


class ClaimRequest(RequestModel):
    job_types: Annotated[list[JobType], Field(min_length=1), AfterValidator(_each_once)]
    extractor: ExtractorInfo


class AttemptInfo(BaseModel):
    attempt_id: UUID
    attempt_no: int
    resumed: bool


class LeaseGrant(BaseModel):
    """The token is returned this once. The API keeps only its SHA-256."""

    token: str
    expires_at: UtcTimestamp
    duration_seconds: int
    heartbeat_interval_seconds: int


class DownloadUrl(BaseModel):
    """A presigned GET of one original, which expires with the lease at the latest."""

    url: str
    expires_at: UtcTimestamp


class DocumentToRead(BaseModel):
    sha256: str
    size_bytes: int
    language_hint: str | None
    download: DownloadUrl


class Processing(BaseModel):
    external_inference_allowed: bool


class Checkpoint(BaseModel):
    """Empty until chunks are saved."""

    next_chunk_no: int = 1
    completed_chunks: tuple[()] = ()
    carry_in: None = None


class Limits(BaseModel):
    """The v1 limits: the defaults of the contract's ``Limits``."""

    chunk_request_bytes: int = 2_097_152
    other_request_bytes: int = 65_536
    fragments_per_chunk: int = 2000
    items_per_chunk: int = 500
    fragment_text_chars: int = 4000
    excerpt_chars: int = 1000
    evidence_per_item: int = 10
    chunks_per_attempt: int = 1000


class ClaimResponse(BaseModel):
    job_id: UUID
    job_type: JobType
    attempt: AttemptInfo
    lease: LeaseGrant
    document: DocumentToRead
    processing: Processing
    checkpoint: Checkpoint
    limits: Limits
