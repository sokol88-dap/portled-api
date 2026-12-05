"""The error envelope that every error response uses (docs/api.md#errors)."""

import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from http import HTTPStatus
from typing import cast
from uuid import UUID

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.common.errors import (
    ASSET_IDENTIFIER_EXISTS,
    EXTRA_FORBIDDEN,
    INTERNAL_SERVER_ERROR,
    OWNER_OVERRIDE_FORBIDDEN,
    VALIDATION_ERROR,
    AssetIdentifierExists,
    InvalidFields,
    NotFound,
)

logger = logging.getLogger(__name__)

INVALID_FIELDS_MESSAGE = "Request has invalid fields."
# The owner comes from the access token. A request that names one is refused
# wherever it does (docs/security.md#owner-override).
OWNER_ID = "owner_id"


class FieldError(BaseModel):
    """One invalid field: where it is in the request, and why it is invalid."""

    path: str
    reason: str


class ErrorDetail(BaseModel):
    reason: str
    message: str
    fields: list[FieldError]
    # Only with asset_identifier_exists: the asset that has the identifier.
    asset_id: UUID | None = None


class ErrorEnvelope(BaseModel):
    """The body of every error response. OpenAPI publishes it under this name."""

    error: ErrorDetail


def envelope(
    reason: str,
    message: str,
    fields: Sequence[FieldError] = (),
    asset_id: UUID | None = None,
) -> dict[str, object]:
    """The body of an error response. ``asset_id`` is left out unless given."""
    detail = ErrorDetail(
        reason=reason, message=message, fields=list(fields), asset_id=asset_id
    )
    return ErrorEnvelope(error=detail).model_dump(mode="json", exclude_none=True)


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
        VALIDATION_ERROR,
        INVALID_FIELDS_MESSAGE,
        fields=fields,
    )


async def api_error(_request: Request, error: ApiError) -> JSONResponse:
    return JSONResponse(
        envelope(error.reason, error.message, error.fields),
        status_code=error.status,
        headers=error.headers,
    )


async def not_found(_request: Request, _error: NotFound) -> JSONResponse:
    """404 ``not_found``, the answer to a route that doesn't exist too, so another
    owner's record looks like no record at all."""
    return status_error(HTTPStatus.NOT_FOUND)


async def refused_fields(request: Request, error: InvalidFields) -> JSONResponse:
    return await api_error(
        request,
        invalid_fields(
            [FieldError(path=path, reason=reason) for path, reason in error.fields]
        ),
    )


async def asset_identifier_exists(
    _request: Request, error: AssetIdentifierExists
) -> JSONResponse:
    """409 ``asset_identifier_exists``, naming the asset that has the identifier."""
    return JSONResponse(
        envelope(
            ASSET_IDENTIFIER_EXISTS,
            "An identifier sent belongs to another asset.",
            asset_id=error.asset_id,
        ),
        status_code=HTTPStatus.CONFLICT,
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
    the value sent, which can be a password or document text.

    Every ``owner_id`` key in the body is listed as an owner override
    (docs/security.md#owner-override). Pydantic names one only where a model
    refuses it as an unknown field, not inside an unknown field or a value of the
    wrong type, so a JSON body is searched instead, and each one found is listed
    by its place in the body, after the other fields. Pydantic's own location
    would add a union variant's name, which is no key of the body. A form isn't
    searched, so Pydantic's listing of one in a form stays.

    A field refused twice for one reason is listed once: the owner guard and the
    query-string model both refuse an ``owner_id`` in the query string.
    """
    searched = isinstance(error.body, dict | list)
    fields: list[FieldError] = []
    # By location, not by dotted path: a key may itself contain a dot.
    listed: set[tuple[tuple[int | str, ...], str]] = set()
    for detail in error.errors():
        location = detail["loc"]
        reason = field_reason(detail["type"], location)
        found_by_search = searched and location[0] == "body"
        if reason == OWNER_OVERRIDE_FORBIDDEN and found_by_search:
            continue
        if (tuple(location), reason) in listed:
            continue
        listed.add((tuple(location), reason))
        fields.append(
            FieldError(path=field_path(detail["type"], location), reason=reason)
        )
    fields += [
        FieldError(path=".".join(location), reason=OWNER_OVERRIDE_FORBIDDEN)
        for location in owner_id_locations(error.body)
    ]
    return JSONResponse(
        envelope(VALIDATION_ERROR, INVALID_FIELDS_MESSAGE, fields),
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


def field_reason(reason: str, location: Sequence[int | str]) -> str:
    """Pydantic's error type, except for an ``owner_id`` that a model refuses as an
    unknown field: it is an attempt to act as another owner, so it gets a reason
    of its own."""
    if reason == EXTRA_FORBIDDEN and location[-1] == OWNER_ID:
        return OWNER_OVERRIDE_FORBIDDEN
    return reason


def owner_id_locations(value: object) -> Iterator[tuple[str, ...]]:
    """Where each ``owner_id`` key is inside ``value``, a decoded JSON body,
    relative to it, including one inside another's value. Array indexes are
    written as text, as in a field's path.

    It walks with a stack of its own, not by recursion: JSON can nest deeper than
    Python's recursion limit, and a body is whatever was sent.
    """
    path: list[str] = []
    branches = [iter(members(value))]
    while branches:
        member = next(branches[-1], None)
        if member is None:
            branches.pop()
            if branches:
                path.pop()
            continue
        key, inner = member
        if key == OWNER_ID:
            yield (*path, OWNER_ID)
        path.append(str(key))
        branches.append(iter(members(inner)))


def members(value: object) -> Iterable[tuple[int | str, object]]:
    """The keys and values of a JSON object, the indexes and items of an array, or
    nothing for any other value."""
    if isinstance(value, dict):
        # Decoded JSON, so the keys are strings.
        return cast(dict[str, object], value).items()
    if isinstance(value, list):
        return enumerate(cast(list[object], value))
    return ()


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
            "reason": INTERNAL_SERVER_ERROR,
            "exception": type(unhandled).__qualname__,
        },
    )
