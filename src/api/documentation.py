"""The interactive API documentation at ``/docs``, with a content policy of its
own (docs/security.md#http-security-headers)."""

import base64
import hashlib
import re

from fastapi import APIRouter
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse

# Where FastAPI's page loads Swagger UI's script and style sheet, and its icon.
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
FAVICON = "https://fastapi.tiangolo.com/img/favicon.png"
_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)


def documentation_router(title: str, openapi_url: str) -> APIRouter:
    """``GET /docs``: Swagger UI for the schema at ``openapi_url``, which sits
    beside it at the root, such as ``/openapi.json``."""
    # Named relative to the page, so under a path prefix, such as /ledger/docs,
    # the browser loads /ledger/openapi.json. The page stays the same for every
    # prefix, and so does the hash of its inline script.
    beside_the_page = openapi_url.removeprefix("/")
    page = bytes(
        get_swagger_ui_html(
            openapi_url=beside_the_page, title=f"{title} - Swagger UI"
        ).body
    )
    headers = {"Content-Security-Policy": documentation_policy(page)}
    router = APIRouter(include_in_schema=False)

    @router.get("/docs")
    def documentation() -> HTMLResponse:
        return HTMLResponse(page, headers=headers)

    return router


def documentation_policy(page: bytes) -> str:
    """The policy of every other page, except that Swagger UI's files may load
    from its CDN, and the inline script that starts it may run, by its hash.
    The page never changes, so neither does the hash."""
    initializers = " ".join(
        f"'sha256-{base64.b64encode(hashlib.sha256(script).digest()).decode()}'"
        for script in _INLINE_SCRIPT.findall(page)
    )
    return "; ".join(
        [
            "default-src 'none'",
            f"script-src {SWAGGER_UI} {initializers}",
            f"style-src {SWAGGER_UI}",
            f"img-src 'self' data: {FAVICON}",
            "connect-src 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
            "base-uri 'none'",
        ]
    )
