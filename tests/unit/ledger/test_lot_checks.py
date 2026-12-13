"""What a posting must leave true of the lots at an account (docs/accounting.md#invariants)."""

from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.common.ids import new_id
from src.ledger.core.balances import Anchor
from src.ledger.core.commands import LotPortion
from src.ledger.core.invariants import (
    LotOverdraft,
    SharedCaps,
    anchor_lot_conflicts,
    lot_overdrafts,
    unsettled_inferences,
)
from src.ledger.core.lots import HeldLeg, anchor_leg
from src.ledger.core.movements import LotStatus

L1, L2 = new_id(), new_id()
BUY_1, BUY_2, CASH_IN, SALE_1, SALE_2, TRANSFER = (new_id() for _ in range(6))
SOURCE = "Broker B"


def june(day: int) -> date:
    return date(2024, 6, day)


def leg(
    operation: UUID,
    quantity: int,
    on: date,
    lot_id: UUID | None = None,
    *,
    lot_status: LotStatus | None = None,
    inferred: bool = False,
    measured: bool = True,
) -> HeldLeg[str]:
    lots = () if lot_id is None else (LotPortion(lot_id, Decimal(quantity)),)
    return HeldLeg(
        SOURCE,
        Decimal(quantity),
        on,
        lots,
        lot_status,
        measured,
        operation_id=operation,
        inferred=inferred,
    )


def after_an_unresolved_sale(*, measured: bool = True) -> list[HeldLeg[str]]:
    """L1 (10) and 1 unit of no lot, then 9 sold unresolved, then L2 (10) bought:
    at most 2 of the 12 units held can still be L1's."""
    return [
        leg(BUY_1, 10, june(1), L1, measured=measured),
        leg(CASH_IN, 1, june(2), measured=measured),
        leg(SALE_1, -9, june(3), lot_status="unresolved", measured=measured),
        leg(BUY_2, 10, june(4), L2, measured=measured),
    ]


def test_units_an_opening_holds_count_toward_what_a_lot_may_still_be() -> None:
    """10 units opened and L1 (5) bought, then 8 sent with no lot named: 7 remain,
    and L1 may still be any 5 of them."""
    legs = [
        leg(BUY_1, 5, june(2), L1),
        leg(TRANSFER, -8, june(3), lot_status="unresolved"),
        leg(SALE_1, -1, june(4), L1),
    ]
    opened = anchor_leg(SOURCE, legs, Anchor(june(1), Decimal(10)), through=june(4))
    assert opened is not None

    assert lot_overdrafts([opened, *legs], checked_from=june(4)) == ()


def test_a_lot_cannot_be_drawn_beyond_what_unresolved_sales_left_of_it() -> None:
    legs = [*after_an_unresolved_sale(), leg(SALE_2, -10, june(5), L1)]

    assert lot_overdrafts(legs, checked_from=june(5)) == (
        LotOverdraft(L1, june(5), (SALE_2,)),
    )


def test_a_lot_may_be_drawn_up_to_what_could_still_be_its() -> None:
    legs = [*after_an_unresolved_sale(), leg(SALE_2, -2, june(5), L1)]

    assert lot_overdrafts(legs, checked_from=june(5)) == ()


def test_a_lot_cannot_be_drawn_beyond_its_portion() -> None:
    legs = [leg(BUY_1, 10, june(1), L1), leg(SALE_2, -12, june(2), L1)]

    assert lot_overdrafts(legs, checked_from=june(2)) == (
        LotOverdraft(L1, june(2), (SALE_2,)),
    )


def test_a_backdated_unresolved_sale_overdraws_a_later_named_draw() -> None:
    legs = [*after_an_unresolved_sale(), leg(SALE_2, -10, june(5), L1)]

    assert lot_overdrafts(legs, checked_from=june(3)) == (
        LotOverdraft(L1, june(5), (SALE_2,)),
    )


def test_an_unmeasured_holding_bounds_a_lot_by_its_portion_alone() -> None:
    """A snapshot-mode account's legs never say what it holds."""
    legs = [
        *after_an_unresolved_sale(measured=False),
        leg(SALE_2, -10, june(5), L1, measured=False),
    ]

    assert lot_overdrafts(legs, checked_from=june(5)) == ()


def test_overdrafts_before_the_checked_day_are_not_reported() -> None:
    legs = [*after_an_unresolved_sale(), leg(SALE_2, -10, june(5), L1)]

    assert lot_overdrafts(legs, checked_from=june(6)) == ()


