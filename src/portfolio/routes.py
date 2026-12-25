"""The caller's holdings (docs/api.md#ledger-and-portfolio)."""

from decimal import Decimal
from fractions import Fraction
from http import HTTPStatus
from operator import attrgetter
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query
from pydantic import TypeAdapter

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.api.pagination import CursorPagination, Page
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.db.uow import UnitOfWork
from src.portfolio import service
from src.portfolio.core.valuation import round_to_minor_units
from src.portfolio.schemas import (
    HoldingStatement,
    LotHolding,
    LotQuery,
    PortfolioSummary,
    Position,
    PositionQuery,
    Positions,
    Quote,
    QuoteFilters,
    QuoteRequest,
    QuoteUsed,
    SummaryGroup,
    SummaryHolding,
    SummaryQuery,
    Unvalued,
)

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)
_ABOUT_A_RECORD = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.NOT_FOUND,
    HTTPStatus.SERVICE_UNAVAILABLE,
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
        ``as_of``, and of each transfer's units still in transit then, with what
        may be done with them. By holder, then asset; a transit holder's place is
        its transfer's ID, and ``account_id`` leaves it out."""
        found = await service.positions(uow, user.owner_id, query)
        return Positions(
            as_of=query.as_of,
            positions=[Position.model_validate(position) for position in found],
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

    @router.get(
        "/portfolio/summary", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED
    )
    async def portfolio_summary(
        user: Annotated[CurrentUser, caller], query: Annotated[SummaryQuery, Query()]
    ) -> PortfolioSummary:
        """The value of every holding at the end of ``as_of`` in ``currency``, by
        default the saved display currency, from the latest quotes on or before
        that day, with at most one FX step. Holdings with no value are listed with
        the reason, and make the coverage partial. ``group_by`` adds the totals of
        each account kind, institution, country or currency. ``holdings`` adds
        every holding with its value, its group and its latest statement."""
        found = await service.summary(uow, user.owner_id, query)
        return _summary(found)

    @router.get("/quotes", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_quotes(
        user: Annotated[CurrentUser, caller], filters: Annotated[QuoteFilters, Query()]
    ) -> list[Quote]:
        """The caller's quotes that match every filter sent: each asset's series in
        each currency, by day, then as recorded."""
        found = await service.list_quotes(uow, user.owner_id, filters)
        return [Quote.model_validate(quote) for quote in found]

    @router.post(
        "/quotes",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def record_quote(
        user: Annotated[CurrentUser, caller], quote: Annotated[QuoteRequest, Body()]
    ) -> Quote:
        """Record a manual quote: the price of one unit of the asset in
        ``quote_currency``. An FX rate is a fiat asset's price in another
        currency."""
        recorded = await service.record_quote(uow, user.owner_id, quote)
        return Quote.model_validate(recorded)

    return router


def _summary(found: service.Summary) -> PortfolioSummary:
    """Totals and values are rounded to the currency's minor units here, each on its
    own, and nowhere before."""
    minor_units = found.currency.minor_units
    groups = None
    if found.groups is not None:
        groups = [
            SummaryGroup(
                key=group.key,
                known_total=round_to_minor_units(group.totals.known_total, minor_units),
                available_known_total=round_to_minor_units(
                    group.totals.available_known_total, minor_units
                ),
                coverage=group.totals.coverage,
            )
            for group in found.groups
        ]
    return PortfolioSummary(
        as_of=found.as_of,
        currency=found.currency.code,
        known_total=round_to_minor_units(found.totals.known_total, minor_units),
        available_known_total=round_to_minor_units(
            found.totals.available_known_total, minor_units
        ),
        coverage=found.totals.coverage,
        unvalued=[Unvalued.model_validate(entry) for entry in found.unvalued],
        quotes_used=[
            QuoteUsed(
                asset_id=quote.asset_id,
                quote_currency=quote.quote_currency,
                price=quote.price,
                date=quote.quoted_on,
                source=quote.source,
            )
            for quote in found.quotes_used
        ],
        groups=groups,
        holdings=None
        if found.holdings is None
        else [_valued(holding, minor_units) for holding in found.holdings],
    )


def _valued(holding: service.ValuedHolding, minor_units: int | None) -> SummaryHolding:
    """The holding's entry in the position list, and what the summary adds to it."""

    def rounded(value: Fraction | None) -> Decimal | None:
        return None if value is None else round_to_minor_units(value, minor_units)

    statement = holding.statement
    return SummaryHolding(
        **dict(Position.model_validate(holding.position)),
        value=rounded(holding.valuation.value),
        available_value=rounded(holding.valuation.available_value),
        reason=holding.valuation.reason,
        group_key=holding.group_key,
        statement=None
        if statement is None
        else HoldingStatement.model_validate(statement),
    )
