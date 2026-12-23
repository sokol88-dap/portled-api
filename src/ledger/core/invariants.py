"""What every write must leave true, checked on end-of-day values only.

See docs/accounting.md#invariants. Within a day the order of movements never matters,
so the checks look only at each day's closing value.
"""

from collections import defaultdict
from collections.abc import Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.errors import (
    INSUFFICIENT_QUANTITY,
    LOT_ALLOCATION_CONFLICT,
    LOT_NOT_AVAILABLE,
)
from src.ledger.core.balances import (
    Anchor,
    BucketedQuantity,
    DatedQuantity,
    balances_on,
    bucket_anchor,
    end_of_day_balances,
)
from src.ledger.core.lots import HeldLeg, LotSource, anchor_leg
from src.ledger.core.movements import BUCKETS, Bucket, Holder, Movement


@dataclass(frozen=True, slots=True)
class Shortfall:
    """``quantity`` is how many units the end of ``on`` lacks."""

    on: date
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class HoldingShortfall:
    """An account's (asset, bucket) that ends ``on`` with ``quantity`` units too few."""

    account_id: UUID
    asset_id: UUID
    bucket: Bucket
    on: date
    quantity: Decimal


class InsufficientQuantity(Exception):
    def __init__(self, shortfall: HoldingShortfall) -> None:
        super().__init__(INSUFFICIENT_QUANTITY)
        self.shortfall = shortfall


class LotNotAvailable(Exception):
    """A lot allocation draws more than the lot's portion at its holder."""

    def __init__(self) -> None:
        super().__init__(LOT_NOT_AVAILABLE)


class LotAllocationConflict(Exception):
    """A change would break lot allocations later operations made. An import's commit
    names those of its own operations by their draft items, ``item_ids``."""

    def __init__(
        self, operation_ids: tuple[UUID, ...], item_ids: tuple[UUID, ...] = ()
    ) -> None:
        super().__init__(LOT_ALLOCATION_CONFLICT)
        self.operation_ids = operation_ids
        self.item_ids = item_ids


@dataclass(frozen=True, slots=True)
class LotOverdraft:
    """A lot drawn on ``on`` beyond what its holder could still hold of it, by
    the operations drawing on it that day."""

    lot_id: UUID
    on: date
    operation_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class DailyNet:
    """What one bucket's legs net to on one day."""

    bucket: Bucket
    effective_on: date
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Holding:
    """An account's asset: its anchor, its current legs of every bucket, or their
    daily nets, and the buckets that must end every day at zero or above."""

    account_id: UUID
    asset_id: UUID
    anchor: Anchor | None
    legs: tuple[BucketedQuantity, ...]
    checked: frozenset[Bucket]


def first_negative_end_of_day(
    anchor: Anchor | None, movements: Iterable[DatedQuantity], checked_from: date
) -> Shortfall | None:
    """The first day from ``checked_from`` that a (holder, asset, bucket) ends below 0.

    The change being checked leaves earlier days as they were. A posting never moves
    the anchor either, so its day isn't checked: ``anchor_shortfall`` checks an
    opening as it is recorded or adopted.
    """
    for day, balance in end_of_day_balances(anchor, movements):
        if day >= checked_from and balance < 0:
            return Shortfall(day, balance.copy_negate())
    return None


def checked_buckets(
    tracking_mode: str, allow_negative: bool, fiat: bool
) -> frozenset[Bucket]:
    """The buckets of a holding that must end every day at zero or above.

    A snapshot-mode balance never comes from its legs (docs/accounting.md#snapshot-mode),
    so none is. An ``allow_negative`` account may overdraw its available fiat, but
    can't release more than it has blocked.
    """
    if tracking_mode != "ledger":
        return frozenset()
    if allow_negative and fiat:
        return frozenset(BUCKETS) - {"available"}
    return frozenset(BUCKETS)


# An (account, asset).
type HoldingKey = tuple[UUID, UUID]

# A posting or a correction moves no anchor.
_NO_ANCHOR_MOVED: Final[Mapping[HoldingKey, Anchor | None]] = {}


