"""The statements a call sends, and the rows their plans read
(docs/testing.md#query-plans)."""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy.ext.asyncio import AsyncSession

type Plan = dict[str, Any]
# A statement as the driver gets it, and its parameters.
type Sent = tuple[str, Any]

_THROWN_AWAY = (
    "Rows Removed by Filter",
    "Rows Removed by Join Filter",
    "Rows Removed by Index Recheck",
)


@contextmanager
def statements_sent() -> Generator[list[Sent]]:
    sent: list[Sent] = []

    def note(*args: Any) -> None:
        sent.append((args[2], args[3]))

    event.listen(Engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(Engine, "before_cursor_execute", note)


async def plan_of(session: AsyncSession, sent: Sent) -> Plan:
    """Run the statement again as it was sent, and return the plan it ran with."""
    statement, parameters = sent
    connection = await session.connection()
    rows = await connection.exec_driver_sql(
        f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters
    )
    # asyncpg returns json as text, and psycopg as the value.
    sent_back: object = rows.scalar_one()
    text_of = sent_back if isinstance(sent_back, str) else json.dumps(sent_back)
    plans: list[Plan] = json.loads(text_of)
    plan: Plan = plans[0]["Plan"]
    return plan


def rows_read(plan: Plan) -> float:
    """Every row a node returned or threw away, over all its loops."""
    return sum(_rows_of(node) for node in _nodes(plan))


def rows_scanned(plan: Plan, table: str) -> float:
    """Every row read from ``table`` itself, over all the plan's scans of it."""
    return sum(
        _rows_of(node) for node in _nodes(plan) if node.get("Relation Name") == table
    )


def _nodes(plan: Plan) -> Iterator[Plan]:
    yield plan
    for inner in plan.get("Plans", []):
        yield from _nodes(inner)


def _rows_of(node: Plan) -> float:
    rows: float = node["Actual Rows"] + sum(node.get(name, 0) for name in _THROWN_AWAY)
    loops: int = node["Actual Loops"]
    return rows * loops
