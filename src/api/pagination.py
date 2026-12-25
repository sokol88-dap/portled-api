"""Cursor pagination (docs/api.md#pagination)."""

import base64
from collections.abc import Callable, Sequence
from typing import Annotated
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, TypeAdapter

from src.api.errors import ApiError, FieldError, invalid_fields
from src.common.errors import INVALID_CURSOR
from src.common.ordering import SortOrder

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]

# What a descending cursor has before its key. An ascending one names no order.
_DESCENDING = b'["desc",'


class Page[T](BaseModel):
    """One page of a list. The last page's ``next_cursor`` is ``None``."""

    items: list[T]
    next_cursor: str | None


class CursorPagination[K: tuple[object, UUID]]:
    """Pages in (sort value, ID) order after a cursor: the last key, base64url JSON.

    A cursor belongs to its order: a descending one has ``"desc"`` before the key. It
    isn't signed: a forged one only moves where the client's own list starts.
    """

    def __init__(self, sort_key: TypeAdapter[K]) -> None:
        self._sort_key = sort_key

    def encode(self, key: K, order: SortOrder = "asc") -> str:
        content = self._sort_key.dump_json(key)
        if order == "desc":
            content = _DESCENDING + content.removeprefix(b"[")
        return base64.urlsafe_b64encode(content).rstrip(b"=").decode("ascii")

    def decode(self, cursor: str, order: SortOrder = "asc") -> K:
        """Accept only what ``encode`` writes for ``order``: lenient base64 skips
        unknown characters."""
        padding = "=" * (-len(cursor) % 4)
        try:
            content = base64.urlsafe_b64decode(cursor + padding)
            if order == "desc" and content.startswith(_DESCENDING):
                content = b"[" + content.removeprefix(_DESCENDING)
            key = self._sort_key.validate_json(content)
        except ValueError:
            raise _invalid_cursor() from None
        if self.encode(key, order) != cursor:
            raise _invalid_cursor()
        return key

    def page[T](
        self,
        rows: Sequence[T],
        limit: int,
        sort_key: Callable[[T], K],
        order: SortOrder = "asc",
    ) -> Page[T]:
        """``rows`` has up to ``limit + 1`` rows; the extra one means a next page."""
        items = list(rows[:limit])
        if len(rows) <= limit:
            return Page(items=items, next_cursor=None)
        return Page(items=items, next_cursor=self.encode(sort_key(items[-1]), order))


def _invalid_cursor() -> ApiError:
    return invalid_fields([FieldError(path="cursor", reason=INVALID_CURSOR)])
