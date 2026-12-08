"""The columns every private table starts with (docs/data-model.md#conventions)."""

from uuid import UUID

import sqlalchemy as sa


def owner_column() -> sa.Column[UUID]:
    return sa.Column(
        "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), nullable=False
    )


def id_column() -> sa.Column[UUID]:
    """The API sets it. The default covers rows a migration adds."""
    return sa.Column(
        "id", sa.Uuid, primary_key=True, server_default=sa.text("uuidv7()")
    )
