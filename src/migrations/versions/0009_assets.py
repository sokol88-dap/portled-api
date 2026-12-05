"""Assets and their identifiers, each isolated by owner
(docs/data-model.md#catalog). Each owner gets the fiat asset of every currency
its accounts already hold (docs/operations.md#upgrading-to-assets).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05 11:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A fiat asset is the owner's asset of one ISO 4217 currency. Securities and
    # cryptoassets are named by their owner and found by their identifiers.
    assets = op.create_table(
        "assets",
        owner_column(),
        id_column(),
        sa.Column("asset_class", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column(
            "fiat_code", sa.String(3), sa.ForeignKey("portled.ref_currencies.code")
        ),
        sa.UniqueConstraint("owner_id", "id"),
        sa.CheckConstraint(
            "asset_class IN ('fiat', 'security', 'crypto')", name="asset_class"
        ),
        sa.CheckConstraint(
            "(asset_class = 'fiat') = (fiat_code IS NOT NULL)", name="fiat_code"
        ),
        schema="portled",
    )
    # One fiat asset per currency for each owner. Two requests that create the
    # same one at once meet here, and one of them finds the other's.
    op.create_index(
        "ix_assets_owner_id_fiat_code",
        "assets",
        ["owner_id", "fiat_code"],
        unique=True,
        postgresql_where=sa.text("fiat_code IS NOT NULL"),
        schema="portled",
    )
    add_fiat_assets_of_existing_accounts()
    enable_owner_rls(assets)
    grant_runtime(assets, api=["SELECT", "INSERT", "UPDATE"], worker=["SELECT"])

    # A ticker is qualified by its exchange and a token contract by its network.
    # An ISIN stands alone. Values are stored in canonical form
    # (catalog/core/identifiers.py), so the unique constraint compares them as
    # the API does. NULLS NOT DISTINCT makes an ISIN, whose exchange and network
    # are NULL, unique too.
    asset_identifiers = op.create_table(
        "asset_identifiers",
        owner_column(),
        id_column(),
        sa.Column("asset_id", sa.Uuid, nullable=False),
        sa.Column("scheme", sa.Text, nullable=False),
        sa.Column("value_normalized", sa.Text, nullable=False),
        sa.Column("exchange", sa.Text),
        sa.Column("network", sa.Text),
        sa.UniqueConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id",
            "scheme",
            "value_normalized",
            "exchange",
            "network",
            postgresql_nulls_not_distinct=True,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "asset_id"], ["portled.assets.owner_id", "portled.assets.id"]
        ),
        sa.CheckConstraint("scheme IN ('isin', 'ticker', 'contract')", name="scheme"),
        sa.CheckConstraint(
            "(scheme = 'ticker') = (exchange IS NOT NULL)"
            " AND (scheme = 'contract') = (network IS NOT NULL)",
            name="qualifier",
        ),
        schema="portled",
    )
    op.create_index(
        "ix_asset_identifiers_owner_id_asset_id",
        "asset_identifiers",
        ["owner_id", "asset_id"],
        schema="portled",
    )
    enable_owner_rls(asset_identifiers)
    # A change replaces an asset's identifiers, so the API deletes the old ones.
    # UPDATE serves only the no-op update that reports a conflict
    # (catalog/repository.py::insert_identifiers).
    grant_runtime(
        asset_identifiers,
        api=["SELECT", "INSERT", "UPDATE", "DELETE"],
        worker=["SELECT"],
    )


def add_fiat_assets_of_existing_accounts() -> None:
    """Revision 0007 let an account hold currencies before there were assets. Each
    owner gets the fiat asset of each currency its accounts hold, as opening such
    an account now gives it, with the currency's ISO name.

    It runs before ``assets`` has its row policy. A forced row policy hides every
    row of ``account_currencies`` from a transaction without an owner, the
    migrator's too. Unforced, it lets the table's owner through. The ALTER locks
    the table until the transaction ends, so no one else sees it unforced, and an
    error undoes it with the rest of the transaction.
    """
    op.execute("ALTER TABLE portled.account_currencies NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "INSERT INTO portled.assets (owner_id, asset_class, name, fiat_code)"
        " SELECT held.owner_id, 'fiat', currency.name, currency.code"
        "   FROM (SELECT DISTINCT owner_id, currency_code"
        "           FROM portled.account_currencies) AS held"
        "   JOIN portled.ref_currencies AS currency"
        "     ON currency.code = held.currency_code"
    )
    op.execute("ALTER TABLE portled.account_currencies FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("asset_identifiers", schema="portled")
    op.drop_table("assets", schema="portled")
