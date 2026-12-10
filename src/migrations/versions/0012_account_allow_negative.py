"""Accounts whose fiat may go below zero.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The default stays, so an API of the previous version can still open accounts.
    op.add_column(
        "accounts",
        sa.Column(
            "allow_negative", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        schema="portled",
    )


def downgrade() -> None:
    op.drop_column("accounts", "allow_negative", schema="portled")
