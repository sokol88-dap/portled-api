"""Re-extraction: the items a later extraction no longer has, and the revision since
which an item has changed (docs/data-model.md#imports,
docs/import-pipeline.md#re-extraction).

A withdrawn item keeps the decision it had, so the owner can still read it. No item
written before this revision was extracted again. The runtime role's grants on
``draft_items`` cover the new column: it is only ever inserted.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-23 22:00:00.000000
"""

from collections.abc import Mapping, Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKS = {
    "status": "status IN ('pending', 'decided', 'withdrawn')",
    "decided": (
        "(status = 'withdrawn' OR (status = 'decided') = (decision IS NOT NULL))"
        " AND (decision IS NULL) = (decided_revision IS NULL)"
    ),
}
# As revision 0023 wrote them.
EARLIER_CHECKS = {
    "status": "status IN ('pending', 'decided')",
    "decided": (
        "(status = 'decided') = (decision IS NOT NULL)"
        " AND (decision IS NULL) = (decided_revision IS NULL)"
    ),
}


def upgrade() -> None:
    op.add_column(
        "draft_items", sa.Column("changed_since_revision", sa.Integer), schema="portled"
    )
    replace_checks(CHECKS)


def replace_checks(checks: Mapping[str, str]) -> None:
    for name, condition in checks.items():
        op.drop_constraint(
            op.f(f"ck_draft_items_{name}"), "draft_items", schema="portled"
        )
        op.create_check_constraint(name, "draft_items", condition, schema="portled")


def downgrade() -> None:
    # The migrator owns the table, but sees every owner's rows only without FORCE.
    op.execute("ALTER TABLE portled.draft_items NO FORCE ROW LEVEL SECURITY")
    # Its import has a later attempt, so the item is in no draft anyone reads.
    op.execute(
        "UPDATE portled.draft_items SET status ="
        " CASE WHEN decision IS NULL THEN 'pending' ELSE 'decided' END"
        " WHERE status = 'withdrawn'"
    )
    op.execute("ALTER TABLE portled.draft_items FORCE ROW LEVEL SECURITY")
    replace_checks(EARLIER_CHECKS)
    op.drop_column("draft_items", "changed_since_revision", schema="portled")
