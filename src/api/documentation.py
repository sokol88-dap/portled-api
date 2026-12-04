"""The interactive API documentation at ``/docs``, which signs in through the
identity provider, each page with a content policy of its own
(docs/security.md#http-security-headers)."""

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

# Where FastAPI's page loads Swagger UI's script and style sheet, and its icon.
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
FAVICON = "https://fastapi.tiangolo.com/img/favicon.png"
# Where the identity provider sends the browser back with the authorization
# code. The provider's client allows exactly this address under the public URL.
OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
# The code comes back in the URL's fragment, which a browser never sends to a
# server, so no access log or proxy on the way can record it. The redirect page
# reads the fragment.
_SIGN_IN = {
    "usePkceWithAuthorizationCodeGrant": True,
    "additionalQueryStringParams": {"response_mode": "fragment"},
}
_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)


def documentation_router(
    title: str, openapi_url: str, client_id: str, issuer: str, public_path: str
) -> APIRouter:
    """``GET /docs``: Swagger UI for the schema at ``openapi_url``, which sits
    beside it at the root, such as ``/openapi.json``.

    Its Authorize button signs in at ``issuer`` as the public client
    ``client_id``, with the authorization code flow and PKCE, and sends the
    access token it gets as a Bearer token. ``GET /docs/oauth2-redirect`` takes
    the code back.

    The browser is sent back under ``public_path``, the prefix a proxy serves
    the API under, which the provider's client registers: behind a proxy that
    serves the API at ``https://ledger.example/ledger``, the callback is
    ``/ledger/docs/oauth2-redirect``.
    """
    # Named relative to the page, so under a path prefix, such as /ledger/docs,
    # the browser loads /ledger/openapi.json.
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
    """The policy of every other page, except that Swagger UI's files may load
    from its CDN, the inline script that starts it may run, by its hash, and the
    page may call the identity provider, for its discovery document and its token
    endpoint. The page never changes, so neither does the hash."""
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
    """The redirect page runs only its own inline script, which hands the code to
    the Swagger UI window that opened it."""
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
