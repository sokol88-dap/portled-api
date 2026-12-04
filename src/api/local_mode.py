"""Local HTTP mode serves only loopback host names
(docs/security.md#local-http-mode)."""

import re
from http import HTTPStatus

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from src.api.errors import envelope
from src.common.errors import INVALID_HOST
from src.config import LOOPBACK_HOSTS

# A whole Host header: a loopback name, IPv6 in brackets, and an optional port.
# Nothing else is allowed, such as userinfo, a path or a port that isn't a number.
_LOOPBACK_HOST_HEADER = re.compile(
    "(?:{})(?::[0-9]{{1,5}})?".format(
        "|".join(
            re.escape(f"[{host}]" if ":" in host else host)
            for host in sorted(LOOPBACK_HOSTS)
        )
    ),
    re.IGNORECASE,
)


def loopback_hosts_only(app: ASGIApp) -> ASGIApp:
    """Wrap ``app`` so that a request whose ``Host`` isn't a loopback name gets
    ``400 invalid_host``.

    Behind Docker's NAT the client's address can't be checked, so the guard
    relies on the Host header, and Compose publishes the port only on 127.0.0.1.
    """

    async def with_loopback_hosts_only(
        scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http" or is_loopback(Headers(scope=scope).get("host")):
            await app(scope, receive, send)
            return
        refusal = JSONResponse(
            envelope(INVALID_HOST, "Local HTTP mode serves only loopback names."),
            status_code=HTTPStatus.BAD_REQUEST,
        )
        await refusal(scope, receive, send)

    return with_loopback_hosts_only


def is_loopback(host: str | None) -> bool:
    """Whether a ``Host`` header, with or without its port, names a loopback host."""
    return host is not None and _LOOPBACK_HOST_HEADER.fullmatch(host) is not None
