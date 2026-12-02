"""Users and owner settings, each isolated by owner.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02 14:52:28.420108
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # No server default for id: a user is created in its own owner context, so
    # the id has to be known before the row is written.
    users = op.create_table(
        "users",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("login", sa.Text, nullable=False),
        schema="portled",
    )
    # A user's own row is the one whose id is the owner.
    enable_owner_rls(users, owner_column="id")
    grant_runtime(users, api=["SELECT", "INSERT", "UPDATE"], worker=[])

    owner_settings = op.create_table(
        "owner_settings",
        sa.Column(
            "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), primary_key=True
        ),
        schema="portled",
    )
    enable_owner_rls(owner_settings)
    grant_runtime(owner_settings, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def downgrade() -> None:
    op.drop_table("owner_settings", schema="portled")
    op.drop_table("users", schema="portled")
