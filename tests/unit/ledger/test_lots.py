"""Lot attribution and attributable cost (docs/accounting.md#lots-and-cost-lineage)."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from src.common.errors import LOTS_EXCEED_QUANTITY, InvalidFields
from src.common.ids import new_id
from src.ledger.core.balances import Anchor
from src.ledger.core.commands import LotPortion
from src.ledger.core.lots import (
    Attribution,
    HeldLeg,
    HeldPortion,
    anchor_leg,
    attributable_cost,
    attribute_lots,
    lot_portions_as_of,
)
from src.ledger.core.movements import LotAllocation, LotStatus

L1 = new_id()
L2 = new_id()
SOURCE = "Broker B"
ON = date(2024, 6, 5)


def in_lot(lot_id: UUID, quantity: int, on: date = ON) -> HeldLeg[str]:
    """A leg at the source carrying ``quantity`` of the lot, all of it."""
    return HeldLeg(
        SOURCE, Decimal(quantity), on, (LotPortion(lot_id, Decimal(quantity)),)
    )


def outside(
    quantity: int, lot_status: LotStatus | None = None, on: date = ON
) -> HeldLeg[str]:
    """A leg at the source whose units no lot accounts for."""
    return HeldLeg(SOURCE, Decimal(quantity), on, lot_status=lot_status)


OPENED = date(2024, 6, 1)


@pytest.mark.parametrize(
    ("opening", "expected"),
    [
        (12, outside(2, on=OPENED)),
        (7, outside(-3, "unresolved", on=OPENED)),
        (10, None),
    ],
    ids=["more-than-the-legs", "fewer-than-the-legs", "as-the-legs-say"],
)
def test_an_opening_holds_what_its_legs_up_to_its_day_dont_say(
    opening: int, expected: HeldLeg[str] | None
) -> None:
    """More units are in no lot; fewer left with their lots unnamed."""
    legs = [in_lot(L1, 10, date(2024, 5, 20)), in_lot(L2, 4, ON)]

    anchor = Anchor(OPENED, Decimal(opening))

    assert anchor_leg(SOURCE, legs, anchor, through=ON) == expected


@pytest.mark.parametrize(
    "anchor",
    [None, Anchor(None, Decimal(0)), Anchor(date(2024, 6, 6), Decimal(12))],
    ids=["unanchored", "before-every-day", "after-the-legs-read"],
)
def test_the_legs_say_everything_without_an_anchor_up_to_through(
    anchor: Anchor | None,
) -> None:
    assert anchor_leg(SOURCE, [in_lot(L1, 10)], anchor, through=ON) is None


def test_units_an_opening_holds_rule_out_a_single_candidate() -> None:
    """The 3 units that move may be the opening's, which no lot accounts for."""
    bought = in_lot(L1, 5)
    opened = anchor_leg(SOURCE, [bought], Anchor(OPENED, Decimal(10)), through=ON)
    assert opened is not None

    attribution = attribute_lots(Decimal(3), (), [opened, bought], on=date(2024, 6, 6))

    assert attribution == Attribution(lots=(), unattributed=Decimal(3))


def test_explicit_lots_come_before_a_single_candidate() -> None:
    attribution = attribute_lots(
        Decimal(4), (LotPortion(L1, Decimal(4)),), [in_lot(L2, 10)], on=ON
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(4), "explicit"),), unattributed=Decimal(0)
    )


def test_explicit_lots_may_leave_units_unattributed() -> None:
    attribution = attribute_lots(
        Decimal(5), (LotPortion(L1, Decimal(3)),), [in_lot(L1, 10)], on=ON
    )

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(3), "explicit"),), unattributed=Decimal(2)
    )


def test_explicit_lots_never_name_more_units_than_move() -> None:
    with pytest.raises(InvalidFields) as refused:
        attribute_lots(Decimal(4), (LotPortion(L1, Decimal(6)),), [], on=ON)

    assert refused.value.fields == (("lots", LOTS_EXCEED_QUANTITY),)


def test_a02_the_only_lot_at_broker_b_is_the_single_candidate() -> None:
    attribution = attribute_lots(Decimal(10), (), [in_lot(L1, 10)], on=ON)

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(10), "single_candidate"),),
        unattributed=Decimal(0),
    )


