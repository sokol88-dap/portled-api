"""Local HTTP mode serves only loopback host names."""

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import OpenClient


@pytest.fixture
def local_client(
    open_client: OpenClient, local_api_settings: ApiSettings
) -> TestClient:
    return open_client(local_api_settings)


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8000", "localhost:8000", "LOCALHOST", "[::1]:8000"],
)
def test_a_loopback_host_is_served(local_client: TestClient, host: str) -> None:
    response = local_client.get("/health/ready", headers={"Host": host})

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
def test_any_other_host_gets_400(local_client: TestClient, host: str) -> None:
    response = local_client.get("/health/ready", headers={"Host": host})

    assert response.status_code == 400
    assert response.json()["error"]["reason"] == "invalid_host"


def test_over_https_the_host_is_not_checked(client: TestClient) -> None:
    response = client.get("/health/ready", headers={"Host": "ledger.example"})

    assert response.status_code == 200


@pytest.fixture
def aliased_client(
    open_client: OpenClient, local_api_settings: ApiSettings
) -> TestClient:
    """As Compose runs the API: also named ``portled-api`` on the shared network."""
    return open_client(
        local_api_settings.model_copy(update={"local_host_aliases": ["portled-api"]})
    )


@pytest.mark.parametrize(
    "host", ["portled-api:8000", "portled-api", "PORTLED-API:8000", "localhost:8000"]
)
def test_an_alias_is_served_beside_the_loopback_names(
    aliased_client: TestClient, host: str
) -> None:
    response = aliased_client.get("/health/ready", headers={"Host": host})

    assert response.status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "portled-api.example:8000",
        "portled-api2:8000",
        "x.portled-api:8000",
        "portled-api:not-a-port",
        "evil@portled-api:8000",
    ],
    ids=["as-a-domain", "longer-name", "subdomain", "bad-port", "userinfo"],
)
def test_a_name_that_is_not_exactly_an_alias_gets_400(
    aliased_client: TestClient, host: str
) -> None:
    response = aliased_client.get("/health/ready", headers={"Host": host})

    assert response.status_code == 400
    assert response.json()["error"]["reason"] == "invalid_host"


def test_an_alias_with_a_dot_stops_the_api_at_start(
    local_api_settings: ApiSettings,
) -> None:
    """A name with a dot could be a domain a browser is sent to (ADR-0022)."""
    with pytest.raises(ValidationError, match="local_host_aliases"):
        ApiSettings.model_validate(
            {
                **local_api_settings.model_dump(),
                "local_host_aliases": ["portled-api.example"],
            }
        )
