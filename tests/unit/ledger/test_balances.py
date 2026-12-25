"""Anchors, balances, checkpoints and backfill (docs/accounting.md#balances)."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.common.errors import (
    ACCOUNT_CLOSED,
    ACCOUNT_NOT_OPENED,
    ALREADY_SUPERSEDED,
    BELOW_ZERO,
    BREAKDOWN_MISMATCH,
    IN_TRANSIT_AT_ACCOUNT,
    NOT_BEFORE_OPENING,
    InvalidFields,
    NotFound,
)
from src.common.ids import new_id
from src.ledger.core.balances import (
    Anchor,
    Balance,
    ConflictingOpenings,
    Demotion,
    OpeningExists,
    Reconciliation,
    Snapshot,
    StatedParts,
    admit_snapshot,
    adopt_earlier_opening,
    balance_as_of,
    balances_on,
    bucket_anchor,
    bucket_balances_as_of,
    latest_checkpoint,
    reconcile_checkpoint,
    reconcile_checkpoints,
    refuse_transit_opening,
    select_anchor,
    snapshot_mode_balance,
    statement_checkpoints,
)
from src.ledger.core.commands import CashIn, RecordSnapshot, Release, Restrict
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
    ("bucket", "expected"),
    [("available", Decimal(92)), ("blocked", Decimal(8)), ("in_transit", Decimal(0))],
    ids=["available", "blocked", "in-transit"],
)
def test_an_opening_that_states_its_blocked_part_sets_it(
    bucket: Bucket, expected: Decimal
) -> None:
    """The opening says how much of it was blocked, so the restrictions before it
    no longer decide."""
    stated = Anchor(SEPTEMBER_30, Decimal(100), blocked=Decimal(8))

    anchor = bucket_anchor(stated, bucket, restrict(20, date(2026, 9, 15)))

    assert anchor == Anchor(SEPTEMBER_30, expected)


@pytest.mark.parametrize(
    ("bucket", "expected"),
    [("available", Decimal(-30)), ("blocked", Decimal(70))],
    ids=["available", "blocked"],
)
def test_an_opening_its_legs_add_up_to_keeps_their_split(
    bucket: Bucket, expected: Decimal
) -> None:
    """At an overdraft account 70 can be blocked of a net 40. The legs up to the
    opening say all of it, so nothing caps what they block."""
    legs = [cash_in(40, date(2026, 9, 1)), *restrict(70, date(2026, 9, 15))]

    anchor = bucket_anchor(Anchor(SEPTEMBER_30, Decimal(40)), bucket, legs)

    assert anchor == Anchor(SEPTEMBER_30, expected)


def test_the_active_opening_anchors_with_the_blocked_part_it_states() -> None:
    stated = replace(opening(100, SEPTEMBER_30), blocked=Decimal(8))

    anchor = select_anchor([stated], opened_on=None)

    assert anchor == Anchor(SEPTEMBER_30, Decimal(100), blocked=Decimal(8))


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


def test_only_active_statements_are_checkpoints() -> None:
    mistaken = statement(125, OCTOBER_1)
    corrected = superseding(mistaken, 121)
    earlier = statement(90, date(2026, 9, 15))
    snapshots = [earlier, opening(100, SEPTEMBER_30), mistaken, corrected]

    assert statement_checkpoints(snapshots, "ledger") == [earlier, corrected]


def test_a_snapshot_mode_account_has_no_checkpoint() -> None:
    snapshots = [statement(75000, SEPTEMBER_30)]

    assert statement_checkpoints(snapshots, "snapshot") == []
    assert latest_checkpoint(snapshots, "snapshot", OCTOBER_1) is None


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        (date(2026, 9, 14), None),
        (date(2026, 9, 15), 90),
        (SEPTEMBER_30, 90),
        (OCTOBER_1, 121),
        (date(2026, 10, 31), 121),
    ],
    ids=["before-the-first", "on-its-day", "after-an-opening", "corrected", "later"],
)
def test_the_latest_checkpoint_is_dated_on_or_before_the_date(
    as_of: date, expected: int | None
) -> None:
    mistaken = statement(125, OCTOBER_1)
    snapshots = [
        superseding(mistaken, 121),
        mistaken,
        opening(100, SEPTEMBER_30),
        statement(90, date(2026, 9, 15)),
        statement(500, date(2026, 11, 5)),
    ]

    latest = latest_checkpoint(snapshots, "ledger", as_of)

    assert (None if latest is None else latest.quantity) == expected


def test_of_two_checkpoints_on_one_day_the_later_recorded_counts() -> None:
    # Created first, so its ID is the smaller one, though it was recorded later.
    later = statement(122, OCTOBER_1, datetime(2026, 10, 4, tzinfo=UTC))
    earlier = statement(130, OCTOBER_1, datetime(2026, 10, 3, tzinfo=UTC))

    for snapshots in ([earlier, later], [later, earlier]):
        assert latest_checkpoint(snapshots, "ledger", OCTOBER_1) == later


def test_of_two_checkpoints_recorded_at_once_the_greater_id_counts() -> None:
    first, second = statement(130, OCTOBER_1), statement(122, OCTOBER_1)

    for snapshots in ([first, second], [second, first]):
        assert latest_checkpoint(snapshots, "ledger", OCTOBER_1) == max(
            first, second, key=lambda snapshot: snapshot.id
        )


def record(
    observed_on: date,
    purpose: Literal["opening", "statement"] = "opening",
    *,
    supersedes: Snapshot | None = None,
    adopt_as_opening: bool = False,
) -> RecordSnapshot:
    """A new snapshot of 100 GEL at the current account."""
    return RecordSnapshot(
        CURRENT,
        GEL,
        observed_on,
        Decimal(100),
        purpose,
        "Statement 7",
        supersedes_id=None if supersedes is None else supersedes.id,
        reason=None if supersedes is None else "Typo",
        adopt_as_opening=adopt_as_opening,
    )


@pytest.mark.parametrize(
    "snapshots",
    [[], [statement(125, OCTOBER_1)]],
    ids=["first-snapshot", "beside-a-statement"],
)
def test_a_first_opening_demotes_nothing(snapshots: list[Snapshot]) -> None:
    assert (
        admit_snapshot(snapshots, record(SEPTEMBER_30), opened_on=None, closed_on=None)
        is None
    )


def test_a_statement_is_admitted_beside_the_opening() -> None:
    snapshots = [opening(100, SEPTEMBER_30)]

    assert (
        admit_snapshot(
            snapshots, record(OCTOBER_1, "statement"), opened_on=None, closed_on=None
        )
        is None
    )


def test_a_second_opening_is_refused_unless_it_is_adopted() -> None:
    snapshots = [opening(100, SEPTEMBER_30)]

    with pytest.raises(OpeningExists):
        admit_snapshot(
            snapshots, record(date(2026, 8, 31)), opened_on=None, closed_on=None
        )


def test_an_earlier_opening_adopted_demotes_the_current_one() -> None:
    current = opening(100, SEPTEMBER_30)

    demotion = admit_snapshot(
        [current],
        record(date(2026, 8, 31), adopt_as_opening=True),
        opened_on=None,
        closed_on=None,
    )

    assert demotion == Demotion(supersedes_id=current.id)


@pytest.mark.parametrize(
    "opening_on", [SEPTEMBER_30, OCTOBER_1], ids=["same-day", "later"]
)
def test_an_opening_adopted_on_or_after_the_current_one_is_refused(
    opening_on: date,
) -> None:
    snapshots = [opening(100, SEPTEMBER_30)]

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot(
            snapshots,
            record(opening_on, adopt_as_opening=True),
            opened_on=None,
            closed_on=None,
        )

    assert refused.value.fields == (("observed_on", NOT_BEFORE_OPENING),)


@pytest.mark.parametrize(
    "observed_on", [date(2026, 8, 31), OCTOBER_1], ids=["earlier", "later"]
)
def test_a_corrected_opening_replaces_the_current_one_on_any_day(
    observed_on: date,
) -> None:
    current = opening(100, SEPTEMBER_30)

    assert (
        admit_snapshot(
            [current],
            record(observed_on, supersedes=current),
            opened_on=None,
            closed_on=None,
        )
        is None
    )


def test_correcting_the_latest_of_a_chain_of_openings_revives_none_of_them() -> None:
    first = opening(100, SEPTEMBER_30)
    second = superseding(first, 110)

    assert (
        admit_snapshot(
            [first, second],
            record(OCTOBER_1, supersedes=second),
            opened_on=None,
            closed_on=None,
        )
        is None
    )


def test_an_opening_that_corrects_a_statement_adopts_beside_the_opening() -> None:
    current = opening(100, SEPTEMBER_30)
    checkpoint = statement(125, date(2026, 8, 31))

    demotion = admit_snapshot(
        [current, checkpoint],
        record(date(2026, 8, 31), supersedes=checkpoint, adopt_as_opening=True),
        opened_on=None,
        closed_on=None,
    )

    assert demotion == Demotion(supersedes_id=current.id)


def test_parts_held_apart_are_never_below_zero() -> None:
    snapshot = replace(
        record(OCTOBER_1, "statement"),
        blocked=Decimal(-1),
        restricted=Decimal(-2),
        in_transit=Decimal(-3),
    )

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot([], snapshot, opened_on=None, closed_on=None)

    assert refused.value.fields == (
        ("blocked", BELOW_ZERO),
        ("restricted", BELOW_ZERO),
        ("in_transit", BELOW_ZERO),
    )


def test_an_overdrafts_available_part_may_be_below_zero() -> None:
    overdraft = replace(
        record(OCTOBER_1, "statement"),
        quantity=Decimal(-50),
        available=Decimal(-60),
        blocked=Decimal(10),
    )

    assert admit_snapshot([], overdraft, opened_on=None, closed_on=None) is None


def stated(available: int | None, blocked: int | None) -> RecordSnapshot:
    """A statement of 100 GEL, with the parts given."""
    return replace(
        record(OCTOBER_1, "statement"),
        available=None if available is None else Decimal(available),
        blocked=None if blocked is None else Decimal(blocked),
    )


@pytest.mark.parametrize(
    ("available", "blocked"),
    [(80, 20), (70, None), (None, 120)],
    ids=["all-of-it", "some-of-it", "available-unstated"],
)
def test_parts_that_fit_in_the_holding_are_admitted(
    available: int | None, blocked: int | None
) -> None:
    """While the available part isn't stated, it may be an overdraft's."""
    assert (
        admit_snapshot([], stated(available, blocked), opened_on=None, closed_on=None)
        is None
    )


@pytest.mark.parametrize(
    ("available", "blocked"),
    [(90, 20), (101, None)],
    ids=["more-than-all", "one-part-too-many"],
)
def test_parts_that_add_up_to_more_than_the_holding_are_refused(
    available: int | None, blocked: int | None
) -> None:
    with pytest.raises(InvalidFields) as refused:
        admit_snapshot([], stated(available, blocked), opened_on=None, closed_on=None)

    assert refused.value.fields == (("", BREAKDOWN_MISMATCH),)


def test_a_complete_breakdown_that_falls_short_of_the_holding_is_refused() -> None:
    """Every part is stated, so none can hold the 20 units missing."""
    snapshot = replace(stated(80, 0), restricted=Decimal(0), in_transit=Decimal(0))

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot([], snapshot, opened_on=None, closed_on=None)

    assert refused.value.fields == (("", BREAKDOWN_MISMATCH),)


def test_a_complete_breakdown_that_adds_up_to_the_holding_is_admitted() -> None:
    snapshot = replace(stated(80, 15), restricted=Decimal(0), in_transit=Decimal(5))

    assert admit_snapshot([], snapshot, opened_on=None, closed_on=None) is None


def test_a_ledger_opening_that_states_units_in_transit_is_refused() -> None:
    """Units in transit are their transfer's, held by its transit holder: an
    opening at the account would count them twice, or let them be spent."""
    opening_in_transit = replace(
        record(OCTOBER_1), available=Decimal(60), in_transit=Decimal(40)
    )

    with pytest.raises(InvalidFields) as refused:
        refuse_transit_opening(opening_in_transit, tracking_mode="ledger")

    assert refused.value.fields == (("in_transit", IN_TRANSIT_AT_ACCOUNT),)


def test_a_ledger_opening_whose_breakdown_leaves_units_in_transit_is_refused() -> None:
    """60 available, nothing blocked or restricted: the 40 left out must be in
    transit, though the opening doesn't say so."""
    implied = replace(
        record(OCTOBER_1),
        available=Decimal(60),
        blocked=Decimal(0),
        restricted=Decimal(0),
    )

    with pytest.raises(InvalidFields) as refused:
        refuse_transit_opening(implied, tracking_mode="ledger")

    assert refused.value.fields == (("in_transit", IN_TRANSIT_AT_ACCOUNT),)


