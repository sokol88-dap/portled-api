"""Each link of a separately booked charge belongs to the revision that wrote it,
and says how the charge relates.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-14 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Through the revision's own key, so a link can't name another operation's revision.
# The naming convention's name, as SQLAlchemy shortens it to fit PostgreSQL.
REVISION_KEY = "fk_operation_links_owner_id_revision_id_operation_id_op_ba59"
RELATIONS = "relation IN ('booked_separately')"
# The backfill reads these, so none may hide its rows from it.
UNFORCED = ("operation_links", "operations", "operation_revisions")


def upgrade() -> None:
    op.add_column(
        "operation_links", sa.Column("revision_id", sa.Uuid), schema="portled"
    )
    link_kept_rows_to_their_current_revision()
    op.alter_column("operation_links", "revision_id", nullable=False, schema="portled")
    op.create_foreign_key(
        REVISION_KEY,
        "operation_links",
        "operation_revisions",
        ["owner_id", "revision_id", "operation_id"],
        ["owner_id", "id", "operation_id"],
        source_schema="portled",
        referent_schema="portled",
    )
    op.create_check_constraint(
        "relation", "operation_links", RELATIONS, schema="portled"
    )


def link_kept_rows_to_their_current_revision() -> None:
    """No earlier version writes links, but a link written on this revision survives
    its downgrade without its revision: it gets its operation's current one. Runs
    with the row policies unforced inside the transaction, as revision 0013 did."""
    for table in UNFORCED:
        op.execute(f"ALTER TABLE portled.{table} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE portled.operation_links AS link SET revision_id = revision.id"
        " FROM portled.operations AS operation"
        " JOIN portled.operation_revisions AS revision"
        " ON revision.owner_id = operation.owner_id"
        " AND revision.operation_id = operation.id"
        " AND revision.revision = operation.current_revision"
        " WHERE operation.owner_id = link.owner_id"
        " AND operation.id = link.operation_id"
        " AND link.revision_id IS NULL"
    )
    for table in UNFORCED:
        op.execute(f"ALTER TABLE portled.{table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_constraint(
        "ck_operation_links_relation", "operation_links", schema="portled"
    )
    op.drop_constraint(REVISION_KEY, "operation_links", schema="portled")
    op.drop_column("operation_links", "revision_id", schema="portled")
