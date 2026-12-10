"""End-of-day invariants on balances and lots (docs/accounting.md#invariants)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.common.ids import new_id
from src.ledger.core.balances import Anchor, Snapshot, bucket_anchor, select_anchor
from src.ledger.core.commands import CashIn, CashOut, Release, Restrict
from src.ledger.core.invariants import (
    Holding,
    HoldingShortfall,
    InsufficientQuantity,
    LotConflict,
    PostedAllocation,
    Shortfall,
    anchor_shortfall,
    first_negative_end_of_day,
    is_checked,
    lot_conflicts,
    refuse_shortfall,
)
from src.ledger.core.movements import Bucket, Movement
from src.ledger.core.posting import (
    plan_cash_in,
    plan_cash_out,
    plan_release,
    plan_restrict,
)

ACCOUNT = new_id()
GEL = new_id()


def cash(quantity: Decimal, booked_on: date) -> Movement:
    """A credit, or a debit when ``quantity`` is negative."""
    if quantity < 0:
        plan = plan_cash_out(CashOut(ACCOUNT, GEL, quantity.copy_negate(), booked_on))
    else:
        plan = plan_cash_in(CashIn(ACCOUNT, GEL, quantity, booked_on))
    [movement] = plan.movements
    return movement


def june(day: int) -> date:
    return date(2024, 6, day)


def test_a_debit_beyond_the_balance_falls_short() -> None:
    movements = [cash(Decimal(5), june(2)), cash(Decimal(-20), june(3))]

    shortfall = first_negative_end_of_day(
        Anchor(june(1), Decimal(10)), movements, checked_from=june(2)
    )

    assert shortfall == Shortfall(on=june(3), quantity=Decimal(5))


def test_a_debit_before_a_credit_on_the_same_day_does_not_fall_short() -> None:
    movements = [cash(Decimal(-10), june(2)), cash(Decimal(10), june(2))]

    assert (
        first_negative_end_of_day(Anchor(june(1), Decimal(0)), movements, june(2))
        is None
    )


def test_days_before_the_checked_date_are_not_checked() -> None:
    movements = [
        cash(Decimal(-5), june(2)),
        cash(Decimal(10), june(3)),
        cash(Decimal(-10), june(4)),
    ]

    shortfall = first_negative_end_of_day(None, movements, checked_from=june(3))

    assert shortfall == Shortfall(on=june(4), quantity=Decimal(5))


def opening_anchor(quantity: int, observed_on: date) -> Anchor | None:
    recorded_at = datetime(2024, 7, 1, tzinfo=UTC)
    snapshot = Snapshot(
        new_id(), observed_on, Decimal(quantity), "opening", recorded_at
    )
    return select_anchor([snapshot], opened_on=None)


def in_bucket(bucket: Bucket, legs: list[Movement]) -> list[Movement]:
    return [leg for leg in legs if leg.bucket == bucket]


def restrict(quantity: int, on: date) -> list[Movement]:
    return list(plan_restrict(Restrict(ACCOUNT, GEL, Decimal(quantity), on)).movements)


def release(quantity: int, on: date) -> list[Movement]:
    return list(plan_release(Release(ACCOUNT, GEL, Decimal(quantity), on)).movements)


def test_a_release_with_nothing_blocked_falls_short() -> None:
    legs = release(5, june(5))
    anchor = bucket_anchor(opening_anchor(100, june(1)), "blocked", legs)

    shortfall = first_negative_end_of_day(anchor, in_bucket("blocked", legs), june(5))

    assert shortfall == Shortfall(on=june(5), quantity=Decimal(5))


def test_releasing_units_restricted_before_the_opening_does_not_fall_short() -> None:
    legs = [*restrict(2, june(14)), *release(2, date(2024, 7, 10))]
    anchor = bucket_anchor(opening_anchor(6, june(30)), "blocked", legs)

    shortfall = first_negative_end_of_day(anchor, in_bucket("blocked", legs), june(30))

    assert shortfall is None


def test_a_credit_after_restrictions_the_opening_contradicts_still_posts() -> None:
    restricted = restrict(10, june(14))
    anchor = bucket_anchor(opening_anchor(6, june(30)), "available", restricted)

    shortfall = first_negative_end_of_day(
        anchor, [cash(Decimal(1), date(2024, 7, 1))], date(2024, 7, 1)
    )

    assert shortfall is None


def test_a_negative_opening_falls_short_on_its_own_day() -> None:
    shortfall = anchor_shortfall(Anchor(june(1), Decimal(-5)))

    assert shortfall == Shortfall(on=june(1), quantity=Decimal(5))


@pytest.mark.parametrize(
    "anchor", [None, Anchor(june(1), Decimal(0))], ids=["unanchored", "zero"]
)
def test_an_opening_of_zero_or_none_falls_short_of_nothing(
    anchor: Anchor | None,
) -> None:
    assert anchor_shortfall(anchor) is None


def test_a_backfill_before_a_negative_opening_is_not_refused() -> None:
    backfill = [cash(Decimal(1), date(2024, 5, 1))]

    shortfall = first_negative_end_of_day(
        Anchor(june(1), Decimal(-5)), backfill, date(2024, 5, 1)
    )

    assert shortfall is None


def test_movements_already_in_the_anchor_cannot_fall_short() -> None:
    movements = [cash(Decimal(-50), june(15))]

    assert (
        first_negative_end_of_day(Anchor(june(30), Decimal(10)), movements, june(1))
        is None
    )


def holding(*legs: Movement, anchor: Anchor | None = None) -> Holding:
    return Holding(ACCOUNT, GEL, anchor, legs)


def shortfall_refused(
    holdings: list[Holding], posted: list[Movement]
) -> HoldingShortfall:
    with pytest.raises(InsufficientQuantity) as refusal:
        refuse_shortfall(holdings, posted)
    return refusal.value.shortfall


def test_a_posting_that_overdraws_a_holding_is_refused_with_its_shortfall() -> None:
    debit = cash(Decimal(-15), june(3))

    refused = shortfall_refused([holding(cash(Decimal(10), june(2)), debit)], [debit])

    assert refused == HoldingShortfall(ACCOUNT, GEL, "available", june(3), Decimal(5))


def test_a_backdated_debit_that_leaves_a_later_day_short_is_refused() -> None:
    backdated = cash(Decimal(-5), june(3))
    legs = [cash(Decimal(10), june(2)), backdated, cash(Decimal(-8), june(5))]

    refused = shortfall_refused([holding(*legs)], [backdated])

    assert (refused.on, refused.quantity) == (june(5), Decimal(3))


def test_days_before_the_earliest_posted_leg_are_not_checked() -> None:
    credit = cash(Decimal(10), june(3))

    refuse_shortfall([holding(cash(Decimal(-5), june(2)), credit)], [credit])


def test_a_credit_into_a_holding_already_short_is_not_refused() -> None:
    credit = cash(Decimal(5), june(3))

    refuse_shortfall([holding(cash(Decimal(-10), june(2)), credit)], [credit])


def test_a_debit_that_deepens_a_later_shortfall_is_refused_with_the_whole_lack() -> (
    None
):
    debit = cash(Decimal(-1), june(5))
    legs = [cash(Decimal(10), june(2)), debit, cash(Decimal(-20), june(10))]

    refused = shortfall_refused([holding(*legs)], [debit])

    assert (refused.on, refused.quantity) == (june(10), Decimal(11))


def test_a_day_the_posting_leaves_as_it_was_is_not_refused() -> None:
    """The debit and the credit cancel out by 6 June, the day already short."""
    posted = [cash(Decimal(-5), june(3)), cash(Decimal(5), june(4))]
    legs = [cash(Decimal(10), june(2)), *posted, cash(Decimal(-20), june(6))]

    refuse_shortfall([holding(*legs)], posted)


def test_the_holding_starts_from_its_anchor() -> None:
    debit = cash(Decimal(-15), june(3))

    refuse_shortfall([holding(debit, anchor=Anchor(june(1), Decimal(20)))], [debit])


def test_each_bucket_of_a_holding_is_checked_on_its_own() -> None:
    released = release(5, june(5))

    refused = shortfall_refused(
        [holding(cash(Decimal(10), june(2)), *released)], released
    )

    assert (refused.bucket, refused.on, refused.quantity) == (
        "blocked",
        june(5),
        Decimal(5),
    )


def test_of_two_short_holdings_the_first_by_account_is_refused() -> None:
    first, second = sorted([new_id(), new_id()])
    debits = [
        plan_cash_out(CashOut(account, GEL, Decimal(1), june(2))).movements[0]
        for account in (second, first)
    ]
    holdings = [
        Holding(account, GEL, None, (debit,))
        for account, debit in zip((second, first), debits, strict=True)
    ]

    refused = shortfall_refused(holdings, debits)

    assert refused.account_id == first


def test_a_holding_left_out_of_the_check_is_never_refused() -> None:
    debit = cash(Decimal(-15), june(3))

    refuse_shortfall([], [debit])


@pytest.mark.parametrize(
    ("tracking_mode", "allow_negative", "fiat", "checked"),
    [
        ("ledger", False, True, True),
        ("ledger", True, True, False),
        ("ledger", True, False, True),
        ("snapshot", False, False, False),
    ],
    ids=["fiat", "fiat-allowed-negative", "security-allowed-negative", "snapshot"],
)
def test_which_holdings_must_stay_at_zero_or_above(
    tracking_mode: str, allow_negative: bool, fiat: bool, checked: bool
) -> None:
    assert is_checked(tracking_mode, allow_negative, fiat) is checked


# A plan posts no zero leg.
signed_amounts = (
    st.integers(min_value=0, max_value=2)
    .flatmap(
        lambda places: st.decimals(
            min_value=Decimal(-100), max_value=Decimal(100), places=places
        )
    )
    .filter(lambda amount: amount != 0)
)
days_in_a_week = st.integers(0, 7).map(lambda day: june(1) + timedelta(day))
movements_in_a_week = st.lists(
    st.builds(cash, signed_amounts, days_in_a_week), max_size=12
)
anchors_in_a_week = st.none() | st.builds(
    Anchor, days_in_a_week, st.integers(-20, 100).map(Decimal)
)


@given(data=st.data())
def test_the_order_of_movements_never_changes_the_result(data: st.DataObject) -> None:
    movements = data.draw(movements_in_a_week)
    shuffled = data.draw(st.permutations(movements))
    anchor = data.draw(anchors_in_a_week)
    checked_from = data.draw(days_in_a_week)

    assert first_negative_end_of_day(anchor, shuffled, checked_from) == (
        first_negative_end_of_day(anchor, movements, checked_from)
    )


# A02's lot L1 (docs/accounting.md#a02--broker-b--broker-c--broker-d). A transit
# holder is identified by its transfer.
L1 = new_id()
BUY, T1, T2 = new_id(), new_id(), new_id()
BROKER_B, BROKER_C, BROKER_D = new_id(), new_id(), new_id()


def posted(operation: UUID, holder: UUID, quantity: int, on: date) -> PostedAllocation:
    return PostedAllocation(operation, holder, L1, Decimal(quantity), on)


BOUGHT = [posted(BUY, BROKER_B, 10, june(3))]
T1_ALLOCATIONS = [
    posted(T1, BROKER_B, -10, june(5)),
    posted(T1, T1, 10, june(5)),
    posted(T1, T1, -10, june(10)),
    posted(T1, BROKER_C, 10, june(10)),
]
T2_ALLOCATIONS = [
    posted(T2, BROKER_C, -4, june(11)),
    posted(T2, T2, 4, june(11)),
    posted(T2, T2, -4, june(13)),
    posted(T2, BROKER_D, 4, june(13)),
]


def test_a02_every_portion_of_l1_stays_covered() -> None:
    allocations = [*BOUGHT, *T1_ALLOCATIONS, *T2_ALLOCATIONS]

    assert lot_conflicts(allocations, checked_from=june(3)) == ()


def test_voiding_the_transfer_to_broker_c_leaves_t2_without_units() -> None:
    allocations = [*BOUGHT, *T2_ALLOCATIONS]

    conflicts = lot_conflicts(allocations, checked_from=june(5))

    assert conflicts == (
        LotConflict(
            L1, BROKER_C, on=june(11), shortfall=Decimal(4), operation_ids=(T2,)
        ),
    )


def test_a_receipt_later_the_same_day_covers_a_draw() -> None:
    allocations = [
        posted(T2, BROKER_C, -4, june(10)),
        posted(T1, BROKER_C, 10, june(10)),
    ]

    assert lot_conflicts(allocations, checked_from=june(10)) == ()


def test_a_day_without_a_draw_adds_no_conflict() -> None:
    allocations = [
        *BOUGHT,
        posted(T2, BROKER_C, -6, june(11)),
        posted(T1, BROKER_C, 2, june(12)),
    ]

    conflicts = lot_conflicts(allocations, checked_from=june(3))

    assert conflicts == (
        LotConflict(
            L1, BROKER_C, on=june(11), shortfall=Decimal(6), operation_ids=(T2,)
        ),
    )


def test_an_operation_drawing_twice_in_a_day_is_named_once() -> None:
    allocations = [
        posted(T2, BROKER_C, -1, june(11)),
        posted(T2, BROKER_C, -2, june(11)),
    ]

    conflicts = lot_conflicts(allocations, checked_from=june(11))

    assert conflicts == (
        LotConflict(
            L1, BROKER_C, on=june(11), shortfall=Decimal(3), operation_ids=(T2,)
        ),
    )


def test_lot_conflicts_before_the_checked_date_are_not_reported() -> None:
    allocations = [*BOUGHT, *T2_ALLOCATIONS]

    assert lot_conflicts(allocations, checked_from=june(12)) == ()