@pytest.mark.parametrize(
    ("purpose", "in_transit", "tracking_mode"),
    [
        ("statement", 40, "ledger"),
        ("opening", 0, "ledger"),
        ("opening", 40, "snapshot"),
    ],
    ids=["a-statement", "none-in-transit", "snapshot-mode"],
)
def test_units_in_transit_are_stated_freely_where_nothing_starts_from_them(
    purpose: Literal["opening", "statement"], in_transit: int, tracking_mode: str
) -> None:
    """A statement is reported, never a balance, and a snapshot-mode position
    takes its units in transit from its observation."""
    snapshot = replace(record(OCTOBER_1, purpose), in_transit=Decimal(in_transit))

    refuse_transit_opening(snapshot, tracking_mode=tracking_mode)


def test_a_snapshot_before_its_account_opens_is_refused() -> None:
    """The account held nothing then, as no leg there can say otherwise."""
    snapshot = record(date(2026, 9, 29), "statement")

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot([], snapshot, opened_on=OCTOBER_1, closed_on=None)

    assert refused.value.fields == (("observed_on", ACCOUNT_NOT_OPENED),)


@pytest.mark.parametrize(
    "observed_on", [SEPTEMBER_30, OCTOBER_1], ids=["the-day-before", "the-day"]
)
def test_a_snapshot_from_the_end_of_the_day_before_its_account_opens_is_admitted(
    observed_on: date,
) -> None:
    """A statement's balance at the start of its first day is dated the day before
    (docs/accounting.md#statement-checkpoints)."""
    snapshot = record(observed_on, "statement")

    assert admit_snapshot([], snapshot, opened_on=OCTOBER_1, closed_on=None) is None


