"""Table grants for the runtime roles."""

from collections.abc import Sequence
from typing import Literal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.compiler import IdentifierPreparer


class UpdateOf:
    """``UPDATE`` on the named columns only."""

    def __init__(self, *columns: str) -> None:
        self.columns = columns


type Privilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE"] | UpdateOf


def grant_runtime(
    table: sa.Table, *, api: Sequence[Privilege], worker: Sequence[Privilege]
) -> None:
    """Name both roles every time, so each table states what the worker may do."""
    preparer = op.get_context().dialect.identifier_preparer
    name = preparer.format_table(table)
    for role, privileges in (("portled_api", api), ("portled_worker", worker)):
        if privileges:
            granted = ", ".join(
                _sql(privilege, table, preparer) for privilege in privileges
            )
            op.execute(f"GRANT {granted} ON {name} TO {role}")


def _sql(privilege: Privilege, table: sa.Table, preparer: IdentifierPreparer) -> str:
    if isinstance(privilege, UpdateOf):
        # table.c[...] refuses a column the table doesn't have.
        columns = ", ".join(
            preparer.format_column(table.c[column]) for column in privilege.columns
        )
        return f"UPDATE ({columns})"
    return privilege
