"""The columns every private table starts with (docs/data-model.md#conventions)."""

from uuid import UUID

import sqlalchemy as sa


def owner_column() -> sa.Column[UUID]:
    """The owner of the row, which its row policy compares
    (migrations/helpers/rls.py)."""
    return sa.Column(
        "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), nullable=False
    )


def id_column() -> sa.Column[UUID]:
    """The row's own ID, a UUIDv7. The API sets it, and the default covers rows
    that a migration adds."""
    return sa.Column(
        "id", sa.Uuid, primary_key=True, server_default=sa.text("uuidv7()")
    )
