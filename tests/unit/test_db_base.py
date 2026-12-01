"""The declarative base: schema, constraint names and the quantity type."""

from collections.abc import Iterator
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Table,
    UniqueConstraint,
    Uuid,
)

from portfolio_ledger.db.base import Base, Quantity


@pytest.fixture
def private_tables() -> Iterator[tuple[Table, Table]]:
    """Two private tables shaped like docs/data-model.md, removed afterwards."""
    accounts = Table(
        "accounts",
        Base.metadata,
        Column("owner_id", Uuid, nullable=False),
        Column("id", Uuid, primary_key=True),
        UniqueConstraint("owner_id", "id"),
    )
    movements = Table(
        "movements",
        Base.metadata,
        Column("owner_id", Uuid, nullable=False),
        Column("id", Uuid, primary_key=True),
        Column("account_id", Uuid, nullable=False),
        Column("quantity", Quantity, nullable=False),
        ForeignKeyConstraint(
            ["owner_id", "account_id"],
            ["portled.accounts.owner_id", "portled.accounts.id"],
        ),
        CheckConstraint("quantity <> 0", name="quantity_not_zero"),
        Index(None, "owner_id", "account_id"),
    )
    yield accounts, movements
    Base.metadata.remove(movements)
    Base.metadata.remove(accounts)


def test_tables_live_in_schema_portled(
    private_tables: tuple[Table, Table],
) -> None:
    assert {table.schema for table in private_tables} == {"portled"}


def test_constraint_names_follow_the_convention(
    private_tables: tuple[Table, Table],
) -> None:
    constraint_names = {
        constraint.name for table in private_tables for constraint in table.constraints
    }
    index_names = {index.name for table in private_tables for index in table.indexes}

    assert constraint_names == {
        "pk_accounts",
        "uq_accounts_owner_id_id",
        "pk_movements",
        "fk_movements_owner_id_account_id_accounts",
        "ck_movements_quantity_not_zero",
    }
    assert index_names == {"ix_movements_owner_id_account_id"}


def test_quantity_is_numeric_38_18() -> None:
    assert (Quantity.precision, Quantity.scale) == (38, 18)
    assert Quantity.python_type is Decimal
