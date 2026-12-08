"""The ledger tables, each isolated by owner.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-08 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import Privilege, UpdateOf, grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPERATION_TYPES = (
    "'cash_in', 'cash_out', 'transfer', 'fx', 'buy', 'sell', 'interest',"
    " 'dividend', 'fee', 'tax_withheld', 'restrict', 'release'"
)
QUANTITY = sa.Numeric(38, 18)
CURRENT_REVISION = "fk_operations_owner_id_id_current_revision_operation_revisions"

# Ledger history is append-only: the API never deletes a row, and updates only
# the columns a table's own grant names. Updating them also lets a writer lock
# the row, which FOR NO KEY UPDATE requires.
API_APPENDS: Sequence[Privilege] = ("SELECT", "INSERT")
WORKER_READS: Sequence[Privilege] = ("SELECT",)


def upgrade() -> None:
    create_operations()
    create_operation_parts()
    create_lots()
    create_balance_snapshots()
    create_quotes()
    create_idempotency_keys()


def owned_table(name: str, *items: sa.schema.SchemaItem) -> sa.Table:
    """A private table under the owner's row policy, unique on ``(owner_id, id)``."""
    table = op.create_table(
        name,
        owner_column(),
        id_column(),
        *items,
        sa.UniqueConstraint("owner_id", "id"),
        schema="portled",
    )
    enable_owner_rls(table)
    return table


def owned_by(
    column: str, parent: str, *, matching: Sequence[str] = ()
) -> sa.ForeignKeyConstraint:
    """``(owner_id, column)`` references ``parent``, so it finds only the owner's row.

    Each ``matching`` column must hold the same value as the parent row's.
    """
    keys = ["owner_id", "id", *matching]
    return sa.ForeignKeyConstraint(
        ["owner_id", column, *matching], [f"portled.{parent}.{key}" for key in keys]
    )


