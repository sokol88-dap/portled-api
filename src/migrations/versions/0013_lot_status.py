"""Legs that took non-fiat units out of an account before lots existed, marked
unresolved; the lot status checked; and lot allocations indexed.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNFORCED = ("movements", "assets", "lot_allocations")
# A leg's lots are read by its movement, and a lot's portions by the lot.
ALLOCATION_INDEXES = {
    "ix_lot_allocations_owner_id_movement_id": ["owner_id", "movement_id"],
    "ix_lot_allocations_owner_id_lot_id": ["owner_id", "lot_id"],
}


def upgrade() -> None:
    mark_draws_before_lots()
    op.create_check_constraint(
        "lot_status", "movements", "lot_status = 'unresolved'", schema="portled"
    )
    for name, columns in ALLOCATION_INDEXES.items():
        op.create_index(name, "lot_allocations", columns, schema="portled")


def mark_draws_before_lots() -> None:
    """Mark the legs that drew non-fiat units before any lot could be opened.

    No lot accounts for those units, so the posting handler would have marked each
    leg that took them out of an account, and a transfer's legs that carried them
    on, ``unresolved`` (docs/accounting.md#lots-and-cost-lineage). A move between
    buckets takes nothing out. Runs with the row policies unforced inside the
    transaction, as revision 0009 did.
    """
    for table in UNFORCED:
        op.execute(f"ALTER TABLE portled.{table} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE portled.movements AS leg SET lot_status = 'unresolved'"
        "  FROM portled.assets AS asset"
        " WHERE asset.owner_id = leg.owner_id AND asset.id = leg.asset_id"
        "   AND asset.asset_class <> 'fiat'"
        "   AND leg.lot_status IS NULL"
        "   AND (leg.role IN ('transit_in', 'transit_out', 'transfer_in')"
        "        OR (leg.account_id IS NOT NULL AND leg.quantity < 0"
        "            AND leg.role NOT IN ('restrict', 'release')))"
        "   AND NOT EXISTS (SELECT FROM portled.lot_allocations AS allocation"
        "                    WHERE allocation.owner_id = leg.owner_id"
        "                      AND allocation.movement_id = leg.id)"
    )
    for table in UNFORCED:
        op.execute(f"ALTER TABLE portled.{table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for name in ALLOCATION_INDEXES:
        op.drop_index(name, "lot_allocations", schema="portled")
    # The marks stay: the code of revision 0012 never reads lot_status.
    op.drop_constraint("ck_movements_lot_status", "movements", schema="portled")
