"""A15, build and startup: the Compose stack, built from the real image
(docs/testing.md#acceptance-matrix).

Start the stack, then point the test at it::

    docker compose up --build -d
    PORTLED_SMOKE_BASE_URL=http://127.0.0.1:8000 uv run --locked pytest -m smoke tests/smoke
"""

import os

import httpx2
import pytest

pytestmark = pytest.mark.smoke


@pytest.fixture
def base_url() -> str:
    """The running stack under test (docs/testing.md#markers)."""
    url = os.environ.get("PORTLED_SMOKE_BASE_URL")
    if not url:
        pytest.fail("PORTLED_SMOKE_BASE_URL must point at a running stack")
    return url


def test_api_is_ready_once_migrations_have_run(base_url: str) -> None:
    response = httpx2.get(f"{base_url}/health/ready")

    assert (response.status_code, response.json()) == (200, {"status": "ready"})
