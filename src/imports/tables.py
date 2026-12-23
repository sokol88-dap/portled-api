"""The import tables (docs/data-model.md#imports)."""

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    Column,
    Integer,
    LargeBinary,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from src.db.base import Base

stored_files = Table(
    "stored_files",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("sha256", LargeBinary, nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("storage_key", Text, nullable=False),
    Column("storage_state", Text, nullable=False),
    Column("original_filename", Text, nullable=False),
    Column("declared_content_type", Text, nullable=False),
    Column("detected_format", Text),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
)

import_jobs = Table(
    "import_jobs",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("job_type", Text, nullable=False),
    Column("file_id", Uuid, nullable=False),
    Column("account_hint_id", Uuid),
    Column("language", Text),
    Column("stage", Text, nullable=False),
    Column("queued_at", TIMESTAMP(timezone=True), nullable=False),
    Column("next_claim_at", TIMESTAMP(timezone=True), nullable=False),
    Column("duplicate_of_id", Uuid),
    Column("failure_reason", Text),
    Column("failure_detail", Text),
    Column("current_lease_id", Uuid),
    Column("current_attempt_id", Uuid),
    Column("technical_failures", Integer, nullable=False),
    Column("last_failure_code", Text),
)

job_leases = Table(
    "job_leases",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False),
    Column("attempt_id", Uuid),
    Column("token_sha256", LargeBinary, nullable=False),
    Column("holder", Text, nullable=False),
    Column("claimed_at", TIMESTAMP(timezone=True), nullable=False),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=False),
    Column("ended_at", TIMESTAMP(timezone=True)),
    Column("end_reason", Text),
    Column("duration_seconds", Integer, nullable=False),
    Column("progressed", Boolean, nullable=False),
    Column("end_digest", LargeBinary),
    Column("end_response", JSONB),
)

import_attempts = Table(
    "import_attempts",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False),
    Column("attempt_no", Integer, nullable=False),
    Column("file_id", Uuid, nullable=False),
    Column("status", Text, nullable=False),
    Column("started_at", TIMESTAMP(timezone=True), nullable=False),
    Column("inference_location", Text, nullable=False),
    Column("extractor_version", Text),
    Column("reader_version", Text),
    Column("chunking_version", Text),
    Column("schema_version", Text),
    Column("instruction_version", Text),
    Column("model_identifier", Text),
    Column("checkpoint_key", LargeBinary),
    Column("finished_at", TIMESTAMP(timezone=True)),
    Column("coverage", JSONB),
    Column("usage", JSONB),
    Column("sections", JSONB),
)

import_chunks = Table(
    "import_chunks",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("attempt_id", Uuid, nullable=False),
    Column("chunk_no", Integer, nullable=False),
    Column("digest", LargeBinary, nullable=False),
    Column("locator", Text, nullable=False),
    Column("result", JSONB, nullable=False),
    Column("lease_id", Uuid, nullable=False),
    Column("saved_at", TIMESTAMP(timezone=True), nullable=False),
)

document_fragments = Table(
    "document_fragments",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("attempt_id", Uuid, nullable=False),
    Column("chunk_no", Integer, nullable=False),
    Column("ref", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("locator", Text, nullable=False),
    Column("page", Integer),
    Column("bbox", JSONB),
    Column("sheet", Text),
    Column("cell_range", Text),
    Column("row_start", Integer),
    Column("row_end", Integer),
    Column("text", Text, nullable=False),
    Column("cells", JSONB, nullable=False),
    Column("ocr", Boolean, nullable=False),
    Column("ocr_confidence_pct", Integer),
)

import_account_refs = Table(
    "import_account_refs",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False),
    Column("attempt_id", Uuid, nullable=False),
    Column("ref", Text, nullable=False),
    Column("label", Text),
    Column("inferred", JSONB, nullable=False),
    Column("mapped_account_id", Uuid),
)

draft_items = Table(
    "draft_items",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False),
    Column("attempt_id", Uuid, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("chunk_no", Integer, nullable=False),
    Column("section_ref", Text),
    Column("kind", Text, nullable=False),
    Column("type", Text),
    Column("account_ref", Text),
    Column("fields", JSONB, nullable=False),
    Column("issues", JSONB, nullable=False),
    Column("candidates", JSONB, nullable=False),
    Column("proposed_decision", JSONB),
)

evidence_refs = Table(
    "evidence_refs",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("file_id", Uuid, nullable=False),
    Column("job_id", Uuid, nullable=False),
    Column("attempt_id", Uuid, nullable=False),
    Column("draft_item_id", Uuid, nullable=False),
    Column("fragment_id", Uuid, nullable=False),
    Column("fields", ARRAY(Text), nullable=False),
    Column("excerpt", Text, nullable=False),
)

evidence_links = Table(
    "evidence_links",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("evidence_ref_id", Uuid, nullable=False),
    Column("target_kind", Text, nullable=False),
    Column("operation_id", Uuid),
    Column("balance_snapshot_id", Uuid),
    Column("deposit_terms_id", Uuid),
)
