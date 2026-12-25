"""Balances derived from an anchor and movements, and checked against snapshots.

See docs/accounting.md#balances. Snapshots and anchors are of one (account, asset)'s
whole holding, whose balance adds the movements of every bucket. One bucket's balance
starts from its ``bucket_anchor`` and adds only that bucket's movements. A function
that takes snapshots needs every one of the (account, asset)'s, because whether one
is active depends on the others.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from operator import attrgetter
from typing import Literal, Protocol
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.errors import (
    ACCOUNT_CLOSED,
    ACCOUNT_NOT_OPENED,
    ALREADY_SUPERSEDED,
    BELOW_ZERO,
    BREAKDOWN_MISMATCH,
    IN_TRANSIT_AT_ACCOUNT,
    MISSING,
    NOT_BEFORE_OPENING,
    OPENING_EXISTS,
    InvalidField,
    InvalidFields,
    NotFound,
)
from src.ledger.core.commands import RecordSnapshot
from src.ledger.core.movements import BUCKETS, Bucket

type HistoryStatus = Literal["anchored", "unanchored", "before_first_anchor"]


class DatedQuantity(Protocol):
    """A signed quantity booked on a day: a movement, or a lot allocation."""

    @property
    def effective_on(self) -> date: ...

    @property
    def quantity(self) -> Decimal: ...


class BucketedQuantity(DatedQuantity, Protocol):
    """A signed quantity booked on a day in one bucket: a leg, or a day's net."""

    @property
    def bucket(self) -> Bucket: ...


@dataclass(frozen=True, slots=True)
class StatedParts:
    """The parts of a holding a source states, each None when it doesn't."""

    available: Decimal | None = None
    blocked: Decimal | None = None
    restricted: Decimal | None = None
    in_transit: Decimal | None = None

    def completed(self, quantity: Decimal) -> StatedParts:
        """The parts with the one left out, if only one is, as the rest of
        ``quantity``: the others say it too."""
        parts = {
            "available": self.available,
            "blocked": self.blocked,
            "restricted": self.restricted,
            "in_transit": self.in_transit,
        }
        missing = [name for name, part in parts.items() if part is None]
        if len(missing) != 1:
            return self
        with localcontext(LEDGER_CONTEXT):
            rest = quantity - sum(
                (part for part in parts.values() if part is not None), Decimal(0)
            )
        return replace(self, **{missing[0]: rest})


@dataclass(frozen=True, slots=True)
class Snapshot:
    """An observed end-of-day quantity, never changed once recorded, with the part
    of it its source says is blocked, if it says (``StatedParts.completed``)."""

    id: UUID
    observed_on: date
    quantity: Decimal
    purpose: Literal["opening", "statement"]
    recorded_at: datetime
    supersedes_id: UUID | None = None
    blocked: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Anchor:
    """The quantity at the end of ``on``, which a ledger-mode balance starts from,
    and the part of it its opening states is blocked, if it does.

    ``on`` is ``None`` for a zero before every day: that of an account opened on
    the calendar's first day, which has no day before it.
    """

    on: date | None
    quantity: Decimal
    blocked: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Balance:
    """``quantity`` is None before the first anchor, where history is missing."""

    quantity: Decimal | None
    history_status: HistoryStatus


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """A checkpoint against the ledger, with ``difference = stated − calculated``.

    ``history_status`` is the calculated balance's: an unanchored one may lack history.
    """

    calculated: Decimal | None
    stated: Decimal
    difference: Decimal | None
    history_status: HistoryStatus


@dataclass(frozen=True, slots=True)
class Demotion:
    """The statement that repeats the displaced opening ``supersedes_id``.

    It repeats that row in full, bucket breakdown and document date included, so the
    old opening is still reconciled as it was stated.
    """

    supersedes_id: UUID
    reason: Literal["demoted_by_backfill"] = "demoted_by_backfill"


class ConflictingOpenings(Exception):
    """More than one opening of an (account, asset) is active, so none can anchor it."""

    def __init__(self, opening_ids: tuple[UUID, ...]) -> None:
        super().__init__(*opening_ids)
        self.opening_ids = opening_ids


class OpeningExists(Exception):
    """An opening that would stand beside the active one, without adopting it."""

    def __init__(self) -> None:
        super().__init__(OPENING_EXISTS)


def select_anchor(
    snapshots: Iterable[Snapshot], opened_on: date | None
) -> Anchor | None:
    """Pick the anchor in the order docs/accounting.md#ledger-mode sets.

    An active opening is a statement of the balance, so it wins. Without one, an
    account that is known to open on ``opened_on`` held nothing the day before.
    With neither, there is no anchor: the balance sums every movement from zero and
    is marked ``unanchored``, because earlier history may be missing.
    """
    opening = _active_opening(snapshots)
    if opening is not None:
        return Anchor(opening.observed_on, opening.quantity, opening.blocked)
    if opened_on is not None:
        day_before = None if opened_on == date.min else opened_on - timedelta(days=1)
        return Anchor(day_before, Decimal(0))
    return None


