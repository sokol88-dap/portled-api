"""The caller's holdings (docs/api.md#ledger-and-portfolio)."""

from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.api.schemas import AccountHolder
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.db.uow import UnitOfWork
from src.portfolio import service
from src.portfolio.schemas import Position, PositionQuery, Positions

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)


def portfolio_router(current_user: CurrentUserDependency, uow: UnitOfWork) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["portfolio"])
    caller = Depends(current_user)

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

    return router