def test_a_snapshot_after_its_account_closes_is_refused() -> None:
    """The account holds nothing after its closing day, so nothing is observed."""
    snapshot = record(date(2026, 10, 2), "statement")

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot([], snapshot, opened_on=None, closed_on=OCTOBER_1)

    assert refused.value.fields == (("observed_on", ACCOUNT_CLOSED),)


@pytest.mark.parametrize(
    "observed_on", [SEPTEMBER_30, OCTOBER_1], ids=["before", "the-day"]
)
def test_a_snapshot_up_to_its_accounts_closing_day_is_admitted(
    observed_on: date,
) -> None:
    snapshot = record(observed_on, "statement")

    assert admit_snapshot([], snapshot, opened_on=None, closed_on=OCTOBER_1) is None


def test_a_snapshot_already_superseded_is_not_superseded_again() -> None:
    original = statement(125, OCTOBER_1)
    corrected = superseding(original, 120)

    with pytest.raises(InvalidFields) as refused:
        admit_snapshot(
            [original, corrected],
            record(OCTOBER_1, "statement", supersedes=original),
            opened_on=None,
            closed_on=None,
        )

    assert refused.value.fields == (("supersedes_id", ALREADY_SUPERSEDED),)


def test_a_snapshot_of_another_holding_is_not_found_to_supersede() -> None:
    elsewhere = statement(125, OCTOBER_1)

    with pytest.raises(NotFound):
        admit_snapshot(
            [],
            record(OCTOBER_1, "statement", supersedes=elsewhere),
            opened_on=None,
            closed_on=None,
        )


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


