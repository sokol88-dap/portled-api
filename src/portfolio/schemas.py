"""Wire models of the portfolio endpoints (docs/api.md#ledger-and-portfolio)."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import (
    AccountHolder,
    CurrencyCode,
    Date,
    DecimalStr,
    Holder,
    RequestModel,
    TotalStr,
    TransitHolder,
)
from src.ledger.core.balances import HistoryStatus
from src.ledger.core.lots import Unattributed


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