def refuse_shortfall(
    holdings: Iterable[Holding],
    posted: Iterable[Movement],
    removed: Iterable[Movement] = (),
    moved_from: Mapping[HoldingKey, Anchor | None] = _NO_ANCHOR_MOVED,
) -> None:
    """Refuse a posting that leaves a holding's bucket below zero at the end of a day,
    and lower than it would be without the posting.

    ``holdings`` are the checked ones the posted legs are at, with those legs among
    their own. A correction's ``removed`` legs, those of the revision it replaces,
    are no longer among them: the change is compared with the holding as it was
    with them. A day the change doesn't lower is never refused, so a holding that
    is already short can still take a credit. A restriction or release dated on or
    before the anchor changes how the anchor splits among the buckets, so the days
    after the anchor are compared with that split undone too. Of several short
    buckets, the first by account, asset and bucket is named.

    ``moved_from`` holds the earlier anchor of each holding whose anchor the change
    moved too, as a batch may that adopts an opening. Every balance after a moved
    anchor differs, so each checked bucket there is compared.
    """
    added = _by_bucket(posted)
    taken = _by_bucket(removed)
    for holding in sorted(holdings, key=attrgetter("account_id", "asset_id")):
        key = holding.account_id, holding.asset_id
        new, old = added.get(key, {}), taken.get(key, {})
        undone = [
            DailyNet(leg.bucket, leg.effective_on, leg.quantity.copy_negate())
            for legs in new.values()
            for leg in legs
        ]
        restored = [leg for legs in old.values() for leg in legs]
        without = [*holding.legs, *undone, *restored]
        if key in moved_from:
            _refuse_deepened(holding, holding.checked, moved_from[key], without)
        else:
            changed = holding.checked & (new.keys() | old.keys())
            _refuse_deepened(holding, changed, holding.anchor, without)


def _refuse_deepened(
    holding: Holding,
    buckets: Iterable[Bucket],
    before_anchor: Anchor | None,
    before_legs: Sequence[BucketedQuantity],
) -> None:
    """Refuse the first of ``buckets`` by name that ends a day below zero, and lower
    than under ``before_anchor`` with ``before_legs``, with the whole of what its
    day lacks."""
    for bucket in sorted(buckets):
        short = _first_deepened(
            bucket_anchor(holding.anchor, bucket, holding.legs),
            _in_bucket(holding.legs, bucket),
            bucket_anchor(before_anchor, bucket, before_legs),
            _in_bucket(before_legs, bucket),
        )
        if short is not None:
            raise InsufficientQuantity(
                HoldingShortfall(
                    holding.account_id,
                    holding.asset_id,
                    bucket,
                    short.on,
                    short.quantity,
                )
            )


def _first_deepened(
    anchor: Anchor | None,
    movements: Iterable[DatedQuantity],
    before_anchor: Anchor | None,
    before_movements: Iterable[DatedQuantity],
) -> Shortfall | None:
    """The first day from the anchor's day on that ends below zero, and lower than
    under ``before_anchor`` with ``before_movements``. A day that had no balance
    before, being before that anchor, is newly short."""
    shorts = list(_short_days(anchor, movements))
    earlier = balances_on(before_anchor, before_movements, (s.on for s in shorts))
    for short in shorts:
        balance = earlier[short.on].quantity
        if balance is None or short.quantity.copy_negate() < balance:
            return short
    return None


def _in_bucket(
    legs: Iterable[BucketedQuantity], bucket: Bucket
) -> list[BucketedQuantity]:
    return [leg for leg in legs if leg.bucket == bucket]


def _by_bucket(
    legs: Iterable[Movement],
) -> dict[tuple[Holder, UUID], dict[Bucket, list[Movement]]]:
    """The legs of each holder's asset, by bucket."""
    grouped: dict[tuple[Holder, UUID], dict[Bucket, list[Movement]]] = {}
    for leg in legs:
        grouped.setdefault((leg.holder, leg.asset_id), {}).setdefault(
            leg.bucket, []
        ).append(leg)
    return grouped


def refuse_anchor_shortfall(holding: Holding, previous: Anchor | None) -> None:
    """Refuse an anchor, as an opening is recorded, corrected or adopted, that leaves
    a checked bucket of the holding below zero at the end of a day, and lower than
    under ``previous``: on its own day, or a later one.

    A new anchor changes every balance after it. As a posting may, it may still
    leave a holding that was already short, such as one written before postings
    were checked, as short or less. A day before ``previous`` had no balance, so
    any shortfall there is new. Of several short buckets, the first by name is
    named, with the whole of what its day lacks.
    """
    _refuse_deepened(holding, holding.checked, previous, holding.legs)


