"""Where each balance snapshot's figure comes from, and its account and asset
indexed.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-12 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What a row has when its source was never kept, or was dropped by a downgrade.
UNKNOWN_SOURCE = "unknown"
# Every posting reads its holdings' openings by account and asset.
HOLDING_INDEX = "ix_balance_snapshots_owner_id_account_id_asset_id"


def upgrade() -> None:
    op.add_column("balance_snapshots", sa.Column("source", sa.Text), schema="portled")
    give_kept_rows_an_unknown_source()
    op.alter_column("balance_snapshots", "source", nullable=False, schema="portled")
    op.create_index(
        HOLDING_INDEX,
        "balance_snapshots",
        ["owner_id", "account_id", "asset_id"],
        schema="portled",
    )


def give_kept_rows_an_unknown_source() -> None:
    """No earlier version writes snapshots, but a row recorded on this revision
    survives its downgrade without its source. Runs with the row policy unforced
    inside the transaction, as revision 0013 did."""
    op.execute("ALTER TABLE portled.balance_snapshots NO FORCE ROW LEVEL SECURITY")
    op.execute(
        sa.text(
            "UPDATE portled.balance_snapshots SET source = :unknown"
            " WHERE source IS NULL"
        ).bindparams(unknown=UNKNOWN_SOURCE)
    )
    op.execute("ALTER TABLE portled.balance_snapshots FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_index(HOLDING_INDEX, "balance_snapshots", schema="portled")
    op.drop_column("balance_snapshots", "source", schema="portled")
