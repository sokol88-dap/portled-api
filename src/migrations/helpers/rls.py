"""Row-level security for a private table (docs/data-model.md#row-level-security)."""

import sqlalchemy as sa
from alembic import op

from src.db.base import SCHEMA


def enable_owner_rls(table: sa.Table, *, owner_column: str = "owner_id") -> None:
    """Enable and force row-level security on ``table``, with the
    ``owner_isolation`` policy.

    The policy compares ``owner_column`` with ``portled.current_owner_id()`` for
    the rows a statement reads and for the rows it writes. Only ``users`` passes
    ``owner_column="id"``. ``table`` is the one ``op.create_table`` returns.
    """
    _check_isolatable(table, owner_column)
    # DDL takes no bound parameters, so identifiers are quoted by the dialect.
    preparer = op.get_context().dialect.identifier_preparer
    name = preparer.format_table(table)
    rule = f"{preparer.quote(owner_column)} = portled.current_owner_id()"
    op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
    # Without FORCE, the table's owner, the migrator, would skip the policy.
    op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY owner_isolation ON {name} FOR ALL TO PUBLIC"
        f" USING ({rule}) WITH CHECK ({rule})"
    )


def _check_isolatable(table: sa.Table, owner_column: str) -> None:
    """Refuse a table the policy would leave open, or that sits outside the
    schema the runtime roles use."""
    if table.schema != SCHEMA:
        raise ValueError(f"{table.name} is not in schema {SCHEMA}")
    column = table.columns.get(owner_column)
    if column is None:
        raise ValueError(f"{table.fullname} has no column {owner_column}")
    # A NULL owner never matches, so the row would be invisible to everyone.
    if column.nullable:
        raise ValueError(f"{table.fullname}.{owner_column} may be NULL")
