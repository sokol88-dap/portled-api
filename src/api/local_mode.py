"""Local HTTP mode serves only loopback host names."""

import re
from http import HTTPStatus

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from src.api.errors import envelope
from src.common.errors import INVALID_HOST
from src.config import LOOPBACK_HOSTS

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
    """Refuse a non-loopback Host: behind Docker's NAT the client can't be checked."""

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
    return host is not None and _LOOPBACK_HOST_HEADER.fullmatch(host) is not None
