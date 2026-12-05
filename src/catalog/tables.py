"""The catalog tables (docs/data-model.md#catalog)."""

from sqlalchemy import Column, Date, String, Table, Text, Uuid

from src.db.base import Base

owner_settings = Table(
    "owner_settings",
    Base.metadata,
    Column("owner_id", Uuid, primary_key=True),
    Column("display_currency", String(3), nullable=False),
    Column("goal_currency", String(3), nullable=False),
    Column("spending_currency", String(3)),
    Column("spending_country", String(2)),
)

institutions = Table(
    "institutions",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("country_code", String(2), nullable=False),
)

accounts = Table(
    "accounts",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("institution_id", Uuid),
    Column("kind", Text, nullable=False),
    Column("label", Text, nullable=False),
    Column("tracking_mode", Text, nullable=False),
    Column("custody_country", String(2)),
    Column("opened_on", Date),
    Column("closed_on", Date),
)

# The currencies an account holds, one row each.
account_currencies = Table(
    "account_currencies",
    Base.metadata,
    Column("owner_id", Uuid, primary_key=True),
    Column("account_id", Uuid, primary_key=True),
    Column("currency_code", String(3), primary_key=True),
)
