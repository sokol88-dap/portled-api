"""The interactive API documentation at ``/docs``, which signs in through the
identity provider (docs/api.md#openapi)."""

import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from fastapi.testclient import TestClient

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import OpenClient

# How Swagger UI's inline script names the schema it loads, and where the
# provider sends the browser back.
SCHEMA_URL = re.compile(r"url: '([^']+)'")


def test_the_documentation_loads_the_schema_from_beside_itself(
    client: TestClient,
) -> None:
    # A relative address, so under a path prefix such as /ledger/docs the schema
    # is /ledger/openapi.json, as FastAPI's own page made it.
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
    """The authorization code flow with PKCE, as a public client: no secret is
    ever in the page. The code comes back in the fragment, which never reaches
    the server, so no log can hold it."""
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
    """The realm registers <PORTLED_PUBLIC_URL>/docs/oauth2-redirect, prefix
    included, and the proxy strips the prefix on the way in."""
    settings = api_settings.model_copy(
        update={"public_url": "https://ledger.example/ledger"}
    )

    # As the proxy passes it on: without the prefix.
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
