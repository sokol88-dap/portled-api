"""The client's IP address, which the per-address sign-in limit counts
(docs/security.md#rate-limiting).

It is the socket's peer. ``X-Forwarded-For`` counts only when the peer is a
proxy that ``PORTLED_TRUSTED_PROXIES`` lists.
"""

from fastapi import Request
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import ApiSettings

PROXY = "203.0.113.7"
FORWARDED_CLIENT = "198.51.100.9"


def client_address_seen(settings: ApiSettings) -> str:
    """The address the app sees for a request from ``PROXY`` that forwards one."""
    app = create_app(settings)

    @app.get("/probe/client-address")
    def client_address(request: Request) -> str:
        assert request.client is not None
        return request.client.host

    with TestClient(app, base_url=settings.public_url, client=(PROXY, 50000)) as client:
        response = client.get(
            "/probe/client-address", headers={"X-Forwarded-For": FORWARDED_CLIENT}
        )
    address = response.json()
    assert isinstance(address, str)
    return address


def test_x_forwarded_for_is_ignored_by_default(api_settings: ApiSettings) -> None:
    assert client_address_seen(api_settings) == PROXY


def test_x_forwarded_for_is_used_from_a_listed_proxy(
    api_settings: ApiSettings,
) -> None:
    settings = api_settings.model_copy(update={"trusted_proxies": PROXY})

    assert client_address_seen(settings) == FORWARDED_CLIENT
