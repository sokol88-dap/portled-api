"""Holdings valued in a report currency (docs/accounting.md#valuation-and-report-currency).

v1 takes one FX step at most, and never triangulates through a third currency.
A value is an exact ``Fraction`` until it or a total is rounded to a ``Decimal``
for the response: an inverse rate divides, and no decimal precision holds every
quotient.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Final, Literal
from uuid import UUID

type UnvaluedReason = Literal["unknown_quantity", "missing_price", "missing_fx_rate"]
type Coverage = Literal["complete", "partial"]

# The scale a quantity is stored at, NUMERIC(38,18): what a currency whose minor
# units ISO 4217 doesn't state, such as gold, is rounded to.
_UNSTATED_MINOR_UNITS: Final = 18


@dataclass(frozen=True, slots=True)
class Quote:
    """The price of one unit of ``asset_id`` in ``quote_currency``. An FX rate is
    the price of a fiat asset in another currency."""

    id: UUID
    asset_id: UUID
    quote_currency: str
    quoted_on: date
    price: Decimal
    source: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class FxStep:
    """The quote that converts one currency into another: the first currency
    priced in the second, or, ``inverse``, the second priced in the first."""

    quote: Quote
    inverse: bool


@dataclass(frozen=True, slots=True)
class Market:
    """What a valuation reads, indexed once per report (``index_market``): the
    report ``currency``, the currency of each fiat asset, each other asset's
    price, and each currency's FX step into the report currency."""

    currency: str
    fiat_codes: Mapping[UUID, str]
    prices: Mapping[UUID, Quote]
    fx_steps: Mapping[str, FxStep]


@dataclass(frozen=True, slots=True)
class Holding:
    """A position to value. ``quantity`` is None when it is unknown; ``available``
    is the part of it that may be used."""

    asset_id: UUID
    quantity: Decimal | None
    available: Decimal | None


@dataclass(frozen=True, slots=True)
class Valuation:
    """A holding's value in the report currency, or the ``reason`` it has none.

    ``currency`` is the one the holding is priced in before any FX step, when it
    is known, its quantity or not. ``quotes`` are those applied, the FX step's
    last.
    """

    value: Fraction | None
    available_value: Fraction | None
    currency: str | None
    quotes: tuple[Quote, ...] = ()
    reason: UnvaluedReason | None = None


@dataclass(frozen=True, slots=True)
class Totals:
    """The exact sum of the valued holdings, and of their available parts.
    Coverage is ``partial`` when any holding has no value."""

    known_total: Fraction
    available_known_total: Fraction
    coverage: Coverage


def index_market(
    currency: str,
    as_of: date,
    fiat_codes: Mapping[UUID, str],
    quotes: Iterable[Quote],
) -> Market:
    """Each asset's latest quote on or before ``as_of``, and each currency's latest
    FX step into ``currency`` then, in one pass, so a quote dated later is never
    read.

    Of the quotes of one day, one in ``currency`` is the asset's price, then the
    one recorded later. Of two FX steps of one day, the one recorded later wins,
    whichever its direction.
    """
    prices: dict[UUID, Quote] = {}
    fx_steps: dict[str, FxStep] = {}
    for quote in quotes:
        if quote.quoted_on > as_of:
            continue
        priced = fiat_codes.get(quote.asset_id)
        if priced is None:
            price = prices.get(quote.asset_id)
            if price is None or _price_rank(quote, currency) > _price_rank(
                price, currency
            ):
                prices[quote.asset_id] = quote
            continue
        converted = _converts(quote, priced, currency)
        if converted is not None:
            from_currency, step = converted
            known = fx_steps.get(from_currency)
            if known is None or _rank(step.quote) > _rank(known.quote):
                fx_steps[from_currency] = step
    return Market(currency, fiat_codes, prices, fx_steps)


