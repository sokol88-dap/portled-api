"""Local HTTP mode serves only loopback host names, and the aliases it is given."""

import re
from collections.abc import Collection
from http import HTTPStatus

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from src.api.errors import envelope
from src.common.errors import INVALID_HOST
from src.config import LOOPBACK_HOSTS


def host_header(names: Collection[str]) -> re.Pattern[str]:
    """A whole ``Host`` header: one of ``names``, and an optional numeric port."""
    return re.compile(
        "(?:{})(?::[0-9]{{1,5}})?".format(
            "|".join(
                re.escape(f"[{name}]" if ":" in name else name)
                for name in sorted(names)
            )
        ),
        re.IGNORECASE,
    )


def loopback_hosts_only(app: ASGIApp, aliases: Collection[str] = ()) -> ASGIApp:
    """Refuse any other Host: behind Docker's NAT the client can't be checked.
    An alias is one DNS label, which no browser resolves to this host."""
    served = host_header(LOOPBACK_HOSTS | set(aliases))

    def is_served(host: str | None) -> bool:
        return host is not None and served.fullmatch(host) is not None

    async def with_loopback_hosts_only(
        scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http" or is_served(Headers(scope=scope).get("host")):
            await app(scope, receive, send)
            return
        refusal = JSONResponse(
            envelope(INVALID_HOST, "Local HTTP mode serves only loopback names."),
            status_code=HTTPStatus.BAD_REQUEST,
        )
        await refusal(scope, receive, send)

    return with_loopback_hosts_only
