"""Anchors, balances, checkpoints and backfill (docs/accounting.md#balances)."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from src.common.errors import NOT_BEFORE_OPENING, InvalidFields
from src.common.ids import new_id
from src.ledger.core.balances import (
    Anchor,
    Balance,
    ConflictingOpenings,
    Demotion,
    Reconciliation,
    Snapshot,
    adopt_earlier_opening,
    balance_as_of,
    bucket_anchor,
    bucket_balances_as_of,
    reconcile_checkpoint,
    select_anchor,
    snapshot_mode_balance,
)
from src.ledger.core.commands import CashIn, Release, Restrict
from src.ledger.core.movements import Bucket, Movement
from src.ledger.core.posting import plan_cash_in, plan_release, plan_restrict

CURRENT = new_id()
GEL = new_id()

SEPTEMBER_30 = date(2026, 9, 30)
OCTOBER_1 = date(2026, 10, 1)
RECORDED_AT = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


def cash_in(quantity: int, booked_on: date) -> Movement:
    [movement] = plan_cash_in(
        CashIn(CURRENT, GEL, Decimal(quantity), booked_on)
    ).movements
    return movement


def restrict(quantity: int, on: date) -> tuple[Movement, ...]:
    return plan_restrict(
        Restrict(CURRENT, GEL, Decimal(quantity), on, "Pledged")
    ).movements


def release(quantity: int, on: date) -> tuple[Movement, ...]:
    return plan_release(
        Release(CURRENT, GEL, Decimal(quantity), on, "Pledged")
    ).movements


def opening(quantity: int, observed_on: date) -> Snapshot:
    return Snapshot(new_id(), observed_on, Decimal(quantity), "opening", RECORDED_AT)


def statement(
    quantity: int, observed_on: date, recorded_at: datetime = RECORDED_AT
) -> Snapshot:
    return Snapshot(new_id(), observed_on, Decimal(quantity), "statement", recorded_at)


def superseding(original: Snapshot, quantity: int) -> Snapshot:
    """A correction of ``original``: the same day and purpose, another quantity."""
    return Snapshot(
        new_id(),
        original.observed_on,
        Decimal(quantity),
        original.purpose,
        RECORDED_AT,
        supersedes_id=original.id,
    )


def test_the_active_opening_is_the_anchor() -> None:
    snapshots = [opening(100, SEPTEMBER_30), statement(125, OCTOBER_1)]

    anchor = select_anchor(snapshots, opened_on=date(2026, 9, 1))

    assert anchor == Anchor(SEPTEMBER_30, Decimal(100))


def test_a_corrected_opening_replaces_the_one_it_supersedes() -> None:
    original = opening(100, SEPTEMBER_30)

    anchor = select_anchor([original, superseding(original, 110)], opened_on=None)

    assert anchor == Anchor(SEPTEMBER_30, Decimal(110))


def test_without_an_opening_the_anchor_is_zero_the_day_before_opened_on() -> None:
    anchor = select_anchor([statement(125, OCTOBER_1)], opened_on=date(2026, 10, 2))

    assert anchor == Anchor(OCTOBER_1, Decimal(0))


def test_an_account_opened_on_the_first_day_counts_every_leg_from_zero() -> None:
    """The calendar has no day before 0001-01-01, so the zero comes before every
    day, and the balance is still anchored."""
    first_day = date.min
    anchor = select_anchor((), opened_on=first_day)
    legs = [*restrict(2, first_day), cash_in(5, first_day)]

    assert balance_as_of(anchor, legs, first_day) == Balance(Decimal(5), "anchored")
    assert bucket_anchor(anchor, "blocked", legs) == Anchor(None, Decimal(0))


def test_without_an_opening_or_opened_on_there_is_no_anchor() -> None:
    anchor = select_anchor([statement(125, OCTOBER_1)], opened_on=None)

    assert anchor is None


def test_two_active_openings_are_never_chosen_between() -> None:
    first = opening(100, SEPTEMBER_30)
    second = opening(0, date(2026, 8, 31))

    with pytest.raises(ConflictingOpenings) as conflict:
        select_anchor([first, second], opened_on=None)

    assert set(conflict.value.opening_ids) == {first.id, second.id}


@pytest.mark.parametrize(
    ("bucket", "expected"),
    [("available", Decimal(75)), ("blocked", Decimal(25)), ("in_transit", Decimal(0))],
    ids=["available", "blocked", "in-transit"],
)
def test_units_restricted_by_the_anchor_date_stay_blocked(
    bucket: Bucket, expected: Decimal
) -> None:
    movements = [
        *restrict(20, date(2026, 9, 15)),
        *restrict(5, SEPTEMBER_30),
        *restrict(7, OCTOBER_1),
    ]

    anchor = bucket_anchor(Anchor(SEPTEMBER_30, Decimal(100)), bucket, movements)

    assert anchor == Anchor(SEPTEMBER_30, expected)


@pytest.mark.parametrize(
    ("holding", "movements", "available", "blocked"),
    [
        (6, restrict(10, date(2026, 9, 15)), 0, 6),
        (6, release(2, date(2026, 9, 15)), 6, 0),
        (-5, restrict(2, date(2026, 9, 15)), -5, 0),
    ],
    ids=["restricted-more-than-held", "released-but-never-restricted", "negative"],
)
def test_incomplete_history_never_blocks_more_than_held_or_less_than_nothing(
    holding: int, movements: tuple[Movement, ...], available: int, blocked: int
) -> None:
    anchor = Anchor(SEPTEMBER_30, Decimal(holding))

    assert bucket_anchor(anchor, "available", movements) == Anchor(
        SEPTEMBER_30, Decimal(available)
    )
    assert bucket_anchor(anchor, "blocked", movements) == Anchor(
        SEPTEMBER_30, Decimal(blocked)
    )


def test_an_unanchored_bucket_has_no_anchor() -> None:
    assert bucket_anchor(None, "blocked", []) is None


def test_each_bucket_adds_its_own_movements_to_its_part_of_the_anchor() -> None:
    movements = [
        *restrict(20, date(2026, 9, 15)),
        *restrict(5, OCTOBER_1),
        cash_in(10, OCTOBER_1),
        *release(3, date(2026, 10, 2)),
    ]
    anchor = Anchor(SEPTEMBER_30, Decimal(100))

    assert bucket_balances_as_of(anchor, movements, OCTOBER_1) == {
        "available": Decimal(85),
        "blocked": Decimal(25),
        "in_transit": Decimal(0),
    }
    assert bucket_balances_as_of(anchor, movements, date(2026, 10, 2)) == {
        "available": Decimal(88),
        "blocked": Decimal(22),
        "in_transit": Decimal(0),
    }


def test_unanchored_buckets_sum_every_movement() -> None:
    movements = [cash_in(10, SEPTEMBER_30), *restrict(4, OCTOBER_1)]

    assert bucket_balances_as_of(None, movements, OCTOBER_1) == {
        "available": Decimal(6),
        "blocked": Decimal(4),
        "in_transit": Decimal(0),
    }


def test_buckets_have_no_balance_before_the_first_anchor() -> None:
    anchor = Anchor(OCTOBER_1, Decimal(100))

    assert bucket_balances_as_of(anchor, [], SEPTEMBER_30) is None


def test_movements_on_or_before_the_anchor_date_are_already_in_it() -> None:
    movements = [
        cash_in(100, date(2026, 9, 15)),
        cash_in(5, SEPTEMBER_30),
        cash_in(20, OCTOBER_1),
    ]

    balance = balance_as_of(Anchor(SEPTEMBER_30, Decimal(100)), movements, OCTOBER_1)

    assert balance == Balance(Decimal(120), "anchored")


def test_as_of_includes_the_whole_day_and_nothing_after_it() -> None:
    movements = [cash_in(20, OCTOBER_1), cash_in(7, date(2026, 10, 2))]

    balance = balance_as_of(Anchor(SEPTEMBER_30, Decimal(100)), movements, OCTOBER_1)

    assert balance == Balance(Decimal(120), "anchored")


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        (date(2026, 9, 29), Balance(None, history_status="before_first_anchor")),
        (SEPTEMBER_30, Balance(Decimal(100), history_status="anchored")),
    ],
    ids=["day-before-the-anchor", "anchor-day"],
)
def test_history_before_the_anchor_date_is_unknown(
    as_of: date, expected: Balance
) -> None:
    anchor = Anchor(SEPTEMBER_30, Decimal(100))

    assert balance_as_of(anchor, [cash_in(20, date(2026, 9, 15))], as_of) == expected


def test_an_unanchored_balance_starts_from_zero_over_all_movements() -> None:
    movements = [cash_in(100, date(2026, 9, 15)), cash_in(20, OCTOBER_1)]

    assert balance_as_of(None, movements, OCTOBER_1) == Balance(
        Decimal(120), "unanchored"
    )


def test_a_checkpoint_before_the_anchor_has_nothing_to_reconcile() -> None:
    checkpoint = statement(90, date(2026, 9, 1))

    reconciliation = reconcile_checkpoint(
        checkpoint, Anchor(SEPTEMBER_30, Decimal(100)), []
    )

    assert reconciliation == Reconciliation(
        calculated=None,
        stated=Decimal(90),
        difference=None,
        history_status="before_first_anchor",
    )


def test_a_statement_is_reconciled_against_every_bucket() -> None:
    anchor = select_anchor([opening(100, SEPTEMBER_30)], opened_on=None)

    reconciliation = reconcile_checkpoint(
        statement(100, date(2026, 10, 5)), anchor, restrict(20, date(2026, 10, 2))
    )

    assert reconciliation == Reconciliation(
        calculated=Decimal(100),
        stated=Decimal(100),
        difference=Decimal(0),
        history_status="anchored",
    )


def test_an_unanchored_checkpoint_says_its_history_may_be_incomplete() -> None:
    reconciliation = reconcile_checkpoint(
        statement(500, OCTOBER_1), None, [cash_in(300, date(2026, 9, 15))]
    )

    assert reconciliation == Reconciliation(
        calculated=Decimal(300),
        stated=Decimal(500),
        difference=Decimal(200),
        history_status="unanchored",
    )


def test_adopting_with_no_opening_demotes_nothing() -> None:
    assert adopt_earlier_opening([statement(125, OCTOBER_1)], SEPTEMBER_30) is None


@pytest.mark.parametrize(
    "opening_on", [SEPTEMBER_30, OCTOBER_1], ids=["same-day", "later"]
)
def test_only_an_earlier_opening_can_be_adopted(opening_on: date) -> None:
    with pytest.raises(InvalidFields) as refused:
        adopt_earlier_opening([opening(100, SEPTEMBER_30)], opening_on)

    assert refused.value.fields == (("observed_on", NOT_BEFORE_OPENING),)


def test_the_order_of_same_day_observations_never_changes_the_result() -> None:
    first = statement(75000, date(2026, 3, 31))
    second = statement(75500, date(2026, 3, 31))
    as_of = date(2026, 6, 30)

    assert snapshot_mode_balance([first, second], as_of) == snapshot_mode_balance(
        [second, first], as_of
    )


def test_of_two_observations_on_one_day_the_later_recorded_counts() -> None:
    # Created first, so its ID is the smaller one, though it was recorded later.
    later = statement(75500, date(2026, 3, 31), datetime(2026, 4, 2, tzinfo=UTC))
    earlier = statement(75000, date(2026, 3, 31), datetime(2026, 4, 1, tzinfo=UTC))

    for observations in ([earlier, later], [later, earlier]):
        assert snapshot_mode_balance(observations, date(2026, 6, 30)) == later


def test_a_superseded_observation_is_not_reported() -> None:
    original = statement(75000, date(2026, 3, 31))
    corrected = superseding(original, 75500)

    assert snapshot_mode_balance([original, corrected], date(2026, 6, 30)) == corrected


# A03: a pension account in snapshot mode
# (docs/accounting.md#a03--pension-snapshot-mode).
PENSION_MARCH = statement(75000, date(2026, 3, 31))
PENSION_SEPTEMBER = statement(78000, date(2026, 9, 30))


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        (date(2026, 2, 28), None),
        (date(2026, 6, 30), PENSION_MARCH),
        (date(2026, 9, 30), PENSION_SEPTEMBER),
        (date(2026, 10, 31), PENSION_SEPTEMBER),
    ],
    ids=["before-the-first", "between", "on-the-second", "after-the-second"],
)
def test_a03_reports_the_latest_statement_on_or_before_the_date(
    as_of: date, expected: Snapshot | None
) -> None:
    observations = [PENSION_MARCH, PENSION_SEPTEMBER]

    assert snapshot_mode_balance(observations, as_of) == expected


# A05: backfill and adopting an earlier anchor
# (docs/accounting.md#a05--backfill-and-adopting-an-earlier-anchor).
S1 = opening(100, SEPTEMBER_30)
AUGUST_31 = date(2026, 8, 31)
A05_MOVEMENTS = [cash_in(20, OCTOBER_1), cash_in(100, date(2026, 9, 15))]


def adopt_s2() -> list[Snapshot]:
    """S2, the zero opening of 31 August, adopted: S1 becomes the checkpoint S1′."""
    demotion = adopt_earlier_opening([S1], AUGUST_31)
    assert demotion is not None
    s1_prime = Snapshot(
        new_id(),
        S1.observed_on,
        S1.quantity,
        "statement",
        RECORDED_AT,
        supersedes_id=demotion.supersedes_id,
    )
    return [S1, opening(0, AUGUST_31), s1_prime]


def test_a05_the_opening_and_the_october_credit_make_120() -> None:
    anchor = select_anchor([S1], opened_on=None)

    assert balance_as_of(anchor, A05_MOVEMENTS[:1], OCTOBER_1) == Balance(
        Decimal(120), "anchored"
    )


def test_a05_the_backfilled_credit_is_already_in_the_opening() -> None:
    anchor = select_anchor([S1], opened_on=None)

    assert balance_as_of(anchor, A05_MOVEMENTS, OCTOBER_1) == Balance(
        Decimal(120), "anchored"
    )


def test_a05_adopting_the_earlier_opening_demotes_s1() -> None:
    demotion = adopt_earlier_opening([S1], AUGUST_31)

    assert demotion == Demotion(supersedes_id=S1.id, reason="demoted_by_backfill")


def test_a05_after_adoption_the_balance_is_still_120() -> None:
    anchor = select_anchor(adopt_s2(), opened_on=None)

    assert anchor == Anchor(AUGUST_31, Decimal(0))
    assert balance_as_of(anchor, A05_MOVEMENTS, OCTOBER_1) == Balance(
        Decimal(120), "anchored"
    )


def test_a05_the_demoted_opening_reconciles() -> None:
    snapshots = adopt_s2()
    s1_prime = snapshots[-1]

    reconciliation = reconcile_checkpoint(
        s1_prime, select_anchor(snapshots, opened_on=None), A05_MOVEMENTS
    )

    assert reconciliation == Reconciliation(
        calculated=Decimal(100),
        stated=Decimal(100),
        difference=Decimal(0),
        history_status="anchored",
    )


def test_a05_a_statement_of_125_is_5_more_than_calculated() -> None:
    snapshots = [*adopt_s2(), statement(125, OCTOBER_1)]

    reconciliation = reconcile_checkpoint(
        snapshots[-1], select_anchor(snapshots, opened_on=None), A05_MOVEMENTS
    )

    assert reconciliation == Reconciliation(
        calculated=Decimal(120),
        stated=Decimal(125),
        difference=Decimal(5),
        history_status="anchored",
    )
