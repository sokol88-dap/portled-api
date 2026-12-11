"""Balances derived from an anchor and movements, and checked against snapshots.

See docs/accounting.md#balances. Snapshots and anchors are of one (account, asset)'s
whole holding, whose balance adds the movements of every bucket. One bucket's balance
starts from its ``bucket_anchor`` and adds only that bucket's movements. A function
that takes snapshots needs every one of the (account, asset)'s, because whether one
is active depends on the others.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Literal, Protocol
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.errors import NOT_BEFORE_OPENING, InvalidField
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
class Snapshot:
    """An observed end-of-day quantity, never changed once recorded."""

    id: UUID
    observed_on: date
    quantity: Decimal
    purpose: Literal["opening", "statement"]
    recorded_at: datetime
    supersedes_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Anchor:
    """The quantity at the end of ``on``, which a ledger-mode balance starts from.

    ``on`` is ``None`` for a zero before every day: that of an account opened on
    the calendar's first day, which has no day before it.
    """

    on: date | None
    quantity: Decimal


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
        return Anchor(opening.observed_on, opening.quantity)
    if opened_on is not None:
        day_before = None if opened_on == date.min else opened_on - timedelta(days=1)
        return Anchor(day_before, Decimal(0))
    return None


def bucket_anchor(
    anchor: Anchor | None, bucket: Bucket, movements: Iterable[BucketedQuantity]
) -> Anchor | None:
    """The part of the whole holding's ``anchor`` that one bucket starts from.

    An opening doesn't say how much of the holding was blocked, but the ledger's
    restrictions up to its date do: those units stay blocked, and the rest is
    available. ``movements`` are the (account, asset)'s, of every bucket and date.
    """
    if anchor is None:
        return None
    with localcontext(LEDGER_CONTEXT):
        restricted = sum(
            (
                movement.quantity
                for movement in movements
                if movement.bucket == "blocked"
                and _holds(anchor, movement.effective_on)
            ),
            Decimal(0),
        )
        # History before an opening can be incomplete, such as a restrict whose
        # release was never entered, so it never blocks more than the opening holds,
        # or less than nothing.
        blocked = max(Decimal(0), min(restricted, anchor.quantity))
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
    calculated = balance_as_of(anchor, movements, checkpoint.observed_on)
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
    observed = [
        snapshot for snapshot in _active(snapshots) if snapshot.observed_on <= as_of
    ]
    # Of two observations of one day, the later recorded counts. Rows recorded in one
    # transaction share recorded_at, and then the ID settles it (ADR-0003), so the
    # answer never depends on the order they were read in.
    return max(
        observed,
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


def _active(snapshots: Iterable[Snapshot]) -> list[Snapshot]:
    """A snapshot is active until another one supersedes it."""
    snapshots = list(snapshots)
    superseded = {snapshot.supersedes_id for snapshot in snapshots}
    return [snapshot for snapshot in snapshots if snapshot.id not in superseded]


def _active_opening(snapshots: Iterable[Snapshot]) -> Snapshot | None:
    openings = [
        snapshot for snapshot in _active(snapshots) if snapshot.purpose == "opening"
    ]
    # At most one opening is active: choosing between two would guess the anchor.
    if len(openings) > 1:
        raise ConflictingOpenings(tuple(opening.id for opening in openings))
    return openings[0] if openings else None
