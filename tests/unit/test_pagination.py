"""Opaque cursors over a list ordered by a sort value with an ID tie-breaker
(docs/api.md#pagination)."""

import base64
import re
from dataclasses import dataclass
from datetime import date
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter

from src.api.errors import ApiError, FieldError
from src.api.pagination import CursorPagination
from src.common.ids import new_id

# Operations, for example, are ordered by (occurred_on, id).
type OperationKey = tuple[date, UUID]
OPERATIONS = CursorPagination(TypeAdapter[OperationKey](tuple[date, UUID]))

# The base64url alphabet, without padding.
URL_SAFE = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class Operation:
    occurred_on: date
    id: UUID


def sort_key(operation: Operation) -> OperationKey:
    return (operation.occurred_on, operation.id)


def operations(count: int) -> list[Operation]:
    return [Operation(date(2026, 11, 30), new_id()) for _ in range(count)]


def base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


# A cursor as the API writes it, and its sort key's JSON, which the cursor encodes.
KEY_JSON = b'["2026-11-30","00000000-0000-0000-0000-00000000000a"]'
ISSUED = OPERATIONS.encode((date(2026, 11, 30), UUID(int=10)))


@given(st.tuples(st.dates(), st.uuids()))
def test_a_cursor_round_trips_to_its_sort_key(key: OperationKey) -> None:
    assert OPERATIONS.decode(OPERATIONS.encode(key)) == key


@given(st.tuples(st.dates(), st.uuids()))
def test_a_cursor_is_safe_in_a_url_as_it_is(key: OperationKey) -> None:
    assert URL_SAFE.fullmatch(OPERATIONS.encode(key))


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "not a cursor!",
        "é",
        "abcde",
        base64url(b"not json"),
        base64url(b'["2026-11-30"]'),
        base64url(b'["2026-11-30", "not-a-uuid"]'),
        base64url(b'["30.11.2026", "019ad6a4-0d1c-7c7e-8f3a-2b1c4d5e6f70"]'),
        base64url(b'{"occurred_on": "2026-11-30"}'),
        ISSUED + "!!!!",
        ISSUED[:4] + " " + ISSUED[4:],
        base64url(KEY_JSON),
        base64url(KEY_JSON.replace(b",", b", ")).rstrip("="),
        base64url(KEY_JSON.upper()).rstrip("="),
    ],
    ids=[
        "empty",
        "not base64",
        "not ascii",
        "cut short",
        "not json",
        "no id",
        "id not a uuid",
        "date not iso",
        "object",
        "junk appended",
        "space inside",
        "padded",
        "json spaced out",
        "uuid in capitals",
    ],
)
def test_a_malformed_cursor_is_an_invalid_field(cursor: str) -> None:
    with pytest.raises(ApiError) as refusal:
        OPERATIONS.decode(cursor)

    assert (refusal.value.status, refusal.value.reason) == (422, "validation_error")
    assert refusal.value.fields == [FieldError(path="cursor", reason="invalid_cursor")]


def test_an_issued_cursor_is_the_unpadded_base64url_of_its_key() -> None:
    assert ISSUED == base64url(KEY_JSON).rstrip("=")


def test_a_full_page_points_at_the_next_after_its_last_item() -> None:
    rows = operations(4)

    page = OPERATIONS.page(rows, limit=3, sort_key=sort_key)

    assert page.items == rows[:3]
    assert page.next_cursor is not None
    assert OPERATIONS.decode(page.next_cursor) == sort_key(rows[2])


@pytest.mark.parametrize("count", [0, 2, 3], ids=["none", "fewer", "exactly limit"])
def test_the_last_page_has_no_next_cursor(count: int) -> None:
    rows = operations(count)

    page = OPERATIONS.page(rows, limit=3, sort_key=sort_key)

    assert page.items == rows
    assert page.next_cursor is None
