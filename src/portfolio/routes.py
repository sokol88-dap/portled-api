"""The caller's holdings (docs/api.md#ledger-and-portfolio)."""

from http import HTTPStatus
from operator import attrgetter
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import TypeAdapter

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.api.pagination import CursorPagination, Page
from src.api.schemas import AccountHolder
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.db.uow import UnitOfWork
from src.portfolio import service
from src.portfolio.schemas import (
    LotHolding,
    LotQuery,
    Position,
    PositionQuery,
    Positions,
)

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)


def portfolio_router(current_user: CurrentUserDependency, uow: UnitOfWork) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["portfolio"])
    caller = Depends(current_user)
    pagination = CursorPagination(TypeAdapter(tuple[UUID, UUID]))

    @router.get("/positions", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_positions(
        user: Annotated[CurrentUser, caller],
        query: Annotated[PositionQuery, Query()],
    ) -> Positions:
        """The native quantity of each asset at each account at the end of
        ``as_of``, by account, then asset."""
        found = await service.positions(uow, user.owner_id, query)
        return Positions(
            as_of=query.as_of,
            positions=[
                Position(
                    holder=AccountHolder(account_id=position.account_id),
                    asset_id=position.asset_id,
                    quantity=position.balance.quantity,
                    history_status=position.balance.history_status,
                )
                for position in found
            ],
        )

    @router.get("/lots", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_lots(
        user: Annotated[CurrentUser, caller], query: Annotated[LotQuery, Query()]
    ) -> Page[LotHolding]:
        """The asset's units at each holder at the end of ``as_of``: each lot's
        portion, then the units no lot accounts for, by reason. By holder, then
        lot; a transit holder's place is its transfer's ID."""
        after = None if query.cursor is None else pagination.decode(query.cursor)
        found = await service.lots(uow, user.owner_id, query, after)
        page = pagination.page(found, query.limit, attrgetter("place"))
        return Page(
            items=[LotHolding.model_validate(item) for item in page.items],
            next_cursor=page.next_cursor,
        )

    return router