def inferred_transfer(on: date) -> HeldLeg[str]:
    """4 units sent from L1, taken as the single candidate when posted."""
    return leg(TRANSFER, -4, on, L1, inferred=True)


def test_a_second_lot_bought_by_a_draws_day_unsettles_its_inference() -> None:
    legs = [
        leg(BUY_1, 10, june(1), L1),
        inferred_transfer(june(2)),
        leg(BUY_2, 10, june(2), L2),
    ]

    assert unsettled_inferences(legs, checked_from=june(2), posting=BUY_2) == (
        TRANSFER,
    )


def test_units_of_no_lot_received_before_a_draw_unsettle_its_inference() -> None:
    legs = [
        leg(CASH_IN, 5, june(1)),
        leg(BUY_1, 10, june(1), L1),
        inferred_transfer(june(2)),
    ]

    assert unsettled_inferences(legs, checked_from=june(1), posting=CASH_IN) == (
        TRANSFER,
    )


def test_a_lot_bought_after_a_draws_day_leaves_its_inference_settled() -> None:
    legs = [
        leg(BUY_1, 10, june(1), L1),
        inferred_transfer(june(2)),
        leg(BUY_2, 10, june(3), L2),
    ]

    assert unsettled_inferences(legs, checked_from=june(3), posting=BUY_2) == ()


def test_the_postings_own_inferences_and_named_draws_are_not_rechecked() -> None:
    legs = [
        leg(BUY_1, 10, june(1), L1),
        leg(BUY_2, 10, june(1), L2),
        leg(SALE_2, -4, june(2), L1),
        inferred_transfer(june(2)),
    ]

    assert unsettled_inferences(legs, checked_from=june(1), posting=TRANSFER) == ()


def test_an_opening_before_a_single_candidate_draw_unsettles_it() -> None:
    """The 4 units sent may be among the 15 the opening holds, which no lot
    accounts for."""
    legs = [leg(BUY_1, 10, june(2), L1), inferred_transfer(june(3))]

    conflicts = anchor_lot_conflicts(
        SOURCE, legs, Anchor(june(1), Decimal(15)), previous=None
    )

    assert conflicts == (TRANSFER,)


def test_an_opening_below_the_lots_caps_what_later_draws_may_take() -> None:
    """20 units bought, but the opening holds 10: 10 left unnamed, so L1 and L2
    together may still be 10, and the second sale takes 12."""
    legs = [
        leg(BUY_1, 10, june(1), L1),
        leg(BUY_2, 10, june(2), L2),
        leg(SALE_1, -6, june(4), L1),
        leg(SALE_2, -6, june(5), L2),
    ]

    conflicts = anchor_lot_conflicts(
        SOURCE, legs, Anchor(june(3), Decimal(10)), previous=None
    )

    assert conflicts == (SALE_2,)


def test_an_opening_that_agrees_with_the_legs_changes_no_lot() -> None:
    legs = [leg(BUY_1, 10, june(1), L1), inferred_transfer(june(3))]

    conflicts = anchor_lot_conflicts(
        SOURCE, legs, Anchor(june(2), Decimal(10)), previous=None
    )

    assert conflicts == ()


def test_moving_an_opening_later_rechecks_from_its_old_day() -> None:
    """On 1 June the opening held 5 units more, so after 10 left unnamed on
    3 June, L1 could still be 5 of what remained. Moved to 5 June, it no longer
    holds them, and the sale of 5 from L1 on 4 June has nothing to draw on."""
    legs = [
        leg(BUY_1, 10, june(2), L1),
        leg(TRANSFER, -10, june(3), lot_status="unresolved"),
        leg(SALE_1, -5, june(4), L1),
    ]

    conflicts = anchor_lot_conflicts(
        SOURCE,
        legs,
        Anchor(june(5), Decimal(0)),
        previous=Anchor(june(1), Decimal(5)),
    )

    assert conflicts == (SALE_1,)


def test_a_single_candidate_before_an_unexplained_opening_is_unsettled() -> None:
    """The opening holds 4 units its legs don't say, and they may have been there
    any day before it: the units sent on 2 June may be among them."""
    legs = [leg(BUY_1, 10, june(1), L1), inferred_transfer(june(2))]

    conflicts = anchor_lot_conflicts(
        SOURCE, legs, Anchor(june(5), Decimal(10)), previous=None
    )

    assert conflicts == (TRANSFER,)


