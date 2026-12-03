"""Local HTTP mode serves only loopback host names
(docs/security.md#sessions-and-cookies)."""

from typing import TYPE_CHECKING

import pytest

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import Browser, OpenBrowser


@pytest.fixture
def local_browser(
    open_browser: OpenBrowser, local_api_settings: ApiSettings
) -> Browser:
    return open_browser(local_api_settings)


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8000", "localhost:8000", "LOCALHOST", "[::1]:8000"],
)
def test_a_loopback_host_is_served(local_browser: Browser, host: str) -> None:
    response = local_browser.client.get("/health/ready", headers={"Host": host})

    assert response.status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "ledger.example",
        "192.168.1.20:8000",
        "127.0.0.1.example:8000",
        "[::1",
        "localhost:not-a-port",
        "evil@localhost:8000",
        "localhost:8000/path",
    ],
    ids=[
        "name",
        "private-address",
        "loopback-lookalike",
        "malformed",
        "bad-port",
        "userinfo",
        "path",
    ],
)
def test_any_other_host_gets_400(local_browser: Browser, host: str) -> None:
    response = local_browser.client.get("/health/ready", headers={"Host": host})

    assert response.status_code == 400
    assert response.json()["error"]["reason"] == "invalid_host"


def test_over_https_the_host_is_not_checked(browser: Browser) -> None:
    response = browser.client.get("/health/ready", headers={"Host": "ledger.example"})

    assert response.status_code == 200
