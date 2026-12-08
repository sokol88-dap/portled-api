"""The interactive API documentation at ``/docs``."""

import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from fastapi.testclient import TestClient

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import OpenClient

SCHEMA_URL = re.compile(r"url: '([^']+)'")


def test_the_documentation_loads_the_schema_from_beside_itself(
    client: TestClient,
) -> None:
    page = client.get("/docs")
    schema_url = SCHEMA_URL.search(page.text)
    assert schema_url is not None

    schema = client.get(urljoin(str(page.url), schema_url[1]))

    assert schema.json()["info"]["title"] == "Portfolio Ledger"
    assert urljoin("https://ledger.example/ledger/docs", schema_url[1]) == (
        "https://ledger.example/ledger/openapi.json"
    )


def test_the_documentation_signs_in_as_the_public_client_with_pkce(
    client: TestClient,
) -> None:
    page = client.get("/docs").text

    assert (
        'ui.initOAuth({"clientId": "portled-swagger",'
        ' "usePkceWithAuthorizationCodeGrant": true,'
        ' "additionalQueryStringParams": {"response_mode": "fragment"}})'
    ) in page
    assert "oauth2RedirectUrl: window.location.origin + '/docs/oauth2-redirect'" in page
    assert "clientSecret" not in page


def test_under_a_path_prefix_the_provider_sends_the_browser_back_under_it(
    open_client: OpenClient, api_settings: ApiSettings
) -> None:
    settings = api_settings.model_copy(
        update={"public_url": "https://ledger.example/ledger"}
    )

    page = open_client(settings).get("https://ledger.example/docs").text

    assert (
        "oauth2RedirectUrl: window.location.origin + '/ledger/docs/oauth2-redirect'"
    ) in page


def test_the_redirect_page_hands_the_code_back_to_swagger_ui(
    client: TestClient,
) -> None:
    response = client.get("/docs/oauth2-redirect")

    assert response.status_code == 200
    assert "window.opener.swaggerUIRedirectOauth2" in response.text
