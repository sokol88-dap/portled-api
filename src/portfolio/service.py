"""Portfolio use cases, each in the caller's owner transaction."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from src.catalog import repository as catalog
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.balances import (
    HistoryStatus,
    balance_as_of,
    bucket_balances_as_of,
    select_anchor,
)
from src.ledger.core.lots import (
    HeldPortion,
    Unattributed,
    attributable_cost,
    lot_portions_as_of,
)
from src.ledger.repository import (
    AccountHolder,
    AccountMovement,
    Lot,
    StoredHolder,
    TransitHolding,
    TransitTransfer,
)
from src.portfolio import schemas
from src.portfolio.core.availability import (
    Availability,
    availability_breakdown,
    derived_restriction,
)

# The places after every lot ID: units outside every lot follow the holder's lots.
_LAST_PLACE: Final = UUID(int=(1 << 128) - 1)
_NO_LOT_PLACE: Final = UUID(int=(1 << 128) - 2)


@dataclass(frozen=True, slots=True)
class Position:
    """``quantity`` and ``availability`` are None before the account's history starts."""

    holder: AccountHolder | TransitTransfer
    asset_id: UUID
    quantity: Decimal | None
    availability: Availability | None
    history_status: HistoryStatus


@dataclass(frozen=True, slots=True)
class LotHolding:
    """``place`` is its place in the list, which the cursor names."""

    holder: StoredHolder
    lot: Lot | None
    quantity: Decimal
    attributable_cost: Decimal | None
    reason: Unattributed | None
    place: tuple[UUID, UUID]


async def positions(
    uow: UnitOfWork, owner: OwnerId, query: schemas.PositionQuery
) -> list[Position]:
    """Each account and asset with a leg by the end of ``as_of``, and each transfer's
    units still in transit then, by holder, then asset. A transit holder's place is
    its transfer's ID. It is no account's, so ``account_id`` leaves it out."""
    async with uow.owner_transaction(owner) as session:
        legs, in_transit = await ledger.holdings_as_of(
            session,
            account_id=query.account_id,
            asset_id=query.asset_id,
            through=query.as_of,
        )
        accounts = await catalog.find_accounts(
            session, {leg.account_id for leg in legs}
        )
    held = [
        _at_account(accounts[account_id], asset_id, list(holding), query.as_of)
        for (account_id, asset_id), holding in groupby(
            legs, attrgetter("account_id", "asset_id")
        )
    ]
    held.extend(_in_transit(holding) for holding in in_transit)
    return sorted(held, key=_position_place)


async def lots(
    uow: UnitOfWork,
    owner: OwnerId,
    query: schemas.LotQuery,
    after: tuple[UUID, UUID] | None,
) -> list[LotHolding]:
    """Up to ``query.limit + 1`` of the asset's lot holdings after ``after``, so the
    caller can tell if more follow. Cash is in no lot, so it has none.

    The portions are cut to the page before their lots are read.
    """
    async with uow.owner_transaction(owner) as session:
        if await ledger.fiat_assets(session, {query.asset_id}):
            return []
        legs = await ledger.lot_holdings(
            session, query.asset_id, through=query.as_of, account_id=query.account_id
        )
        held = sorted(lot_portions_as_of(legs, query.as_of), key=_place)
        page = [
            portion for portion in held if after is None or _place(portion) > after
        ][: query.limit + 1]
        found = await ledger.find_lots(
            session, {portion.lot_id for portion in page if portion.lot_id is not None}
        )
    return [_holding(portion, found) for portion in page]


def _at_account(
    account: catalog.Account,
    asset_id: UUID,
    legs: Sequence[AccountMovement],
    as_of: date,
) -> Position:
    # No opening balance is recorded yet, so the account's opening day anchors it.
    anchor = select_anchor((), account.opened_on)
    balance = balance_as_of(anchor, legs, as_of)
    stored = bucket_balances_as_of(anchor, legs, as_of)
    availability = None
    if stored is not None:
        restriction = derived_restriction(account.kind, account.terms_versions, as_of)
        availability = availability_breakdown(stored, restriction)
    return Position(
        AccountHolder(account.id),
        asset_id,
        balance.quantity,
        availability,
        balance.history_status,
    )


def _in_transit(holding: TransitHolding) -> Position:
    """A transit holder starts from nothing when its transfer sends the units."""
    return Position(
        holding.holder,
        holding.asset_id,
        holding.quantity,
        availability_breakdown({"in_transit": holding.quantity}, None),
        "anchored",
    )


def _position_place(position: Position) -> tuple[UUID, UUID]:
    holder = position.holder
    holder_id = (
        holder.account_id if isinstance(holder, AccountHolder) else holder.operation_id
    )
    return holder_id, position.asset_id


def _place(portion: HeldPortion[StoredHolder]) -> tuple[UUID, UUID]:
    """The list's order: by holder, then by lot, then the units outside every lot.

    A transit holder's place is its transfer's ID.
    """
    holder = portion.holder
    holder_id = (
        holder.account_id if isinstance(holder, AccountHolder) else holder.operation_id
    )
    match portion.lot_id, portion.reason:
        case UUID() as lot_id, _:
            return holder_id, lot_id
        case None, "no_lot":
            return holder_id, _NO_LOT_PLACE
        case _:
            return holder_id, _LAST_PLACE


def _holding(
    portion: HeldPortion[StoredHolder], found: Mapping[UUID, Lot]
) -> LotHolding:
    lot = None if portion.lot_id is None else found[portion.lot_id]
    cost = None
    if lot is not None and lot.cost_amount is not None:
        cost = attributable_cost(
            portion.quantity,
            cost_amount=lot.cost_amount,
            original_quantity=lot.original_quantity,
        )
    return LotHolding(
        portion.holder, lot, portion.quantity, cost, portion.reason, _place(portion)
    )