def test_checkpoints_reconciled_together_match_each_reconciled_alone() -> None:
    snapshots = [*adopt_s2(), statement(125, OCTOBER_1)]
    checkpoints = [snapshots[2], snapshots[3]]
    anchor = select_anchor(snapshots, opened_on=None)

    together = reconcile_checkpoints(checkpoints, anchor, A05_MOVEMENTS)

    assert together == {
        checkpoint.id: reconcile_checkpoint(checkpoint, anchor, A05_MOVEMENTS)
        for checkpoint in checkpoints
    }


days_in_october = st.integers(0, 10).map(lambda day: OCTOBER_1 + timedelta(day))
credits_in_october = st.lists(
    st.builds(cash_in, st.integers(1, 100), days_in_october), max_size=8
)
anchors_in_october = st.none() | st.builds(
    Anchor, st.none() | days_in_october, st.integers(0, 100).map(Decimal)
)


@given(
    anchor=anchors_in_october,
    movements=credits_in_october,
    days=st.lists(days_in_october, max_size=6),
)
def test_balances_on_many_days_match_each_days_balance(
    anchor: Anchor | None, movements: list[Movement], days: list[date]
) -> None:
    assert balances_on(anchor, movements, days) == {
        day: balance_as_of(anchor, movements, day) for day in days
    }


def test_a_breakdown_missing_one_part_says_that_part_too() -> None:
    """The holding is 100: 60 available, nothing restricted or in transit, so the
    40 left are blocked."""
    stated = StatedParts(
        available=Decimal(60), restricted=Decimal(0), in_transit=Decimal(0)
    )

    assert stated.completed(Decimal(100)) == StatedParts(
        Decimal(60), Decimal(40), Decimal(0), Decimal(0)
    )


@pytest.mark.parametrize(
    "stated",
    [
        StatedParts(available=Decimal(60), in_transit=Decimal(0)),
        StatedParts(Decimal(60), Decimal(30), Decimal(10), Decimal(0)),
    ],
    ids=["two-missing", "none-missing"],
)
def test_a_breakdown_missing_more_or_less_than_one_part_stays_as_stated(
    stated: StatedParts,
) -> None:
    assert stated.completed(Decimal(100)) == stated
