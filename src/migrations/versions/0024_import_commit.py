"""The import commit: which import each record came from, what a commit did, and the
indexes a record's parts are read by (docs/data-model.md#ledger,
docs/import-pipeline.md#commit).

Every record written before this revision is its owner's own. The defaults say so,
so an API of the previous version can still write. The runtime role's grants on
these tables cover the new columns.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-23 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MANUAL = "manual"
SOURCE_KINDS = "source_kind IN ('manual', 'import')"
# The ledger's records, which name the import they came from.
FROM_AN_IMPORT = ("operation_revisions", "balance_snapshots")
# An operation's legs, external IDs and evidence, and a balance snapshot's evidence,
# are read by the record they belong to.
LOOKUPS = (
    ("movements", "operation_id"),
    ("operation_sources", "operation_id"),
    ("evidence_links", "operation_id"),
    ("evidence_links", "balance_snapshot_id"),
)
COMMITTED = (
    "(committed_at IS NULL) = (commit_result IS NULL)"
    " AND (committed_at IS NULL OR stage = 'committed')"
)


def source_column(name: str) -> sa.Column[str]:
    return sa.Column(name, sa.Text, nullable=False, server_default=MANUAL)


def upgrade() -> None:
    for table in FROM_AN_IMPORT:
        add_import_source(table)
    op.add_column("deposit_terms", source_column("source_kind"), schema="portled")
    op.create_check_constraint(
        "source_kind", "deposit_terms", SOURCE_KINDS, schema="portled"
    )
    # The import's ID, or "manual".
    op.add_column(
        "deposit_expected_payments", source_column("source"), schema="portled"
    )
    op.add_column(
        "import_jobs",
        sa.Column("committed_at", sa.TIMESTAMP(timezone=True)),
        schema="portled",
    )
    op.add_column("import_jobs", sa.Column("commit_result", JSONB), schema="portled")
    op.create_check_constraint("committed", "import_jobs", COMMITTED, schema="portled")
    for table, column in LOOKUPS:
        op.create_index(
            f"ix_{table}_owner_id_{column}",
            table,
            ["owner_id", column],
            schema="portled",
        )


def add_import_source(table: str) -> None:
    op.add_column(table, source_column("source_kind"), schema="portled")
    op.add_column(table, sa.Column("import_job_id", sa.Uuid), schema="portled")
    op.create_check_constraint("source_kind", table, SOURCE_KINDS, schema="portled")
    op.create_check_constraint(
        "import_job",
        table,
        "(source_kind = 'import') = (import_job_id IS NOT NULL)",
        schema="portled",
    )
    op.create_foreign_key(
        None,
        table,
        "import_jobs",
        ["owner_id", "import_job_id"],
        ["owner_id", "id"],
        source_schema="portled",
        referent_schema="portled",
    )


def downgrade() -> None:
    for table, column in LOOKUPS:
        op.drop_index(f"ix_{table}_owner_id_{column}", table, schema="portled")
    # Dropping a column drops the constraints that name it.
    for column in ("commit_result", "committed_at"):
        op.drop_column("import_jobs", column, schema="portled")
    op.drop_column("deposit_expected_payments", "source", schema="portled")
    op.drop_column("deposit_terms", "source_kind", schema="portled")
    for table in FROM_AN_IMPORT:
        op.drop_column(table, "import_job_id", schema="portled")
        op.drop_column(table, "source_kind", schema="portled")
