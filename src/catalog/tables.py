"""The catalog tables (docs/data-model.md#catalog)."""

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    Column,
    Date,
    Numeric,
    SmallInteger,
    String,
    Table,
    Text,
    Uuid,
)

from src.db.base import Base, Quantity

ref_countries = Table(
    "ref_countries",
    Base.metadata,
    Column("code", String(2), primary_key=True),
    Column("name", Text, nullable=False),
)
ref_currencies = Table(
    "ref_currencies",
    Base.metadata,
    Column("code", String(3), primary_key=True),
    Column("name", Text, nullable=False),
    Column("minor_units", SmallInteger),
)

owner_settings = Table(
    "owner_settings",
    Base.metadata,
    Column("owner_id", Uuid, primary_key=True),
    Column("display_currency", String(3), nullable=False),
    Column("goal_currency", String(3), nullable=False),
    Column("spending_currency", String(3)),
    Column("spending_country", String(2)),
    Column("allow_cloud_processing", Boolean, nullable=False),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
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
    Column("allow_negative", Boolean, nullable=False),
)

account_currencies = Table(
    "account_currencies",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("account_id", Uuid, nullable=False),
    Column("currency_code", String(3), nullable=False),
)

assets = Table(
    "assets",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("asset_class", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("fiat_code", String(3)),
)

asset_identifiers = Table(
    "asset_identifiers",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("asset_id", Uuid, nullable=False),
    Column("scheme", Text, nullable=False),
    Column("value_normalized", Text, nullable=False),
    Column("exchange", Text),
    Column("network", Text),
)

deposit_terms = Table(
    "deposit_terms",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("account_id", Uuid, nullable=False),
    Column("effective_on", Date, nullable=False),
    Column("maturity_on", Date),
    Column("rate", Numeric(12, 8), nullable=False),
    Column("rate_unit", Text, nullable=False),
    Column("compounding", Text),
    Column("top_ups", Boolean),
    Column("renewal", Text),
    Column("early_withdrawal", Text),
    Column("notes", Text),
    Column("source_kind", Text, nullable=False),
)

deposit_expected_payments = Table(
    "deposit_expected_payments",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("terms_id", Uuid, nullable=False),
    Column("due_on", Date, nullable=False),
    Column("amount", Quantity, nullable=False),
    Column("currency_code", String(3), nullable=False),
    Column("kind", Text, nullable=False),
    Column("source", Text, nullable=False),
)
