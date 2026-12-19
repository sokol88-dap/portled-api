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
from sqlalchemy.dialects.postgresql import JSONB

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
)
