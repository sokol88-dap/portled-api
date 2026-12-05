"""Account rules that revision 0007 left out: an account at an institution names
it, an account closes no earlier than it opened, and each currency of an account
is a private row with an ID of its own (docs/data-model.md#catalog).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-05 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Only a self-custody wallet, or a pension account whose provider is unknown,
    # has no institution.
    op.create_check_constraint(
        "institution",
        "accounts",
        "institution_id IS NOT NULL OR kind IN ('wallet', 'pension')",
        schema="portled",
    )
    # NULL, for a date that isn't known, satisfies it.
    op.create_check_constraint(
        "closed_on", "accounts", "closed_on >= opened_on", schema="portled"
    )

    # Every private table has its own id and UNIQUE (owner_id, id)
    # (docs/data-model.md#conventions). Each existing row gets an id from the
    # default.
    op.drop_constraint("pk_account_currencies", "account_currencies", schema="portled")
    op.add_column(
        "account_currencies",
        sa.Column("id", sa.Uuid, server_default=sa.text("uuidv7()"), nullable=False),
        schema="portled",
    )
    op.create_primary_key(
        "pk_account_currencies", "account_currencies", ["id"], schema="portled"
    )
    op.create_unique_constraint(
        None, "account_currencies", ["owner_id", "id"], schema="portled"
    )
    op.create_unique_constraint(
        None,
        "account_currencies",
        ["owner_id", "account_id", "currency_code"],
        schema="portled",
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_account_currencies_owner_id_account_id_currency_code",
        "account_currencies",
        schema="portled",
    )
    op.drop_constraint(
        "uq_account_currencies_owner_id_id", "account_currencies", schema="portled"
    )
    op.drop_constraint("pk_account_currencies", "account_currencies", schema="portled")
    op.drop_column("account_currencies", "id", schema="portled")
    op.create_primary_key(
        "pk_account_currencies",
        "account_currencies",
        ["owner_id", "account_id", "currency_code"],
        schema="portled",
    )
    op.drop_constraint("ck_accounts_closed_on", "accounts", schema="portled")
    op.drop_constraint("ck_accounts_institution", "accounts", schema="portled")
