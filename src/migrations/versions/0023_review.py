"""Review: the import's revision, and the owner's edits and decision on each draft
item (docs/data-model.md#imports, docs/import-pipeline.md#review).

An import written before this revision is at revision 1, and its items have no edits
and no decision, as a new one starts.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-23 09:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from src.migrations.helpers.grants import UpdateOf, grant_runtime

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What a decision holds, and the columns set only with one of its kinds. Compared
# with IS NOT DISTINCT FROM, because an item without a decision has none of them.
CHECKS = {
    "edits": "jsonb_typeof(edits) = 'object'",
    "status": "status IN ('pending', 'decided')",
    "decision": "decision IN ('create', 'link', 'skip')",
    "decided": (
        "(status = 'decided') = (decision IS NOT NULL)"
        " AND (decision IS NULL) = (decided_revision IS NULL)"
    ),
    "decision_target_id": (
        "(decision IS NOT DISTINCT FROM 'link') = (decision_target_id IS NOT NULL)"
    ),
    "decision_reason": (
        "(decision IS NOT DISTINCT FROM 'skip') = (decision_reason IS NOT NULL)"
    ),
    "decision_with_item_id": (
        "decision_with_item_id IS NULL"
        " OR (decision IS NOT NULL AND decision_with_item_id <> id)"
    ),
    "adopt_as_opening": (
        "NOT adopt_as_opening OR decision IS NOT DISTINCT FROM 'create'"
    ),
}


def review_columns() -> list[sa.Column[object]]:
    """The columns of ``draft_items`` that only review writes."""
    return [
        sa.Column("edits", JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("decision", sa.Text),
        # A record of the kind the item states, so no one foreign key can hold it.
        sa.Column("decision_target_id", sa.Uuid),
        sa.Column("decision_with_item_id", sa.Uuid),
        sa.Column("decision_reason", sa.Text),
        sa.Column("decided_revision", sa.Integer),
        sa.Column(
            "adopt_as_opening", sa.Boolean, nullable=False, server_default=sa.false()
        ),
    ]


def upgrade() -> None:
    op.add_column(
        "import_jobs",
        sa.Column("revision", sa.Integer, nullable=False, server_default="1"),
        schema="portled",
    )
    op.create_check_constraint(
        "revision", "import_jobs", "revision > 0", schema="portled"
    )
    for column in review_columns():
        op.add_column("draft_items", column, schema="portled")
    for name, condition in CHECKS.items():
        op.create_check_constraint(name, "draft_items", condition, schema="portled")
    op.create_foreign_key(
        None,
        "draft_items",
        "draft_items",
        ["owner_id", "decision_with_item_id"],
        ["owner_id", "id"],
        source_schema="portled",
        referent_schema="portled",
    )
    # An item is in one pair at most. Checked at commit: one change moves a leg
    # from a pair to another.
    op.create_unique_constraint(
        None,
        "draft_items",
        ["owner_id", "decision_with_item_id"],
        schema="portled",
        deferrable=True,
        initially="DEFERRED",
    )
    grant_review_columns()


def grant_review_columns() -> None:
    draft_items = sa.Table(
        "draft_items",
        sa.MetaData(),
        # A change re-runs the item's checks.
        sa.Column("issues", JSONB),
        *review_columns(),
        schema="portled",
    )
    account_refs = sa.Table(
        "import_account_refs",
        sa.MetaData(),
        sa.Column("mapped_account_id", sa.Uuid),
        schema="portled",
    )
    for table in (draft_items, account_refs):
        grant_runtime(table, api=[UpdateOf(*table.columns.keys())], worker=[])


def downgrade() -> None:
    op.execute(
        "REVOKE UPDATE (mapped_account_id) ON portled.import_account_refs"
        " FROM portled_api"
    )
    op.execute("REVOKE UPDATE (issues) ON portled.draft_items FROM portled_api")
    # Dropping a column drops its grant, and the constraints that name it.
    for column in reversed(review_columns()):
        op.drop_column("draft_items", column.name, schema="portled")
    op.drop_column("import_jobs", "revision", schema="portled")