def _short_days(
    anchor: Anchor | None, movements: Iterable[DatedQuantity]
) -> Iterator[Shortfall]:
    """Each day from the anchor's day on that ends below zero: a shortfall can begin
    only on the anchor's own day, or on a day a movement is booked."""
    opening = anchor_shortfall(anchor)
    if opening is not None:
        yield opening
    for day, balance in end_of_day_balances(anchor, movements):
        if balance < 0:
            yield Shortfall(day, balance.copy_negate())


def anchor_shortfall(anchor: Anchor | None) -> Shortfall | None:
    """How far an opening, as it is recorded or adopted, is below zero.

    An anchor before every day is an implicit zero, never an opening.
    """
    if anchor is None or anchor.on is None or anchor.quantity >= 0:
        return None
    return Shortfall(anchor.on, anchor.quantity.copy_negate())


@dataclass(slots=True)
class _SharedCap:
    """What the ``lots`` together may still hold at their holder."""

    lots: frozenset[UUID]
    room: Decimal


@dataclass(slots=True)
class SharedCaps:
    """The caps on what sets of a holder's lots may still hold together.

    A cap is added at the end of a day units left the holder with no lot named,
    if its lots' bounds then add up to more than it holds: the units that left may
    have been any of theirs. Named allocations afterwards keep each cap up to date,
    so a later day needs no cap of its own unless units leave unnamed again.
    """

    caps: list[_SharedCap] = field(default_factory=list[_SharedCap])

    def __len__(self) -> int:
        return len(self.caps)

    def allocate(self, lot_id: UUID, quantity: Decimal) -> None:
        with localcontext(LEDGER_CONTEXT):
            for cap in self.caps:
                if lot_id in cap.lots:
                    cap.room += quantity

    def short(self, lot_id: UUID) -> bool:
        """Whether a cap the lot is in has been drawn below zero."""
        return any(cap.room < 0 for cap in self.caps if lot_id in cap.lots)

    def close_day(
        self, bounds: Mapping[UUID, Decimal], holding: Decimal, *, drew_unnamed: bool
    ) -> None:
        if not drew_unnamed:
            return
        held = {lot_id: bound for lot_id, bound in bounds.items() if bound > 0}
        ceiling = max(holding, Decimal(0))
        with localcontext(LEDGER_CONTEXT):
            if sum(held.values(), Decimal(0)) > ceiling:
                self.caps.append(_SharedCap(frozenset(held), ceiling))


def lot_overdrafts[H: Hashable](
    legs: Sequence[HeldLeg[H]], checked_from: date
) -> tuple[LotOverdraft, ...]:
    """The days from ``checked_from`` that a draw takes more of a lot than its
    holder could still hold of it.

    ``legs`` are one holder's legs of one asset. A lot's bound is its allocations to
    date. Where the holder's legs say what it holds, its lots are also capped
    together after units leave it with no lot named (``SharedCaps``). It returns at
    once when nothing is drawn from ``checked_from`` on, since then nothing can be
    overdrawn.
    """
    if not any(
        portion.quantity < 0 and leg.effective_on >= checked_from
        for leg in legs
        for portion in leg.lots
    ):
        return ()
    measured = all(leg.measured for leg in legs)
    bounds: dict[UUID, Decimal] = {}
    caps = SharedCaps()
    holding = Decimal(0)
    overdrafts: list[LotOverdraft] = []
    with localcontext(LEDGER_CONTEXT):
        for day, on_day in groupby(sorted(legs, key=_held_on), key=_held_on):
            drawing: defaultdict[UUID, dict[UUID, None]] = defaultdict(dict)
            drew_unnamed = False
            for leg in on_day:
                holding += leg.quantity
                allocated = Decimal(0)
                for portion in leg.lots:
                    bounds[portion.lot_id] = (
                        bounds.get(portion.lot_id, Decimal(0)) + portion.quantity
                    )
                    caps.allocate(portion.lot_id, portion.quantity)
                    allocated += portion.quantity
                    if portion.quantity < 0 and leg.operation_id is not None:
                        drawing[portion.lot_id][leg.operation_id] = None
                drew_unnamed = drew_unnamed or leg.quantity < allocated
            if day >= checked_from:
                overdrafts.extend(
                    LotOverdraft(lot_id, day, tuple(operations))
                    for lot_id, operations in drawing.items()
                    if bounds[lot_id] < 0 or caps.short(lot_id)
                )
            if measured:
                caps.close_day(bounds, holding, drew_unnamed=drew_unnamed)
    return tuple(overdrafts)


