"""Swagger UI at ``/docs``, which signs in through the identity provider."""

import base64
import hashlib
import re
from urllib.parse import urlsplit

from fastapi import APIRouter
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse

SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
FAVICON = "https://fastapi.tiangolo.com/img/favicon.png"
# The provider's client allows exactly this redirect under the public URL.
OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
# Fragment mode keeps the code out of every server and proxy log.
_SIGN_IN = {
    "usePkceWithAuthorizationCodeGrant": True,
    "additionalQueryStringParams": {"response_mode": "fragment"},
}
_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)


def documentation_router(
    title: str, openapi_url: str, client_id: str, issuer: str, public_path: str
) -> APIRouter:
    """Swagger UI that signs in at ``issuer`` as ``client_id`` with PKCE.

    The redirect lies under ``public_path``, the prefix a proxy serves the API under.
    """
    beside_the_page = openapi_url.removeprefix("/")
    page = bytes(
        get_swagger_ui_html(
            openapi_url=beside_the_page,
            title=f"{title} - Swagger UI",
            oauth2_redirect_url=public_path + OAUTH2_REDIRECT_PATH,
            init_oauth={"clientId": client_id, **_SIGN_IN},
        ).body
    )
    redirect_page = bytes(get_swagger_ui_oauth2_redirect_html().body)
    page_headers = {"Content-Security-Policy": documentation_policy(page, issuer)}
    redirect_headers = {"Content-Security-Policy": redirect_policy(redirect_page)}
    router = APIRouter(include_in_schema=False)

    @router.get("/docs")
    def documentation() -> HTMLResponse:
        return HTMLResponse(page, headers=page_headers)

    @router.get(OAUTH2_REDIRECT_PATH)
    def oauth2_redirect() -> HTMLResponse:
        return HTMLResponse(redirect_page, headers=redirect_headers)

    return router


def documentation_policy(page: bytes, issuer: str) -> str:
    """Allow Swagger UI's CDN, its inline script by hash, and calls to the provider."""
    provider = "{0.scheme}://{0.netloc}".format(urlsplit(issuer))
    return "; ".join(
        [
            "default-src 'none'",
            f"script-src {SWAGGER_UI} {_script_hashes(page)}",
            f"style-src {SWAGGER_UI}",
            f"img-src 'self' data: {FAVICON}",
            f"connect-src 'self' {provider}",
            "form-action 'self'",
            "frame-ancestors 'none'",
            "base-uri 'none'",
        ]
    )


def redirect_policy(page: bytes) -> str:
    return "; ".join(
        [
            "default-src 'none'",
            f"script-src {_script_hashes(page)}",
            "frame-ancestors 'none'",
            "base-uri 'none'",
        ]
    )


def _script_hashes(page: bytes) -> str:
    return " ".join(
        f"'sha256-{base64.b64encode(hashlib.sha256(script).digest()).decode()}'"
        for script in _INLINE_SCRIPT.findall(page)
    )
