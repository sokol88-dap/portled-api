"""Institutions, accounts and their currencies, each isolated by owner
(docs/data-model.md#catalog).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04 15:00:00.000000
"""

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.grants import Privilege, grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The worker reads the catalog to match statements to accounts and assets
# (docs/data-model.md#roles-bootstrap-and-grants).
API_PRIVILEGES: Sequence[Privilege] = ("SELECT", "INSERT", "UPDATE")
WORKER_PRIVILEGES: Sequence[Privilege] = ("SELECT",)


def owner_column() -> sa.Column[UUID]:
    return sa.Column(
        "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), nullable=False
    )


def id_column() -> sa.Column[UUID]:
    return sa.Column(
        "id", sa.Uuid, primary_key=True, server_default=sa.text("uuidv7()")
    )


def upgrade() -> None:
    # UNIQUE (owner_id, id) is what the composite foreign keys refer to, so a row
    # can refer only to a row of its own owner (docs/data-model.md#conventions).
    institutions = op.create_table(
        "institutions",
        owner_column(),
        id_column(),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column(
            "country_code",
            sa.String(2),
            sa.ForeignKey("portled.ref_countries.code"),
            nullable=False,
        ),
        sa.UniqueConstraint("owner_id", "id"),
        sa.CheckConstraint(
            "type IN ('bank', 'broker', 'exchange', 'pension_provider', 'other')",
            name="type",
        ),
        schema="portled",
    )
    enable_owner_rls(institutions)
    grant_runtime(institutions, api=API_PRIVILEGES, worker=WORKER_PRIVILEGES)

    # institution_id is NULL for a self-custody wallet, or for a pension account
    # whose provider is unknown. The foreign key then checks nothing.
    accounts = op.create_table(
        "accounts",
        owner_column(),
        id_column(),
        sa.Column("institution_id", sa.Uuid),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("tracking_mode", sa.Text, nullable=False),
        sa.Column(
            "custody_country", sa.String(2), sa.ForeignKey("portled.ref_countries.code")
        ),
        sa.Column("opened_on", sa.Date),
        sa.Column("closed_on", sa.Date),
        sa.UniqueConstraint("owner_id", "id"),
        sa.ForeignKeyConstraint(
            ["owner_id", "institution_id"],
            ["portled.institutions.owner_id", "portled.institutions.id"],
        ),
        sa.CheckConstraint(
            "kind IN ('bank', 'term_deposit', 'wallet', 'exchange', 'brokerage',"
            " 'pension')",
            name="kind",
        ),
        sa.CheckConstraint(
            "tracking_mode IN ('ledger', 'snapshot')", name="tracking_mode"
        ),
        schema="portled",
    )
    enable_owner_rls(accounts)
    grant_runtime(accounts, api=API_PRIVILEGES, worker=WORKER_PRIVILEGES)

    account_currencies = op.create_table(
        "account_currencies",
        owner_column(),
        sa.Column("account_id", sa.Uuid, nullable=False),
        sa.Column(
            "currency_code",
            sa.String(3),
            sa.ForeignKey("portled.ref_currencies.code"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("owner_id", "account_id", "currency_code"),
        sa.ForeignKeyConstraint(
            ["owner_id", "account_id"],
            ["portled.accounts.owner_id", "portled.accounts.id"],
        ),
        schema="portled",
    )
    enable_owner_rls(account_currencies)
    grant_runtime(account_currencies, api=API_PRIVILEGES, worker=WORKER_PRIVILEGES)


def downgrade() -> None:
    op.drop_table("account_currencies", schema="portled")
    op.drop_table("accounts", schema="portled")
    op.drop_table("institutions", schema="portled")