def test_a_lot_with_no_units_left_at_the_source_is_no_candidate() -> None:
    held = [in_lot(L1, 10), in_lot(L2, 5), in_lot(L2, -5)]

    attribution = attribute_lots(Decimal(4), (), held, on=ON)

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(4), "single_candidate"),),
        unattributed=Decimal(0),
    )


def test_portions_of_one_lot_are_added_up() -> None:
    held = [in_lot(L1, 5), in_lot(L1, 5)]

    attribution = attribute_lots(Decimal(8), (), held, on=ON)

    assert attribution == Attribution(
        lots=(LotAllocation(L1, Decimal(8), "single_candidate"),),
        unattributed=Decimal(0),
    )


def test_legs_after_the_movements_day_are_not_counted() -> None:
    held = [in_lot(L1, 10), outside(5, on=date(2024, 6, 6))]

    attribution = attribute_lots(Decimal(4), (), held, on=ON)

    assert attribution.lots == (LotAllocation(L1, Decimal(4), "single_candidate"),)


def test_a_day_that_ends_empty_clears_what_came_before_it() -> None:
    """Every unit held since came after that day, so neither units of no lot nor a
    lot's leftover portion from before it can be the ones that move."""
    emptied, bought = date(2024, 6, 1), date(2024, 6, 2)
    held = [
        outside(5, on=emptied),
        in_lot(L2, 3, on=emptied),
        outside(-8, "unresolved", on=emptied),
        in_lot(L1, 10, on=bought),
    ]

    attribution = attribute_lots(Decimal(4), (), held, on=ON)

    assert attribution.lots == (LotAllocation(L1, Decimal(4), "single_candidate"),)


@pytest.mark.parametrize(
    "held",
    [
        [outside(4)],
        [in_lot(L1, 3)],
        [in_lot(L1, 10), in_lot(L2, 10)],
        [in_lot(L1, 10), outside(5)],
        [in_lot(L1, 10), outside(5, "unresolved")],
        # An earlier draw left without its lot named, so the lot may hold the
        # units outside every lot: the two cancel in the holding, not in lineage.
        [in_lot(L1, 10), outside(5), outside(-5, "unresolved")],
        # The units that left may have been the lot's, even though as many came
        # in unresolved as went out.
        [in_lot(L1, 10), outside(5, "unresolved"), outside(-5, "unresolved")],
    ],
    ids=[
        "no-lot",
        "too-few-units",
        "two-lots",
        "units-outside-every-lot",
        "units-received-unresolved",
        "units-owed-after-an-unresolved-draw",
        "units-received-then-sent-unresolved",
    ],
)
def test_without_one_clear_candidate_the_units_stay_unresolved(
    held: list[HeldLeg[str]],
) -> None:
    attribution = attribute_lots(Decimal(4), (), held, on=ON)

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


# A02 (docs/accounting.md#a02--broker-b--broker-c--broker-d). A transit holder is
# named by its transfer.
JUNE_10, JUNE_11, JUNE_12, JUNE_13 = (date(2024, 6, day) for day in (10, 11, 12, 13))
BROKER_C, BROKER_D, T2 = "Broker C", "Broker D", "T2"


def leg(
    holder: str,
    quantity: int,
    on: date,
    lots: tuple[LotPortion, ...] = (),
    lot_status: LotStatus | None = None,
) -> HeldLeg[str]:
    return HeldLeg(holder, Decimal(quantity), on, lots, lot_status)


def of_l1(quantity: int) -> tuple[LotPortion, ...]:
    return (LotPortion(L1, Decimal(quantity)),)


A02_LEGS = [
    leg(BROKER_C, 10, JUNE_10, of_l1(10)),
    leg(BROKER_C, -4, JUNE_11, of_l1(-4)),
    leg(T2, 4, JUNE_11, of_l1(4)),
    leg(T2, -4, JUNE_13, of_l1(-4)),
    leg(BROKER_D, 4, JUNE_13, of_l1(4)),
]


