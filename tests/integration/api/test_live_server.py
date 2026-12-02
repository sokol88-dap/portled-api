"""The ``live_server`` fixture serves the app over real HTTP
(docs/testing.md#database-fixtures)."""

import httpx2


def test_live_server_serves_readiness(live_server: str) -> None:
    response = httpx2.get(f"{live_server}/health/ready")

    assert (response.status_code, response.json()) == (200, {"status": "ready"})