def create_operations() -> None:
    operations = owned_table(
        "operations",
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("current_revision", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("occurred_on", sa.Date, nullable=False),
        sa.CheckConstraint(f"type IN ({OPERATION_TYPES})", name="type"),
        sa.CheckConstraint("status IN ('active', 'voided')", name="status"),
    )
    grant_runtime(
        operations,
        # A replace may change the type and the date: the row follows the revision.
        api=[
            *API_APPENDS,
            UpdateOf("type", "current_revision", "status", "occurred_on"),
        ],
        worker=WORKER_READS,
    )

    operation_revisions = owned_table(
        "operation_revisions",
        sa.Column("operation_id", sa.Uuid, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("document_date", sa.Date),
        sa.Column(
            "recorded_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("owner_id", "operation_id", "revision"),
        # Lets a movement name its revision together with the revision's operation.
        sa.UniqueConstraint("owner_id", "id", "operation_id"),
        owned_by("operation_id", "operations"),
        sa.CheckConstraint("kind IN ('original', 'replace', 'void')", name="kind"),
        sa.CheckConstraint(f"type IN ({OPERATION_TYPES})", name="type"),
    )
    grant_runtime(operation_revisions, api=API_APPENDS, worker=WORKER_READS)
    # Deferred, because an operation is written before its first revision.
    op.create_foreign_key(
        CURRENT_REVISION,
        "operations",
        "operation_revisions",
        ["owner_id", "id", "current_revision"],
        ["owner_id", "operation_id", "revision"],
        source_schema="portled",
        referent_schema="portled",
        deferrable=True,
        initially="DEFERRED",
    )

    movements = owned_table(
        "movements",
        sa.Column("operation_id", sa.Uuid, nullable=False),
        sa.Column("revision_id", sa.Uuid, nullable=False),
        sa.Column("leg_no", sa.Integer, nullable=False),
        sa.Column("holder_kind", sa.Text, nullable=False),
        sa.Column("account_id", sa.Uuid),
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("bucket", sa.Text, nullable=False),
        sa.Column("quantity", QUANTITY, nullable=False),
        sa.Column("effective_on", sa.Date, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("is_current", sa.Boolean, nullable=False),
        sa.Column("lot_status", sa.Text),
        # Lets a lot allocation name its movement together with the movement's asset.
        sa.UniqueConstraint("owner_id", "id", "asset_id"),
        owned_by("revision_id", "operation_revisions", matching=["operation_id"]),
        owned_by("account_id", "accounts"),
        owned_by("asset_id", "assets"),
        sa.CheckConstraint("holder_kind IN ('account', 'transit')", name="holder_kind"),
        # A NULL account_id skips its foreign key, so only a transit leg may have one.
        sa.CheckConstraint(
            "(holder_kind = 'account') = (account_id IS NOT NULL)", name="holder"
        ),
        sa.CheckConstraint(
            "bucket IN ('available', 'blocked', 'in_transit')", name="bucket"
        ),
    )
    op.create_index(
        "ix_movements_owner_id_account_id_asset_id_effective_on",
        "movements",
        ["owner_id", "account_id", "asset_id", "effective_on"],
        postgresql_where=sa.text("is_current"),
        schema="portled",
    )
    grant_runtime(
        movements, api=[*API_APPENDS, UpdateOf("is_current")], worker=WORKER_READS
    )


def create_operation_parts() -> None:
    operation_components = owned_table(
        "operation_components",
        sa.Column("revision_id", sa.Uuid, nullable=False),
        sa.Column("component", sa.Text, nullable=False),
        sa.Column("amount", QUANTITY, nullable=False),
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("account_id", sa.Uuid),
        sa.Column("booked_movement_id", sa.Uuid),
        owned_by("revision_id", "operation_revisions"),
        owned_by("asset_id", "assets"),
        owned_by("account_id", "accounts"),
        owned_by("booked_movement_id", "movements"),
        sa.CheckConstraint(
            "component IN ('gross', 'withholding', 'fee')", name="component"
        ),
    )
    grant_runtime(operation_components, api=API_APPENDS, worker=WORKER_READS)

    operation_links = owned_table(
        "operation_links",
        sa.Column("operation_id", sa.Uuid, nullable=False),
        sa.Column("related_operation_id", sa.Uuid, nullable=False),
        # The related operation's component that the linked fee or tax books, so
        # the component itself is never rewritten.
        sa.Column("component_id", sa.Uuid),
        sa.Column("relation", sa.Text, nullable=False),
        owned_by("operation_id", "operations"),
        owned_by("related_operation_id", "operations"),
        owned_by("component_id", "operation_components"),
    )
    grant_runtime(operation_links, api=API_APPENDS, worker=WORKER_READS)

    operation_sources = owned_table(
        "operation_sources",
        sa.Column("operation_id", sa.Uuid, nullable=False),
        sa.Column("account_id", sa.Uuid, nullable=False),
        sa.Column("source_system", sa.Text, nullable=False),
        sa.Column("external_id", sa.Text, nullable=False),
        sa.UniqueConstraint("owner_id", "account_id", "source_system", "external_id"),
        owned_by("operation_id", "operations"),
        owned_by("account_id", "accounts"),
    )
    grant_runtime(operation_sources, api=API_APPENDS, worker=WORKER_READS)


def create_lots() -> None:
    lots = owned_table(
        "lots",
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("origin_operation_id", sa.Uuid, nullable=False),
        sa.Column("acquired_on", sa.Date, nullable=False),
        sa.Column("original_quantity", QUANTITY, nullable=False),
        sa.Column("cost_amount", QUANTITY),
        sa.Column(
            "cost_currency", sa.String(3), sa.ForeignKey("portled.ref_currencies.code")
        ),
        sa.Column("fee_amount", QUANTITY),
        sa.Column("cost_status", sa.Text, nullable=False),
        sa.UniqueConstraint("owner_id", "id", "asset_id"),
        owned_by("asset_id", "assets"),
        owned_by("origin_operation_id", "operations"),
        sa.CheckConstraint(
            "cost_status IN ('known', 'unknown', 'partial')", name="cost_status"
        ),
    )
    # Later evidence fills in an unknown cost (ADR-0007).
    grant_runtime(
        lots,
        api=[
            *API_APPENDS,
            UpdateOf("cost_amount", "cost_currency", "fee_amount", "cost_status"),
        ],
        worker=WORKER_READS,
    )

    lot_allocations = owned_table(
        "lot_allocations",
        sa.Column("movement_id", sa.Uuid, nullable=False),
        sa.Column("lot_id", sa.Uuid, nullable=False),
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("quantity", QUANTITY, nullable=False),
        sa.Column("basis", sa.Text, nullable=False),
        # The movement and the lot must both be of the allocation's asset.
        owned_by("movement_id", "movements", matching=["asset_id"]),
        owned_by("lot_id", "lots", matching=["asset_id"]),
        sa.CheckConstraint(
            "basis IN ('explicit', 'single_candidate', 'import')", name="basis"
        ),
    )
    grant_runtime(lot_allocations, api=API_APPENDS, worker=WORKER_READS)


def create_balance_snapshots() -> None:
    balance_snapshots = owned_table(
        "balance_snapshots",
        sa.Column("account_id", sa.Uuid, nullable=False),
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("observed_on", sa.Date, nullable=False),
        sa.Column("quantity", QUANTITY, nullable=False),
        sa.Column("available", QUANTITY),
        sa.Column("blocked", QUANTITY),
        sa.Column("restricted", QUANTITY),
        sa.Column("in_transit", QUANTITY),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("document_date", sa.Date),
        sa.Column("supersedes_id", sa.Uuid),
        sa.Column("reason", sa.Text),
        sa.Column(
            "recorded_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        # An observation is superseded at most once, by one of its account and asset.
        sa.UniqueConstraint("owner_id", "supersedes_id"),
        sa.UniqueConstraint("owner_id", "id", "account_id", "asset_id"),
        owned_by("account_id", "accounts"),
        owned_by("asset_id", "assets"),
        owned_by(
            "supersedes_id", "balance_snapshots", matching=["account_id", "asset_id"]
        ),
        sa.CheckConstraint("purpose IN ('opening', 'statement')", name="purpose"),
    )
    grant_runtime(balance_snapshots, api=API_APPENDS, worker=WORKER_READS)


def create_quotes() -> None:
    quotes = owned_table(
        "quotes",
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column(
            "quote_currency",
            sa.String(3),
            sa.ForeignKey("portled.ref_currencies.code"),
            nullable=False,
        ),
        sa.Column("quoted_on", sa.Date, nullable=False),
        sa.Column("price", QUANTITY, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column(
            "recorded_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        owned_by("asset_id", "assets"),
    )
    grant_runtime(quotes, api=API_APPENDS, worker=WORKER_READS)


def create_idempotency_keys() -> None:
    """Keyed by owner first, so two owners never share a key (ADR-0013)."""
    idempotency_keys = op.create_table(
        "idempotency_keys",
        owner_column(),
        sa.Column("id", sa.Uuid, nullable=False, server_default=sa.text("uuidv7()")),
        sa.Column("method", sa.Text, nullable=False),
        sa.Column("resource", sa.Text, nullable=False),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("fingerprint", sa.LargeBinary, nullable=False),
        # Written later in the same transaction, once the command has run.
        sa.Column("status_code", sa.Integer),
        sa.Column("response", JSONB),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("owner_id", "method", "resource", "key"),
        sa.UniqueConstraint("owner_id", "id"),
        sa.CheckConstraint(
            "(status_code IS NULL) = (response IS NULL)", name="response"
        ),
        schema="portled",
    )
    enable_owner_rls(idempotency_keys)
    grant_runtime(idempotency_keys, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def downgrade() -> None:
    op.drop_constraint(CURRENT_REVISION, "operations", schema="portled")
    for table in (
        "idempotency_keys",
        "quotes",
        "balance_snapshots",
        "lot_allocations",
        "lots",
        "operation_sources",
        "operation_links",
        "operation_components",
        "movements",
        "operation_revisions",
        "operations",
    ):
        op.drop_table(table, schema="portled")