def bucket_anchor(
    anchor: Anchor | None, bucket: Bucket, movements: Iterable[BucketedQuantity]
) -> Anchor | None:
    """The part of the whole holding's ``anchor`` that one bucket starts from.

    An opening that states how much of the holding was blocked sets it, and the
    rest is available. Without that, the ledger's restrictions up to its date
    say: those units stay blocked. ``movements`` are the (account, asset)'s, of
    every bucket and date.
    """
    if anchor is None:
        return None
    with localcontext(LEDGER_CONTEXT):
        blocked = (
            _blocked_by_restrictions(anchor, movements)
            if anchor.blocked is None
            else anchor.blocked
        )
        parts = {"available": anchor.quantity - blocked, "blocked": blocked}
    return Anchor(anchor.on, parts.get(bucket, Decimal(0)))


def balance_as_of(
    anchor: Anchor | None, movements: Iterable[DatedQuantity], as_of: date
) -> Balance:
    """The balance at the end of ``as_of``."""
    if anchor is not None and anchor.on is not None and as_of < anchor.on:
        return Balance(None, "before_first_anchor")
    start, counted = _counted(anchor, movements)
    with localcontext(LEDGER_CONTEXT):
        quantity = sum(
            (
                movement.quantity
                for movement in counted
                if movement.effective_on <= as_of
            ),
            start,
        )
    return Balance(quantity, "unanchored" if anchor is None else "anchored")


def balances_on(
    anchor: Anchor | None, movements: Iterable[DatedQuantity], days: Iterable[date]
) -> dict[date, Balance]:
    """The balance at the end of each of ``days``, as ``balance_as_of`` gives it,
    from one pass over the movements."""
    start, counted = _counted(anchor, movements)
    counted.sort(key=attrgetter("effective_on"))
    status: HistoryStatus = "unanchored" if anchor is None else "anchored"
    balances: dict[date, Balance] = {}
    total, taken = start, 0
    with localcontext(LEDGER_CONTEXT):
        for day in sorted(set(days)):
            if anchor is not None and anchor.on is not None and day < anchor.on:
                balances[day] = Balance(None, "before_first_anchor")
                continue
            while taken < len(counted) and counted[taken].effective_on <= day:
                total += counted[taken].quantity
                taken += 1
            balances[day] = Balance(total, status)
    return balances


def bucket_balances_as_of(
    anchor: Anchor | None, movements: Iterable[BucketedQuantity], as_of: date
) -> dict[Bucket, Decimal] | None:
    """Each bucket's balance at the end of ``as_of``, or None before the first anchor.

    ``movements`` are the holding's, of every bucket. Each bucket starts from its
    part of the anchor, so the balances add up to the holding's.
    """
    movements = list(movements)
    balances: dict[Bucket, Decimal] = {}
    for bucket in BUCKETS:
        balance = balance_as_of(
            bucket_anchor(anchor, bucket, movements),
            [movement for movement in movements if movement.bucket == bucket],
            as_of,
        )
        if balance.quantity is None:
            return None
        balances[bucket] = balance.quantity
    return balances


def end_of_day_balances(
    anchor: Anchor | None, movements: Iterable[DatedQuantity]
) -> list[tuple[date, Decimal]]:
    """The balance at the end of each day a counted movement falls on, by date.

    Movements are summed per day first, so their order within a day never matters.
    """
    balance, counted = _counted(anchor, movements)
    daily: defaultdict[date, Decimal] = defaultdict(Decimal)
    balances: list[tuple[date, Decimal]] = []
    with localcontext(LEDGER_CONTEXT):
        for movement in counted:
            daily[movement.effective_on] += movement.quantity
        for day in sorted(daily):
            balance += daily[day]
            balances.append((day, balance))
    return balances


def reconcile_checkpoint(
    checkpoint: Snapshot, anchor: Anchor | None, movements: Iterable[DatedQuantity]
) -> Reconciliation:
    """Compare a statement with the ledger on its date: reported, never enforced.

    A statement's quantity is the whole holding, so ``anchor`` is the whole holding's
    and ``movements`` are those of every bucket.
    """
    return reconcile_checkpoints([checkpoint], anchor, movements)[checkpoint.id]


def reconcile_checkpoints(
    checkpoints: Sequence[Snapshot],
    anchor: Anchor | None,
    movements: Iterable[DatedQuantity],
) -> dict[UUID, Reconciliation]:
    """Each of one holding's checkpoints compared with the ledger on its date, from
    one pass over the movements (``reconcile_checkpoint``)."""
    calculated = balances_on(
        anchor, movements, (checkpoint.observed_on for checkpoint in checkpoints)
    )
    return {
        checkpoint.id: _reconciled(checkpoint, calculated[checkpoint.observed_on])
        for checkpoint in checkpoints
    }


