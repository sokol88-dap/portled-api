"""The one posting path, shared by manual entry and import commit, for operations
and for balance snapshots.

It writes in its caller's transaction and never commits, so an import commit can
post many operations at once (docs/architecture.md#the-shared-posting-path).
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import groupby
from operator import attrgetter
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.errors import NotFound
from src.common.ids import OwnerId, new_id
from src.ledger import repository
from src.ledger.core.balances import (
    Anchor,
    Balance,
    DatedQuantity,
    Demotion,
    admit_snapshot,
    balance_as_of,
    refuse_transit_opening,
    select_anchor,
)
from src.ledger.core.commands import (
    Command,
    Dividend,
    Fee,
    ImportSource,
    Interest,
    RecordSnapshot,
    TaxWithheld,
)
from src.ledger.core.corrections import (
    Correction,
    earliest_changed_date,
    refuse_stale_revision,
)
from src.ledger.core.invariants import (
    Holding,
    HoldingKey,
    LotAllocationConflict,
    LotNotAvailable,
    anchor_lot_conflicts,
    checked_buckets,
    lot_conflicts,
    lot_overdrafts,
    refuse_anchor_shortfall,
    refuse_shortfall,
    unsettled_inferences,
)
from src.ledger.core.links import booked_component
from src.ledger.core.lots import HeldLeg, anchor_leg, measures_holdings
from src.ledger.core.movements import BETWEEN_BUCKETS, Movement
from src.ledger.core.posting import (
    OpenedLot,
    PostingPlan,
    attribute_draws,
    name_new_lots,
    plan_operation,
    refuse_fiat_trade,
    refuse_outside_open_days,
)
from src.ledger.locking import lock_for_posting, lock_operations
from src.ledger.repository import NewRevision, PostingAccount, StoredSnapshot

_COMMANDS: TypeAdapter[Command] = TypeAdapter(Command)


@dataclass(frozen=True, slots=True)
class _LockedState:
    """What a writer reads once, under its accounts' locks: the owner's accounts it
    has legs at, which of the legs' assets are fiat, and the anchor of each holding
    whose legs say what it holds. No other writer can change them until it commits.
    """

    accounts: Mapping[UUID, PostingAccount]
    fiat: Collection[UUID]
    anchors: Mapping[tuple[UUID, UUID], Anchor | None]


@dataclass(frozen=True, slots=True)
class BalanceChange:
    """An account's asset that a correction has legs at: its whole holding once
    every leg is counted, before the correction and after it."""

    account_id: UUID
    asset_id: UUID
    before: Balance
    after: Balance


@dataclass(slots=True)
class DeferredChecks:
    """The balance and lot checks a batch puts off until its last posting is in: only
    the end of the batch has to leave every day covered, and every draw borne out
    (docs/accounting.md#deferred-checks). Given to each posting of the batch, then to
    ``refuse_deferred``.

    ``anchors`` holds the anchor each holding had before the batch first touched it.
    ``moved`` are the holdings whose anchor the batch has moved. ``unexplained`` is
    what the opening of a holding holds that the legs of the whole batch don't say
    (``unexplained_openings``): the draws of the batch up to its day take only the
    lots they name, whichever legs are in when they are posted. Of a holding that
    isn't there, the legs say it all.
    """

    anchors: dict[HoldingKey, Anchor | None] = field(
        default_factory=dict[HoldingKey, Anchor | None]
    )
    posted: list[Movement] = field(default_factory=list[Movement])
    removed: list[Movement] = field(default_factory=list[Movement])
    moved: set[HoldingKey] = field(default_factory=set[HoldingKey])
    unexplained: Mapping[HoldingKey, HeldLeg[UUID]] = field(
        default_factory=dict[HoldingKey, HeldLeg[UUID]]
    )

    def add_legs(
        self,
        anchors: Mapping[HoldingKey, Anchor | None],
        posted: Iterable[Movement],
        removed: Iterable[Movement] = (),
    ) -> None:
        for holding, anchor in anchors.items():
            self.anchors.setdefault(holding, anchor)
        self.posted.extend(posted)
        self.removed.extend(removed)


async def post_operation(
    session: AsyncSession,
    owner: OwnerId,
    command: Command,
    *,
    source: ImportSource | None = None,
    deferred: DeferredChecks | None = None,
) -> UUID:
    """Post ``command`` as a new operation, and return the operation's ID.

    The plan and its checks come first, so a command they refuse writes nothing.
    The lots its units come from are read under the accounts' locks. The
    invariants are checked after the writes, against what the transaction now
    holds (docs/accounting.md#invariants). ``source`` is the import the operation
    comes from. With ``deferred``, they are checked with the rest of their batch.
    """
    plan = plan_operation(command)
    await lock_operations(session, _related_operations(command))
    await lock_for_posting(session, plan.accounts)
    state = await _read_locked(session, plan.movements)
    plan, opened = _admitted(plan, state)
    await _refuse_unknown_related_asset(session, command)
    plan = await _attribute(session, plan, state, deferred)
    operation_id = new_id()
    original = NewRevision(
        new_id(),
        1,
        "original",
        command.operation_type,
        _payload(command),
        source=source,
    )
    await repository.insert_operation(
        session, owner, operation_id, original, occurred_on=plan.occurred_on
    )
    await _write_legs(session, owner, operation_id, original, plan, opened)
    await _link_related(session, owner, operation_id, original.id, command)
    if deferred is None:
        await _refuse_shortfall(
            session, state, plan.movements, removed=(), since=plan.occurred_on
        )
        await _refuse_lot_conflicts(session, state, plan.movements, operation_id)
    else:
        deferred.add_legs(state.anchors, plan.movements)
    return operation_id


async def correct_operation(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    correction: Correction,
    *,
    source: ImportSource | None = None,
    deferred: DeferredChecks | None = None,
) -> tuple[BalanceChange, ...]:
    """Replace or void the operation as a new revision, and return the balances of
    the holdings its old and new legs are at, before and after.

    The steps of docs/accounting.md#corrections, in order: lock the operation, and
    the one its replacement relates to, and check its revision; plan the
    replacement; lock the accounts and lots both revisions touch; retire the old
    legs and write the new revision; check the invariants again from the earliest
    day either revision changes. ``source`` and ``deferred`` are as in
    ``post_operation``.
    """
    command = correction.replacement
    locked = (
        await lock_operations(session, {operation_id, *_related_operations(command)})
    ).get(operation_id)
    if locked is None:
        raise NotFound
    refuse_stale_revision(
        expected=correction.expected_revision, current=locked.current_revision
    )
    plan = None if command is None else plan_operation(command)
    old = await repository.current_movements(session, operation_id)
    touched = [*old, *(() if plan is None else plan.movements)]
    await lock_for_posting(session, _accounts_of(touched), _lots_of(touched))
    state = await _read_locked(session, touched)
    opened: tuple[OpenedLot, ...] = ()
    if plan is not None and command is not None:
        plan, opened = _admitted(plan, state)
        await _refuse_unknown_related_asset(session, command)
    before = await _balances(session, state)
    await repository.retire_movements(session, operation_id)
    revision = NewRevision(
        new_id(),
        locked.current_revision + 1,
        "void" if command is None else "replace",
        locked.type if command is None else command.operation_type,
        {} if command is None else _payload(command),
        correction.reason,
        source,
    )
    await repository.insert_revision(session, owner, operation_id, revision)
    new: tuple[Movement, ...] = ()
    occurred_on = None
    if plan is not None and command is not None:
        # Attributed once the old legs are retired, so the replacement never draws
        # on units the operation itself moved before.
        plan = await _attribute(session, plan, state, deferred)
        await _write_legs(session, owner, operation_id, revision, plan, opened)
        await _link_related(session, owner, operation_id, revision.id, command)
        new, occurred_on = plan.movements, plan.occurred_on
    await repository.advance_operation(
        session, operation_id, revision, occurred_on=occurred_on
    )
    changed_from = earliest_changed_date(old, new)
    if changed_from is not None:
        if deferred is None:
            await _refuse_shortfall(session, state, new, old, since=changed_from)
            await _refuse_lot_conflicts(session, state, [*old, *new], operation_id)
        else:
            deferred.add_legs(state.anchors, new, old)
    after = await _balances(session, state)
    return tuple(
        BalanceChange(account_id, asset_id, before[account_id, asset_id], balance)
        for (account_id, asset_id), balance in sorted(after.items())
    )


async def record_snapshot(
    session: AsyncSession,
    owner: OwnerId,
    record: RecordSnapshot,
    *,
    source: ImportSource | None = None,
    deferred: DeferredChecks | None = None,
) -> UUID:
    """Record an observation of an account's asset, and return its ID.

    The account is locked as a posting locks it, so the writers of its snapshots
    and of its legs take turns: each one reads what the one before committed, so
    at most one opening of each asset is ever active. A snapshot that moves the
    anchor is refused if it leaves a day short that wasn't, or breaks a lot draw
    from the earlier anchor's day on (docs/accounting.md#recording-snapshots).
    ``source`` and ``deferred`` are as in ``post_operation``.
    """
    await lock_for_posting(session, [record.account_id])
    account = (await repository.posting_accounts(session, [record.account_id])).get(
        record.account_id
    )
    if account is None:
        raise NotFound
    refuse_transit_opening(record, tracking_mode=account.tracking_mode)
    named = () if record.supersedes_id is None else (record.supersedes_id,)
    stored = await repository.snapshots_around(
        session, record.account_id, record.asset_id, named
    )
    before = [entry.snapshot for entry in stored]
    demotion = admit_snapshot(
        before, record, opened_on=account.opened_on, closed_on=account.closed_on
    )
    snapshot_id = new_id()
    await repository.insert_snapshot(
        session,
        owner,
        snapshot_id,
        record,
        import_job_id=None if source is None else source.import_job_id,
    )
    if demotion is not None:
        displaced = next(
            entry for entry in stored if entry.snapshot.id == demotion.supersedes_id
        )
        # The checkpoint is no new observation: it ranks as the opening did, comes
        # from wherever that did, and has the same evidence.
        checkpoint_id = new_id()
        await repository.insert_snapshot(
            session,
            owner,
            checkpoint_id,
            _demoted(displaced, demotion),
            import_job_id=displaced.import_job_id,
            recorded_at=displaced.snapshot.recorded_at,
        )
        await repository.copy_evidence(
            session, owner, demotion.supersedes_id, checkpoint_id
        )
    previous = select_anchor(before, account.opened_on)
    anchor = await _anchor(session, record.account_id, record.asset_id, account)
    if anchor != previous:
        holding = record.account_id, record.asset_id
        if deferred is None:
            await _refuse_moved_shortfall(session, holding, account, anchor, previous)
            await _refuse_moved_lots(session, holding, account, anchor, previous)
        else:
            deferred.add_legs({holding: previous}, ())
            deferred.moved.add(holding)
    return snapshot_id


async def unexplained_openings(
    session: AsyncSession,
    openings: Iterable[RecordSnapshot],
    posted: Iterable[Movement],
    removed: Iterable[Movement],
) -> dict[HoldingKey, HeldLeg[UUID]]:
    """What the opening of each holding a batch touches holds that the legs up to its
    day don't say, or holds fewer of, as a leg on that day (``anchor_leg``). An
    opening they explain is left out.

    The opening is the one that anchors the holding after the batch: that of
    ``openings``, which the batch is about to adopt, or else the one recorded. The
    legs are those recorded, less those the batch replaces, ``removed``, and those it
    posts, ``posted``. Told once from the whole batch, before any of it is posted:
    posting by posting, the legs so far may add up by chance, or not yet.
    """
    # Of two openings of one holding, only the earliest could stand.
    adopted = {
        (opening.account_id, opening.asset_id): Anchor(
            opening.observed_on, opening.quantity
        )
        for opening in sorted(openings, key=attrgetter("observed_on"), reverse=True)
    }
    batch: defaultdict[HoldingKey, list[Movement]] = defaultdict(list)
    for leg in (
        *posted,
        *(replace(leg, quantity=leg.quantity.copy_negate()) for leg in removed),
    ):
        if leg.holder != "transit":
            batch[leg.holder, leg.asset_id].append(leg)
    touched = adopted.keys() | batch.keys()
    accounts = await repository.posting_accounts(
        session, {account_id for account_id, _ in touched}
    )
    fiat = await repository.fiat_assets(session, {asset_id for _, asset_id in touched})
    unexplained: dict[HoldingKey, HeldLeg[UUID]] = {}
    for account_id, asset_id in sorted(touched):
        account = accounts[account_id]
        if asset_id in fiat or not measures_holdings(account.tracking_mode):
            continue
        holding = account_id, asset_id
        anchor = adopted.get(holding) or await _anchor(
            session, account_id, asset_id, account
        )
        beyond = await _beyond_its_legs(
            session, account_id, asset_id, anchor, planned=batch[holding]
        )
        if beyond is not None:
            unexplained[holding] = beyond
    return unexplained


async def refuse_deferred(session: AsyncSession, deferred: DeferredChecks) -> None:
    """Check each holding the batch touched once, now that all of it is written:
    its balances against what they were before the batch, and then its lots, in the
    order a posting by hand is checked (docs/accounting.md#deferred-checks)."""
    legs = [*deferred.posted, *deferred.removed]
    accounts = await repository.posting_accounts(
        session, {account_id for account_id, _ in (*_held(legs), *deferred.anchors)}
    )
    fiat = await repository.fiat_assets(
        session, {asset_id for _, asset_id in (*_held(legs), *deferred.anchors)}
    )
    anchors: dict[HoldingKey, Anchor | None] = {}
    for account_id, asset_id in deferred.anchors:
        account = accounts[account_id]
        if measures_holdings(account.tracking_mode):
            anchors[account_id, asset_id] = await _anchor(
                session, account_id, asset_id, account
            )
    state = _LockedState(accounts, fiat, anchors)
    await _refuse_deferred_shortfall(session, state, deferred)
    await _refuse_deferred_lots(session, state, deferred)


async def _refuse_deferred_shortfall(
    session: AsyncSession, state: _LockedState, deferred: DeferredChecks
) -> None:
    since = _first_days((*deferred.posted, *deferred.removed))
    holdings: list[Holding] = []
    moved_from: dict[HoldingKey, Anchor | None] = {}
    for key, anchor in state.anchors.items():
        account_id, asset_id = key
        account = state.accounts[account_id]
        checked = checked_buckets(
            account.tracking_mode, account.allow_negative, asset_id in state.fiat
        )
        if key in deferred.moved:
            moved_from[key] = deferred.anchors[key]
        nets = await repository.daily_nets(
            session,
            account_id,
            asset_id,
            anchor_on=None if anchor is None else anchor.on,
            since=date.min if key in moved_from else since[key],
        )
        holdings.append(Holding(account_id, asset_id, anchor, tuple(nets), checked))
    refuse_shortfall(holdings, deferred.posted, deferred.removed, moved_from)


async def _refuse_deferred_lots(
    session: AsyncSession, state: _LockedState, deferred: DeferredChecks
) -> None:
    """Refuse a batch that leaves a draw its lots don't bear out: a recorded one, or
    one of its own. Checked from the first day it changed each holding: that of its
    earliest leg there, or of either anchor if it moved the anchor."""
    since = _first_days(
        leg
        for leg in (*deferred.posted, *deferred.removed)
        # A move between buckets changes no lot's bound and no single candidate.
        if leg.role not in BETWEEN_BUCKETS
    )
    dependent: dict[UUID, None] = {}
    for key in sorted(since.keys() | (deferred.moved & state.anchors.keys())):
        account_id, asset_id = key
        if asset_id in state.fiat:
            continue
        # None at a snapshot-mode account too, whose legs never say what it holds.
        anchor = state.anchors.get(key)
        days = [since.get(key)]
        if key in deferred.moved and key in state.anchors:
            days += [each.on for each in (anchor, deferred.anchors[key]) if each]
        legs = await repository.lot_legs(
            session, asset_id, account_id, through=date.max
        )
        conflicts = lot_conflicts(
            account_id, legs, anchor, min(day for day in days if day is not None)
        )
        dependent.update(dict.fromkeys(conflicts))
    if dependent:
        raise LotAllocationConflict(tuple(dependent))


def _first_days(legs: Iterable[Movement]) -> dict[HoldingKey, date]:
    """The day of the earliest of ``legs`` at each account's asset."""
    first: dict[HoldingKey, date] = {}
    for leg in legs:
        if leg.holder != "transit":
            key = leg.holder, leg.asset_id
            first[key] = min(leg.effective_on, first.get(key, leg.effective_on))
    return first


def _related_operations(command: Command | None) -> frozenset[UUID]:
    """The operation a fee or tax withheld names as the one it relates to."""
    if (
        isinstance(command, Fee | TaxWithheld)
        and command.related_operation_id is not None
    ):
        return frozenset({command.related_operation_id})
    return frozenset()


async def _refuse_unknown_related_asset(
    session: AsyncSession, command: Command
) -> None:
    """Refuse income whose related asset the owner doesn't have, as a missing one.

    The revision's payload is all that keeps it, so no foreign key checks it.
    """
    if (
        isinstance(command, Interest | Dividend)
        and command.related_asset_id is not None
        and not await repository.has_asset(session, command.related_asset_id)
    ):
        raise NotFound


async def _link_related(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    revision_id: UUID,
    command: Command,
) -> None:
    """Link a fee or tax withheld's revision to the operation it relates to, and to
    the disclosed component there that it books, if one matches
    (docs/accounting.md#related-operations).

    The related operation is locked, so its current revision and the components
    other charges book stay as read until commit.
    """
    if (
        not isinstance(command, Fee | TaxWithheld)
        or command.related_operation_id is None
    ):
        return
    related = command.related_operation_id
    components = await repository.related_components(
        session, related, charge_id=operation_id
    )
    await repository.insert_link(
        session,
        owner,
        operation_id,
        revision_id,
        related,
        booked_component(command, components),
    )


def _demoted(displaced: StoredSnapshot, demotion: Demotion) -> RecordSnapshot:
    """The statement that repeats the displaced opening in full, and supersedes it."""
    opening = displaced.snapshot
    return RecordSnapshot(
        displaced.account_id,
        displaced.asset_id,
        opening.observed_on,
        opening.quantity,
        "statement",
        displaced.source,
        available=displaced.available,
        blocked=displaced.blocked,
        restricted=displaced.restricted,
        in_transit=displaced.in_transit,
        document_date=displaced.document_date,
        supersedes_id=demotion.supersedes_id,
        reason=demotion.reason,
    )


async def _refuse_moved_shortfall(
    session: AsyncSession,
    holding: HoldingKey,
    account: PostingAccount,
    anchor: Anchor | None,
    previous: Anchor | None,
) -> None:
    """Refuse an anchor that leaves the holding short at the end of a day: it changes
    every balance after it."""
    account_id, asset_id = holding
    fiat = bool(await repository.fiat_assets(session, [asset_id]))
    checked = checked_buckets(account.tracking_mode, account.allow_negative, fiat)
    if not checked:
        return
    nets = await repository.daily_nets(
        session,
        account_id,
        asset_id,
        anchor_on=None if anchor is None else anchor.on,
        since=date.min,
    )
    refuse_anchor_shortfall(
        Holding(account_id, asset_id, anchor, tuple(nets), checked), previous
    )


async def _refuse_moved_lots(
    session: AsyncSession,
    holding: HoldingKey,
    account: PostingAccount,
    anchor: Anchor | None,
    previous: Anchor | None,
) -> None:
    """Refuse an anchor that breaks a lot draw: it changes what the holding's lots
    may hold.

    Cash is in no lot, and a snapshot-mode account's legs never say what it holds,
    so neither has its lots checked again.
    """
    account_id, asset_id = holding
    if not measures_holdings(account.tracking_mode) or await repository.fiat_assets(
        session, [asset_id]
    ):
        return
    legs = await repository.lot_legs(session, asset_id, account_id, through=date.max)
    conflicts = anchor_lot_conflicts(account_id, legs, anchor, previous)
    if conflicts:
        raise LotAllocationConflict(conflicts)


async def _anchor(
    session: AsyncSession, account_id: UUID, asset_id: UUID, account: PostingAccount
) -> Anchor | None:
    """The anchor of the account's asset: its active opening, or its opening day."""
    openings = await repository.active_openings(session, account_id, asset_id)
    return select_anchor(openings, account.opened_on)


async def _read_locked(session: AsyncSession, legs: Sequence[Movement]) -> _LockedState:
    """What the writer of ``legs`` reads under their accounts' locks.

    An anchor is read once: neither a posting nor a correction moves one, and the
    accounts' locks keep every other writer out. Another owner's account isn't
    among the owner's accounts: its foreign key refuses the write later.
    """
    accounts = await repository.posting_accounts(session, _accounts_of(legs))
    fiat = await repository.fiat_assets(session, {leg.asset_id for leg in legs})
    anchors: dict[tuple[UUID, UUID], Anchor | None] = {}
    for account_id, asset_id in sorted(_held(legs)):
        account = accounts.get(account_id)
        if account is not None and measures_holdings(account.tracking_mode):
            anchors[account_id, asset_id] = await _anchor(
                session, account_id, asset_id, account
            )
    return _LockedState(accounts, fiat, anchors)


def _admitted(
    plan: PostingPlan, state: _LockedState
) -> tuple[PostingPlan, tuple[OpenedLot, ...]]:
    """The plan with the lots it opens named, once its legs are dated within their
    accounts' open days and it trades no cash: cash is in no lot."""
    refuse_outside_open_days(
        plan,
        {
            account_id: account.opened_on
            for account_id, account in state.accounts.items()
            if account.opened_on is not None
        },
        {
            account_id: account.closed_on
            for account_id, account in state.accounts.items()
            if account.closed_on is not None
        },
    )
    refuse_fiat_trade(plan, state.fiat)
    return name_new_lots(plan, iter(new_id, None))


async def _write_legs(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    revision: NewRevision,
    plan: PostingPlan,
    opened: Sequence[OpenedLot],
) -> None:
    """The lots the plan opens, with the operation as their origin, then its legs.

    A replaced buy opens a new lot: the old one stays, carried by no current leg.
    """
    if opened:
        await repository.insert_lots(session, owner, operation_id, opened)
    await repository.insert_movements(
        session, owner, operation_id, revision.id, plan.movements
    )


async def _balances(
    session: AsyncSession, state: _LockedState
) -> dict[tuple[UUID, UUID], Balance]:
    """The whole of each holding with an anchor, once every leg of it is counted."""
    nets = await repository.holding_nets(session, state.anchors, through=date.max)
    legs = {
        holding: list(held)
        for holding, held in groupby(nets, attrgetter("account_id", "asset_id"))
    }
    return {
        holding: balance_as_of(anchor, legs.get(holding, []), date.max)
        for holding, anchor in state.anchors.items()
    }


def _accounts_of(legs: Iterable[Movement]) -> frozenset[UUID]:
    """The accounts the legs are at. A transit holder is none of them."""
    return frozenset(leg.holder for leg in legs if leg.holder != "transit")


def _held(legs: Iterable[Movement]) -> set[tuple[UUID, UUID]]:
    """Each (account, asset) the legs are at."""
    return {(leg.holder, leg.asset_id) for leg in legs if leg.holder != "transit"}


def _lots_of(legs: Iterable[Movement]) -> frozenset[UUID]:
    """The lots the legs carry, or their command names. A lot a buy opens has no
    ID until it is written, so no other writer can hold it."""
    return frozenset(
        allocation.lot
        for leg in legs
        for allocation in leg.lots
        if isinstance(allocation.lot, UUID)
    )


async def _attribute(
    session: AsyncSession,
    plan: PostingPlan,
    state: _LockedState,
    deferred: DeferredChecks | None,
) -> PostingPlan:
    """Name the lots each of the plan's draws comes from, from those at its source.

    Each source is read once, up to its latest draw. A draw that names its lots,
    or one from a snapshot-mode account, whose legs never say what it holds, reads
    none. Nor does one from another owner's account, which holds nothing the owner
    can see: its foreign key refuses the posting later. What a source's opening
    holds that its legs don't say is told by the legs recorded so far and the
    plan's, or with ``deferred``, by its whole batch.
    """
    accounts = state.accounts
    unmeasured = {
        account_id
        for account_id, account in accounts.items()
        if not measures_holdings(account.tracking_mode)
    }
    draws = [draw for draw in plan.draws if draw.asset_id not in state.fiat]
    read_through: dict[HoldingKey, date] = {}
    for draw in draws:
        if (
            not draw.lots
            and draw.account_id in accounts
            and draw.account_id not in unmeasured
        ):
            source = draw.account_id, draw.asset_id
            read_through[source] = max(draw.on, read_through.get(source, draw.on))
    history: dict[HoldingKey, list[HeldLeg[UUID]]] = {}
    unexplained: dict[HoldingKey, date] = {}
    for source, through in sorted(read_through.items()):
        account_id, asset_id = source
        if deferred is None:
            beyond = await _beyond_its_legs(
                session,
                account_id,
                asset_id,
                state.anchors.get(source),
                planned=[
                    leg
                    for leg in plan.movements
                    if (leg.holder, leg.asset_id) == source
                ],
            )
        else:
            beyond = deferred.unexplained.get(source)
        history[source] = await _lot_history(
            session, account_id, asset_id, beyond, through=through
        )
        if beyond is not None:
            unexplained[source] = beyond.effective_on
    # Those units may have been there any day before the opening.
    uncertain = {
        draw
        for draw in draws
        if (until := unexplained.get((draw.account_id, draw.asset_id))) is not None
        and draw.on <= until
    }
    return attribute_draws(
        plan,
        {draw: history.get((draw.account_id, draw.asset_id), []) for draw in draws},
        unmeasured,
        uncertain,
    )


async def _lot_history(
    session: AsyncSession,
    account_id: UUID,
    asset_id: UUID,
    beyond: HeldLeg[UUID] | None,
    *,
    through: date,
) -> list[HeldLeg[UUID]]:
    """The asset's legs at the account up to the end of ``through``, led by what its
    opening holds ``beyond`` its legs, on the opening's own day."""
    legs = await repository.lot_legs(session, asset_id, account_id, through=through)
    return legs if beyond is None else [beyond, *legs]


async def _beyond_its_legs(
    session: AsyncSession,
    account_id: UUID,
    asset_id: UUID,
    anchor: Anchor | None,
    *,
    planned: Sequence[DatedQuantity] = (),
) -> HeldLeg[UUID] | None:
    """What the holding's ``anchor`` holds that its legs up to then, the ``planned``
    ones not yet written included, don't say, as a leg on the anchor's day. Until
    that day the holding's history is incomplete: those units may have been there
    any day before it."""
    if anchor is None or anchor.on is None:
        return None
    held = await repository.held_through(session, asset_id, {account_id: anchor.on})
    return anchor_leg(
        account_id, [held[account_id], *planned], anchor, through=anchor.on
    )


async def _refuse_lot_conflicts(
    session: AsyncSession,
    state: _LockedState,
    legs: Sequence[Movement],
    operation_id: UUID,
) -> None:
    """Refuse a write of ``legs``, posted or replaced, that leaves a lot at an
    account unable to cover a draw, or a later draw's single candidate no longer
    the only lot it could be.

    Checked after the writes, from the earliest of ``legs`` at each account and
    asset. A transit holder's portion comes only from its own transfer, which never
    delivers more than it sent.
    """
    since: dict[tuple[UUID, UUID], date] = {}
    for leg in legs:
        # A move between buckets changes no lot's bound and no single candidate.
        if (
            leg.holder == "transit"
            or leg.asset_id in state.fiat
            or leg.role in BETWEEN_BUCKETS
        ):
            continue
        holding = leg.holder, leg.asset_id
        since[holding] = min(leg.effective_on, since.get(holding, leg.effective_on))
    dependent: dict[UUID, None] = {}
    for (account_id, asset_id), checked_from in sorted(since.items()):
        anchor = state.anchors.get((account_id, asset_id))
        # The operation's legs are written, so they are among those read.
        beyond = await _beyond_its_legs(session, account_id, asset_id, anchor)
        held = await _lot_history(
            session, account_id, asset_id, beyond, through=date.max
        )
        for overdraft in lot_overdrafts(held, checked_from):
            if operation_id in overdraft.operation_ids:
                raise LotNotAvailable
            dependent.update(dict.fromkeys(overdraft.operation_ids))
        unknown = None if beyond is None else beyond.effective_on
        dependent.update(
            dict.fromkeys(
                unsettled_inferences(held, checked_from, operation_id, unknown)
            )
        )
    if dependent:
        raise LotAllocationConflict(tuple(dependent))


async def _refuse_shortfall(
    session: AsyncSession,
    state: _LockedState,
    posted: Sequence[Movement],
    removed: Sequence[Movement],
    *,
    since: date,
) -> None:
    """Check, from ``since`` on, the buckets that may not go below zero of each
    holding the ``posted`` legs, or a correction's ``removed`` ones, are at.

    The legs are written, so every account is the owner's: another owner's would
    have broken a foreign key.
    """
    holdings: list[Holding] = []
    for account_id, asset_id in _held([*posted, *removed]):
        account = state.accounts[account_id]
        checked = checked_buckets(
            account.tracking_mode, account.allow_negative, asset_id in state.fiat
        )
        if not checked:
            continue
        anchor = state.anchors[account_id, asset_id]
        legs = await repository.daily_nets(
            session,
            account_id,
            asset_id,
            anchor_on=None if anchor is None else anchor.on,
            since=since,
        )
        holdings.append(Holding(account_id, asset_id, anchor, tuple(legs), checked))
    refuse_shortfall(holdings, posted, removed)


def _payload(command: Command) -> dict[str, Any]:
    """The facts the revision keeps: the command as JSON, decimals as strings."""
    payload: dict[str, Any] = _COMMANDS.dump_python(command, mode="json")
    return payload
