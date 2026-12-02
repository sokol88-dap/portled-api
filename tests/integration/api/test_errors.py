"""Every error uses one envelope (docs/api.md#errors): invalid requests, unknown
routes, wrong methods and unhandled exceptions."""

import io
import json
import logging
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from portfolio_ledger.api.app import create_app
from portfolio_ledger.config import ApiSettings
from portfolio_ledger.logging import JsonFormatter

# Stands for text from an owner's document, which no log may show.
STATEMENT_LINE = "31.10.2026 | Interest credited | 20.00 | GEL"


class Lot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: str


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lots: list[Lot]


@pytest.fixture
def client(api_settings: ApiSettings) -> Iterator[TestClient]:
    """The app, plus probe routes: one validates a body, one fails."""
    app = create_app(api_settings)

    @app.post("/probe/orders")
    def accept_order(order: Order) -> None:
        pass

    @app.post("/probe/failures")
    def fail(order: Order) -> None:
        raise RuntimeError(f"cannot book {order.lots[0].quantity}")

    # TestClient re-raises any exception that escapes the app, so a test that
    # gets a 500 response proves the app answered the exception itself.
    with TestClient(app) as client:
        yield client


@contextmanager
def json_log_lines() -> Generator[io.StringIO]:
    """The lines the service's loggers write, formatted as they are logged, while
    the request is still being served."""
    lines = io.StringIO()
    handler = logging.StreamHandler(lines)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("portfolio_ledger")
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


def error(reason: str, message: str, fields: list[dict[str, str]]) -> object:
    return {"error": {"reason": reason, "message": message, "fields": fields}}


def test_invalid_fields_are_listed_by_dotted_path(client: TestClient) -> None:
    lot_without_quantity: dict[str, str] = {}

    response = client.post(
        "/probe/orders", json={"lots": [lot_without_quantity], "note": "x"}
    )

    assert response.status_code == 422
    assert response.json() == error(
        "validation_error",
        "Request has invalid fields.",
        [
            {"path": "lots.0.quantity", "reason": "missing"},
            {"path": "note", "reason": "extra_forbidden"},
        ],
    )


def test_malformed_json_is_invalid_as_a_whole(client: TestClient) -> None:
    response = client.post(
        "/probe/orders",
        content=b'{"lots": [',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json() == error(
        "validation_error",
        "Request has invalid fields.",
        [{"path": "", "reason": "json_invalid"}],
    )


def test_unknown_route_is_not_found(client: TestClient) -> None:
    response = client.get("/no-such-route")

    assert response.status_code == 404
    assert response.json() == error("not_found", "Not Found", [])


def test_wrong_method_is_not_allowed(client: TestClient) -> None:
    response = client.get("/probe/orders")

    assert response.status_code == 405
    assert response.headers["Allow"] == "POST"
    assert response.json() == error("method_not_allowed", "Method Not Allowed", [])


def test_unhandled_exception_returns_a_generic_500(client: TestClient) -> None:
    response = client.post("/probe/failures", json={"lots": [{"quantity": "1"}]})

    assert response.status_code == 500
    assert response.json() == error(
        "internal_server_error", "Internal Server Error", []
    )


def test_unhandled_exception_is_logged_without_the_request_body(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO), json_log_lines() as lines:
        client.post("/probe/failures", json={"lots": [{"quantity": STATEMENT_LINE}]})

    [failure] = map(json.loads, lines.getvalue().splitlines())
    assert UUID(failure.pop("request_id")).version == 7
    del failure["ts"]
    assert failure == {
        "level": "ERROR",
        "event": "request.failed",
        "route": "/probe/failures",
        "status": 500,
        "reason": "internal_server_error",
        "exception": "RuntimeError",
    }
    # caplog.text holds every message and any traceback, which would quote it.
    assert STATEMENT_LINE not in caplog.text
