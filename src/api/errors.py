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

from src.api.schemas import AccountHolder, Date, TotalStr
from src.common.errors import (
    ASSET_IDENTIFIER_EXISTS,
    ATTEMPT_MISMATCH,
    CANDIDATE_ALREADY_LINKED,
    CHUNK_CONFLICT,
    CHUNK_OUT_OF_ORDER,
    CHUNKS_MISSING,
    CLOUD_PROCESSING_DISABLED,
    EXTRA_FORBIDDEN,
    IDEMPOTENCY_KEY_REUSED,
    IMPORT_ALREADY_COMMITTED,
    IMPORT_NOT_IN_REVIEW,
    INSUFFICIENT_QUANTITY,
    INTERNAL_SERVER_ERROR,
    LEASE_LOST,
    LOT_ALLOCATION_CONFLICT,
    LOT_NOT_AVAILABLE,
    OBJECT_STORE_UNAVAILABLE,
    OPENING_EXISTS,
    ORIGINAL_UNAVAILABLE,
    OWNER_OVERRIDE_FORBIDDEN,
    STALE_REVISION,
    UNRESOLVED_ITEMS,
    VALIDATION_ERROR,
    AssetIdentifierExists,
    AttemptMismatch,
    CandidateAlreadyLinked,
    ChunkConflict,
    ChunkOutOfOrder,
    ChunksMissing,
    CloudProcessingDisabled,
    IdempotencyKeyReused,
    ImportAlreadyCommitted,
    ImportNotInReview,
    InvalidFields,
    LeaseLost,
    NotFound,
    ObjectStoreUnavailable,
    OriginalUnavailable,
    UnresolvedItems,
    status_reason,
)
from src.ledger.core.balances import OpeningExists
from src.ledger.core.corrections import StaleRevision
from src.ledger.core.invariants import (
    InsufficientQuantity,
    LotAllocationConflict,
    LotNotAvailable,
)
from src.ledger.core.movements import Bucket

logger = logging.getLogger(__name__)

INVALID_FIELDS_MESSAGE = "Request has invalid fields."
OWNER_ID = "owner_id"


class FieldError(BaseModel):
    """One invalid field: where it is in the request, and why it is invalid."""

    path: str
    reason: str


class Shortfall(BaseModel):
    """The holder's bucket of an asset that would end ``on`` with ``quantity``
    units too few."""

    holder: AccountHolder
    asset_id: UUID
    bucket: Bucket
    on: Date
    quantity: TotalStr


class ErrorDetail(BaseModel):
    reason: str
    message: str
    fields: list[FieldError]
    asset_id: UUID | None = None
    shortfall: Shortfall | None = None
    operation_ids: list[UUID] | None = None
    current_revision: int | None = None
    lease_status: str | None = None
    next_chunk_no: int | None = None
    item_ids: list[UUID] | None = None


class ErrorEnvelope(BaseModel):
    """The body of every error response. OpenAPI publishes it under this name."""

    error: ErrorDetail


def envelope(
    reason: str,
    message: str,
    fields: Sequence[FieldError] = (),
    asset_id: UUID | None = None,
    shortfall: Shortfall | None = None,
    operation_ids: Sequence[UUID] | None = None,
    current_revision: int | None = None,
    lease_status: str | None = None,
    next_chunk_no: int | None = None,
    item_ids: Sequence[UUID] | None = None,
) -> dict[str, object]:
    detail = ErrorDetail(
        reason=reason,
        message=message,
        fields=list(fields),
        asset_id=asset_id,
        shortfall=shortfall,
        operation_ids=None if operation_ids is None else list(operation_ids),
        current_revision=current_revision,
        lease_status=lease_status,
        next_chunk_no=next_chunk_no,
        item_ids=None if item_ids is None else list(item_ids),
    )
    return ErrorEnvelope(error=detail).model_dump(mode="json", exclude_none=True)


