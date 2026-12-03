"""Table grants for the runtime roles
(docs/data-model.md#roles-bootstrap-and-grants)."""

from collections.abc import Sequence
from typing import Literal

import sqlalchemy as sa
from alembic import op

type Privilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE"]


def grant_runtime(
    table: sa.Table, *, api: Sequence[Privilege], worker: Sequence[Privilege]
) -> None:
    """Grant ``portled_api`` and ``portled_worker`` these privileges on ``table``.

    Both roles are named on every call, so each table states what the worker may
    do, even when that is nothing.
    """
    # DDL takes no bound parameters. The table name is quoted by the dialect, and
    # the privileges and roles come from fixed sets.
    name = op.get_context().dialect.identifier_preparer.format_table(table)
    for role, privileges in (("portled_api", api), ("portled_worker", worker)):
        if privileges:
            op.execute(f"GRANT {', '.join(privileges)} ON {name} TO {role}")
