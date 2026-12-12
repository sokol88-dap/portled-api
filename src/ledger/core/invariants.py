"""What every write must leave true, checked on end-of-day values only.

See docs/accounting.md#invariants. Within a day the order of movements never matters,
so the checks look only at each day's closing value.
"""

from collections import defaultdict
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from itertools import groupby
from operator import attrgetter, itemgetter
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
    bucket_anchor,
    end_of_day_balances,
)
from src.ledger.core.lots import HeldLeg, LotSource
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
    """A change would break lot allocations later operations made."""

    def __init__(self, operation_ids: tuple[UUID, ...]) -> None:
        super().__init__(LOT_ALLOCATION_CONFLICT)
        self.operation_ids = operation_ids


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


def refuse_shortfall(holdings: Iterable[Holding], posted: Iterable[Movement]) -> None:
    """Refuse a posting that leaves a holding's bucket below zero at the end of a day,
    and lower than it was.

    ``holdings`` are the checked ones the posted legs are at, with those legs among
    their own. A day the posting doesn't lower is never refused, so a holding that
    is already short can still take a credit. Of several short buckets, the first
    by account, asset and bucket is named.
    """
    series = _posted_by_bucket(posted)
    for holding in sorted(holdings, key=attrgetter("account_id", "asset_id")):
        buckets = series.get((holding.account_id, holding.asset_id), {})
        for bucket, legs in sorted(buckets.items(), key=itemgetter(0)):
            if bucket not in holding.checked:
                continue
            shortfall = _first_lowered_below_zero(
                bucket_anchor(holding.anchor, bucket, holding.legs),
                [leg for leg in holding.legs if leg.bucket == bucket],
                legs,
            )
            if shortfall is not None:
                raise InsufficientQuantity(
                    HoldingShortfall(
                        holding.account_id,
                        holding.asset_id,
                        bucket,
                        shortfall.on,
                        shortfall.quantity,
                    )
                )


def _first_lowered_below_zero(
    anchor: Anchor | None,
    movements: Iterable[DatedQuantity],
    posted: Iterable[DatedQuantity],
) -> Shortfall | None:
    """The first day that ends below 0 and lower than it would without ``posted``.

    ``movements`` include ``posted``. A day ends lower exactly when the posted
    movements up to it net below zero, so the days before the first of them are
    never refused.
    """
    # The anchor's quantity is in both balances, so the difference starts from 0.
    from_zero = None if anchor is None else Anchor(anchor.on, Decimal(0))
    posted_net = dict(end_of_day_balances(from_zero, posted))
    net = Decimal(0)
    for day, balance in end_of_day_balances(anchor, movements):
        net = posted_net.get(day, net)
        if balance < 0 and net < 0:
            return Shortfall(day, balance.copy_negate())
    return None


def _posted_by_bucket(
    posted: Iterable[Movement],
) -> dict[tuple[Holder, UUID], dict[Bucket, list[Movement]]]:
    """The posted legs of each holder's asset, by bucket."""
    grouped: dict[tuple[Holder, UUID], dict[Bucket, list[Movement]]] = {}
    for leg in posted:
        grouped.setdefault((leg.holder, leg.asset_id), {}).setdefault(
            leg.bucket, []
        ).append(leg)
    return grouped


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
    legs: Sequence[HeldLeg[H]], checked_from: date, posting: UUID
) -> tuple[UUID, ...]:
    """The operations whose single-candidate draw, from ``checked_from`` on, the
    history no longer bears out: their lot is no longer the only one it could be.

    ``legs`` are one holder's legs of one asset, ``posting``'s included. A day's
    single-candidate draws are checked together, each one's lot set aside, since
    one can't vouch for another: both may have taken either lot. ``posting``'s own
    draws are among them, but only other operations are named.
    """
    if not any(
        leg.inferred and leg.quantity < 0 and leg.effective_on >= checked_from
        for leg in legs
    ):
        return ()
    source = LotSource()
    unsettled: dict[UUID, None] = {}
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


def _held_on[H: Hashable](leg: HeldLeg[H]) -> date:
    return leg.effective_on