def _reconciled(checkpoint: Snapshot, calculated: Balance) -> Reconciliation:
    if calculated.quantity is None:
        return Reconciliation(
            None, checkpoint.quantity, None, calculated.history_status
        )
    with localcontext(LEDGER_CONTEXT):
        difference = checkpoint.quantity - calculated.quantity
    return Reconciliation(
        calculated.quantity, checkpoint.quantity, difference, calculated.history_status
    )


def snapshot_mode_balance(
    snapshots: Iterable[Snapshot], as_of: date
) -> Snapshot | None:
    """The latest active observation on or before ``as_of``, if any.

    Movements never change a snapshot-mode balance, and the difference between two
    observations is never income (docs/accounting.md#snapshot-mode).
    """
    return _latest(active_snapshots(snapshots), as_of)


def statement_checkpoints(
    snapshots: Iterable[Snapshot], tracking_mode: str
) -> list[Snapshot]:
    """One holding's active statements, if its account is in ledger mode: a
    snapshot-mode balance never comes from its legs, so nothing there is reconciled
    (docs/accounting.md#statement-checkpoints)."""
    if tracking_mode != "ledger":
        return []
    return [
        snapshot
        for snapshot in active_snapshots(snapshots)
        if snapshot.purpose == "statement"
    ]


def latest_checkpoint(
    snapshots: Iterable[Snapshot], tracking_mode: str, as_of: date
) -> Snapshot | None:
    """The latest of one holding's checkpoints on or before ``as_of``, if any."""
    return _latest(statement_checkpoints(snapshots, tracking_mode), as_of)


def _latest(snapshots: Iterable[Snapshot], as_of: date) -> Snapshot | None:
    """The latest snapshot on or before ``as_of``, if any.

    Of two of one day, the later recorded counts. Two rows can share
    ``recorded_at``, as a demoted opening's copy shares the opening's, and then the
    ID settles it (ADR-0003), so the answer never depends on the order they are read.
    """
    return max(
        (snapshot for snapshot in snapshots if snapshot.observed_on <= as_of),
        key=lambda snapshot: (snapshot.observed_on, snapshot.recorded_at, snapshot.id),
        default=None,
    )


def adopt_earlier_opening(
    snapshots: Iterable[Snapshot], opening_on: date
) -> Demotion | None:
    """The checkpoint the current opening becomes when one of ``opening_on`` is adopted.

    None when there is no opening to demote. The old opening stays as a statement, so
    it is still reconciled (docs/accounting.md#adopting-an-earlier-opening-backfill).
    """
    current = _active_opening(snapshots)
    if current is None:
        return None
    if opening_on >= current.observed_on:
        raise InvalidField("observed_on", NOT_BEFORE_OPENING)
    return Demotion(supersedes_id=current.id)


def admit_snapshot(
    snapshots: Iterable[Snapshot],
    record: RecordSnapshot,
    *,
    opened_on: date | None,
    closed_on: date | None,
) -> Demotion | None:
    """Check a new snapshot against its account's open days and the others of its
    account and asset, and name the opening it demotes, if it adopts an earlier one.

    The account held nothing before it opened. The end of the day before is its
    starting point, which a statement's balance at the start of its first day is
    dated on (docs/accounting.md#statement-checkpoints), so no snapshot is earlier.
    Nor is one later than the day the account closed
    (docs/accounting.md#closing-day). A correction supersedes one of their active
    snapshots. An opening never stands beside another active one: it corrects that
    one, or adopts an earlier date and turns it into a checkpoint, or it is refused
    (docs/accounting.md#adopting-an-earlier-opening-backfill).
    """
    _refuse_correction_fields(record)
    _refuse_breakdown(record)
    if opened_on is not None and (opened_on - record.observed_on).days > 1:
        raise InvalidField("observed_on", ACCOUNT_NOT_OPENED)
    if closed_on is not None and record.observed_on > closed_on:
        raise InvalidField("observed_on", ACCOUNT_CLOSED)
    snapshots = list(snapshots)
    if record.supersedes_id is not None:
        _refuse_supersedes(snapshots, record.supersedes_id)
    if record.purpose != "opening":
        return None
    current = _active_opening(snapshots)
    if current is None or current.id == record.supersedes_id:
        return None
    if not record.adopt_as_opening:
        raise OpeningExists
    return adopt_earlier_opening(snapshots, record.observed_on)


