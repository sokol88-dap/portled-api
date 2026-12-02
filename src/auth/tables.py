"""The authentication tables (docs/data-model.md#authentication)."""

from sqlalchemy import TIMESTAMP, Column, Table, Text, Uuid

from src.db.base import Base

# A user's id is the owner_id of every private row the user owns.
users = Table(
    "users",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("login", Text, nullable=False),
    Column("login_normalized", Text, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("disabled_at", TIMESTAMP(timezone=True)),
)
