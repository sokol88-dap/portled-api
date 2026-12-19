"""Wire models of the internal job API, as docs/contracts/document-extraction-v1.yaml
defines them. The contract tests check that the two agree."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
)
from pydantic_core import PydanticCustomError

from src.api.schemas import RequestModel, UtcTimestamp
from src.common.errors import DUPLICATE_JOB_TYPE
from src.imports.core.results import (
    CHUNK_REQUEST_BYTES,
    CHUNKS_PER_ATTEMPT,
    EVIDENCE_PER_ITEM,
    EXCERPT_CHARS,
    FRAGMENT_TEXT_CHARS,
    FRAGMENTS_PER_CHUNK,
    ITEMS_PER_CHUNK,
    OTHER_REQUEST_BYTES,
    CarryContext,
    refuse_unstorable_text,
)
from src.imports.core.retries import FailureReason
from src.imports.repository import JobType

type InferenceLocation = Literal["local", "external"]
type Phase = Literal["reading", "extracting", "checking"]
# A lease's token: 32 random bytes, base64url without padding.
LEASE_TOKEN_PATTERN = r"^[A-Za-z0-9_-]{43}$"
# A short machine-readable detail, never a message or document text.
DetailCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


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

    @field_validator("*")
    @classmethod
    def _storable(cls, value: object) -> object:
        """The versions are stored with the attempt."""
        refuse_unstorable_text(value)
        return value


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


class CompletedChunk(BaseModel):
    chunk_no: int
    digest: str
    locator: str


class Checkpoint(BaseModel):
    """The attempt's saved chunks, and the ``carry_out`` of the last one."""

    next_chunk_no: int
    completed_chunks: list[CompletedChunk]
    carry_in: CarryContext | None


class Limits(BaseModel):
    """The v1 limits: the defaults of the contract's ``Limits``."""

    chunk_request_bytes: int = CHUNK_REQUEST_BYTES
    other_request_bytes: int = OTHER_REQUEST_BYTES
    fragments_per_chunk: int = FRAGMENTS_PER_CHUNK
    items_per_chunk: int = ITEMS_PER_CHUNK
    fragment_text_chars: int = FRAGMENT_TEXT_CHARS
    excerpt_chars: int = EXCERPT_CHARS
    evidence_per_item: int = EVIDENCE_PER_ITEM
    chunks_per_attempt: int = CHUNKS_PER_ATTEMPT


class ClaimResponse(BaseModel):
    job_id: UUID
    job_type: JobType
    attempt: AttemptInfo
    lease: LeaseGrant
    document: DocumentToRead
    processing: Processing
    checkpoint: Checkpoint
    limits: Limits


class AttemptRef(RequestModel):
    attempt_id: UUID


class HeartbeatRequest(RequestModel):
    """``chunks_total`` is the number of chunks reading found, once it knows."""

    attempt_id: UUID
    phase: Phase
    # Strict: the contract's integer is neither a boolean nor a numeric string.
    chunks_total: Annotated[StrictInt, Field(ge=1, le=1000)] | None = None


class HeartbeatResponse(BaseModel):
    lease_expires_at: UtcTimestamp
    external_inference_allowed: bool


class CatalogInstitution(BaseModel):
    institution_id: UUID
    name: str
    type: str
    country: str


class CatalogAccount(BaseModel):
    account_id: UUID
    label: str
    kind: str
    institution_id: UUID | None
    currencies: list[str]
    closed_on: date | None


class CatalogIdentifier(BaseModel):
    scheme: str
    value: str
    exchange: str | None
    network: str | None


class CatalogAsset(BaseModel):
    asset_id: UUID
    asset_class: str
    name: str
    identifiers: list[CatalogIdentifier]


class Catalog(BaseModel):
    institutions: list[CatalogInstitution]
    accounts: list[CatalogAccount]
    assets: list[CatalogAsset]


class Hints(BaseModel):
    """What the owner named at upload."""

    account_id: UUID | None
    language: str | None


class JobContext(BaseModel):
    """The owner's catalog, with no balances or operations."""

    catalog: Catalog
    hints: Hints


class ChunkAccepted(BaseModel):
    chunk_no: int
    digest: str
    next_chunk_no: int
    lease_expires_at: UtcTimestamp


class CompleteResponse(BaseModel):
    """Until step 3.6 runs the checks, a completed job stops at ``checking``."""

    job_id: UUID
    attempt_id: UUID
    stage: Literal["checking", "review"]
    item_count: int


class FailRequest(RequestModel):
    attempt_id: UUID
    reason: FailureReason
    detail_code: DetailCode | None = None


class FailResponse(BaseModel):
    job_id: UUID
    outcome: Literal["requeued", "failed"]
    stage: Literal["queued", "failed"]
    failure_reason: str | None
    next_claim_at: UtcTimestamp | None


class ReleaseResponse(BaseModel):
    job_id: UUID
    stage: Literal["queued"] = "queued"
