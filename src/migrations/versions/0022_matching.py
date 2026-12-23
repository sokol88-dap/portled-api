"""Ledger matching: each draft item's candidates and proposal, and the links from
evidence to the records committed with it (docs/data-model.md#imports,
docs/import-pipeline.md#ledger-matching).

Items written before this revision were never matched, and get no candidate and no
proposal. Every completion writes its items' candidates itself: no default stands
for a search that found nothing.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-22 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import UpdateOf, grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What a link points at, and the column and table that hold it.
TARGETS = (
    ("operation", "operation_id", "operations"),
    ("balance_snapshot", "balance_snapshot_id", "balance_snapshots"),
    ("deposit_terms", "deposit_terms_id", "deposit_terms"),
)


def upgrade() -> None:
    add_matching_columns()
    create_evidence_links()
    # A re-upload is matched by the evidence of its stored file.
    op.create_index(
        "ix_evidence_refs_owner_id_file_id",
        "evidence_refs",
        ["owner_id", "file_id"],
        schema="portled",
    )


def add_matching_columns() -> None:
    op.add_column(
        "draft_items",
        sa.Column(
            "candidates", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        schema="portled",
    )
    op.alter_column("draft_items", "candidates", server_default=None, schema="portled")
    op.add_column(
        "draft_items", sa.Column("proposed_decision", JSONB), schema="portled"
    )
    op.create_check_constraint(
        "candidates",
        "draft_items",
        "jsonb_typeof(candidates) = 'array'",
        schema="portled",
    )
    op.create_check_constraint(
        "proposed_decision",
        "draft_items",
        "jsonb_typeof(proposed_decision) = 'object'",
        schema="portled",
    )
    columns = ("candidates", "proposed_decision")
    draft_items = sa.Table(
        "draft_items",
        sa.MetaData(),
        *(sa.Column(name, JSONB) for name in columns),
        schema="portled",
    )
    grant_runtime(draft_items, api=[UpdateOf(*columns)], worker=[])


def create_evidence_links() -> None:
    names = ", ".join(f"'{kind}'" for kind, _, _ in TARGETS)
    evidence_links = op.create_table(
        "evidence_links",
        owner_column(),
        id_column(),
        sa.Column("evidence_ref_id", sa.Uuid, nullable=False),
        sa.Column("target_kind", sa.Text, nullable=False),
        *(sa.Column(column, sa.Uuid) for _, column, _ in TARGETS),
        sa.UniqueConstraint("owner_id", "id"),
        # One link per evidence and target, found by its evidence.
        sa.UniqueConstraint(
            "owner_id",
            "evidence_ref_id",
            *(column for _, column, _ in TARGETS),
            name="uq_evidence_links_target",
            postgresql_nulls_not_distinct=True,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "evidence_ref_id"],
            ["portled.evidence_refs.owner_id", "portled.evidence_refs.id"],
        ),
        *(
            sa.ForeignKeyConstraint(
                ["owner_id", column],
                [f"portled.{table}.owner_id", f"portled.{table}.id"],
            )
            for _, column, table in TARGETS
        ),
        sa.CheckConstraint(f"target_kind IN ({names})", name="target_kind"),
        # The column of its kind holds the target, and no other one.
        *(
            sa.CheckConstraint(
                f"(target_kind = '{kind}') = ({column} IS NOT NULL)", name=column
            )
            for kind, column, _ in TARGETS
        ),
        schema="portled",
    )
    enable_owner_rls(evidence_links)
    grant_runtime(evidence_links, api=["SELECT", "INSERT"], worker=[])


def downgrade() -> None:
    op.drop_index(
        "ix_evidence_refs_owner_id_file_id", "evidence_refs", schema="portled"
    )
    op.drop_table("evidence_links", schema="portled")
    # Dropping a column drops its CHECK and its grant.
    op.drop_column("draft_items", "proposed_decision", schema="portled")
    op.drop_column("draft_items", "candidates", schema="portled")
