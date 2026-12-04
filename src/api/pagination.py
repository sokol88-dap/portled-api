"""Paginated lists, a page at a time after an opaque cursor
(docs/api.md#pagination)."""

import base64
from collections.abc import Callable, Sequence
from typing import Annotated
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, TypeAdapter

from src.api.errors import ApiError, FieldError, invalid_fields
from src.common.errors import INVALID_CURSOR

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

# The query parameter that caps how many items a page holds.
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]


class Page[T](BaseModel):
    """One page of a list. The last page's ``next_cursor`` is ``None``."""

    items: list[T]
    next_cursor: str | None


class CursorPagination[K: tuple[object, UUID]]:
    """The pages of a list in a fixed order: by a sort value, then by the item's
    ID, which breaks ties, so each item has exactly one place.

    A cursor is the sort key of a page's last item, as JSON in base64url. The
    next page lists the items whose key is greater. A cursor isn't signed: a
    client can write one of its own, which only moves where its own list starts.
    """

    def __init__(self, sort_key: TypeAdapter[K]) -> None:
        self._sort_key = sort_key

    def encode(self, key: K) -> str:
        """The cursor of ``key``, without padding, so it needs no escaping in a
        URL."""
        return (
            base64.urlsafe_b64encode(self._sort_key.dump_json(key))
            .rstrip(b"=")
            .decode("ascii")
        )

    def decode(self, cursor: str) -> K:
        """The sort key of ``cursor``, which must be written exactly as ``encode``
        writes it. Anything else gets ``422``, with ``invalid_cursor`` for the
        field ``cursor``: even the same key with padding, or with JSON spaced out.
        Lenient base64 decoding would skip characters it doesn't know."""
        padding = "=" * (-len(cursor) % 4)
        try:
            key = self._sort_key.validate_json(
                base64.urlsafe_b64decode(cursor + padding)
            )
        # Text that isn't ASCII, isn't base64 or isn't the JSON of a sort key:
        # each one is a ValueError.
        except ValueError:
            raise _invalid_cursor() from None
        if self.encode(key) != cursor:
            raise _invalid_cursor()
        return key

    def page[T](
        self, rows: Sequence[T], limit: int, sort_key: Callable[[T], K]
    ) -> Page[T]:
        """The page of ``rows``, which a query for one more than ``limit`` rows
        after the cursor returned. A row beyond the limit means another page."""
        items = list(rows[:limit])
        if len(rows) <= limit:
            return Page(items=items, next_cursor=None)
        return Page(items=items, next_cursor=self.encode(sort_key(items[-1])))


def _invalid_cursor() -> ApiError:
    return invalid_fields([FieldError(path="cursor", reason=INVALID_CURSOR)])
