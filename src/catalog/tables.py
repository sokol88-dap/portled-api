"""The catalog tables (docs/data-model.md#catalog)."""

from sqlalchemy import Column, Table, Uuid

from src.db.base import Base

owner_settings = Table(
    "owner_settings", Base.metadata, Column("owner_id", Uuid, primary_key=True)
)
