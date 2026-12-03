"""The error envelope that every error response uses (docs/api.md#errors)."""

import logging
from collections.abc import Mapping, Sequence
from http import HTTPStatus

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

INVALID_FIELDS_MESSAGE = "Request has invalid fields."


class FieldError(BaseModel):
    """One invalid field: where it is in the request, and why it is invalid."""

    path: str
    reason: str


class ErrorDetail(BaseModel):
    reason: str
    message: str
    fields: list[FieldError]


class ErrorEnvelope(BaseModel):
    """The body of every error response. OpenAPI publishes it under this name."""

    error: ErrorDetail


def envelope(
    reason: str, message: str, fields: Sequence[FieldError] = ()
) -> dict[str, object]:
    detail = ErrorDetail(reason=reason, message=message, fields=list(fields))
    return ErrorEnvelope(error=detail).model_dump()


class ApiError(Exception):
    """An error answered with the envelope and a reason code from
    docs/api.md#reason-codes."""

    def __init__(
        self,
        status: HTTPStatus,
        reason: str,
        message: str,
        headers: Mapping[str, str] | None = None,
        fields: Sequence[FieldError] = (),
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.message = message
        self.headers = headers
        self.fields = fields


def invalid_fields(fields: Sequence[FieldError]) -> ApiError:
    """422 ``validation_error`` for a rule that request validation can't check,
    such as one that depends on the current time."""
    return ApiError(
        HTTPStatus.UNPROCESSABLE_CONTENT,
        "validation_error",
        INVALID_FIELDS_MESSAGE,
        fields=fields,
    )


async def api_error(_request: Request, error: ApiError) -> JSONResponse:
    return JSONResponse(
        envelope(error.reason, error.message, error.fields),
        status_code=error.status,
        headers=error.headers,
    )


def status_error(
    status: HTTPStatus, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """An error named after its HTTP status, such as ``not_found``,
    ``method_not_allowed`` or ``internal_server_error``."""
    return JSONResponse(
        envelope(status.name.lower(), status.phrase),
        status_code=status,
        headers=headers,
    )


async def invalid_request(
    _request: Request, error: RequestValidationError
) -> JSONResponse:
    """422 ``validation_error``, listing each invalid field and its reason, but never
    the value sent, which can be a password or document text."""
    fields = [
        FieldError(
            path=field_path(detail["type"], detail["loc"]),
            reason=detail["type"],
        )
        for detail in error.errors()
    ]
    return JSONResponse(
        envelope("validation_error", INVALID_FIELDS_MESSAGE, fields),
        status_code=HTTPStatus.UNPROCESSABLE_CONTENT,
    )


def field_path(reason: str, location: Sequence[int | str]) -> str:
    """The dotted path to the field, such as ``lots.0.quantity``. The location's
    first part, which says where the field was sent (body, query, path, header or
    cookie), is left out. An empty path means the whole body."""
    if reason == "json_invalid":
        # FastAPI puts the character offset of the JSON error here. It names no field.
        return ""
    return ".".join(map(str, location[1:]))


async def http_error(_request: Request, error: HTTPException) -> JSONResponse:
    """Errors the framework raises itself, such as an unknown route or method."""
    return status_error(HTTPStatus(error.status_code), error.headers)


def answer_unhandled_errors(app: ASGIApp) -> ASGIApp:
    """Wrap ``app`` so that an exception nothing else handled gets a generic 500.

    The exception goes no further, so the server never logs its traceback: the
    message can quote the request body or an owner's document
    (docs/security.md#logging-and-secrets).
    """

    async def with_unhandled_errors_answered(
        scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        response_started = False

        async def send_and_note_start(message: Message) -> None:
            nonlocal response_started
            response_started |= message["type"] == "http.response.start"
            await send(message)

        try:
            await app(scope, receive, send_and_note_start)
        # The last resort, so it catches everything that reaches it.
        except Exception as unhandled:  # noqa: BLE001
            log_unhandled(scope, unhandled)
            # Once a response has started, no other can be sent. The server closes
            # the connection on the unfinished one.
            if not response_started:
                await status_error(HTTPStatus.INTERNAL_SERVER_ERROR)(
                    scope, receive, send
                )

    return with_unhandled_errors_answered


def log_unhandled(scope: Scope, unhandled: Exception) -> None:
    """Log the route and the exception's class, never its message or the body."""
    logger.error(
        "request.failed",
        extra={
            "route": getattr(scope.get("route"), "path", None),
            "status": HTTPStatus.INTERNAL_SERVER_ERROR.value,
            "reason": "internal_server_error",
            "exception": type(unhandled).__qualname__,
        },
    )
