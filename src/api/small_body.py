"""Routes that take only a small request body (docs/security.md#rate-limiting)."""

from collections.abc import Callable, Coroutine
from http import HTTPStatus
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.types import Message

from src.api.errors import ApiError

# Enough for a sign-in form: the longest password users create accepts, 1024
# characters, at 12 bytes each when four UTF-8 bytes are percent-encoded, plus
# the login, the token and the field names. A test signs in with exactly that.
MAX_BODY_BYTES = 16_384


class SmallBodyRoute(APIRoute):
    """A route that reads at most ``MAX_BODY_BYTES`` of body, and answers
    ``413 content_too_large`` for more, before anything parses it.

    Otherwise a form route would parse any body it is sent, and Starlette would
    spool a multipart file part of any size to disk.
    """

    # The signature is APIRoute's own, Any included.
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_small_body(request: Request) -> Response:
            return await handle(await with_small_body(request))

        return handle_small_body


async def with_small_body(request: Request) -> Request:
    """``request``, its body read and replayed, or ``ApiError`` if it holds more
    than ``MAX_BODY_BYTES``. A ``Content-Length`` over the limit is refused unread."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise content_too_large()
    body = bytearray()
    async for chunk in request.stream():
        # Checked before copying: one chunk can be larger than the whole limit.
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise content_too_large()
        body += chunk
    replayed = False

    async def receive() -> Message:
        nonlocal replayed
        if replayed:
            return await request.receive()
        replayed = True
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    return Request(request.scope, receive)


def content_too_large() -> ApiError:
    return ApiError(
        HTTPStatus.CONTENT_TOO_LARGE,
        "content_too_large",
        f"The request body is larger than {MAX_BODY_BYTES} bytes.",
    )
