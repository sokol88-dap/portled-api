"""Decimal strings, dates and paginated lists over HTTP: each invalid value is a
``422`` with its own field-level reason, never a ``500`` (docs/api.md#conventions,
docs/api.md#pagination)."""

from collections.abc import Iterator
from datetime import date
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from src.api.app import create_app
from src.api.pagination import DEFAULT_LIMIT, CursorPagination, Limit, Page
from src.api.schemas import Date, DecimalStr, RequestModel
from src.config import ApiSettings

type ItemKey = tuple[date, UUID]
ITEMS = CursorPagination(TypeAdapter[ItemKey](tuple[date, UUID]))
# Three items of one day, so only the ID orders them.
DAY = date(2026, 11, 30)
ITEM_IDS = [UUID(int=number) for number in (1, 2, 3)]


class Quote(RequestModel):
    quoted_on: Date
    price: DecimalStr


@pytest.fixture
def probe_client(api_settings: ApiSettings) -> Iterator[TestClient]:
    """The app, plus probe routes: one takes a quote, and one lists three items a
    page at a time, as a repository would list rows after a cursor."""
    app = create_app(api_settings)

    @app.post("/probe/quotes")
    def accept_quote(quote: Quote) -> Quote:
        return quote

    @app.get("/probe/items")
    def list_items(
        limit: Limit = DEFAULT_LIMIT, cursor: str | None = None
    ) -> Page[UUID]:
        after = ITEMS.decode(cursor) if cursor is not None else (date.min, UUID(int=0))
        rows = [item for item in ITEM_IDS if sort_key(item) > after][: limit + 1]
        return ITEMS.page(rows, limit, sort_key=sort_key)

    with TestClient(app) as client:
        yield client


def sort_key(item: UUID) -> ItemKey:
    return (DAY, item)


def field_reasons(response: httpx2.Response) -> tuple[int, str, list[object]]:
    error = response.json()["error"]
    return response.status_code, error["reason"], error["fields"]


def test_a_valid_quote_is_echoed_with_its_decimal_places(
    probe_client: TestClient,
) -> None:
    quote = {"quoted_on": "2026-11-30", "price": "2700.00"}

    response = probe_client.post("/probe/quotes", json=quote)

    assert response.status_code == 200
    assert response.json() == quote


@pytest.mark.parametrize(
    ("price", "reason"),
    [
        (2700, "invalid_decimal"),
        ("2.7e3", "invalid_decimal"),
        ("NaN", "invalid_decimal"),
        ("0.0000000000000000001", "scale_exceeded"),
    ],
    ids=["number", "exponent", "NaN", "19 decimal places"],
)
def test_an_invalid_price_is_reported_with_its_reason(
    probe_client: TestClient, price: object, reason: str
) -> None:
    response = probe_client.post(
        "/probe/quotes", json={"quoted_on": "2026-11-30", "price": price}
    )

    assert field_reasons(response) == (
        422,
        "validation_error",
        [{"path": "price", "reason": reason}],
    )


def test_an_invalid_date_is_reported_with_its_reason(probe_client: TestClient) -> None:
    response = probe_client.post(
        "/probe/quotes", json={"quoted_on": "30.11.2026", "price": "1"}
    )

    assert field_reasons(response) == (
        422,
        "validation_error",
        [{"path": "quoted_on", "reason": "invalid_date"}],
    )


def test_a_malformed_cursor_is_an_invalid_field_not_a_server_error(
    probe_client: TestClient,
) -> None:
    response = probe_client.get("/probe/items", params={"cursor": "garbage!"})

    assert field_reasons(response) == (
        422,
        "validation_error",
        [{"path": "cursor", "reason": "invalid_cursor"}],
    )


def test_the_next_cursor_leads_through_every_item_once(
    probe_client: TestClient,
) -> None:
    first = probe_client.get("/probe/items", params={"limit": 2}).json()
    last = probe_client.get(
        "/probe/items", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()

    assert first["items"] == [str(item) for item in ITEM_IDS[:2]]
    assert last == {"items": [str(ITEM_IDS[2])], "next_cursor": None}


@pytest.mark.parametrize(
    ("limit", "reason"),
    [("0", "greater_than_equal"), ("201", "less_than_equal")],
    ids=["zero", "over the maximum"],
)
def test_a_limit_outside_1_to_200_is_an_invalid_field(
    probe_client: TestClient, limit: str, reason: str
) -> None:
    response = probe_client.get("/probe/items", params={"limit": limit})

    assert field_reasons(response) == (
        422,
        "validation_error",
        [{"path": "limit", "reason": reason}],
    )