def _price_rank(quote: Quote, currency: str) -> tuple[date, bool, datetime, UUID]:
    return (
        quote.quoted_on,
        quote.quote_currency == currency,
        quote.recorded_at,
        quote.id,
    )


def _rank(quote: Quote) -> tuple[date, datetime, UUID]:
    return quote.quoted_on, quote.recorded_at, quote.id


def _converts(quote: Quote, priced: str, currency: str) -> tuple[str, FxStep] | None:
    """The currency a fiat asset's quote converts into ``currency``, and how: the
    asset's own, priced in ``currency``, or, inverse, the quote's, when the asset
    is ``currency``'s own."""
    if quote.quote_currency == currency and priced != currency:
        return priced, FxStep(quote, inverse=False)
    if priced == currency and quote.quote_currency != currency:
        return quote.quote_currency, FxStep(quote, inverse=True)
    return None


def value_holding(holding: Holding, market: Market) -> Valuation:
    """The holding's value in ``market.currency``, in five steps.

    1. An unknown quantity has no value.
    2. Nothing held, with nothing available either, is worth zero: no price is
       needed.
    3. Cash in the report currency has a factor of one.
    4. Cash in another currency is its own price, one unit of itself. Anything
       else takes its latest quote, or has no value.
    5. A price in another currency than the report's takes one FX step, or has
       no value: an earlier quote that would convert never stands in.
    """
    fiat_code = market.fiat_codes.get(holding.asset_id)
    quote = None if fiat_code is not None else market.prices.get(holding.asset_id)
    currency = fiat_code if quote is None else quote.quote_currency
    if holding.quantity is None or holding.available is None:
        return Valuation(None, None, currency, reason="unknown_quantity")
    if holds_nothing(holding):
        return Valuation(Fraction(0), Fraction(0), currency)
    if currency is None:
        return Valuation(None, None, None, reason="missing_price")
    price, quotes = (
        (Fraction(1), ()) if quote is None else (Fraction(quote.price), (quote,))
    )
    value, available = (
        Fraction(holding.quantity) * price,
        Fraction(holding.available) * price,
    )
    if currency == market.currency:
        return Valuation(value, available, currency, quotes)
    step = market.fx_steps.get(currency)
    if step is None:
        return Valuation(None, None, currency, reason="missing_fx_rate")
    rate = Fraction(step.quote.price)
    if step.inverse:
        rate = 1 / rate
    return Valuation(value * rate, available * rate, currency, (*quotes, step.quote))


def holds_nothing(holding: Holding) -> bool:
    """Nothing held, and nothing available: worth zero with no price."""
    return holding.quantity == 0 and holding.available == 0


def total_valuations(valuations: Iterable[Valuation]) -> Totals:
    """Each holding counts once in ``known_total``, blocked and restricted units
    too; only the available part counts in ``available_known_total``."""
    known, available = Fraction(0), Fraction(0)
    coverage: Coverage = "complete"
    for valuation in valuations:
        if valuation.value is None or valuation.available_value is None:
            coverage = "partial"
            continue
        known += valuation.value
        available += valuation.available_value
    return Totals(known, available, coverage)


def quotes_used(valuations: Iterable[Valuation]) -> list[Quote]:
    """Every quote applied, once, by asset, currency and day."""
    used = {quote for valuation in valuations for quote in valuation.quotes}
    return sorted(
        used,
        key=lambda quote: (
            quote.asset_id,
            quote.quote_currency,
            quote.quoted_on,
            quote.recorded_at,
            quote.id,
        ),
    )


def round_to_minor_units(amount: Fraction, minor_units: int | None) -> Decimal:
    """The exact total or value rounded half to even, once the response is built, to
    the currency's minor units, or to the stored scale where ISO 4217 states none.
    A whole number of minor units carries no sign at zero."""
    places = _UNSTATED_MINOR_UNITS if minor_units is None else minor_units
    units = round(amount * 10**places)
    return Decimal(f"{units}E-{places}")
