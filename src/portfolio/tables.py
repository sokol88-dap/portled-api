"""The portfolio tables (docs/data-model.md#ledger)."""

from sqlalchemy import TIMESTAMP, Column, Date, String, Table, Text, Uuid

from src.db.base import Base, Quantity

quotes = Table(
    "quotes",
    Base.metadata,
    Column("owner_id", Uuid, nullable=False),
    Column("id", Uuid, primary_key=True),
    Column("asset_id", Uuid, nullable=False),
    Column("quote_currency", String(3), nullable=False),
    Column("quoted_on", Date, nullable=False),
    Column("price", Quantity, nullable=False),
    Column("source", Text, nullable=False),
    Column("recorded_at", TIMESTAMP(timezone=True), nullable=False),
)
