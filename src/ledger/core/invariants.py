"""What every write must leave true, checked on end-of-day values only.

See docs/accounting.md#invariants. Within a day the order of movements never matters,
so the checks look only at each day's closing value.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.ledger.core.balances import Anchor, DatedQuantity, end_of_day_balances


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


def anchor_shortfall(anchor: Anchor | None) -> Shortfall | None:
    """How far an opening, as it is recorded or adopted, is below zero."""
    if anchor is None or anchor.quantity >= 0:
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