def unsettled_inferences[H: Hashable](
    legs: Sequence[HeldLeg[H]],
    checked_from: date,
    posting: UUID | None,
    unknown_through: date | None = None,
) -> tuple[UUID, ...]:
    """The operations whose single-candidate draw, from ``checked_from`` on, the
    history no longer bears out: their lot is no longer the only one it could be.

    ``legs`` are one holder's legs of one asset, ``posting``'s included. A day's
    single-candidate draws are checked together, each one's lot set aside, since
    one can't vouch for another: both may have taken either lot. ``posting``'s own
    draws are among them, but only other operations are named. With no posting,
    as when an anchor moves, every one is named. Up to ``unknown_through`` the
    history is incomplete: an opening then holds units its legs don't say, which
    may have been there any day before it, so no single candidate there is borne
    out, whatever its day.
    """
    unsettled: dict[UUID, None] = dict.fromkeys(
        leg.operation_id
        for leg in legs
        if unknown_through is not None
        and leg.inferred
        and leg.quantity < 0
        and leg.effective_on <= unknown_through
        and leg.operation_id is not None
        and leg.operation_id != posting
    )
    if not any(
        leg.inferred and leg.quantity < 0 and leg.effective_on >= checked_from
        for leg in legs
    ):
        return tuple(unsettled)
    source = LotSource()
    for day, on_day in groupby(sorted(legs, key=_held_on), key=_held_on):
        day_legs = list(on_day)
        inferred = [leg for leg in day_legs if leg.inferred and leg.quantity < 0]
        if inferred and day >= checked_from:
            set_aside = {id(leg) for leg in inferred}
            before = source.copy()
            for leg in day_legs:
                if id(leg) not in set_aside:
                    before.add(leg)
            with localcontext(LEDGER_CONTEXT):
                drawn = sum((leg.quantity for leg in inferred), Decimal(0))
            lot_id = before.single_candidate(drawn.copy_negate())
            if lot_id is None or any(
                portion.lot_id != lot_id for leg in inferred for portion in leg.lots
            ):
                unsettled.update(
                    dict.fromkeys(
                        leg.operation_id
                        for leg in inferred
                        if leg.operation_id is not None and leg.operation_id != posting
                    )
                )
        for leg in day_legs:
            source.add(leg)
        source.close_day()
    return tuple(unsettled)


def anchor_lot_conflicts[H: Hashable](
    holder: H,
    legs: Sequence[HeldLeg[H]],
    anchor: Anchor | None,
    previous: Anchor | None,
) -> tuple[UUID, ...]:
    """The operations whose lot draws a new anchor of ``holder`` breaks, in place of
    ``previous``: a draw beyond what its lot could still hold there, or a single
    candidate no longer the only lot it could be.

    ``legs`` are the holder's legs of one asset, every day of them. Each anchor
    counts as a leg of no lot on its day (``anchor_leg``), so the lots are checked
    again from the earlier of the two, where the history first differs. The units
    of no lot the new anchor holds may have been there any day before it, so a
    single candidate up to its day is unsettled too.
    """
    opened = anchor_leg(holder, legs, anchor, through=date.max)
    replaced = anchor_leg(holder, legs, previous, through=date.max)
    if opened == replaced:
        return ()
    checked_from = min(
        leg.effective_on for leg in (opened, replaced) if leg is not None
    )
    return lot_conflicts(holder, legs, anchor, checked_from)


def lot_conflicts[H: Hashable](
    holder: H,
    legs: Sequence[HeldLeg[H]],
    anchor: Anchor | None,
    checked_from: date,
) -> tuple[UUID, ...]:
    """The operations whose lot draws from ``checked_from`` on the holder's ``legs``
    don't bear out, with what its ``anchor`` holds that they don't say."""
    opened = anchor_leg(holder, legs, anchor, through=date.max)
    held = list(legs) if opened is None else [opened, *legs]
    dependent: dict[UUID, None] = {}
    for overdraft in lot_overdrafts(held, checked_from):
        dependent.update(dict.fromkeys(overdraft.operation_ids))
    unknown_through = None if opened is None else opened.effective_on
    dependent.update(
        dict.fromkeys(unsettled_inferences(held, checked_from, None, unknown_through))
    )
    return tuple(dependent)


def _held_on[H: Hashable](leg: HeldLeg[H]) -> date:
    return leg.effective_on