def test_a02_at_the_end_of_12_june_l1_is_at_broker_c_and_in_transit() -> None:
    assert lot_portions_as_of(A02_LEGS, JUNE_12) == [
        HeldPortion(BROKER_C, Decimal(6), lot_id=L1),
        HeldPortion(T2, Decimal(4), lot_id=L1),
    ]


def test_a02_once_received_l1_leaves_transit_for_broker_d() -> None:
    """A portion back at zero, as T2's is, is left out."""
    assert lot_portions_as_of(A02_LEGS, JUNE_13) == [
        HeldPortion(BROKER_C, Decimal(6), lot_id=L1),
        HeldPortion(BROKER_D, Decimal(4), lot_id=L1),
    ]


def test_units_no_lot_accounts_for_are_listed_by_reason() -> None:
    legs = [
        leg(BROKER_C, 10, JUNE_10, of_l1(10)),
        leg(BROKER_C, 5, JUNE_10),
        leg(BROKER_C, -1, JUNE_11),
        leg(BROKER_D, 4, JUNE_11, of_l1(3), lot_status="unresolved"),
    ]

    assert lot_portions_as_of(legs, JUNE_11) == [
        HeldPortion(BROKER_C, Decimal(10), lot_id=L1),
        HeldPortion(BROKER_C, Decimal(4), reason="no_lot"),
        HeldPortion(BROKER_D, Decimal(3), lot_id=L1),
        HeldPortion(BROKER_D, Decimal(1), reason="unresolved_attribution"),
    ]


def test_units_that_left_without_their_lots_are_owed_by_the_source() -> None:
    """Its lots still hold them, so its units outside every lot fall below zero."""
    legs = [
        leg(BROKER_C, 10, JUNE_10, of_l1(10)),
        leg(BROKER_C, 10, JUNE_10, (LotPortion(L2, Decimal(10)),)),
        leg(BROKER_C, -4, JUNE_11, lot_status="unresolved"),
    ]

    assert lot_portions_as_of(legs, JUNE_11) == [
        HeldPortion(BROKER_C, Decimal(10), lot_id=L1),
        HeldPortion(BROKER_C, Decimal(10), lot_id=L2),
        HeldPortion(BROKER_C, Decimal(-4), reason="unresolved_attribution"),
    ]


def test_a_holders_portions_add_up_to_its_holding() -> None:
    legs = [
        leg(BROKER_C, 10, JUNE_10, of_l1(10)),
        leg(BROKER_C, 7, JUNE_10),
        leg(BROKER_C, -6, JUNE_11, of_l1(-2), lot_status="unresolved"),
    ]

    held = lot_portions_as_of(legs, JUNE_11)

    assert sum(portion.quantity for portion in held) == Decimal(11)


def test_legs_after_as_of_are_not_counted() -> None:
    assert lot_portions_as_of(A02_LEGS, JUNE_10) == [
        HeldPortion(BROKER_C, Decimal(10), lot_id=L1)
    ]


def test_an_unmeasured_leg_adds_its_lots_and_the_units_it_drew_unresolved() -> None:
    """A snapshot-mode account's legs never say what it holds, so no units without
    a lot are inferred there. Units that left without their lots named still are
    owed, or its lots would count them twice."""
    legs = [
        HeldLeg(BROKER_C, Decimal(10), JUNE_10, of_l1(10), measured=False),
        HeldLeg(BROKER_C, Decimal(5), JUNE_10, measured=False),
        HeldLeg(
            BROKER_C, Decimal(-4), JUNE_11, lot_status="unresolved", measured=False
        ),
    ]

    assert lot_portions_as_of(legs, JUNE_11) == [
        HeldPortion(BROKER_C, Decimal(10), lot_id=L1),
        HeldPortion(BROKER_C, Decimal(-4), reason="unresolved_attribution"),
    ]


def test_units_received_unresolved_by_an_unmeasured_holder_are_listed() -> None:
    """Their sender owes them, so they count here, or they would count nowhere."""
    legs = [
        HeldLeg(BROKER_C, Decimal(4), JUNE_10, lot_status="unresolved", measured=False)
    ]

    assert lot_portions_as_of(legs, JUNE_10) == [
        HeldPortion(BROKER_C, Decimal(4), reason="unresolved_attribution")
    ]
