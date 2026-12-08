"""The users table (docs/data-model.md#users)."""

from sqlalchemy import TIMESTAMP, Column, Table, Text, Uuid

from src.db.base import Base

users = Table(
    "users",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("identity_issuer", Text),
    Column("identity_subject", Text),
    Column("status", Text, nullable=False),
    Column("disabled_at", TIMESTAMP(timezone=True)),
)
