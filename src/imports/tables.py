"""The import tables (docs/data-model.md#imports)."""

from sqlalchemy import TIMESTAMP, BigInteger, Column, LargeBinary, Table, Text, Uuid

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
)
