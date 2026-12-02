"""The request ID, which every log line written while serving a request carries
(docs/operations.md#observability)."""

from starlette.types import ASGIApp, Receive, Scope, Send

from portfolio_ledger.common.ids import new_id
from portfolio_ledger.logging import REQUEST_ID


def assign_request_id(app: ASGIApp) -> ASGIApp:
    """Wrap ``app`` so that ``REQUEST_ID`` holds a new ID while it serves a request."""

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
