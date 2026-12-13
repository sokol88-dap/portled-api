"""Which lots moving units come from, and the cost a portion carries.

See docs/accounting.md#lots-and-cost-lineage and ADR-0007.
"""

from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from itertools import groupby
from typing import Literal
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.errors import LOTS_EXCEED_QUANTITY, InvalidField
from src.ledger.core.balances import Anchor, DatedQuantity
from src.ledger.core.commands import LotPortion
from src.ledger.core.movements import LotAllocation, LotStatus

# Why units are in no lot: their leg named none it could be sure of, or it brought
# them in without opening one, as a cash_in does.
type Unattributed = Literal["unresolved_attribution", "no_lot"]


@dataclass(frozen=True, slots=True)
class Attribution:
    """The lots the units come from, positive, and the units no lot accounts for.

    Unattributed units stay unresolved until a correction names their lots.
    """

    lots: tuple[LotAllocation, ...]
    unattributed: Decimal


@dataclass(frozen=True, slots=True)
class HeldLeg[H: Hashable]:
    """A current leg of one asset at ``holder``, with its signed lot allocations.

    An unmeasured leg never says what its holder holds (``measures_holdings``), so
    no units without a lot are inferred from it. An inferred leg's lots were the
    single candidate when it was posted.
    """

    holder: H
    quantity: Decimal
    effective_on: date
    lots: tuple[LotPortion, ...] = ()
    lot_status: LotStatus | None = None
    measured: bool = True
    operation_id: UUID | None = None
    inferred: bool = False


@dataclass(frozen=True, slots=True)
class HeldPortion[H: Hashable]:
    """Units at ``holder``: a portion of the lot ``lot_id``, or with no lot, units
    no lot accounts for, for ``reason``."""

    holder: H
    quantity: Decimal
    lot_id: UUID | None = None
    reason: Unattributed | None = None


@dataclass(frozen=True, slots=True)
class HeldThrough:
    """What a holder's legs bring up to the end of ``effective_on``, summed: one
    dated quantity in place of the legs it sums, for ``anchor_leg``."""

    effective_on: date
    quantity: Decimal


@dataclass(slots=True)
class LotSource:
    """What a source holds as attribution sees it, folded in day by day: each lot's
    portion, every unit there, and whether units no lot accounts for passed
    through since it last held nothing."""

    portions: dict[UUID, Decimal] = field(default_factory=dict[UUID, Decimal])
    holding: Decimal = Decimal(0)
    units_of_no_lot: bool = False

    def add[H: Hashable](self, leg: HeldLeg[H]) -> None:
        with localcontext(LEDGER_CONTEXT):
            self.holding += leg.quantity
            allocated = Decimal(0)
            for portion in leg.lots:
                self.portions[portion.lot_id] = (
                    self.portions.get(portion.lot_id, Decimal(0)) + portion.quantity
                )
                allocated += portion.quantity
        self.units_of_no_lot = self.units_of_no_lot or leg.quantity != allocated

    def close_day(self) -> None:
        """A day that ends with nothing held clears what came before it: every
        unit held since comes after it."""
        if self.holding == 0:
            self.portions.clear()
            self.units_of_no_lot = False

    def copy(self) -> LotSource:
        return LotSource(dict(self.portions), self.holding, self.units_of_no_lot)

    def single_candidate(self, moved: Decimal) -> UUID | None:
        """The one lot ``moved`` units must come from, if there is one.

        Units no lot accounts for could be the ones that move, and units that left
        unresolved could have been a lot's, so either rules a candidate out.
        """
        if self.units_of_no_lot:
            return None
        candidates = [
            (lot_id, portion)
            for lot_id, portion in self.portions.items()
            if portion > 0
        ]
        if len(candidates) != 1:
            return None
        [(lot_id, portion)] = candidates
        return lot_id if portion >= moved else None


def attribute_lots[H: Hashable](
    moved: Decimal,
    explicit: tuple[LotPortion, ...],
    held: Iterable[HeldLeg[H]],
    *,
    on: date,
) -> Attribution:
    """Attribute ``moved`` units: the lots named, else the single candidate, else none.

    ``held`` is the source's legs up to the end of ``on``, the movement's day,
    without the movement. Once units no lot accounts for have passed through the
    source, in or out, any lot there may hold units of none, so no lot is the
    single candidate until a correction names theirs, or a day ends with nothing
    held. There is no FIFO: when more than one allocation is possible, choosing one
    would guess the history a future tax calculation depends on, so the units stay
    unattributed (spec §4).
    """
    if explicit:
        return _explicit(moved, explicit)
    source = LotSource()
    legs = sorted((leg for leg in held if leg.effective_on <= on), key=_day)
    for day, on_day in groupby(legs, key=_day):
        for leg in on_day:
            source.add(leg)
        if day < on:
            source.close_day()
    lot_id = source.single_candidate(moved)
    if lot_id is None:
        return Attribution((), moved)
    return Attribution((LotAllocation(lot_id, moved, "single_candidate"),), Decimal(0))


