"""The ledger tables (docs/data-model.md#ledger)."""

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    Column,
    Date,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

from src.db.base import Base, Quantity

operations = Table(
    "operations",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("type", Text, nullable=False),
    Column("current_revision", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("occurred_on", Date, nullable=False),
)

operation_revisions = Table(
    "operation_revisions",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("operation_id", Uuid, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("reason", Text),
    Column("document_date", Date),
    Column("recorded_at", TIMESTAMP(timezone=True), nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("import_job_id", Uuid),
)

movements = Table(
    "movements",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("operation_id", Uuid, nullable=False),
    Column("revision_id", Uuid, nullable=False),
    Column("leg_no", Integer, nullable=False),
    Column("holder_kind", Text, nullable=False),
    Column("account_id", Uuid),
    Column("asset_id", Uuid, nullable=False),
    Column("bucket", Text, nullable=False),
    Column("quantity", Quantity, nullable=False),
    Column("effective_on", Date, nullable=False),
    Column("role", Text, nullable=False),
    Column("is_current", Boolean, nullable=False),
    Column("lot_status", Text),
)

operation_components = Table(
    "operation_components",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("revision_id", Uuid, nullable=False),
    Column("component", Text, nullable=False),
    Column("amount", Quantity, nullable=False),
    Column("asset_id", Uuid, nullable=False),
    Column("account_id", Uuid),
    Column("booked_movement_id", Uuid),
)

operation_links = Table(
    "operation_links",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("operation_id", Uuid, nullable=False),
    Column("revision_id", Uuid, nullable=False),
    Column("related_operation_id", Uuid, nullable=False),
    Column("component_id", Uuid),
    Column("relation", Text, nullable=False),
)

operation_sources = Table(
    "operation_sources",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("operation_id", Uuid, nullable=False),
    Column("account_id", Uuid, nullable=False),
    Column("source_system", Text, nullable=False),
    Column("external_id", Text, nullable=False),
)

lots = Table(
    "lots",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("asset_id", Uuid, nullable=False),
    Column("origin_operation_id", Uuid, nullable=False),
    Column("acquired_on", Date, nullable=False),
    Column("original_quantity", Quantity, nullable=False),
    Column("cost_amount", Quantity),
    Column("cost_currency", String(3)),
    Column("fee_amount", Quantity),
    Column("cost_status", Text, nullable=False),
)

lot_allocations = Table(
    "lot_allocations",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("movement_id", Uuid, nullable=False),
    Column("lot_id", Uuid, nullable=False),
    Column("asset_id", Uuid, nullable=False),
    Column("quantity", Quantity, nullable=False),
    Column("basis", Text, nullable=False),
)

balance_snapshots = Table(
    "balance_snapshots",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("account_id", Uuid, nullable=False),
    Column("asset_id", Uuid, nullable=False),
    Column("observed_on", Date, nullable=False),
    Column("quantity", Quantity, nullable=False),
    Column("available", Quantity),
    Column("blocked", Quantity),
    Column("restricted", Quantity),
    Column("in_transit", Quantity),
    Column("purpose", Text, nullable=False),
    Column("document_date", Date),
    Column("source", Text, nullable=False),
    Column("supersedes_id", Uuid),
    Column("reason", Text),
    Column("recorded_at", TIMESTAMP(timezone=True), nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("import_job_id", Uuid),
)

idempotency_keys = Table(
    "idempotency_keys",
    Base.metadata,
    Column("owner_id", Uuid, primary_key=True),
    Column("id", Uuid, nullable=False),
    Column("method", Text, primary_key=True),
    Column("resource", Text, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("fingerprint", LargeBinary, nullable=False),
    Column("status_code", Integer),
    Column("response", JSONB),
)
