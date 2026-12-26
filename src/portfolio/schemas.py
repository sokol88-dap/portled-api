"""Wire models of the portfolio endpoints (docs/api.md#ledger-and-portfolio)."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import (
    AccountHolder,
    CashCurrency,
    CurrencyCode,
    Date,
    DecimalStr,
    Holder,
    Reconciliation,
    RequestModel,
    Text,
    TotalStr,
    TransitHolder,
)
from src.ledger.core.balances import HistoryStatus
from src.ledger.core.lots import Unattributed
from src.portfolio.core.grouping import GroupBy
from src.portfolio.core.valuation import Coverage, UnvaluedReason


class PositionQuery(RequestModel):
    """The day whose end the positions are taken at, and optional filters. A
    filter left out matches every account or asset."""

    as_of: Date
    account_id: UUID | None = None
    asset_id: UUID | None = None


class TransitTransfer(TransitHolder):
    """A transfer's transit holder, with the accounts it moves units between and the
    day it sent them."""

    from_account_id: UUID
    to_account_id: UUID
    sent_on: Date


PositionHolder = Annotated[AccountHolder | TransitTransfer, Field(discriminator="kind")]


class Availability(BaseModel):
    """What may be done with a position's units. The parts add up to its quantity:
    ``blocked`` by a restriction, ``contractually_restricted`` in a term deposit
    whose terms rule out withdrawal before it matures, ``pension_restricted`` in a
    pension account, ``in_transit`` under a transfer, and the rest ``available``."""

    model_config = ConfigDict(from_attributes=True)

    available: TotalStr
    blocked: TotalStr
    contractually_restricted: TotalStr
    pension_restricted: TotalStr
    in_transit: TotalStr


class Observation(BaseModel):
    """The balance snapshot a snapshot-mode position reports, and its source."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    observed_on: Date
    document_date: Date | None
    source: str


class Position(BaseModel):
    """A native quantity of one asset at one holder: an account, or a transfer's
    transit holder while it holds units it sent. ``quantity`` and ``availability``
    are ``null`` before the account's history starts. At a snapshot-mode account
    the position is its latest ``observation`` on or before ``as_of``; elsewhere
    ``observation`` is ``null``."""

    model_config = ConfigDict(from_attributes=True)

    holder: PositionHolder
    asset_id: UUID
    quantity: TotalStr | None
    availability: Availability | None
    history_status: HistoryStatus
    observation: Observation | None


class Positions(BaseModel):
    as_of: Date
    positions: list[Position]


class LotQuery(RequestModel):
    """The day whose end the lots are taken at, the asset, and optionally one
    account. A transit holder is no account's, so an account leaves it out."""

    as_of: Date
    asset_id: UUID
    account_id: UUID | None = None
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None


class Lot(BaseModel):
    """A lot a buy opened, never split. ``origin_operation_id`` is that buy.
    ``fee_amount`` is ``null`` when a fee was in another asset than the cost."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    origin_operation_id: UUID
    acquired_on: Date
    original_quantity: DecimalStr
    cost_amount: DecimalStr | None
    cost_currency: CurrencyCode | None
    fee_amount: DecimalStr | None
    cost_status: Literal["known", "unknown", "partial"]


class LotHolding(BaseModel):
    """Units of the asset at one holder at the end of ``as_of``: a portion of
    ``lot``, with the part of its cost the portion carries, or, with ``lot``
    ``null``, units no lot accounts for, for ``reason``. ``unresolved_attribution``
    units moved without their lots named; ``no_lot`` units came by a leg that
    opens no lot, such as a ``cash_in``. A holder's entries add up to its holding,
    so where units left without their lots named, the entry without a lot is
    below zero."""

    model_config = ConfigDict(from_attributes=True)

    holder: Holder
    lot: Lot | None
    quantity: TotalStr
    attributable_cost: TotalStr | None
    reason: Unattributed | None


class QuoteRequest(RequestModel):
    """The price of one unit of ``asset_id``, or of ``currency``, in
    ``quote_currency`` on ``quoted_on``, as ``source`` states it. An FX rate is a
    currency's price in another one: ``currency`` USD with ``quote_currency`` GEL
    at 2.70 is 2.70 GEL per USD."""

    asset_id: UUID | None = None
    currency: CashCurrency = None
    quote_currency: CurrencyCode
    quoted_on: Date
    price: DecimalStr
    source: Text


class QuoteFilters(RequestModel):
    """The query string of the quote list. A filter left out matches every quote.
    The dates bound ``quoted_on``, and both count."""

    asset_id: UUID | None = None
    quote_currency: CurrencyCode | None = None
    from_date: Date | None = None
    to_date: Date | None = None


class Quote(BaseModel):
    """A quote as it was recorded, and when."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    asset_id: UUID
    quote_currency: CurrencyCode
    quoted_on: Date
    price: DecimalStr
    source: str
    recorded_at: datetime


