"""The authentication tables (docs/data-model.md#authentication)."""

from sqlalchemy import Column, Table, Text, Uuid

from src.db.base import Base

# A user's id is the owner_id of every private row the user owns.
users = Table(
    "users",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("login", Text, nullable=False),
)
