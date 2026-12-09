"""Lot attribution and attributable cost (docs/accounting.md#lots-and-cost-lineage)."""

from decimal import Decimal

import pytest

from src.common.errors import LOTS_EXCEED_QUANTITY, InvalidFields
from src.common.ids import new_id
from src.ledger.core.commands import LotPortion
from src.ledger.core.lots import Attribution, attributable_cost, attribute_lots
from src.ledger.core.movements import LotAllocation

L1 = new_id()
L2 = new_id()


def test_explicit_lots_come_before_a_single_candidate() -> None:
    attribution = attribute_lots(
        Decimal(4),
        explicit=(LotPortion(L1, Decimal(4)),),
        held=[LotPortion(L2, Decimal(10))],
        holding=Decimal(10),
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(4), "explicit"),), unattributed=Decimal(0)
    )


def test_explicit_lots_may_leave_units_unattributed() -> None:
    attribution = attribute_lots(
        Decimal(5),
        explicit=(LotPortion(L1, Decimal(3)),),
        held=[LotPortion(L1, Decimal(10))],
        holding=Decimal(10),
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(3), "explicit"),), unattributed=Decimal(2)
    )


def test_explicit_lots_never_name_more_units_than_move() -> None:
    with pytest.raises(InvalidFields) as refused:
        attribute_lots(
            Decimal(4),
            explicit=(LotPortion(L1, Decimal(6)),),
            held=[],
            holding=Decimal(10),
        )

    assert refused.value.fields == (("lots", LOTS_EXCEED_QUANTITY),)


def test_a02_the_only_lot_at_broker_b_is_the_single_candidate() -> None:
    attribution = attribute_lots(
        Decimal(10),
        explicit=(),
        held=[LotPortion(L1, Decimal(10))],
        holding=Decimal(10),
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(10), "single_candidate"),),
        unattributed=Decimal(0),
    )


def test_a_lot_with_no_units_left_at_the_source_is_no_candidate() -> None:
    held = [LotPortion(L1, Decimal(10)), LotPortion(L2, Decimal(0))]

    attribution = attribute_lots(
        Decimal(4), explicit=(), held=held, holding=Decimal(10)
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(4), "single_candidate"),),
        unattributed=Decimal(0),
    )


def test_portions_of_one_lot_are_added_up() -> None:
    held = [LotPortion(L1, Decimal(5)), LotPortion(L1, Decimal(5))]

    attribution = attribute_lots(
        Decimal(8), explicit=(), held=held, holding=Decimal(10)
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(8), "single_candidate"),),
        unattributed=Decimal(0),
    )


@pytest.mark.parametrize(
    ("held", "holding"),
    [
        ([], Decimal(4)),
        ([LotPortion(L1, Decimal(3))], Decimal(3)),
        ([LotPortion(L1, Decimal(10)), LotPortion(L2, Decimal(10))], Decimal(20)),
        ([LotPortion(L1, Decimal(10))], Decimal(15)),
    ],
    ids=["no-lot", "too-few-units", "two-lots", "units-outside-every-lot"],
)
def test_without_one_clear_candidate_the_units_stay_unresolved(
    held: list[LotPortion], holding: Decimal
) -> None:
    attribution = attribute_lots(Decimal(4), explicit=(), held=held, holding=holding)

    assert attribution == Attribution(lots=(), unattributed=Decimal(4))


def test_a02_the_portions_at_broker_c_and_broker_d_carry_their_cost() -> None:
    def cost(portion: int) -> Decimal:
        return attributable_cost(
            Decimal(portion), cost_amount=Decimal(1000), original_quantity=Decimal(10)
        )

    assert cost(6) == Decimal(600)
    assert cost(4) == Decimal(400)


def test_attributable_cost_is_not_rounded() -> None:
    third = attributable_cost(
        Decimal(1), cost_amount=Decimal(1000), original_quantity=Decimal(3)
    )

    assert third == Decimal("333." + "3" * 47)
