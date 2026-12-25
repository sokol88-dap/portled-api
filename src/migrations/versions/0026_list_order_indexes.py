"""The indexes that the lists of operations and imports are read by, in either order,
and the one that finds the components of a page's legs (docs/api.md#pagination).

PostgreSQL reads an index in both directions, so one per list serves both orders.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-25 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0026"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = {
    "operations": ["owner_id", "occurred_on", "id"],
    "import_jobs": ["owner_id", "queued_at", "id"],
    "operation_components": ["owner_id", "booked_movement_id"],
}


def upgrade() -> None:
    for table, columns in INDEXES.items():
        op.create_index(index_name(table), table, columns, schema="portled")


def downgrade() -> None:
    for table in INDEXES:
        op.drop_index(index_name(table), table, schema="portled")


def index_name(table: str) -> str:
    return f"ix_{table}_{'_'.join(INDEXES[table])}"
