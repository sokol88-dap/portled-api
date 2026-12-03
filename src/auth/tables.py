"""The authentication tables (docs/data-model.md#authentication)."""

from sqlalchemy import TIMESTAMP, Column, Integer, LargeBinary, Table, Text, Uuid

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

sessions = Table(
    "sessions",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("secret_digest", LargeBinary, nullable=False),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=False),
    Column("last_seen_at", TIMESTAMP(timezone=True), nullable=False),
    Column("revoked_at", TIMESTAMP(timezone=True)),
)

api_tokens = Table(
    "api_tokens",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("secret_digest", LargeBinary, nullable=False),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=False),
    Column("revoked_at", TIMESTAMP(timezone=True)),
    Column("last_used_at", TIMESTAMP(timezone=True)),
)

login_throttle = Table(
    "login_throttle",
    Base.metadata,
    Column("scope", Text, primary_key=True),
    Column("key_digest", LargeBinary, primary_key=True),
    Column("window_started_at", TIMESTAMP(timezone=True), nullable=False),
    Column("failures", Integer, nullable=False),
)
