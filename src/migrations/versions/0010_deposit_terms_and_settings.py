"""Deposit terms and their expected payments, each isolated by owner, and the
owner's consent to cloud processing (docs/data-model.md#catalog).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The defaults stay. They give each existing owner its settings, and an API of
    # the previous version, which writes neither column, can still provision a
    # user until it is replaced. No owner has agreed to cloud processing until
    # they turn it on.
    op.add_column(
        "owner_settings",
        sa.Column(
            "allow_cloud_processing",
            sa.Boolean,
            nullable=False,
            server_default=sa.false(),
        ),
        schema="portled",
    )
    op.add_column(
        "owner_settings",
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        schema="portled",
    )

    # One version per date it takes effect. The unique constraint starts with the
    # owner and the account, so it also finds an account's versions.
    deposit_terms = op.create_table(
        "deposit_terms",
        owner_column(),
        id_column(),
        sa.Column("account_id", sa.Uuid, nullable=False),
        sa.Column("effective_on", sa.Date, nullable=False),
        sa.Column("maturity_on", sa.Date),
        sa.Column("rate", sa.Numeric(12, 8), nullable=False),
        sa.Column("rate_unit", sa.Text, nullable=False),
        sa.Column("compounding", sa.Text),
        sa.Column("top_ups", sa.Boolean),
        sa.Column("renewal", sa.Text),
        sa.Column("early_withdrawal", sa.Text),
        sa.Column("notes", sa.Text),
        sa.UniqueConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "account_id", "effective_on"),
        sa.ForeignKeyConstraint(
            ["owner_id", "account_id"],
            ["portled.accounts.owner_id", "portled.accounts.id"],
        ),
        sa.CheckConstraint("rate_unit IN ('percent_per_year')", name="rate_unit"),
        sa.CheckConstraint(
            "compounding IN ('none', 'daily', 'monthly', 'quarterly', 'annually')",
            name="compounding",
        ),
        sa.CheckConstraint("renewal IN ('none', 'automatic')", name="renewal"),
        sa.CheckConstraint(
            "early_withdrawal IN ('allowed', 'with_penalty', 'not_allowed')",
            name="early_withdrawal",
        ),
        schema="portled",
    )
    enable_owner_rls(deposit_terms)
    # Terms sent again for a date replace that version in place
    # (catalog/repository.py::put_deposit_terms).
    grant_runtime(deposit_terms, api=["SELECT", "INSERT", "UPDATE"], worker=["SELECT"])

    deposit_expected_payments = op.create_table(
        "deposit_expected_payments",
        owner_column(),
        id_column(),
        sa.Column("terms_id", sa.Uuid, nullable=False),
        sa.Column("due_on", sa.Date, nullable=False),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),
        sa.Column(
            "currency_code",
            sa.String(3),
            sa.ForeignKey("portled.ref_currencies.code"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text, nullable=False),
        sa.UniqueConstraint("owner_id", "id"),
        sa.ForeignKeyConstraint(
            ["owner_id", "terms_id"],
            ["portled.deposit_terms.owner_id", "portled.deposit_terms.id"],
        ),
        sa.CheckConstraint("kind IN ('interest', 'principal')", name="kind"),
        schema="portled",
    )
    op.create_index(
        "ix_deposit_expected_payments_owner_id_terms_id",
        "deposit_expected_payments",
        ["owner_id", "terms_id"],
        schema="portled",
    )
    enable_owner_rls(deposit_expected_payments)
    # A replaced version's payments are deleted and the new ones inserted. A
    # payment is never updated.
    grant_runtime(
        deposit_expected_payments,
        api=["SELECT", "INSERT", "DELETE"],
        worker=["SELECT"],
    )


def downgrade() -> None:
    op.drop_table("deposit_expected_payments", schema="portled")
    op.drop_table("deposit_terms", schema="portled")
    op.drop_column("owner_settings", "updated_at", schema="portled")
    op.drop_column("owner_settings", "allow_cloud_processing", schema="portled")
