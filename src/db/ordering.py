"""The order and the start of a page, in SQL (docs/api.md#pagination)."""

from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, tuple_

from src.common.ordering import SortOrder


def ordered_after[*Columns](
    query: Select[*Columns],
    sort_columns: tuple[ColumnElement[Any], ColumnElement[UUID]],
    order: SortOrder,
    after: tuple[object, UUID] | None,
) -> Select[*Columns]:
    """The rows of ``query`` that come after the key ``after``, by both columns in
    ``order``: descending is the exact reverse of ascending."""
    descending = order == "desc"
    if after is not None:
        row, key = tuple_(*sort_columns), tuple_(*after)
        query = query.where(row < key if descending else row > key)
    if descending:
        return query.order_by(*(column.desc() for column in sort_columns))
    return query.order_by(*sort_columns)
