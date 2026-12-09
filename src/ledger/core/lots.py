"""Which lots moving units come from, and the cost a portion carries.

See docs/accounting.md#lots-and-cost-lineage and ADR-0007.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.errors import LOTS_EXCEED_QUANTITY, InvalidField
from src.ledger.core.commands import LotPortion
from src.ledger.core.movements import LotAllocation


@dataclass(frozen=True, slots=True)
class Attribution:
    """The lots the units come from, positive, and the units no lot accounts for.

    Unattributed units stay unresolved until a correction names their lots.
    """

    lots: tuple[LotAllocation, ...]
    unattributed: Decimal


def attribute_lots(
    moved: Decimal,
    explicit: tuple[LotPortion, ...],
    held: Iterable[LotPortion],
    holding: Decimal,
) -> Attribution:
    """Attribute ``moved`` units: the lots named, else the single candidate, else none.

    ``held`` is the lots' portions at the source, and ``holding`` every unit there,
    in a lot or not, both at the end of the movement's day without the movement.
    There is no FIFO: when more than one allocation is possible, choosing one would
    guess the history a future tax calculation depends on, so the units stay
    unattributed (spec §4).
    """
    if explicit:
        return _explicit(moved, explicit)
    candidates = [
        (lot_id, portion) for lot_id, portion in _per_lot(held).items() if portion > 0
    ]
    if len(candidates) != 1:
        return Attribution((), moved)
    [(lot_id, portion)] = candidates
    # Units outside every lot, such as an opening's, could be the ones that move, so
    # the one lot must hold every unit at the source.
    if portion < moved or portion < holding:
        return Attribution((), moved)
    return Attribution((LotAllocation(lot_id, moved, "single_candidate"),), Decimal(0))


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


def _per_lot(held: Iterable[LotPortion]) -> dict[UUID, Decimal]:
    portions: defaultdict[UUID, Decimal] = defaultdict(Decimal)
    with localcontext(LEDGER_CONTEXT):
        for portion in held:
            portions[portion.lot_id] += portion.quantity
    return portions