class ApiError(Exception):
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
    """Also the answer to an unknown route, so another owner's record looks absent."""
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
    return JSONResponse(
        envelope(
            ASSET_IDENTIFIER_EXISTS,
            "An identifier sent belongs to another asset.",
            asset_id=error.asset_id,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def idempotency_key_reused(
    _request: Request, _error: IdempotencyKeyReused
) -> JSONResponse:
    return JSONResponse(
        envelope(
            IDEMPOTENCY_KEY_REUSED, "This Idempotency-Key was sent with another body."
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def lot_not_available(_request: Request, _error: LotNotAvailable) -> JSONResponse:
    return JSONResponse(
        envelope(
            LOT_NOT_AVAILABLE,
            "A lot allocation would draw more than the lot's portion at that holder.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def lot_allocation_conflict(
    _request: Request, error: LotAllocationConflict
) -> JSONResponse:
    return JSONResponse(
        envelope(
            LOT_ALLOCATION_CONFLICT,
            "The change would break the lot allocations of later operations.",
            operation_ids=error.operation_ids,
            item_ids=error.item_ids or None,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def stale_revision(_request: Request, error: StaleRevision) -> JSONResponse:
    return JSONResponse(
        envelope(
            STALE_REVISION,
            "expected_revision isn't the current revision.",
            current_revision=error.current_revision,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def opening_exists(_request: Request, _error: OpeningExists) -> JSONResponse:
    return JSONResponse(
        envelope(
            OPENING_EXISTS,
            "The account already has an opening for this asset. Adopt an earlier"
            " one with adopt_as_opening, or correct it with supersedes_id.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def original_unavailable(
    _request: Request, _error: OriginalUnavailable
) -> JSONResponse:
    return JSONResponse(
        envelope(
            ORIGINAL_UNAVAILABLE,
            "The stored original is missing or damaged. Upload the same file again,"
            " or ask the operator to restore it.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def object_store_unavailable(
    _request: Request, _error: ObjectStoreUnavailable
) -> JSONResponse:
    """Only uploads and downloads reach the store, so only they get this."""
    return JSONResponse(
        envelope(
            OBJECT_STORE_UNAVAILABLE, "The object store can't be reached. Retry later."
        ),
        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
    )


async def import_not_in_review(
    _request: Request, _error: ImportNotInReview
) -> JSONResponse:
    return JSONResponse(
        envelope(IMPORT_NOT_IN_REVIEW, "The import isn't waiting for its review."),
        status_code=HTTPStatus.CONFLICT,
    )


async def import_already_committed(
    _request: Request, _error: ImportAlreadyCommitted
) -> JSONResponse:
    return JSONResponse(
        envelope(
            IMPORT_ALREADY_COMMITTED,
            "The import was already committed. Nothing was posted again.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def unresolved_items(_request: Request, error: UnresolvedItems) -> JSONResponse:
    return JSONResponse(
        envelope(
            UNRESOLVED_ITEMS,
            "These items need your decision, or have a new proposal. Read the import"
            " again.",
            item_ids=error.item_ids,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def candidate_already_linked(
    _request: Request, _error: CandidateAlreadyLinked
) -> JSONResponse:
    return JSONResponse(
        envelope(
            CANDIDATE_ALREADY_LINKED,
            "Another item of the import is linked to this record.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def lease_lost(_request: Request, error: LeaseLost) -> JSONResponse:
    return JSONResponse(
        envelope(
            LEASE_LOST,
            "The lease is no longer this job's. Drop the job.",
            lease_status=error.lease_status,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def attempt_mismatch(_request: Request, _error: AttemptMismatch) -> JSONResponse:
    return JSONResponse(
        envelope(ATTEMPT_MISMATCH, "The body names another attempt than the lease's."),
        status_code=HTTPStatus.CONFLICT,
    )


async def chunk_conflict(_request: Request, _error: ChunkConflict) -> JSONResponse:
    return JSONResponse(
        envelope(
            CHUNK_CONFLICT, "The chunk was saved with other content. Drop the job."
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def chunk_out_of_order(_request: Request, error: ChunkOutOfOrder) -> JSONResponse:
    return JSONResponse(
        envelope(
            CHUNK_OUT_OF_ORDER,
            "Chunks are saved in order. Send the next one first.",
            next_chunk_no=error.next_chunk_no,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def chunks_missing(_request: Request, error: ChunksMissing) -> JSONResponse:
    return JSONResponse(
        envelope(
            CHUNKS_MISSING,
            "The completion names another number of chunks than are saved.",
            next_chunk_no=error.next_chunk_no,
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def cloud_processing_disabled(
    _request: Request, _error: CloudProcessingDisabled
) -> JSONResponse:
    return JSONResponse(
        envelope(
            CLOUD_PROCESSING_DISABLED,
            "The owner withdrew cloud processing, and the job has failed. Drop it.",
        ),
        status_code=HTTPStatus.CONFLICT,
    )


async def insufficient_quantity(
    _request: Request, error: InsufficientQuantity
) -> JSONResponse:
    short = error.shortfall
    return JSONResponse(
        envelope(
            INSUFFICIENT_QUANTITY,
            "The change would leave a balance below zero at the end of a day.",
            shortfall=Shortfall(
                holder=AccountHolder(account_id=short.account_id),
                asset_id=short.asset_id,
                bucket=short.bucket,
                on=short.on,
                quantity=short.quantity,
            ),
        ),
        status_code=HTTPStatus.CONFLICT,
    )


def status_error(
    status: HTTPStatus, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        envelope(status_reason(status), status.phrase),
        status_code=status,
        headers=headers,
    )


async def invalid_request(
    _request: Request, error: RequestValidationError
) -> JSONResponse:
    """422 ``validation_error`` naming each invalid field, never the value sent.

    Pydantic misses an ``owner_id`` inside an unknown field or a wrongly typed
    value, so a JSON body is searched for every one instead.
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
    if reason == "json_invalid":
        # FastAPI's location here is a character offset, not a field.
        return ""
    return ".".join(map(str, location[1:]))


def field_reason(reason: str, location: Sequence[int | str]) -> str:
    if reason == EXTRA_FORBIDDEN and location[-1] == OWNER_ID:
        return OWNER_OVERRIDE_FORBIDDEN
    return reason


def owner_id_locations(value: object) -> Iterator[tuple[str, ...]]:
    """Walk with a stack, not recursion: JSON can nest past the recursion limit."""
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
    if isinstance(value, dict):
        # Decoded JSON, so the keys are strings.
        return cast(dict[str, object], value).items()
    if isinstance(value, list):
        return enumerate(cast(list[object], value))
    return ()


async def http_error(_request: Request, error: HTTPException) -> JSONResponse:
    return status_error(HTTPStatus(error.status_code), error.headers)


def answer_unhandled_errors(app: ASGIApp) -> ASGIApp:
    """Answer an unhandled exception with a bare 500, never logging its traceback."""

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
            if not response_started:
                await status_error(HTTPStatus.INTERNAL_SERVER_ERROR)(
                    scope, receive, send
                )

    return with_unhandled_errors_answered


def log_unhandled(scope: Scope, unhandled: Exception) -> None:
    """Never log the message: it can quote the request body or a document."""
    logger.error(
        "request.failed",
        extra={
            "route": getattr(scope.get("route"), "path", None),
            "status": HTTPStatus.INTERNAL_SERVER_ERROR.value,
            "reason": INTERNAL_SERVER_ERROR,
            "exception": type(unhandled).__qualname__,
        },
    )
