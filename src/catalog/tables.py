"""The catalog tables (docs/data-model.md#catalog)."""

from sqlalchemy import Column, String, Table, Uuid

from src.db.base import Base

# The shared ISO lists, read-only for the runtime roles (docs/data-model.md#conventions).
ref_currencies = Table(
    "ref_currencies", Base.metadata, Column("code", String(3), primary_key=True)
)
ref_countries = Table(
    "ref_countries", Base.metadata, Column("code", String(2), primary_key=True)
)

owner_settings = Table(
    "owner_settings",
    Base.metadata,
    Column("owner_id", Uuid, primary_key=True),
    Column("display_currency", String(3), nullable=False),
    Column("goal_currency", String(3), nullable=False),
    Column("spending_currency", String(3)),
    Column("spending_country", String(2)),
)
