"""Each request gets its own ID, which every log line written while serving it
carries (docs/operations.md#observability)."""

from collections.abc import Iterator
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from portfolio_ledger.api.app import create_app
from portfolio_ledger.config import ApiSettings
from portfolio_ledger.logging import REQUEST_ID


@pytest.fixture
def client(api_settings: ApiSettings) -> Iterator[TestClient]:
    """The app, plus a probe route that returns the request ID it sees."""
    app = create_app(api_settings)

    @app.get("/probe/request-id")
    def request_id() -> str | None:
        return REQUEST_ID.get()

    with TestClient(app) as client:
        yield client


def test_each_request_gets_its_own_request_id(client: TestClient) -> None:
    first, second = (client.get("/probe/request-id").json() for _ in range(2))

    assert UUID(first).version == 7
    assert UUID(second).version == 7
    assert first != second
