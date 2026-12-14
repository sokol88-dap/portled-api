"""Queries on the portfolio tables, in the session owner's context."""

from dataclasses import dataclass
from datetime import UTC, date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Row, insert, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId, new_id
from src.portfolio.core.valuation import Quote
from src.portfolio.tables import quotes

_QUOTES = select(
    quotes.c.id,
    quotes.c.asset_id,
    quotes.c.quote_currency,
    quotes.c.quoted_on,
    quotes.c.price,
    quotes.c.source,
    quotes.c.recorded_at,
)
_SERIES_ORDER = (
    quotes.c.asset_id,
    quotes.c.quote_currency,
    quotes.c.quoted_on,
    quotes.c.recorded_at,
    quotes.c.id,
)


@dataclass(frozen=True, slots=True)
class NewQuote:
    asset_id: UUID
    quote_currency: str
    quoted_on: date
    price: Decimal
    source: str


async def insert_quote(session: AsyncSession, owner: OwnerId, quote: NewQuote) -> Quote:
    """Recorded at ``now()``, the start of the transaction (docs/data-model.md#conventions)."""
    row = (
        await session.execute(
            insert(quotes)
            .values(
                owner_id=owner,
                id=new_id(),
                asset_id=quote.asset_id,
                quote_currency=quote.quote_currency,
                quoted_on=quote.quoted_on,
                price=quote.price,
                source=quote.source,
            )
            .returning(*_QUOTES.selected_columns)
        )
    ).one()
    return _quote(row)


async def list_quotes(
    session: AsyncSession,
    *,
    asset_id: UUID | None,
    quote_currency: str | None,
    from_date: date | None,
    to_date: date | None,
) -> list[Quote]:
    """Those that match every filter sent, each series by day. Both dates count."""
    query = _QUOTES
    if asset_id is not None:
        query = query.where(quotes.c.asset_id == asset_id)
    if quote_currency is not None:
        query = query.where(quotes.c.quote_currency == quote_currency)
    if from_date is not None:
        query = query.where(quotes.c.quoted_on >= from_date)
    if to_date is not None:
        query = query.where(quotes.c.quoted_on <= to_date)
    return [
        _quote(row) for row in await session.execute(query.order_by(*_SERIES_ORDER))
    ]


async def latest_quotes(session: AsyncSession, through: date) -> list[Quote]:
    """The latest quote on or before ``through`` of each asset in each currency:
    all that a valuation on that day can choose from."""
    query = (
        _QUOTES.where(quotes.c.quoted_on <= through)
        .ext(distinct_on(quotes.c.asset_id, quotes.c.quote_currency))
        .order_by(
            quotes.c.asset_id,
            quotes.c.quote_currency,
            quotes.c.quoted_on.desc(),
            quotes.c.recorded_at.desc(),
            quotes.c.id.desc(),
        )
    )
    return [_quote(row) for row in await session.execute(query)]


# The columns of a Core table are untyped, so a row's values are Any.
def _quote(row: Row[*tuple[Any, ...]]) -> Quote:
    return Quote(
        id=row.id,
        asset_id=row.asset_id,
        quote_currency=row.quote_currency,
        quoted_on=row.quoted_on,
        price=row.price,
        source=row.source,
        # psycopg reads it in the session's zone, where two times of the autumn
        # fold compare by their wall clocks.
        recorded_at=row.recorded_at.astimezone(UTC),
    )
