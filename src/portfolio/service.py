"""Portfolio use cases, each in the caller's owner transaction."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.balances import Balance, balance_as_of, select_anchor
from src.ledger.core.lots import (
    HeldPortion,
    Unattributed,
    attributable_cost,
    lot_portions_as_of,
)
from src.ledger.repository import AccountHolder, Lot, StoredHolder
from src.portfolio import schemas

# The places after every lot ID: units outside every lot follow the holder's lots.
_LAST_PLACE: Final = UUID(int=(1 << 128) - 1)
_NO_LOT_PLACE: Final = UUID(int=(1 << 128) - 2)


@dataclass(frozen=True, slots=True)
class Position:
    account_id: UUID
    asset_id: UUID
    balance: Balance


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
    """Each account and asset with a leg by the end of ``as_of``, and its balance."""
    async with uow.owner_transaction(owner) as session:
        legs = await ledger.account_movements(
            session,
            account_id=query.account_id,
            asset_id=query.asset_id,
            through=query.as_of,
        )
    held: list[Position] = []
    for (account_id, asset_id), grouped in groupby(
        legs, attrgetter("account_id", "asset_id")
    ):
        holding = list(grouped)
        # No opening balance is recorded yet, so the account's opening day anchors it.
        anchor = select_anchor((), holding[0].opened_on)
        held.append(
            Position(account_id, asset_id, balance_as_of(anchor, holding, query.as_of))
        )
    return held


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
