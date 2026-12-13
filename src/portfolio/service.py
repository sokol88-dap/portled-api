"""Portfolio use cases, each in the caller's owner transaction."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.balances import (
    Anchor,
    HistoryStatus,
    active_snapshots,
    balance_as_of,
    bucket_balances_as_of,
    select_anchor,
    snapshot_mode_balance,
)
from src.ledger.core.lots import (
    HeldLeg,
    HeldPortion,
    Unattributed,
    anchor_leg,
    attributable_cost,
    lot_portions_as_of,
    measures_holdings,
)
from src.ledger.repository import (
    AccountHolder,
    AccountMovement,
    Lot,
    StoredHolder,
    StoredSnapshot,
    TransitHolding,
    TransitTransfer,
)
from src.portfolio import schemas
from src.portfolio.core.availability import (
    Availability,
    DerivedRestrictions,
    availability_breakdown,
    derived_restriction,
    observed_availability,
)

# The places after every lot ID: units outside every lot follow the holder's lots.
_LAST_PLACE: Final = UUID(int=(1 << 128) - 1)
_NO_LOT_PLACE: Final = UUID(int=(1 << 128) - 2)


@dataclass(frozen=True, slots=True)
class Observation:
    """The snapshot a snapshot-mode balance is, and where its figure comes from."""

    id: UUID
    observed_on: date
    document_date: date | None
    source: str


@dataclass(frozen=True, slots=True)
class Position:
    """``quantity`` and ``availability`` are None before the account's history
    starts. A snapshot-mode balance is its ``observation``."""

    holder: AccountHolder | TransitTransfer
    asset_id: UUID
    quantity: Decimal | None
    availability: Availability | None
    history_status: HistoryStatus
    observation: Observation | None = None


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
    """Each transfer's units still in transit at the end of ``as_of``, and each
    account and asset known by then, by holder, then asset.

    A ledger-mode holding is known from its first leg or snapshot. A
    snapshot-mode one is known from any observation, or from a currency its
    account declares, from the day its account opens: before its first
    observation it is listed with its quantity unknown. A transit holder's place
    is its transfer's ID. It is no account's, so ``account_id`` leaves it out. One
    whose units a snapshot-mode sender's observation counts isn't listed
    (``_counted_by_sender``).
    """
    # The legs and the snapshots take two statements, which must see one state.
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        legs, in_transit = await ledger.holdings_as_of(
            session,
            account_id=query.account_id,
            asset_id=query.asset_id,
            through=query.as_of,
        )
        stored = await ledger.snapshots(
            session, account_id=query.account_id, asset_id=query.asset_id
        )
        declared = await catalog.snapshot_mode_currencies(
            session, account_id=query.account_id, asset_id=query.asset_id
        )
        held_legs = _by_holding(legs)
        observed = _by_holding(stored)
        holdings = held_legs.keys() | observed.keys() | declared
        accounts = await catalog.find_accounts(
            session,
            {account_id for account_id, _ in holdings}
            | {holding.holder.from_account_id for holding in in_transit},
        )
    held: list[Position] = []
    for account_id, asset_id in holdings:
        account = accounts[account_id]
        snapshots = observed.get((account_id, asset_id), [])
        if account.tracking_mode == "snapshot":
            position = _observed(account, asset_id, snapshots, query.as_of)
        else:
            position = _at_account(
                account,
                asset_id,
                held_legs.get((account_id, asset_id), []),
                snapshots,
                query.as_of,
            )
        if position is not None:
            held.append(position)
    held.extend(
        _in_transit(holding)
        for holding in in_transit
        if not _counted_by_sender(
            holding,
            accounts[holding.holder.from_account_id],
            observed.get((holding.holder.from_account_id, holding.asset_id), []),
            query.as_of,
        )
    )
    return sorted(held, key=_position_place)


async def lots(
    uow: UnitOfWork,
    owner: OwnerId,
    query: schemas.LotQuery,
    after: tuple[UUID, UUID] | None,
) -> list[LotHolding]:
    """Up to ``query.limit + 1`` of the asset's lot holdings after ``after``, so the
    caller can tell if more follow. Cash is in no lot, so it has none.

    An account's opening holds units its legs may not say (``anchor_leg``). The
    portions are cut to the page before their lots are read.
    """
    # The legs and the snapshots take two statements, which must see one state.
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        if await ledger.fiat_assets(session, {query.asset_id}):
            return []
        legs = await ledger.lot_holdings(
            session, query.asset_id, through=query.as_of, account_id=query.account_id
        )
        stored = await ledger.snapshots(
            session, account_id=query.account_id, asset_id=query.asset_id
        )
        accounts = await catalog.find_accounts(
            session, {entry.account_id for entry in stored}
        )
        opened = await _opening_legs(session, query, stored, accounts)
        held = sorted(lot_portions_as_of([*legs, *opened], query.as_of), key=_place)
        page = [
            portion for portion in held if after is None or _place(portion) > after
        ][: query.limit + 1]
        found = await ledger.find_lots(
            session, {portion.lot_id for portion in page if portion.lot_id is not None}
        )
    return [_holding(portion, found) for portion in page]


async def _opening_legs(
    session: AsyncSession,
    query: schemas.LotQuery,
    recorded: Sequence[StoredSnapshot],
    accounts: Mapping[UUID, catalog.Account],
) -> list[HeldLeg[StoredHolder]]:
    """What each ledger-mode account's opening holds that its legs don't say.

    The lot holdings are summed through ``as_of``, so each opening reads what the
    legs bring through its own day, all in one query. An implicit zero before the
    opening day has no leg before it, so it adds nothing and reads nothing.
    """
    anchors: dict[UUID, tuple[date, Anchor]] = {}
    for (account_id, _), snapshots in _by_holding(recorded).items():
        account = accounts[account_id]
        observed = [entry.snapshot for entry in snapshots]
        anchor = select_anchor(observed, account.opened_on)
        opening = any(
            snapshot.purpose == "opening" for snapshot in active_snapshots(observed)
        )
        if (
            opening
            and measures_holdings(account.tracking_mode)
            and anchor is not None
            and anchor.on is not None
            and anchor.on <= query.as_of
        ):
            anchors[account_id] = anchor.on, anchor
    held = await ledger.held_through(
        session,
        query.asset_id,
        {account_id: on for account_id, (on, _) in anchors.items()},
    )
    opened: list[HeldLeg[StoredHolder]] = []
    for account_id, (_, anchor) in anchors.items():
        leg: HeldLeg[StoredHolder] | None = anchor_leg(
            AccountHolder(account_id), [held[account_id]], anchor, through=query.as_of
        )
        if leg is not None:
            opened.append(leg)
    return opened


def _by_holding[H: AccountMovement | StoredSnapshot](
    rows: Iterable[H],
) -> dict[tuple[UUID, UUID], list[H]]:
    """Rows of the same account and asset, which they come sorted by."""
    return {
        holding: list(grouped)
        for holding, grouped in groupby(rows, attrgetter("account_id", "asset_id"))
    }


def _at_account(
    account: catalog.Account,
    asset_id: UUID,
    legs: Sequence[AccountMovement],
    recorded: Sequence[StoredSnapshot],
    as_of: date,
) -> Position | None:
    """The holding at the end of ``as_of``, anchored on its active opening, or None
    when nothing shows it by then: no leg, and no active snapshot.

    A statement is never the anchor, but it shows the holding: before the anchor,
    its history is unknown, and after, the ledger says what it holds.
    """
    snapshots = [entry.snapshot for entry in recorded]
    observed = any(
        snapshot.observed_on <= as_of for snapshot in active_snapshots(snapshots)
    )
    if not legs and not observed:
        return None
    anchor = select_anchor(snapshots, account.opened_on)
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


def _observed(
    account: catalog.Account,
    asset_id: UUID,
    recorded: Sequence[StoredSnapshot],
    as_of: date,
) -> Position | None:
    """A snapshot-mode holding: its latest observation on or before ``as_of``, or
    None before its account opens with none yet, when it held nothing. The one
    observation that can come earlier is the balance at the start of its opening
    day, dated the day before.

    Its legs never change it, and the difference between two observations is
    never income (docs/accounting.md#snapshot-mode). Its availability is the
    observation's (``observed_availability``).
    """
    holder = AccountHolder(account.id)
    latest = snapshot_mode_balance([entry.snapshot for entry in recorded], as_of)
    if latest is None:
        if account.opened_on is not None and as_of < account.opened_on:
            return None
        return Position(holder, asset_id, None, None, "before_first_anchor")
    reported = next(entry for entry in recorded if entry.snapshot.id == latest.id)
    parts = reported.stated
    derived = DerivedRestrictions(
        observed=derived_restriction(
            account.kind, account.terms_versions, latest.observed_on
        ),
        as_of=derived_restriction(account.kind, account.terms_versions, as_of),
    )
    return Position(
        holder,
        asset_id,
        latest.quantity,
        observed_availability(latest.quantity, parts, account.kind, derived),
        "anchored",
        Observation(
            latest.id, latest.observed_on, reported.document_date, reported.source
        ),
    )


def _counted_by_sender(
    holding: TransitHolding,
    sender: catalog.Account,
    recorded: Sequence[StoredSnapshot],
    as_of: date,
) -> bool:
    """Whether a snapshot-mode sender's latest observation already counts the units
    its transfer holds in transit: one taken before they left holds them, and
    one taken since that states units in transit counts them there. Its legs are
    records, so the transfer's units are otherwise counted under the transfer.
    """
    if measures_holdings(sender.tracking_mode):
        return False
    latest = snapshot_mode_balance([entry.snapshot for entry in recorded], as_of)
    if latest is None:
        return False
    if latest.observed_on < holding.holder.sent_on:
        return True
    reported = next(entry for entry in recorded if entry.snapshot.id == latest.id)
    in_transit = reported.stated.completed(latest.quantity).in_transit
    return in_transit is not None and in_transit > 0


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
