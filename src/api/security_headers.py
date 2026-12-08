"""HTTP security headers on every response (docs/security.md#http-security-headers)."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self';"
    " img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
# No includeSubDomains: it would force HTTPS on the owner's other sites.
STRICT_TRANSPORT_SECURITY = "max-age=31536000"


def security_headers(app: ASGIApp, *, over_https: bool) -> ASGIApp:

    async def with_security_headers(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
                if over_https:
                    headers["Strict-Transport-Security"] = STRICT_TRANSPORT_SECURITY
            await send(message)

        await app(scope, receive, send_with_headers)

    return with_security_headers
