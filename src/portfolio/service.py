"""Portfolio use cases, each in the caller's owner transaction."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.catalog.core.named_assets import (
    named_asset,
    refused_names,
    resolved_asset,
)
from src.common.errors import (
    NOT_POSITIVE,
    SAME_CURRENCY,
    UNKNOWN_CURRENCY,
    InvalidField,
    InvalidFields,
    NotFound,
)
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.balances import (
    Anchor,
    HistoryStatus,
    Reconciliation,
    Snapshot,
    active_snapshots,
    balance_as_of,
    bucket_balances_as_of,
    latest_checkpoint,
    reconcile_checkpoint,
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
from src.portfolio import repository, schemas
from src.portfolio.core.availability import (
    Availability,
    DerivedRestrictions,
    availability_breakdown,
    derived_restriction,
    observed_availability,
)
from src.portfolio.core.grouping import Group, Location, group_key, group_valuations
from src.portfolio.core.valuation import (
    Holding,
    Quote,
    Totals,
    UnvaluedReason,
    Valuation,
    holds_nothing,
    index_market,
    quotes_used,
    total_valuations,
    value_holding,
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
class HoldingRecords:
    """What positions are derived from: each account and asset's legs and
    snapshots, every holding known, the units in transit, and the accounts they
    are at or were sent from."""

    legs: Mapping[tuple[UUID, UUID], list[AccountMovement]]
    snapshots: Mapping[tuple[UUID, UUID], list[StoredSnapshot]]
    holdings: Collection[tuple[UUID, UUID]]
    in_transit: Sequence[TransitHolding]
    accounts: Mapping[UUID, catalog.Account]


@dataclass(frozen=True, slots=True)
class UnvaluedHolding:
    """``account_id`` is None for units in transit, which ``operation_id`` names by
    their transfer."""

    account_id: UUID | None
    operation_id: UUID | None
    asset_id: UUID
    reason: UnvaluedReason


@dataclass(frozen=True, slots=True)
class Statement:
    """A holding's latest statement, and how it reconciles with the ledger on its
    own day."""

    id: UUID
    observed_on: date
    document_date: date | None
    source: str
    reconciliation: Reconciliation


@dataclass(frozen=True, slots=True)
class ValuedHolding:
    """A position with its exact value, or the reason it has none, and the key of
    its group, None without ``group_by``. A holding of nothing has a key, but is in
    no group."""

    position: Position
    valuation: Valuation
    group_key: str | None
    statement: Statement | None


@dataclass(frozen=True, slots=True)
class Summary:
    """Unrounded: totals and values are rounded to the currency's minor units only
    as the response is built. ``groups`` is None without ``group_by``, and
    ``holdings`` unless they were asked for."""

    as_of: date
    currency: catalog.Currency
    totals: Totals
    unvalued: list[UnvaluedHolding]
    quotes_used: list[Quote]
    groups: list[Group] | None
    holdings: list[ValuedHolding] | None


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
    account and asset known by then, by holder, then asset (``_positions``)."""
    # The legs and the snapshots take two statements, which must see one state.
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        records = await _read_holdings(
            session, query.as_of, account_id=query.account_id, asset_id=query.asset_id
        )
    return _positions(records, query.as_of)