class SummaryQuery(RequestModel):
    """The day whose end the holdings are valued at, the report currency, by
    default the saved ``display_currency``, what to group them by, and whether to
    list them."""

    as_of: Date
    currency: CurrencyCode | None = None
    group_by: GroupBy | None = None
    holdings: bool = False


class Unvalued(BaseModel):
    """A holding with no value, and why: its quantity, its price or the FX rate
    into the report currency is unknown. ``account_id`` is ``null`` for units in
    transit, which ``operation_id`` names by their transfer; it is ``null``
    otherwise."""

    model_config = ConfigDict(from_attributes=True)

    account_id: UUID | None
    operation_id: UUID | None
    asset_id: UUID
    reason: UnvaluedReason


class QuoteUsed(BaseModel):
    """A quote a value was found with: a price, or an FX step."""

    asset_id: UUID
    quote_currency: CurrencyCode
    price: DecimalStr
    date: Date
    source: str


class SummaryGroup(BaseModel):
    """The holdings of one ``key``: ``null`` where they have none, as units in
    transit have no account."""

    key: str | None
    known_total: TotalStr
    available_known_total: TotalStr
    coverage: Coverage


class HoldingStatement(BaseModel):
    """A holding's latest active statement dated on or before ``as_of``. Its
    ``reconciliation`` compares it with the ledger on ``observed_on``, not on
    ``as_of``."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    observed_on: Date
    document_date: Date | None
    source: str
    reconciliation: Reconciliation


class SummaryHolding(Position):
    """A position with its ``value`` and that of its available part in the report
    currency, each rounded on its own, or the ``reason`` it has none.
    ``group_key`` is its key in ``group_by``, and ``null`` without one. A holding
    of nothing has a key too, but joins no group. ``statement`` is ``null``
    without one, in transit, and at a snapshot-mode account, whose balance is its
    ``observation``."""

    value: TotalStr | None
    available_value: TotalStr | None
    reason: UnvaluedReason | None
    group_key: str | None
    statement: HoldingStatement | None


class PortfolioSummary(BaseModel):
    """The value of every holding at the end of ``as_of`` in ``currency``,
    rounded to its minor units. ``known_total`` counts blocked, restricted and
    in-transit units once each; ``available_known_total`` only what is available.
    Coverage is ``partial`` while anything is ``unvalued``. ``groups`` come only
    with ``group_by``, and ``holdings`` only when asked for: every position, in the
    order of the position list. Their rounded values may not add up to a total."""

    as_of: Date
    currency: CurrencyCode
    known_total: TotalStr
    available_known_total: TotalStr
    coverage: Coverage
    unvalued: list[Unvalued]
    quotes_used: list[QuoteUsed]
    groups: list[SummaryGroup] | None = Field(
        default=None, exclude_if=lambda groups: groups is None
    )
    holdings: list[SummaryHolding] | None = Field(
        default=None, exclude_if=lambda holdings: holdings is None
    )
