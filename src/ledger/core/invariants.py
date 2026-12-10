"""What every write must leave true, checked on end-of-day values only.

See docs/accounting.md#invariants. Within a day the order of movements never matters,
so the checks look only at each day's closing value.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from operator import attrgetter, itemgetter
from uuid import UUID

from src.common.errors import INSUFFICIENT_QUANTITY
from src.ledger.core.balances import (
    Anchor,
    BucketedQuantity,
    DatedQuantity,
    bucket_anchor,
    end_of_day_balances,
)
from src.ledger.core.movements import Bucket, Holder, Movement


@dataclass(frozen=True, slots=True)
class Shortfall:
    """``quantity`` is how many units the end of ``on`` lacks."""

    on: date
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class PostedAllocation:
    """A current movement's lot allocation, with the movement's operation and date.

    ``holder_id`` is the movement's account, or for a transit holder its transfer.
    """

    operation_id: UUID
    holder_id: UUID
    lot_id: UUID
    quantity: Decimal
    effective_on: date


@dataclass(frozen=True, slots=True)
class LotConflict:
    """A lot's portion at one holder that ends ``on`` below zero.

    ``operation_ids`` are the operations drawing on that portion that day.
    """

    lot_id: UUID
    holder_id: UUID
    on: date
    shortfall: Decimal
    operation_ids: tuple[UUID, ...]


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


@dataclass(frozen=True, slots=True)
class DailyNet:
    """What one bucket's legs net to on one day."""

    bucket: Bucket
    effective_on: date
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Holding:
    """An account's asset: its anchor, and its current legs of every bucket, or
    their daily nets."""

    account_id: UUID
    asset_id: UUID
    anchor: Anchor | None
    legs: tuple[BucketedQuantity, ...]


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


def is_checked(tracking_mode: str, allow_negative: bool, fiat: bool) -> bool:
    """Whether a holding must end every day at zero or above.

    A snapshot-mode balance never comes from its legs (docs/accounting.md#snapshot-mode),
    and an ``allow_negative`` account may overdraw its fiat.
    """
    return tracking_mode == "ledger" and not (allow_negative and fiat)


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


def lot_conflicts(
    allocations: Iterable[PostedAllocation], checked_from: date
) -> tuple[LotConflict, ...]:
    """The days from ``checked_from`` that a draw leaves a lot's portion below 0.

    One conflict per lot, holder and day. A day the portion stays below zero with no
    draw adds nothing: the conflict began on an earlier day, one that had a draw.
    """
    portions: defaultdict[tuple[UUID, UUID], list[PostedAllocation]] = defaultdict(list)
    for allocation in allocations:
        portions[allocation.lot_id, allocation.holder_id].append(allocation)
    conflicts: list[LotConflict] = []
    for (lot_id, holder_id), posted in portions.items():
        # A portion has no anchor: it is the sum of every allocation to date.
        for day, portion in end_of_day_balances(None, posted):
            drawing = _drawing_on(day, posted)
            if day >= checked_from and portion < 0 and drawing:
                conflicts.append(
                    LotConflict(lot_id, holder_id, day, portion.copy_negate(), drawing)
                )
    return tuple(conflicts)


def _drawing_on(day: date, posted: list[PostedAllocation]) -> tuple[UUID, ...]:
    """The operations drawing on the portion that day, each named once."""
    return tuple(
        dict.fromkeys(
            allocation.operation_id
            for allocation in posted
            if allocation.effective_on == day and allocation.quantity < 0
        )
    )