async def record_quote(
    uow: UnitOfWork, owner: OwnerId, request: schemas.QuoteRequest
) -> Quote:
    """Refuse every field at once: an asset not named by exactly one of its ID and
    its currency, a currency priced in itself, which no valuation reads, an
    unknown currency, and a price that isn't above zero. An asset of another owner
    is ``NotFound``, as a missing one is. A currency the owner hasn't used yet gets
    its fiat asset once nothing is refused."""
    currencies = [] if request.currency is None else [request.currency]
    async with uow.owner_transaction(owner) as session:
        priced = request.currency
        if request.asset_id is not None and request.currency is None:
            asset = await catalog.find_asset(session, request.asset_id)
            if asset is None:
                raise NotFound()
            priced = asset.fiat_code
        known = await catalog.known_currencies(
            session, [*currencies, request.quote_currency]
        )
        refused = refused_names([named_asset(request)], known)
        if priced == request.quote_currency:
            refused.append(("quote_currency", SAME_CURRENCY))
        elif request.quote_currency not in known:
            refused.append(("quote_currency", UNKNOWN_CURRENCY))
        if request.price <= 0:
            refused.append(("price", NOT_POSITIVE))
        if refused:
            raise InvalidFields(*refused)
        fiat = await catalog.ensure_fiat_assets(session, owner, currencies)
        return await repository.insert_quote(
            session,
            owner,
            repository.NewQuote(
                resolved_asset(request, fiat),
                request.quote_currency,
                request.quoted_on,
                request.price,
                request.source,
            ),
        )


async def list_quotes(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.QuoteFilters
) -> list[Quote]:
    async with uow.owner_transaction(owner) as session:
        return await repository.list_quotes(
            session,
            asset_id=filters.asset_id,
            quote_currency=filters.quote_currency,
            from_date=filters.from_date,
            to_date=filters.to_date,
        )


async def summary(
    uow: UnitOfWork, owner: OwnerId, query: schemas.SummaryQuery
) -> Summary:
    """Every position at the end of ``as_of`` valued in the report currency: the
    one asked for, or else the saved display currency.

    The positions, the quotes and the catalog are read in one ``REPEATABLE READ``
    transaction, so they see one committed state. The holdings come from that
    reading too: asking for them sends nothing more to the database.
    """
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        currency = await _report_currency(session, owner, query.currency)
        records = await _read_holdings(
            session, query.as_of, account_id=None, asset_id=None
        )
        fiat = await catalog.list_assets(session, "fiat", None, None)
        quotes = await repository.latest_quotes(session, query.as_of)
        countries: dict[UUID, str] = {}
        if query.group_by == "country":
            countries = {
                institution.id: institution.country
                for institution in await catalog.list_institutions(session, None, None)
            }
    held = _positions(records, query.as_of)
    market = index_market(
        currency.code,
        query.as_of,
        {asset.id: asset.fiat_code for asset in fiat if asset.fiat_code is not None},
        quotes,
    )
    holdings = [_as_holding(position) for position in held]
    valuations = [value_holding(holding, market) for holding in holdings]
    keys: list[str | None] = [None] * len(held)
    groups = None
    if query.group_by is not None:
        keys = [
            group_key(
                query.group_by,
                _location(position, records.accounts, countries),
                valuation,
            )
            for position, valuation in zip(held, valuations, strict=True)
        ]
        # A holding of nothing adds nothing to any group, and may have no currency.
        groups = group_valuations(
            (key, valuation)
            for key, holding, valuation in zip(keys, holdings, valuations, strict=True)
            if not holds_nothing(holding)
        )
    valued = None
    if query.holdings:
        valued = [
            ValuedHolding(
                position, valuation, key, _statement(position, records, query.as_of)
            )
            for position, valuation, key in zip(held, valuations, keys, strict=True)
        ]
    return Summary(
        query.as_of,
        currency,
        total_valuations(valuations),
        [
            _unvalued(position, valuation.reason)
            for position, valuation in zip(held, valuations, strict=True)
            if valuation.reason is not None
        ],
        quotes_used(valuations),
        groups,
        valued,
    )


async def _report_currency(
    session: AsyncSession, owner: OwnerId, requested: str | None
) -> catalog.Currency:
    """The currency asked for, or the saved display currency, which is always known."""
    if requested is None:
        requested = (await catalog.find_owner_settings(session, owner)).display_currency
    currency = await catalog.find_currency(session, requested)
    if currency is None:
        raise InvalidField("currency", UNKNOWN_CURRENCY)
    return currency


def _as_holding(position: Position) -> Holding:
    available = (
        None if position.availability is None else position.availability.available
    )
    return Holding(position.asset_id, position.quantity, available)


