"""Table grants for the runtime roles."""

from collections.abc import Sequence
from typing import Literal

import sqlalchemy as sa
from alembic import op

type Privilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE"]


def grant_runtime(
    table: sa.Table, *, api: Sequence[Privilege], worker: Sequence[Privilege]
) -> None:
    """Name both roles every time, so each table states what the worker may do."""
    # DDL takes no bound parameters: the name is quoted and the rest is fixed.
    name = op.get_context().dialect.identifier_preparer.format_table(table)
    for role, privileges in (("portled_api", api), ("portled_worker", worker)):
        if privileges:
            op.execute(f"GRANT {', '.join(privileges)} ON {name} TO {role}")
