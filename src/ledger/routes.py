"""The caller's operations and balance snapshots (docs/api.md#ledger-and-portfolio)."""

from collections.abc import Callable, Coroutine
from datetime import date
from http import HTTPStatus
from typing import Annotated, Any, ClassVar
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import TypeAdapter

from src.api.openapi import ACCESS_TOKEN, conflict_responses, error_responses
from src.api.pagination import CursorPagination, Page
from src.api.schemas import IdempotencyKey
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.common.errors import (
    IDEMPOTENCY_KEY_REUSED,
    INSUFFICIENT_QUANTITY,
    INVALID_VARIANT,
    LOT_ALLOCATION_CONFLICT,
    LOT_NOT_AVAILABLE,
    MISSING,
    OPENING_EXISTS,
    STALE_REVISION,
)
from src.db.uow import UnitOfWork
from src.ledger import schemas, service

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)
_ABOUT_A_RECORD = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.NOT_FOUND,
    HTTPStatus.SERVICE_UNAVAILABLE,
)
_REPLAYED_HEADER = "Idempotent-Replayed"
_REPLAYED = {_REPLAYED_HEADER: "true"}
_REPLAY_HEADERS = {
    _REPLAYED_HEADER: {
        "description": "Sent only when an Idempotency-Key replays the first response.",
        "schema": {"type": "string", "enum": ["true"]},
    }
}
_POSTED: dict[int | str, dict[str, object]] = {
    **_ABOUT_A_RECORD,
    **conflict_responses(
        IDEMPOTENCY_KEY_REUSED,
        INSUFFICIENT_QUANTITY,
        LOT_NOT_AVAILABLE,
        LOT_ALLOCATION_CONFLICT,
    ),
    service.POSTED.value: {
        "description": "The operation as it was posted, or as it was first posted.",
        "headers": _REPLAY_HEADERS,
    },
}
_CORRECTED: dict[int | str, dict[str, object]] = {
    **_ABOUT_A_RECORD,
    **conflict_responses(
        IDEMPOTENCY_KEY_REUSED,
        STALE_REVISION,
        INSUFFICIENT_QUANTITY,
        LOT_NOT_AVAILABLE,
        LOT_ALLOCATION_CONFLICT,
    ),
    service.POSTED.value: {
        "description": "The operation as it was corrected, or as it was first"
        " corrected, with the balances the correction changes.",
        "headers": _REPLAY_HEADERS,
    },
}


_RECORDED: dict[int | str, dict[str, object]] = {
    **_ABOUT_A_RECORD,
    **conflict_responses(
        OPENING_EXISTS, INSUFFICIENT_QUANTITY, LOT_ALLOCATION_CONFLICT
    ),
}