def lot_portions_as_of[H: Hashable](
    legs: Iterable[HeldLeg[H]], as_of: date
) -> list[HeldPortion[H]]:
    """Each holder's units at the end of ``as_of``: by lot, then outside every lot.

    A lot's portion at a holder is the sum of its allocations there. The rest of a
    leg is in no lot, so a holder's portions add up to its holding. Units that left
    without their lots are still in the lots' portions, so the units outside every
    lot there fall below zero. An unmeasured leg adds its lots and the units it
    drew unresolved, never units with no lot. A portion of zero is left out.
    """
    held: defaultdict[H, defaultdict[UUID | Unattributed, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    with localcontext(LEDGER_CONTEXT):
        for leg in legs:
            if leg.effective_on > as_of:
                continue
            portions = held[leg.holder]
            for portion in leg.lots:
                portions[portion.lot_id] += portion.quantity
            if not leg.measured and leg.lot_status is None:
                continue
            outside: Unattributed = (
                "no_lot" if leg.lot_status is None else "unresolved_attribution"
            )
            portions[outside] += leg.quantity - sum(
                (portion.quantity for portion in leg.lots), Decimal(0)
            )
    return [
        _portion(holder, key, quantity)
        for holder, portions in held.items()
        for key, quantity in sorted(portions.items(), key=_lots_first)
        if quantity
    ]


def anchor_leg[H: Hashable](
    holder: H, legs: Iterable[DatedQuantity], anchor: Anchor | None, *, through: date
) -> HeldLeg[H] | None:
    """What ``holder``'s anchor holds that its legs up to the anchor's day don't
    say, as a leg on that day that carries no lot, or None if they say it all.

    ``legs`` are the holder's, dated, up to the end of ``through`` and of the
    anchor's day, and an anchor after ``through`` adds nothing to them. An opening states the whole holding, whatever the history
    before it says. Units beyond its legs are in no lot, as a cash_in's are. Units
    short of them left with their lots unnamed, so they are unresolved. An implicit
    zero before the opening day has no leg before it, so it adds nothing
    (docs/accounting.md#lots-and-cost-lineage).
    """
    if anchor is None or anchor.on is None or anchor.on > through:
        return None
    day = anchor.on
    with localcontext(LEDGER_CONTEXT):
        beyond = anchor.quantity - sum(
            (leg.quantity for leg in legs if leg.effective_on <= day), Decimal(0)
        )
    if beyond == 0:
        return None
    lot_status: LotStatus | None = None if beyond > 0 else "unresolved"
    return HeldLeg(holder, beyond, day, lot_status=lot_status)


def measures_holdings(tracking_mode: str | None) -> bool:
    """Whether a holder's legs say what it holds.

    A snapshot-mode account's balance comes from its observations, never from its
    legs (docs/accounting.md#snapshot-mode). A transit holder, which has no
    tracking mode, holds what its own transfer's legs say.
    """
    return tracking_mode != "snapshot"


def attributable_cost(
    portion: Decimal, *, cost_amount: Decimal, original_quantity: Decimal
) -> Decimal:
    """The lot's cost that ``portion`` carries, rounded only for display."""
    with localcontext(LEDGER_CONTEXT):
        return cost_amount * portion / original_quantity


def _explicit(moved: Decimal, explicit: tuple[LotPortion, ...]) -> Attribution:
    with localcontext(LEDGER_CONTEXT):
        named = sum((portion.quantity for portion in explicit), Decimal(0))
        unattributed = moved - named
    if unattributed < 0:
        raise InvalidField("lots", LOTS_EXCEED_QUANTITY)
    return Attribution(
        tuple(
            LotAllocation(portion.lot_id, portion.quantity, "explicit")
            for portion in explicit
        ),
        unattributed,
    )


def _day[H: Hashable](leg: HeldLeg[H]) -> date:
    return leg.effective_on


def _lots_first(entry: tuple[UUID | Unattributed, Decimal]) -> bool:
    """False sorts first, and ``sorted`` keeps each group in its order."""
    return not isinstance(entry[0], UUID)


def _portion[H: Hashable](
    holder: H, key: UUID | Unattributed, quantity: Decimal
) -> HeldPortion[H]:
    if isinstance(key, UUID):
        return HeldPortion(holder, quantity, lot_id=key)
    return HeldPortion(holder, quantity, reason=key)