def _location(
    position: Position,
    accounts: Mapping[UUID, catalog.Account],
    countries: Mapping[UUID, str],
) -> Location | None:
    """Units in transit are at no account."""
    if not isinstance(position.holder, AccountHolder):
        return None
    account = accounts[position.holder.account_id]
    institution = account.institution_id
    return Location(
        account.kind,
        institution,
        account.custody_country,
        None if institution is None else countries.get(institution),
    )


def _statement(
    position: Position, records: HoldingRecords, as_of: date
) -> Statement | None:
    """The holding's latest checkpoint on or before ``as_of``, reconciled with the
    legs and the anchor its position is worked out from. Units in transit have
    none, and nor has a snapshot-mode holding, whose balance is a statement."""
    if not isinstance(position.holder, AccountHolder):
        return None
    account = records.accounts[position.holder.account_id]
    holding = account.id, position.asset_id
    recorded = records.snapshots.get(holding, [])
    snapshots = [entry.snapshot for entry in recorded]
    latest = latest_checkpoint(snapshots, account.tracking_mode, as_of)
    if latest is None:
        return None
    stated = _as_recorded(latest, recorded)
    return Statement(
        latest.id,
        latest.observed_on,
        stated.document_date,
        stated.source,
        reconcile_checkpoint(
            latest,
            select_anchor(snapshots, account.opened_on),
            records.legs.get(holding, []),
        ),
    )


def _as_recorded(
    snapshot: Snapshot, recorded: Iterable[StoredSnapshot]
) -> StoredSnapshot:
    """The row of ``recorded`` that ``snapshot`` was read from."""
    return next(entry for entry in recorded if entry.snapshot.id == snapshot.id)


def _unvalued(position: Position, reason: UnvaluedReason) -> UnvaluedHolding:
    holder = position.holder
    if isinstance(holder, AccountHolder):
        return UnvaluedHolding(holder.account_id, None, position.asset_id, reason)
    return UnvaluedHolding(None, holder.operation_id, position.asset_id, reason)


async def _read_holdings(
    session: AsyncSession,
    as_of: date,
    *,
    account_id: UUID | None,
    asset_id: UUID | None,
) -> HoldingRecords:
    """What the positions at the end of ``as_of`` are derived from. A filter left
    out matches every account or asset."""
    legs, in_transit = await ledger.holdings_as_of(
        session, account_id=account_id, asset_id=asset_id, through=as_of
    )
    stored = await ledger.snapshots(session, account_id=account_id, asset_id=asset_id)
    declared = await catalog.snapshot_mode_currencies(
        session, account_id=account_id, asset_id=asset_id
    )
    held_legs = _by_holding(legs)
    observed = _by_holding(stored)
    holdings = held_legs.keys() | observed.keys() | declared
    accounts = await catalog.find_accounts(
        session,
        {account for account, _ in holdings}
        | {holding.holder.from_account_id for holding in in_transit},
    )
    return HoldingRecords(held_legs, observed, holdings, in_transit, accounts)


def _positions(records: HoldingRecords, as_of: date) -> list[Position]:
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
    held: list[Position] = []
    for account_id, asset_id in records.holdings:
        account = records.accounts[account_id]
        snapshots = records.snapshots.get((account_id, asset_id), [])
        if account.tracking_mode == "snapshot":
            position = _observed(account, asset_id, snapshots, as_of)
        else:
            position = _at_account(
                account,
                asset_id,
                records.legs.get((account_id, asset_id), []),
                snapshots,
                as_of,
            )
        if position is not None:
            held.append(position)
    held.extend(
        _in_transit(holding)
        for holding in records.in_transit
        if not _counted_by_sender(
            holding,
            records.accounts[holding.holder.from_account_id],
            records.snapshots.get(
                (holding.holder.from_account_id, holding.asset_id), []
            ),
            as_of,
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
    reported = _as_recorded(latest, recorded)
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
    reported = _as_recorded(latest, recorded)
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
