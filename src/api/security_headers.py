"""HTTP security headers on every response (docs/security.md#http-security-headers)."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# connect-src lets the page's own script call this origin's API. Without it,
# default-src 'none' blocks fetch(), and the sign-out button does nothing.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self';"
    " img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
# Without includeSubDomains, which would bind every other site under the
# owner's domain to HTTPS too.
STRICT_TRANSPORT_SECURITY = "max-age=31536000"


def security_headers(app: ASGIApp, *, over_https: bool) -> ASGIApp:
    """Wrap ``app`` so that every response carries the security headers, and
    ``Strict-Transport-Security`` when the API is served ``over_https``."""

    async def with_security_headers(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                # A page with a policy of its own, such as /docs, keeps it.
                headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
                if over_https:
                    headers["Strict-Transport-Security"] = STRICT_TRANSPORT_SECURITY
            await send(message)

        await app(scope, receive, send_with_headers)

    return with_security_headers