class OperationRoute(APIRoute):
    """Names a body's fields relative to the operation, as the core names them.

    Pydantic puts the variant's ``type`` in each location, as in
    ``transfer.fees.0.quantity``, and the core says ``fees.0.quantity``
    (docs/api.md#errors). The operation is the body itself, or at
    ``operation_at`` inside it.
    """

    operation_at: ClassVar[tuple[str, ...]] = ("body",)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_naming_fields_in_the_operation(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as invalid:
                raise RequestValidationError(
                    [
                        _in_the_operation(error, self.operation_at)
                        for error in invalid.errors()
                    ],
                    body=invalid.body,
                ) from None

        return handle_naming_fields_in_the_operation


class CorrectionRoute(OperationRoute):
    """Names the fields of a correction's ``replace`` as those of the operation:
    a field has the same path whichever check refuses it."""

    operation_at = ("body", "replace")


def _in_the_operation(
    error: dict[str, Any], operation_at: tuple[str, ...]
) -> dict[str, Any]:
    location = tuple(error["loc"])
    if location == operation_at and error["type"] == "union_tag_invalid":
        return {**error, "type": INVALID_VARIANT, "loc": ("body", "type")}
    if location == operation_at and error["type"] == "union_tag_not_found":
        return {**error, "type": MISSING, "loc": ("body", "type")}
    match location[len(operation_at) :]:
        # Inside the operation, the first step is the variant's tag.
        case (str(), *inside) if location[: len(operation_at)] == operation_at:
            return {**error, "loc": ("body", *inside)}
        case _:
            return error


def ledger_router(
    current_user: CurrentUserDependency, uow: UnitOfWork, public_path: str
) -> APIRouter:
    """``public_path`` is the prefix a proxy serves the API under, which the links to
    a piece of evidence's file name."""
    router = APIRouter(prefix="/api/v1", tags=["ledger"])
    # Only a body that is or holds one operation has its paths renamed.
    operation_bodies = APIRouter(tags=["ledger"], route_class=OperationRoute)
    correction_bodies = APIRouter(tags=["ledger"], route_class=CorrectionRoute)
    caller = Depends(current_user)
    pagination = CursorPagination(TypeAdapter(tuple[date, UUID]))
    imports_url = f"{public_path}{service.IMPORTS_URL}"

    @operation_bodies.post(
        "/operations",
        status_code=service.POSTED,
        response_model=schemas.Operation,
        openapi_extra=ACCESS_TOKEN,
        responses=_POSTED,
    )
    async def create_operation(
        user: Annotated[CurrentUser, caller],
        operation: Annotated[schemas.OperationRequest, Body()],
        idempotency_key: Annotated[
            IdempotencyKey | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> JSONResponse:
        """Post one operation. ``type`` selects its variant, and the response
        lists the legs it posted. A retry with the same ``Idempotency-Key`` and
        body gets the first response again, with ``Idempotent-Replayed: true``."""
        reply = await service.create_operation(
            uow, user.owner_id, operation, idempotency_key
        )
        return JSONResponse(
            reply.body,
            status_code=reply.status_code,
            headers=_REPLAYED if reply.replayed else None,
        )

    @correction_bodies.post(
        "/operations/{operation_id}/corrections",
        status_code=service.POSTED,
        response_model=schemas.Correction,
        openapi_extra=ACCESS_TOKEN,
        responses=_CORRECTED,
    )
    async def correct_operation(
        user: Annotated[CurrentUser, caller],
        operation_id: UUID,
        correction: Annotated[schemas.CorrectionRequest, Body()],
        idempotency_key: Annotated[
            IdempotencyKey | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> JSONResponse:
        """Replace the operation with ``replace``, the whole operation as it should
        be, or void it with ``void: true``, as a new revision. ``expected_revision``
        must be its current revision, and ``reason`` says why. Every earlier
        revision stays. The response lists the balances of the accounts the old and
        new legs are at, before and after. A retry with the same
        ``Idempotency-Key`` and body gets the first response again, with
        ``Idempotent-Replayed: true``."""
        reply = await service.correct_operation(
            uow, user.owner_id, operation_id, correction, idempotency_key, imports_url
        )
        return JSONResponse(
            reply.body,
            status_code=reply.status_code,
            headers=_REPLAYED if reply.replayed else None,
        )

    @router.get("/operations", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_operations(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[schemas.OperationFilters, Query()],
    ) -> Page[schemas.Operation]:
        """The caller's operations that match every filter sent, by ``occurred_on``,
        then ID, in ``order``: chronological, or from the newest on."""
        after = (
            None
            if filters.cursor is None
            else pagination.decode(filters.cursor, filters.order)
        )
        found = await service.list_operations(uow, user.owner_id, filters, after)
        page = pagination.page(
            found,
            filters.limit,
            lambda operation: (operation.occurred_on, operation.id),
            filters.order,
        )
        return Page(
            items=[schemas.Operation.model_validate(item) for item in page.items],
            next_cursor=page.next_cursor,
        )

    @router.get(
        "/operations/{operation_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def get_operation(
        user: Annotated[CurrentUser, caller], operation_id: UUID
    ) -> schemas.OperationDetail:
        """The operation as its current revision states it, with every revision
        it has had, the original first, and each piece of evidence of the imports
        that posted it or were linked to it, with its place in the document."""
        return await service.get_operation(
            uow, user.owner_id, operation_id, imports_url
        )

    @router.post(
        "/balance-snapshots",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_RECORDED,
    )
    async def record_snapshot(
        user: Annotated[CurrentUser, caller],
        snapshot: Annotated[schemas.SnapshotRequest, Body()],
    ) -> schemas.BalanceSnapshot:
        """Record an observed end-of-day balance of one account's asset. A second
        opening needs ``adopt_as_opening``, and an earlier date than the current
        one's, which then becomes a checkpoint. A correction names the snapshot
        it supersedes, with a ``reason``."""
        recorded = await service.record_snapshot(uow, user.owner_id, snapshot)
        return schemas.BalanceSnapshot.model_validate(recorded)

    @router.get(
        "/balance-snapshots", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED
    )
    async def list_snapshots(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[schemas.SnapshotFilters, Query()],
    ) -> list[schemas.BalanceSnapshot]:
        """The caller's balance snapshots that match every filter sent, superseded
        ones too, by account, asset, day and ID. Each active statement at a
        ledger-mode account is reconciled with the ledger. Each snapshot has the
        evidence of the imports that recorded it or were linked to it."""
        found = await service.list_snapshots(uow, user.owner_id, filters, imports_url)
        return [schemas.BalanceSnapshot.model_validate(entry) for entry in found]

    router.include_router(operation_bodies)
    router.include_router(correction_bodies)
    return router
