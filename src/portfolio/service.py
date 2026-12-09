"""Portfolio use cases, each in the caller's owner transaction."""

from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from uuid import UUID

from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.balances import Balance, balance_as_of, select_anchor
from src.portfolio import schemas


@dataclass(frozen=True, slots=True)
class Position:
    account_id: UUID
    asset_id: UUID
    balance: Balance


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
