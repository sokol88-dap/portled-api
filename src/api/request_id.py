"""Tag every log line written while serving a request with its request ID."""

from starlette.types import ASGIApp, Receive, Scope, Send

from src.common.ids import new_id
from src.logging import REQUEST_ID


def assign_request_id(app: ASGIApp) -> ASGIApp:

    async def with_request_id(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        token = REQUEST_ID.set(str(new_id()))
        try:
            await app(scope, receive, send)
        finally:
            REQUEST_ID.reset(token)

    return with_request_id