def test_draws_up_to_an_unknown_day_are_unsettled_but_the_postings_own() -> None:
    legs = [leg(BUY_1, 10, june(1), L1), inferred_transfer(june(2))]

    assert unsettled_inferences(
        legs, checked_from=june(5), posting=BUY_2, unknown_through=june(5)
    ) == (TRANSFER,)
    assert (
        unsettled_inferences(
            legs, checked_from=june(5), posting=TRANSFER, unknown_through=june(5)
        )
        == ()
    )


def test_lots_share_the_units_that_survived_an_unresolved_sale() -> None:
    """Only 2 units of A and B together were left, whatever C added later."""
    lot_a, lot_b, lot_c = new_id(), new_id(), new_id()
    legs = [
        leg(BUY_1, 10, june(1), lot_a),
        leg(BUY_1, 10, june(1), lot_b),
        leg(SALE_1, -18, june(2), lot_status="unresolved"),
        leg(BUY_2, 10, june(3), lot_c),
        leg(SALE_2, -2, june(4), lot_a),
        leg(SALE_2, -2, june(4), lot_b),
    ]

    assert lot_overdrafts(legs, checked_from=june(4)) == (
        LotOverdraft(lot_a, june(4), (SALE_2,)),
        LotOverdraft(lot_b, june(4), (SALE_2,)),
    )


class WalkedLegs(list[HeldLeg[str]]):
    """Legs that count how often a check walks them."""

    walks = 0

    def __iter__(self) -> Iterator[HeldLeg[str]]:
        self.walks += 1
        return super().__iter__()


def test_a_posting_that_draws_nothing_is_checked_without_folding_history() -> None:
    """A buy can't overdraw a lot, so one look at the legs settles it."""
    legs = WalkedLegs(
        [
            leg(BUY_1, 10, june(1), L1),
            leg(SALE_1, -4, june(2), L1),
            leg(BUY_2, 10, june(3), L2),
        ]
    )

    assert lot_overdrafts(legs, checked_from=june(3)) == ()
    assert legs.walks == 1


def test_a_cap_is_added_only_on_a_day_units_leave_with_no_lot_named() -> None:
    """Later days keep the cap up to date, so they need no cap of their own."""
    caps = SharedCaps()
    bounds = {L1: Decimal(10)}

    caps.close_day(bounds, holding=Decimal(2), drew_unnamed=True)
    for _ in range(30):
        caps.close_day(bounds, holding=Decimal(2), drew_unnamed=False)

    assert len(caps) == 1


def test_a_cap_is_added_only_while_the_lots_add_up_to_more_than_is_held() -> None:
    caps = SharedCaps()

    caps.close_day({L1: Decimal(10)}, holding=Decimal(12), drew_unnamed=True)

    assert len(caps) == 0


def test_a_capped_lot_is_short_once_draws_take_more_than_the_cap() -> None:
    caps = SharedCaps()
    caps.close_day({L1: Decimal(10), L2: Decimal(10)}, Decimal(2), drew_unnamed=True)

    caps.allocate(L1, Decimal(-2))
    short_after_two = caps.short(L1)
    caps.allocate(L2, Decimal(-1))

    assert (short_after_two, caps.short(L1), caps.short(L2)) == (False, True, True)


def test_same_day_inferences_cannot_vouch_for_each_other() -> None:
    """A sale took the only unit of A. A buy of one unit of B that day pays a
    one-unit fee: the sale and the fee could each have taken either unit."""
    lot_a, lot_b = new_id(), new_id()
    legs = [
        leg(BUY_1, 1, june(1), lot_a),
        leg(SALE_1, -1, june(2), lot_a, inferred=True),
        leg(BUY_2, 1, june(2), lot_b),
        leg(BUY_2, -1, june(2), lot_b, inferred=True),
    ]

    assert unsettled_inferences(legs, checked_from=june(2), posting=BUY_2) == (SALE_1,)


def test_same_day_inferences_from_the_only_lot_stay_settled() -> None:
    legs = [
        leg(BUY_1, 10, june(1), L1),
        leg(SALE_1, -3, june(2), L1, inferred=True),
        leg(TRANSFER, -2, june(2), L1, inferred=True),
        leg(BUY_2, 1, june(2), L1),
    ]

    assert unsettled_inferences(legs, checked_from=june(2), posting=BUY_2) == ()
