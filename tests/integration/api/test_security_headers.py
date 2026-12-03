"""HTTP security headers (docs/security.md#http-security-headers)."""

import base64
import hashlib
import re
from typing import TYPE_CHECKING

import pytest

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import Browser, OpenBrowser

SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.DOTALL)
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self';"
    " img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)


def directives(policy: str) -> dict[str, list[str]]:
    """Each directive of a Content-Security-Policy, with its sources."""
    return {
        name: sources
        for name, *sources in (directive.split() for directive in policy.split(";"))
    }


@pytest.mark.parametrize(
    "path",
    ["/login", "/static/login.js", "/api/v1/auth/me", "/health/ready", "/missing"],
)
def test_every_response_carries_the_security_headers(
    browser: Browser, path: str
) -> None:
    headers = browser.client.get(path).headers

    assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"


def test_the_api_documentation_has_a_policy_of_its_own(browser: Browser) -> None:
    # Swagger UI loads from a CDN and starts with an inline script. The policy
    # lets in exactly those, and keeps every other restriction.
    response = browser.client.get("/docs")
    policy = directives(response.headers["content-security-policy"])
    [initializer] = INLINE_SCRIPT.findall(response.text)
    digest = hashlib.sha256(initializer.encode()).digest()

    assert response.status_code == 200
    assert policy["default-src"] == ["'none'"]
    assert policy["script-src"] == [
        SWAGGER_UI,
        f"'sha256-{base64.b64encode(digest).decode()}'",
    ]
    assert policy["style-src"] == [SWAGGER_UI]
    assert policy["connect-src"] == ["'self'"]
    assert policy["form-action"] == ["'self'"]
    assert policy["frame-ancestors"] == ["'none'"]
    assert policy["base-uri"] == ["'none'"]


@pytest.mark.parametrize("path", ["/redoc", "/docs/oauth2-redirect"])
def test_swagger_ui_is_the_only_documentation_page(browser: Browser, path: str) -> None:
    # The API has no OAuth2 flow, and ReDoc would need a looser policy.
    assert browser.client.get(path).status_code == 404


def test_over_https_responses_carry_strict_transport_security(
    browser: Browser,
) -> None:
    headers = browser.client.get("/login").headers

    assert headers["strict-transport-security"] == "max-age=31536000"


def test_local_http_mode_sends_no_strict_transport_security(
    open_browser: OpenBrowser, local_api_settings: ApiSettings
) -> None:
    headers = open_browser(local_api_settings).client.get("/login").headers

    assert "strict-transport-security" not in headers


def test_cross_origin_requests_get_no_cors_headers(browser: Browser) -> None:
    response = browser.client.get(
        "/health/ready", headers={"Origin": "https://elsewhere.example"}
    )

    assert "access-control-allow-origin" not in response.headers
