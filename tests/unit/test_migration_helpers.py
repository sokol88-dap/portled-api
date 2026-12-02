"""``enable_owner_rls`` refuses a table it can't isolate, before it runs any DDL
(docs/data-model.md#migration-conventions)."""

import re

import pytest
from sqlalchemy import Column, MetaData, Table, Text, Uuid

from src.migrations.helpers.rls import enable_owner_rls


@pytest.mark.parametrize(
    "table, problem",
    [
        (
            Table("notes", MetaData(), Column("owner_id", Uuid, nullable=False)),
            "notes is not in schema portled",
        ),
        (
            Table("notes", MetaData(schema="portled"), Column("body", Text)),
            "portled.notes has no column owner_id",
        ),
        (
            Table("notes", MetaData(schema="portled"), Column("owner_id", Uuid)),
            "portled.notes.owner_id may be NULL",
        ),
    ],
    ids=["schema-missing", "owner-column-missing", "owner-column-nullable"],
)
def test_enable_owner_rls_refuses_a_table_it_cannot_isolate(
    table: Table, problem: str
) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(problem)}$"):
        enable_owner_rls(table)
