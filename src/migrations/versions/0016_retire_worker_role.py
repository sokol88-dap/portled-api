"""Retire portled_worker: revoke every privilege that revisions 0001 to 0015 gave it.

The role itself stays, so a clean database still replays those revisions. The
bootstrap takes its login and its CONNECT (ADR-0019).

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-16 09:42:54.312157
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The reference, catalog and ledger tables it could read, for matching.
WORKER_READS = ", ".join(
    f"portled.{table}"
    for table in (
        "ref_currencies",
        "ref_countries",
        "institutions",
        "accounts",
        "account_currencies",
        "assets",
        "asset_identifiers",
        "deposit_terms",
        "deposit_expected_payments",
        "operations",
        "operation_revisions",
        "movements",
        "operation_components",
        "operation_links",
        "operation_sources",
        "lots",
        "lot_allocations",
        "balance_snapshots",
        "quotes",
    )
)


def upgrade() -> None:
    op.execute(f"REVOKE SELECT ON {WORKER_READS} FROM portled_worker")
    op.execute("REVOKE USAGE ON SCHEMA portled FROM portled_worker")


def downgrade() -> None:
    # GRANT changes each table's pg_class row without locking the table. A vacuum
    # holding one would wait for this transaction to update that row, and deadlock
    # with a later downgrade that needs the table, as dropping quotes needs
    # ref_currencies.
    op.execute(f"LOCK TABLE {WORKER_READS} IN SHARE UPDATE EXCLUSIVE MODE")
    op.execute("GRANT USAGE ON SCHEMA portled TO portled_worker")
    op.execute(f"GRANT SELECT ON {WORKER_READS} TO portled_worker")