def refuse_transit_opening(record: RecordSnapshot, *, tracking_mode: str) -> None:
    """Refuse an opening at a ledger-mode account that states units in transit, or
    whose breakdown leaves them as the one part it leaves out.

    A ledger account's units in transit are held by their transfer's transit
    holder, so its buckets have none to start from: counted at the account, they
    would be counted twice, or spent. A statement is only reported, and a
    snapshot-mode position takes its units in transit from its observation.
    """
    if record.purpose != "opening" or tracking_mode != "ledger":
        return
    stated = StatedParts(
        record.available, record.blocked, record.restricted, record.in_transit
    )
    in_transit = stated.completed(record.quantity).in_transit
    if in_transit is not None and in_transit != 0:
        raise InvalidField("in_transit", IN_TRANSIT_AT_ACCOUNT)


def active_snapshots(snapshots: Iterable[Snapshot]) -> list[Snapshot]:
    """A snapshot is active until another one supersedes it."""
    snapshots = list(snapshots)
    superseded = {snapshot.supersedes_id for snapshot in snapshots}
    return [snapshot for snapshot in snapshots if snapshot.id not in superseded]


def _refuse_correction_fields(record: RecordSnapshot) -> None:
    """A correction names the snapshot it supersedes and says why: one without the
    other is no correction."""
    if record.supersedes_id is not None and record.reason is None:
        raise InvalidField("reason", MISSING)
    if record.supersedes_id is None and record.reason is not None:
        raise InvalidField("supersedes_id", MISSING)


def _refuse_breakdown(record: RecordSnapshot) -> None:
    """The parts of the holding a source states fit in it.

    Units blocked, restricted or in transit are never below zero. An overdraft's
    available part may be, so while it isn't stated it can take any remainder.
    Once it is, the parts stated add up to no more than the holding: those that
    aren't can only add to them. With every part stated, nothing is left to hold
    a difference, so they add up to the holding exactly.
    """
    held_apart = {
        "blocked": record.blocked,
        "restricted": record.restricted,
        "in_transit": record.in_transit,
    }
    below = [
        (path, BELOW_ZERO)
        for path, part in held_apart.items()
        if part is not None and part < 0
    ]
    if below:
        raise InvalidFields(*below)
    if record.available is None:
        return
    stated = [part for part in held_apart.values() if part is not None]
    complete = len(stated) == len(held_apart)
    with localcontext(LEDGER_CONTEXT):
        total = sum(stated, record.available)
    if total > record.quantity or (complete and total != record.quantity):
        raise InvalidField("", BREAKDOWN_MISMATCH)


def _refuse_supersedes(snapshots: list[Snapshot], supersedes_id: UUID) -> None:
    """A snapshot is superseded once, and only by one of its account and asset."""
    if supersedes_id not in {snapshot.id for snapshot in snapshots}:
        raise NotFound
    if supersedes_id in {snapshot.supersedes_id for snapshot in snapshots}:
        raise InvalidField("supersedes_id", ALREADY_SUPERSEDED)


def _blocked_by_restrictions(
    anchor: Anchor, movements: Iterable[BucketedQuantity]
) -> Decimal:
    """What the restrictions up to the anchor's day left blocked.

    When the legs up to then add up to the anchor, the history there is whole,
    and their split stands: at an overdraft account more can be blocked than the
    holding nets. Otherwise history before an opening is incomplete, such as a
    restrict whose release was never entered, so it never blocks more than the
    opening holds, or less than nothing.
    """
    held = [movement for movement in movements if _holds(anchor, movement.effective_on)]
    restricted = sum(
        (movement.quantity for movement in held if movement.bucket == "blocked"),
        Decimal(0),
    )
    if sum((movement.quantity for movement in held), Decimal(0)) == anchor.quantity:
        return restricted
    return max(Decimal(0), min(restricted, anchor.quantity))


def _counted(
    anchor: Anchor | None, movements: Iterable[DatedQuantity]
) -> tuple[Decimal, list[DatedQuantity]]:
    """The quantity a balance starts from, and the movements it adds to it.

    Only movements dated strictly after the anchor count: the anchor already includes
    the rest. They stay in history, and count again if an earlier anchor is adopted
    (docs/accounting.md#ledger-mode).
    """
    if anchor is None:
        return Decimal(0), list(movements)
    return anchor.quantity, [
        movement for movement in movements if not _holds(anchor, movement.effective_on)
    ]


def _holds(anchor: Anchor, day: date) -> bool:
    """Whether ``anchor`` already includes what was booked on ``day``."""
    return anchor.on is not None and day <= anchor.on


def _active_opening(snapshots: Iterable[Snapshot]) -> Snapshot | None:
    openings = [
        snapshot
        for snapshot in active_snapshots(snapshots)
        if snapshot.purpose == "opening"
    ]
    # At most one opening is active: choosing between two would guess the anchor.
    if len(openings) > 1:
        raise ConflictingOpenings(tuple(opening.id for opening in openings))
    return openings[0] if openings else None
