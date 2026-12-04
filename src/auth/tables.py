"""The users table (docs/data-model.md#users)."""

from sqlalchemy import TIMESTAMP, Column, Table, Text, Uuid

from src.db.base import Base

# A user's id is the owner_id of every private row the user owns. The identity
# provider's (issuer, subject) names the identity that signs in as the user.
users = Table(
    "users",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("identity_issuer", Text),
    Column("identity_subject", Text),
    Column("status", Text, nullable=False),
    Column("disabled_at", TIMESTAMP(timezone=True)),
)
