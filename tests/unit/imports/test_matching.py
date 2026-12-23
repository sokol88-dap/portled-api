"""Matching a draft's items to each other and to the owner's records
(docs/import-pipeline.md#ledger-matching): which legs are joined, what each rule
finds, and what each item is offered and proposed."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from itertools import permutations
from time import process_time
from typing import Any, Literal
from uuid import UUID

import pytest

from src.imports.core.checks import DraftContext
from src.imports.core.facts import (
    CANDIDATES_PER_ITEM,
    RECEIPT_DAYS,
    Assets,
    ItemContext,
    ItemFacts,
    item_facts,
    reupload_key,
)
from src.imports.core.joining import may_join
from src.imports.core.matching import (
    Candidate,
    Committed,
    Decision,
    Outcome,
    ProposedDecision,
    Records,
    Rule,
    Target,
    TargetKind,
    match,
    searches,
)
from src.imports.core.results import DraftItem, Fragment, MergedItem, evidence_of
from src.ledger.core.commands import OperationType
from src.ledger.core.movements import Role
from src.ledger.core.records import (
    PendingTransfer,
    RecordedLeg,
    RecordedSnapshot,
    SearchedQuantity,
    SourceRef,
)


def uid(number: int) -> UUID:
    return UUID(int=number)


CURRENT, SAVINGS, BROKER = uid(1001), uid(1002), uid(1003)
ACCOUNTS = {"current": CURRENT, "savings": SAVINGS, "broker": BROKER}
GEL, USD, SHARE = uid(2001), uid(2002), uid(2003)
ASSETS = Assets(fiat={"GEL": GEL, "USD": USD}, identified={"XS0000000017": SHARE})
RECORD, OTHER_RECORD = uid(3001), uid(3002)
NOTHING = Records()

type Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Row:
    """A fragment an item cites, and the fields it cites it for."""

    ref: str
    kind: str = "rows"
    fields: tuple[str, ...] = ("amount",)
    last: int = 1
    numbered: bool = True

    def fragment(self) -> Fragment:
        return Fragment.model_validate(
            {
                "ref": self.ref,
                "kind": self.kind,
                "locator": f"{self.kind}:{self.ref}",
                "row_start": 1 if self.numbered else None,
                "row_end": self.last if self.numbered else None,
                "text": "a row",
                "ocr": False,
            }
        )


def draft(rows: Sequence[Row], **fields: object) -> DraftItem:
    return DraftItem.model_validate(
        {
            "item_no": 1,
            "kind": "operation",
            "evidence": [
                {"fields": list(row.fields), "fragment_refs": [row.ref], "excerpt": "a"}
                for row in rows
            ],
            **fields,
        }
    )


def stated(
    seq: int,
    *,
    rows: Sequence[Row] = (),
    accounts: dict[str, UUID] = ACCOUNTS,
    **fields: object,
) -> ItemFacts:
    """One draft item as matching reads it: by default an operation in lari on the
    current account, cited by a row of its own."""
    stated_fields: Json = {
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": "100.00",
        "currency": "GEL",
        **fields,
    }
    cited = list(rows) or [Row(f"r{seq}")]
    item = draft(cited, **stated_fields)
    fragments = {row.ref: row.fragment() for row in cited}
    draft_context = DraftContext(sections={}, accounts={}, mapped_refs=frozenset())
    return item_facts(
        uid(seq),
        MergedItem(seq, 1, item, evidence_of(item)),
        fragments,
        ItemContext(draft_context, accounts, ASSETS),
    )


def cash(seq: int, direction: str = "out", **fields: object) -> ItemFacts:
    kind = "cash_out" if direction == "out" else "cash_in"
    given: Json = {"type": kind, "direction": direction, **fields}
    return stated(seq, **given)


def sent(seq: int, **fields: object) -> ItemFacts:
    """The sending leg of a transfer from the current account to savings."""
    given: Json = {
        "type": "transfer",
        "direction": "out",
        "counter_account_ref": "savings",
        **fields,
    }
    return stated(seq, **given)


def received(seq: int, **fields: object) -> ItemFacts:
    given: Json = {
        "type": "transfer",
        "direction": "in",
        "account_ref": "savings",
        "counter_account_ref": "current",
        **fields,
    }
    return stated(seq, **given)


def exchanged(seq: int, direction: str, currency: str, **fields: object) -> ItemFacts:
    given: Json = {
        "type": "fx",
        "direction": direction,
        "currency": currency,
        **fields,
    }
    return stated(seq, **given)


def leg(
    operation: UUID,
    quantity: str,
    *,
    account: UUID | None = CURRENT,
    asset: UUID = GEL,
    on: str = "2026-11-10",
    role: Role | None = None,
    number: int = 1,
    of: OperationType = "transfer",
) -> RecordedLeg:
    """A leg of an operation of type ``of``: a fee leg of any other than ``fee``
    is an itemised fee."""
    amount = Decimal(quantity)
    default: Role = "cash_out" if amount < 0 else "cash_in"
    return RecordedLeg(
        operation,
        account,
        asset,
        amount,
        date.fromisoformat(on),
        role or default,
        number,
        of,
    )


def pending(
    operation: UUID,
    quantity: str = "100",
    *,
    to: UUID = SAVINGS,
    sent_on: str = "2026-11-10",
    revision: int = 1,
    sender: UUID = CURRENT,
) -> PendingTransfer:
    return PendingTransfer(
        operation,
        revision,
        sender,
        to,
        GEL,
        Decimal(quantity),
        date.fromisoformat(sent_on),
    )


def committed(
    target: UUID,
    seq: int,
    *,
    rows: Sequence[Row] = (),
    linked_as: TargetKind = TargetKind.OPERATION,
    **fields: object,
) -> Committed:
    """What an earlier import of the file committed from the item ``stated`` makes
    of the same arguments."""
    stated_fields: Json = {
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": "100.00",
        "currency": "GEL",
        **fields,
    }
    cited = list(rows) or [Row(f"r{seq}")]
    item = draft(cited, **stated_fields)
    return Committed(
        reupload_key(item.kind, item.type, item.model_dump(mode="json")),
        Target(linked_as, target),
        frozenset(row.fragment().locator for row in cited),
    )


def matched(
    *items: ItemFacts,
    records: Records = NOTHING,
    decisions: dict[int, Decision] | None = None,
) -> dict[int, Outcome]:
    by_id = {
        outcome.item_id: outcome for outcome in match(items, records, decisions or {})
    }
    return {item.seq: by_id[item.item_id] for item in items}


def proposals(outcomes: dict[int, Outcome]) -> dict[int, ProposedDecision | None]:
    return {seq: outcome.proposal for seq, outcome in outcomes.items()}


def create(with_seq: int | None = None) -> ProposedDecision:
    return ProposedDecision(
        decision="create",
        with_item_id=None if with_seq is None else uid(with_seq),
    )


def link(
    target: UUID,
    with_seq: int | None = None,
    *,
    received_on: str | None = None,
    revision: int | None = None,
) -> ProposedDecision:
    return ProposedDecision(
        decision="link",
        target_id=target,
        with_item_id=None if with_seq is None else uid(with_seq),
        received_on=None if received_on is None else date.fromisoformat(received_on),
        expected_revision=revision,
    )


def record(
    rule: Rule, target: UUID = RECORD, kind: TargetKind = TargetKind.OPERATION
) -> Candidate:
    return Candidate(rule=rule, target_kind=kind, target_id=target)


def other_leg(seq: int, difference: str | None = None) -> Candidate:
    return Candidate(rule=Rule.OTHER_LEG, item_id=uid(seq), difference=difference)


def candidates(outcomes: dict[int, Outcome]) -> dict[int, list[Candidate]]:
    return {seq: list(outcome.candidates) for seq, outcome in outcomes.items()}


# Joining two legs: a shared reference.


def test_legs_with_one_reference_are_joined_and_created_together() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7", counter_account_ref=None),
        received(2, external_id="TR-7", counter_account_ref=None),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}
    assert candidates(outcomes) == {1: [], 2: []}


def test_a_reference_on_three_legs_joins_none() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7"),
        sent(2, external_id="TR-7"),
        received(3, external_id="TR-7"),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}
    assert candidates(outcomes)[3] == [other_leg(1), other_leg(2)]


def test_legs_of_different_types_are_never_joined() -> None:
    outcomes = matched(
        sent(1, external_id="X-1"),
        exchanged(2, "in", "USD", external_id="X-1"),
    )

    assert proposals(outcomes) == {1: create(), 2: None}
    assert candidates(outcomes) == {1: [], 2: []}


@pytest.mark.parametrize(
    "shared",
    [{"external_id": "X-1"}, {"rows": [Row("x")]}],
    ids=["reference", "row"],
)
def test_an_exchange_leg_is_never_joined_to_a_transfer_leg(shared: Json) -> None:
    outcomes = matched(exchanged(1, "out", "USD", **shared), received(2, **shared))

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [], 2: []}


def test_the_legs_of_an_unmapped_document_are_still_joined() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7", accounts={}),
        received(2, external_id="TR-7", accounts={}),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


# Joining two legs: a shared single row.


@pytest.mark.parametrize(
    "shared",
    [Row("x", "rows"), Row("x", "table_row"), Row("x", "cells")],
    ids=["rows", "table-row", "cells"],
)
def test_the_legs_of_an_exchange_in_one_row_keep_their_own_amounts(
    shared: Row,
) -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", amount="100", rows=[shared]),
        exchanged(2, "in", "GEL", amount="270", rows=[shared]),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


@pytest.mark.parametrize(
    "shared",
    [
        Row("x", "text"),
        Row("x", "rows", last=2),
        Row("x", "rows", numbered=False),
        Row("x", "cells", numbered=False),
    ],
    ids=["text", "two-rows", "rows-without-numbers", "cells-without-numbers"],
)
def test_several_exchanges_in_one_fragment_are_only_candidates(shared: Row) -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared]),
        exchanged(2, "in", "GEL", rows=[shared]),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_a_row_cited_only_for_the_account_joins_no_legs() -> None:
    header = Row("h", fields=("account_ref",))

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[Row("a"), header]),
        exchanged(2, "in", "GEL", rows=[Row("b"), header]),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_a_row_that_three_legs_cite_joins_none() -> None:
    shared = Row("x")

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared]),
        exchanged(2, "in", "GEL", rows=[shared]),
        exchanged(3, "in", "GEL", rows=[shared]),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


def test_an_exchange_listed_under_each_currency_is_never_joined_by_guess() -> None:
    """Only one pairing is possible, and nothing in the document proves it."""
    outcomes = matched(
        exchanged(1, "out", "USD", amount="100"),
        exchanged(2, "in", "GEL", amount="270"),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_an_exchange_leg_without_a_date_has_no_partner_by_amount() -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", booked_on=None), exchanged(2, "in", "GEL")
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [], 2: []}


@pytest.mark.parametrize(
    "given_on, received_on, expected",
    [
        ("2026-11-10", "2026-11-13", True),
        ("2026-11-13", "2026-11-10", True),
        ("2026-11-10", "2026-11-14", False),
        ("2026-11-14", "2026-11-10", False),
    ],
    ids=["three-later", "three-earlier", "four-later", "four-earlier"],
)
def test_an_exchange_partner_is_within_three_days(
    given_on: str, received_on: str, expected: bool
) -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", booked_on=given_on),
        exchanged(2, "in", "GEL", booked_on=received_on),
    )

    assert candidates(outcomes) == {
        1: [other_leg(2)] if expected else [],
        2: [other_leg(1)] if expected else [],
    }


@pytest.mark.parametrize(
    "given, got",
    [
        ({}, {}),
        ({"counter_account_ref": "savings"}, {}),
        ({}, {"counter_account_ref": "current"}),
        ({"counter_account_ref": "savings"}, {"counter_account_ref": "current"}),
    ],
    ids=["neither", "the-given-names", "the-received-names", "each-other"],
)
def test_exchange_legs_that_name_no_third_account_are_candidates(
    given: Json, got: Json
) -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", **given),
        exchanged(2, "in", "GEL", account_ref="savings", **got),
    )

    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_exchange_legs_in_one_currency_are_not_joined() -> None:
    outcomes = matched(
        exchanged(1, "out", "GEL", external_id="X-1"),
        exchanged(2, "in", "GEL", external_id="X-1"),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


@pytest.mark.parametrize(
    "first, second", [("out", "in"), ("in", "out")], ids=["out-leg", "in-leg"]
)
def test_a_leg_of_a_row_that_three_legs_cite_is_joined_by_no_other_row(
    first: str, second: str
) -> None:
    crowded, own = Row("x"), Row("y")

    outcomes = matched(
        exchanged(1, first, "USD", rows=[crowded, own]),
        exchanged(2, second, "GEL", rows=[crowded]),
        exchanged(3, second, "GEL", rows=[crowded]),
        exchanged(4, second, "GEL", rows=[own]),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None, 4: None}


@pytest.mark.parametrize(
    "first, second", [("out", "in"), ("in", "out")], ids=["two-outs", "two-ins"]
)
def test_a_leg_that_shares_rows_with_two_legs_is_joined_to_neither(
    first: str, second: str
) -> None:
    one, other = Row("x"), Row("y")

    outcomes = matched(
        exchanged(1, first, "USD", rows=[one]),
        exchanged(2, second, "GEL", rows=[one, other]),
        exchanged(3, first, "USD", rows=[other]),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


def test_a_row_that_only_one_leg_cites_does_not_stand_in_the_way() -> None:
    shared = Row("x")

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared, Row("y")]),
        exchanged(2, "in", "GEL", rows=[shared]),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


def test_legs_with_references_of_their_own_are_joined_by_their_row() -> None:
    shared = Row("x")

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared], external_id="A-1"),
        exchanged(2, "in", "GEL", rows=[shared], external_id="B-2"),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


def test_a_table_row_is_one_row_without_its_number() -> None:
    shared = Row("x", "table_row", numbered=False)

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared]),
        exchanged(2, "in", "GEL", rows=[shared]),
    )

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


def test_the_row_that_two_legs_cite_for_their_units_joins_them() -> None:
    units: Json = {
        "amount": None,
        "currency": None,
        "asset_hint": "XS0000000017",
        "quantity": "2",
        "counter_account_ref": None,
        "rows": [Row("x", fields=("quantity",))],
    }

    outcomes = matched(sent(1, **units), received(2, **units))

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


def test_a_row_never_joins_a_receipt_dated_before_its_sending() -> None:
    shared = Row("x")

    outcomes = matched(
        sent(1, rows=[shared]),
        received(2, rows=[shared], booked_on="2026-11-09"),
    )

    assert proposals(outcomes) == {1: None, 2: None}


@pytest.mark.parametrize(
    "legs",
    [
        (
            exchanged(1, "out", "GEL", external_id="X-1", rows=[Row("x")]),
            exchanged(2, "in", "GEL", external_id="X-1"),
            exchanged(3, "in", "USD", rows=[Row("x")]),
        ),
        (
            exchanged(1, "out", "USD", rows=[Row("x")]),
            exchanged(2, "in", "GEL", external_id="X-1", rows=[Row("x")]),
            exchanged(3, "out", "GEL", external_id="X-1"),
        ),
    ],
    ids=["out-leg", "in-leg"],
)
def test_a_leg_whose_reference_an_opposite_leg_has_is_joined_by_no_row(
    legs: tuple[ItemFacts, ...],
) -> None:
    outcomes = matched(*legs)

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


@pytest.mark.parametrize(
    "outgoing, incoming",
    [
        ({"account_ref": None}, {}),
        ({"amount": None}, {"amount": None}),
        ({"booked_on": None}, {}),
        ({}, {"booked_on": None}),
        ({}, {"currency": "USD"}),
        ({"type": "fx", "currency": None}, {"type": "fx"}),
        ({"type": "fx"}, {"type": "fx", "currency": None}),
    ],
    ids=["account", "amount", "sent-on", "received-on", "asset", "given", "received"],
)
def test_a_reference_joins_no_leg_that_does_not_state_enough(
    outgoing: Json, incoming: Json
) -> None:
    outcomes = matched(
        sent(1, external_id="TR-7", **outgoing),
        received(2, external_id="TR-7", **incoming),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_an_unjoined_leg_without_a_currency_hides_no_other_partner() -> None:
    outcomes = matched(
        stated(1, type="fx", direction="out", currency=None, external_id="X-1"),
        exchanged(2, "in", "GEL", external_id="X-1"),
        exchanged(3, "out", "USD"),
    )

    assert candidates(outcomes)[2] == [other_leg(1), other_leg(3)]


def test_an_unjoined_leg_without_an_amount_hides_no_other_partner() -> None:
    shared = Row("x")

    outcomes = matched(
        sent(1, amount=None, external_id="TR-7"),
        received(2, amount=None, external_id="TR-7", rows=[shared]),
        sent(3, rows=[shared]),
    )

    assert candidates(outcomes)[2] == [other_leg(1), other_leg(3)]


def test_joined_legs_that_cannot_be_posted_are_only_candidates() -> None:
    shared = Row("x")

    outcomes = matched(
        exchanged(1, "out", "USD", rows=[shared]),
        exchanged(2, "in", "GEL", rows=[shared], booked_on=None),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


# A receipt the document calls `cash_in`: never joined, and no second movement.


def sending(**fields: object) -> ItemFacts:
    """300 sent from current, to savings by default."""
    given: Json = {"amount": "300", **fields}
    return sent(1, **given)


def paid_in(**fields: object) -> ItemFacts:
    """300 paid into savings."""
    given: Json = {"account_ref": "savings", "amount": "300", **fields}
    return cash(2, "in", **given)


UNNAMED: Json = {"counter_account_ref": None}
BOTH_NAMED: Json = {"counter_account_ref": "current"}


@pytest.mark.parametrize(
    "rows",
    [
        (sending(), paid_in()),
        (sending(**UNNAMED), paid_in(counter_account_ref="current")),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(external_id="TR-1"),
        ),
        (
            sending(rows=[Row("x")], **UNNAMED),
            paid_in(rows=[Row("x")]),
        ),
        (sending(accounts={}), paid_in(accounts={})),
        (sending(), paid_in(booked_on="2026-11-20")),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(external_id="TR-1", booked_on="2026-11-20"),
        ),
    ],
    ids=[
        "the-sending-names-it",
        "the-receipt-names-it",
        "one-reference",
        "one-row",
        "unmapped",
        "tenth-day",
        "tenth-day-by-reference",
    ],
)
def test_a_cash_in_that_may_be_a_transfers_receipt_keeps_both_from_being_created(
    rows: tuple[ItemFacts, ItemFacts],
) -> None:
    outcomes = matched(*rows)

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


@pytest.mark.parametrize(
    "rows",
    [
        (sending(**UNNAMED), paid_in()),
        (sending(), paid_in(currency="USD")),
        (sending(), paid_in(account_ref="current")),
        (sending(), paid_in(booked_on="2026-11-09")),
        (sending(), paid_in(booked_on="2026-11-21")),
        (sending(counter_account_ref="broker"), paid_in()),
        (sending(), paid_in(counter_account_ref="broker")),
        (sending(), paid_in(amount="301", **BOTH_NAMED)),
        (sending(), paid_in(amount="298")),
        (sending(**UNNAMED), paid_in(amount="298", **BOTH_NAMED)),
        (sending(rows=[Row("x")]), paid_in(rows=[Row("x")], amount="301")),
        (sending(external_id="TR-1"), paid_in(external_id="TR-1", amount="301")),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(external_id="TR-1", booked_on="2026-11-21"),
        ),
        (
            sending(external_id="TR-1", counter_account_ref="broker"),
            paid_in(external_id="TR-1"),
        ),
        (
            sending(external_id="TR-1"),
            paid_in(external_id="TR-1", counter_account_ref="broker"),
        ),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(external_id="TR-1", currency="USD"),
        ),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(external_id="TR-1", booked_on="2026-11-09"),
        ),
    ],
    ids=[
        "nothing-ties-them",
        "another-asset",
        "one-account",
        "before-the-sending",
        "eleventh-day",
        "the-sending-names-a-third",
        "the-receipt-names-a-third",
        "more-received",
        "less-and-only-the-sending-names",
        "less-and-only-the-receipt-names",
        "more-in-one-row",
        "more-with-one-reference",
        "too-late-with-one-reference",
        "a-third-named-with-one-reference",
        "a-third-named-by-the-receipt-with-one-reference",
        "another-asset-with-one-reference",
        "before-the-sending-with-one-reference",
    ],
)
def test_a_cash_in_that_cannot_be_the_receipt_is_left_alone(
    rows: tuple[ItemFacts, ItemFacts],
) -> None:
    outcomes = matched(*rows)

    assert proposals(outcomes)[2] == create()
    assert candidates(outcomes) == {1: [], 2: []}


@pytest.mark.parametrize(
    "rows",
    [
        (sending(), paid_in(amount="298", **BOTH_NAMED)),
        (
            sending(external_id="TR-1", **UNNAMED),
            paid_in(amount="298", external_id="TR-1"),
        ),
        (
            sending(rows=[Row("x")], **UNNAMED),
            paid_in(amount="298", rows=[Row("x")]),
        ),
    ],
    ids=["naming-each-other", "one-reference", "one-row"],
)
def test_a_smaller_cash_in_tied_to_a_transfer_shows_what_was_taken(
    rows: tuple[ItemFacts, ItemFacts],
) -> None:
    outcomes = matched(*rows)

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        1: [other_leg(2, "2")],
        2: [other_leg(1, "2")],
    }


@pytest.mark.parametrize(
    "rows",
    [
        (sending(external_id="TR-1", amount=None), paid_in(external_id="TR-1")),
        (sending(external_id="TR-1"), paid_in(external_id="TR-1", amount=None)),
    ],
    ids=["nothing-sent", "nothing-received"],
)
def test_a_reference_ties_no_cash_in_to_a_row_without_an_amount(
    rows: tuple[ItemFacts, ItemFacts],
) -> None:
    outcomes = matched(*rows)

    assert candidates(outcomes) == {1: [], 2: []}


def test_an_unlinked_cash_in_is_offered_beside_the_records() -> None:
    records = Records(legs=(leg(RECORD, "-300"),))

    outcomes = matched(sending(), paid_in(), records=records)

    assert candidates(outcomes)[1] == [record(Rule.SAME_AMOUNT), other_leg(2)]


def test_a_cash_in_beside_a_joined_transfer_is_left_alone() -> None:
    outcomes = matched(sending(), received(3, amount="300"), paid_in())

    assert proposals(outcomes) == {1: create(3), 3: create(1), 2: create()}
    assert candidates(outcomes) == {1: [], 3: [], 2: []}


def test_a_transfer_linked_by_its_id_stays_linked_beside_a_cash_in() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-300", role="transfer_out"),
            leg(RECORD, "300", account=SAVINGS, role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(sending(external_id="T-1"), paid_in(), records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: None}


def test_a_linked_cash_in_still_keeps_the_transfer_from_being_created() -> None:
    """The statement's transfer was recorded as a payment in: posting it too would
    count it twice. The row is offered the cash_in, as nothing else explains it."""
    records = Records(
        legs=(leg(OTHER_RECORD, "300", account=SAVINGS),),
        sources=(SourceRef(OTHER_RECORD, SAVINGS, "T-1"),),
    )

    outcomes = matched(sending(), paid_in(external_id="T-1"), records=records)

    assert proposals(outcomes) == {1: None, 2: link(OTHER_RECORD)}
    assert candidates(outcomes)[1] == [other_leg(2)]


def test_a_linked_cash_in_is_not_offered_beside_a_record_that_explains_the_row() -> (
    None
):
    records = Records(
        legs=(leg(RECORD, "-300", role="transfer_out"),),
        pending=(pending(RECORD, "300"),),
    )

    outcomes = matched(sending(), paid_in(), records=records)

    assert proposals(outcomes) == {
        1: None,
        2: link(RECORD, received_on="2026-11-10", revision=1),
    }
    assert candidates(outcomes)[1] == [record(Rule.SAME_AMOUNT)]


def test_a_cash_in_that_nothing_allows_does_not_hide_a_tied_one() -> None:
    """More cash_ins share the reference than an item is offered, all nearer, and
    in the sending account."""
    reference: Json = {"external_id": "TR-1", "amount": "300"}
    others = [cash(seq, "in", **reference) for seq in range(3, 4 + CANDIDATES_PER_ITEM)]

    outcomes = matched(
        sending(external_id="TR-1", **UNNAMED),
        paid_in(external_id="TR-1", booked_on="2026-11-15"),
        *others,
    )

    assert candidates(outcomes)[1] == [other_leg(2)]
    assert proposals(outcomes)[2] is None


# Joining two legs: transfers that name each other.


@pytest.mark.parametrize("day", ["2026-11-10", "2026-11-20"], ids=["same", "tenth"])
def test_transfers_that_name_each_other_are_joined(day: str) -> None:
    outcomes = matched(sent(1), received(2, booked_on=day))

    assert proposals(outcomes) == {1: create(2), 2: create(1)}


@pytest.mark.parametrize(
    "day", ["2026-11-09", "2026-11-21"], ids=["before-sending", "eleventh"]
)
def test_a_receipt_outside_the_window_joins_nothing(day: str) -> None:
    outcomes = matched(sent(1), received(2, booked_on=day))

    assert proposals(outcomes) == {1: create(), 2: None}
    assert candidates(outcomes) == {1: [], 2: []}


@pytest.mark.parametrize("received_on", ["2026-11-12", "2026-11-30"])
def test_names_alone_never_join_a_late_receipt_that_shares_a_crowded_row(
    received_on: str,
) -> None:
    """The row's third leg is joined by its reference, which leaves the two others
    only each other, too far apart to be joined by their names."""
    shared = Row("x")
    other = {"amount": "500", "booked_on": "2026-12-30", "external_id": "TR-7"}

    outcomes = matched(
        sent(1, booked_on="2026-11-01", rows=[shared]),
        received(2, booked_on=received_on, rows=[shared]),
        sent(3, rows=[shared], **other),
        received(4, **other),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: create(4), 4: create(3)}


def test_a_shared_reference_never_joins_a_receipt_dated_before_its_sending() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7"),
        received(2, external_id="TR-7", booked_on="2026-11-09"),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_transfer_legs_in_one_account_are_not_joined() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7"),
        received(2, external_id="TR-7", account_ref="current"),
    )

    assert proposals(outcomes) == {1: None, 2: None}


def test_exchange_legs_are_never_joined_by_the_accounts_they_name() -> None:
    outcomes = matched(
        exchanged(1, "out", "USD", counter_account_ref="savings"),
        exchanged(2, "in", "GEL", account_ref="savings", counter_account_ref="current"),
    )

    assert proposals(outcomes) == {1: None, 2: None}


@pytest.mark.parametrize(
    "legs",
    [
        (sent(1), received(2, counter_account_ref=None)),
        (sent(1, counter_account_ref=None), received(2)),
    ],
    ids=["only-the-sending", "only-the-receipt"],
)
def test_one_leg_naming_the_other_joins_nothing(
    legs: tuple[ItemFacts, ...],
) -> None:
    outcomes = matched(*legs)

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


@pytest.mark.parametrize(
    "legs",
    [
        (
            sent(1, counter_account_ref=None),
            received(2, account_ref="current", counter_account_ref=None),
        ),
        (exchanged(1, "out", "GEL"), exchanged(2, "in", "GEL")),
        (
            exchanged(1, "out", "USD", counter_account_ref="broker"),
            exchanged(2, "in", "GEL"),
        ),
        (
            exchanged(1, "out", "USD"),
            exchanged(2, "in", "GEL", counter_account_ref="broker"),
        ),
        (
            sent(1, counter_account_ref="current"),
            received(2, account_ref="current", counter_account_ref=None),
        ),
        (
            exchanged(1, "out", "USD", counter_account_ref="savings"),
            exchanged(
                2, "in", "GEL", account_ref="savings", counter_account_ref="broker"
            ),
        ),
    ],
    ids=[
        "one-account",
        "one-currency",
        "the-given-names",
        "the-received-names",
        "a-leg-that-names-itself",
        "naming-a-third-account",
    ],
)
def test_legs_that_cannot_be_one_operation_are_not_candidates(
    legs: tuple[ItemFacts, ...],
) -> None:
    outcomes = matched(*legs)

    assert candidates(outcomes) == {1: [], 2: []}


def test_amounts_in_two_currencies_have_no_difference() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7"),
        received(2, external_id="TR-7", amount="37", currency="USD"),
    )

    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_legs_that_name_no_account_are_only_candidates() -> None:
    outcomes = matched(
        sent(1, counter_account_ref=None),
        received(2, counter_account_ref=None),
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_legs_that_name_other_accounts_are_not_each_others_candidates() -> None:
    outcomes = matched(sent(1, counter_account_ref="broker"), received(2))

    assert proposals(outcomes) == {1: create(), 2: None}
    assert candidates(outcomes) == {1: [], 2: []}


def test_weekly_equal_transfers_are_not_paired() -> None:
    outcomes = matched(
        sent(1, booked_on="2026-11-02"),
        sent(2, booked_on="2026-11-09"),
        received(3, booked_on="2026-11-03"),
        received(4, booked_on="2026-11-10"),
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None, 4: None}
    assert candidates(outcomes)[1] == [other_leg(3), other_leg(4)]


def test_a_second_equal_leg_makes_a_named_pair_ambiguous() -> None:
    outcomes = matched(sent(1), received(2), received(3, counter_account_ref=None))

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


@pytest.mark.parametrize(
    "evidence",
    [{}, {"external_id": "TR-7"}],
    ids=["naming-each-other", "one-reference"],
)
def test_a_fee_taken_on_the_way_never_posts_as_two_transfers(evidence: Json) -> None:
    outcomes = matched(sent(1, **evidence), received(2, amount="98.00", **evidence))

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        1: [other_leg(2, "2.00")],
        2: [other_leg(1, "2.00")],
    }


def test_a_smaller_receipt_that_names_nothing_is_no_candidate() -> None:
    outcomes = matched(sent(1), received(2, amount="98", counter_account_ref=None))

    assert candidates(outcomes) == {1: [], 2: []}


def test_two_legs_in_one_account_with_one_reference_link_one_operation() -> None:
    legs = [
        exchanged(1, "out", "USD", external_id="X-9", amount="100"),
        exchanged(2, "in", "GEL", external_id="X-9", amount="270"),
    ]
    records = Records(
        legs=(
            leg(RECORD, "-100", asset=USD, role="fx_debit"),
            leg(RECORD, "270", role="fx_credit"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "X-9"),),
    )

    outcomes = matched(*legs, records=records)

    assert proposals(outcomes) == {1: link(RECORD, 2), 2: link(RECORD, 1)}


# A leg that stays alone, and items posted on their own.


def test_a_lone_exchange_leg_is_never_proposed() -> None:
    records = Records(
        legs=(leg(RECORD, "-100", asset=USD, role="fx_debit"),),
        sources=(SourceRef(RECORD, CURRENT, "X-9"),),
    )

    unrecorded = matched(exchanged(1, "out", "USD"))
    recorded = matched(exchanged(1, "out", "USD", external_id="X-9"), records=records)

    assert proposals(unrecorded) == {1: None}
    assert proposals(recorded) == {1: None}
    assert candidates(recorded) == {1: [record(Rule.EXTERNAL_ID)]}


def test_a_leg_that_may_have_another_links_nothing_alone() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(
        sent(1, external_id="T-1", counter_account_ref=None),
        received(2, counter_account_ref=None),
        records=records,
    )

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_lone_sending_to_another_own_account_is_a_pending_transfer() -> None:
    assert proposals(matched(sent(1))) == {1: create()}


@pytest.mark.parametrize(
    "item",
    [
        sent(1, counter_account_ref=None),
        sent(1, counter_account_ref="elsewhere"),
        sent(1, counter_account_ref="current"),
        sent(1, accounts={"savings": SAVINGS}),
        received(1),
    ],
    ids=[
        "no-counter",
        "unmapped-counter",
        "own-account",
        "unmapped-sender",
        "incoming",
    ],
)
def test_other_lone_transfer_legs_are_not_created(item: ItemFacts) -> None:
    assert proposals(matched(item)) == {1: None}


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "cash_out", "direction": "out"},
        {"type": "restrict"},
        {"type": "interest", "direction": "in"},
        {"kind": "balance_snapshot"},
        {
            "kind": "contract_terms",
            "amount": None,
            "currency": None,
            "terms": {
                "effective_on": "2026-11-10",
                "rate": "4",
                "rate_unit": "percent_per_year",
            },
        },
        {
            "type": "buy",
            "direction": "out",
            "asset_hint": "XS0000000017",
            "quantity": "2",
        },
        {"type": "cash_out", "direction": "out", "currency": "EUR"},
        {"kind": "balance_snapshot", "amount": "0"},
        {"kind": "balance_snapshot", "amount": "-5"},
    ],
    ids=[
        "cash",
        "restrict",
        "interest",
        "balance",
        "terms",
        "buy",
        "a-currency-not-yet-held",
        "a-balance-of-nothing",
        "a-balance-below-zero",
    ],
)
def test_an_item_with_no_candidate_that_states_its_facts_is_created(
    fields: Json,
) -> None:
    assert proposals(matched(stated(1, **fields))) == {1: create()}


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "cash_out", "direction": None},
        {"type": "cash_out", "direction": "out", "booked_on": None},
        {"type": "cash_out", "direction": "out", "booked_on": "2026-02-30"},
        {"type": "cash_out", "direction": "out", "amount": None},
        {"type": "cash_out", "direction": "out", "amount": "0"},
        {"type": "cash_out", "direction": "out", "currency": None},
        {"type": None, "direction": "out"},
        {"kind": "unclassified", "direction": "out"},
        {"type": "buy", "direction": "out"},
        {
            "type": "buy",
            "direction": "out",
            "asset_hint": "XS0000000017",
            "quantity": "0",
        },
        {"type": "buy", "direction": "out", "asset_hint": "XYZ", "quantity": "2"},
        {
            "type": "buy",
            "direction": None,
            "asset_hint": "XS0000000017",
            "quantity": "2",
        },
        {
            "type": "buy",
            "direction": "out",
            "currency": None,
            "asset_hint": "XS0000000017",
            "quantity": "2",
        },
        {
            "type": "sell",
            "direction": "in",
            "asset_hint": "XS0000000017",
            "quantity": "-2",
        },
        {
            "type": "cash_in",
            "direction": "in",
            "currency": None,
            "asset_hint": "xs0000000017",
            "quantity": "2",
        },
        {"kind": "contract_terms", "terms": {"effective_on": "2026-11-10"}},
        {
            "kind": "contract_terms",
            "terms": {
                "effective_on": "2026-11-10",
                "rate_unit": "percent_per_year",
            },
        },
        {"kind": "unclassified", "type": "cash_out", "direction": "out"},
        {
            "kind": "contract_terms",
            "terms": {"effective_on": "2026-11-10", "rate": "4"},
        },
        {
            "kind": "contract_terms",
            "terms": {
                "effective_on": "2026-02-30",
                "rate": "4",
                "rate_unit": "percent_per_year",
            },
        },
    ],
    ids=[
        "no-direction",
        "no-date",
        "no-calendar-date",
        "no-amount",
        "zero",
        "no-currency",
        "no-type",
        "unclassified",
        "buy-without-units",
        "buy-of-no-units",
        "buy-of-an-unknown-security",
        "buy-without-a-direction",
        "buy-without-money",
        "sell-of-units-below-zero",
        "unknown-security",
        "terms-without-a-rate",
        "terms-with-only-a-rate-unit",
        "unclassified-with-a-type",
        "terms-without-a-rate-unit",
        "terms-of-no-calendar-date",
    ],
)
def test_an_item_that_cannot_be_posted_has_no_proposal(fields: Json) -> None:
    assert proposals(matched(stated(1, **fields))) == {1: None}


def part(component: str, amount: str) -> Json:
    return {"component": component, "amount": amount, "currency": "GEL"}


@pytest.mark.parametrize(
    "item",
    [
        sent(1, amount="502", components=[part("fee", "2")]),
        stated(
            1,
            type="buy",
            direction="out",
            amount="1005",
            asset_hint="XS0000000017",
            quantity="2",
            components=[part("fee", "5")],
        ),
        cash(1, amount="102", components=[part("fee", "2")]),
        cash(1, "in", type="interest", components=[part("gross", "120")]),
    ],
    ids=["transfer", "buy", "payment", "income-that-is-not-its-net"],
)
def test_an_operation_whose_components_may_be_in_its_amount_is_not_created(
    item: ItemFacts,
) -> None:
    assert proposals(matched(item)) == {1: None}


def test_a_pair_whose_amount_may_hold_a_fee_is_not_created() -> None:
    fee = {"amount": "502", "components": [part("fee", "2")]}

    outcomes = matched(sent(1, **fee), received(2, amount="502"))

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


@pytest.mark.parametrize("type_", ["interest", "dividend"])
def test_income_stated_as_its_net_is_created(type_: str) -> None:
    components = [part("gross", "120"), part("withholding", "20")]

    outcomes = matched(cash(1, "in", type=type_, components=components))

    assert proposals(outcomes) == {1: create()}


def test_a_security_is_the_asset_with_exactly_that_identifier() -> None:
    units = {"currency": None, "amount": None, "quantity": "2"}
    records = Records(legs=(leg(RECORD, "2", asset=SHARE),))

    outcomes = matched(
        cash(1, "in", asset_hint="XS0000000017", **units),
        cash(2, "in", asset_hint="xs0000000017", **units),
        records=records,
    )

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)], 2: []}


def test_an_amount_written_negative_is_its_magnitude() -> None:
    records = Records(legs=(leg(RECORD, "-100"),))

    outcomes = matched(cash(1, amount="-100"), records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_an_entry_without_a_booking_date_is_dated_by_its_value_date() -> None:
    records = Records(legs=(leg(RECORD, "-100"),))

    outcomes = matched(cash(1, booked_on=None, value_on="2026-11-10"), records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


@pytest.mark.parametrize(
    "recorded_on, expected",
    [("2026-11-10", True), ("2026-11-02", False)],
    ids=["booked", "value"],
)
def test_the_booking_date_wins_over_the_value_date(
    recorded_on: str, expected: bool
) -> None:
    records = Records(legs=(leg(RECORD, "-100", on=recorded_on),))

    outcomes = matched(cash(1, value_on="2026-11-02"), records=records)

    assert bool(candidates(outcomes)[1]) is expected


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "transfer", "direction": "out", "currency": "GEL"},
        {"kind": "balance_snapshot", "currency": "GEL"},
    ],
    ids=["transfer", "balance"],
)
def test_units_that_state_their_value_are_compared_as_units(fields: Json) -> None:
    records = Records(
        legs=(leg(RECORD, "-2", asset=SHARE),),
        snapshots=(
            RecordedSnapshot(
                OTHER_RECORD, CURRENT, SHARE, Decimal(2), date(2026, 11, 10)
            ),
        ),
    )
    stated_units = stated(1, asset_hint="XS0000000017", quantity="2", **fields)

    outcomes = matched(stated_units, records=records)

    assert [found.target_id for found in outcomes[1].candidates] == [
        OTHER_RECORD if "kind" in fields else RECORD
    ]


@pytest.mark.parametrize(
    "type_, role, direction, quantity",
    [
        ("fx", "fx_debit", "out", "-2"),
        ("restrict", "restrict", None, "2"),
        ("release", "release", None, "2"),
    ],
    ids=["fx", "restrict", "release"],
)
def test_units_of_an_exchange_or_a_restriction_are_compared_as_units(
    type_: str, role: Role, direction: str | None, quantity: str
) -> None:
    records = Records(legs=(leg(RECORD, quantity, asset=SHARE, role=role),))
    item = stated(
        1,
        type=type_,
        direction=direction,
        asset_hint="XS0000000017",
        quantity="2",
    )

    outcomes = matched(item, records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_a_security_named_without_a_quantity_leaves_the_item_money() -> None:
    records = Records(legs=(leg(RECORD, "-100"),))
    item = stated(1, type="transfer", direction="out", asset_hint="XS0000000017")

    outcomes = matched(item, records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_an_operation_without_a_direction_is_compared_with_no_record() -> None:
    records = Records(legs=(leg(RECORD, "-100"), leg(OTHER_RECORD, "100")))

    item = stated(1, type="cash_out", direction=None)

    outcomes = matched(item, records=records)

    assert candidates(outcomes) == {1: []}


@pytest.mark.parametrize(
    "type_, direction, expected",
    [("buy", "out", RECORD), ("sell", "in", OTHER_RECORD)],
    ids=["buy", "sell"],
)
def test_a_trade_stated_by_its_units_moves_them_against_the_money(
    type_: str, direction: str, expected: UUID
) -> None:
    records = Records(
        legs=(
            leg(RECORD, "2", asset=SHARE, role="purchase"),
            leg(OTHER_RECORD, "-2", asset=SHARE, role="sale"),
        )
    )
    units = stated(
        1,
        type=type_,
        direction=direction,
        amount=None,
        currency=None,
        asset_hint="XS0000000017",
        quantity="2",
    )

    outcomes = matched(units, records=records)

    assert [found.target_id for found in outcomes[1].candidates] == [expected]


def through_transit(*, received: bool) -> tuple[RecordedLeg, ...]:
    """A transfer of 100 from current to savings that went through transit, so it
    has legs with no account."""
    sent = (
        leg(RECORD, "-100", role="transfer_out"),
        leg(RECORD, "100", account=None, role="transit_in"),
    )
    if not received:
        return sent
    return (
        *sent,
        leg(RECORD, "-100", account=None, on="2026-11-12", role="transit_out"),
        leg(RECORD, "100", account=SAVINGS, on="2026-11-12", role="transfer_in"),
    )


@pytest.mark.parametrize(
    "mapped, received",
    [("current", False), ("current", True), ("savings", True)],
    ids=["pending-unmapped-receiver", "unmapped-receiver", "unmapped-sender"],
)
@pytest.mark.parametrize("found_by", ["external_id", "reupload"])
def test_an_unmapped_leg_fits_no_leg_in_transit(
    mapped: str, received: bool, found_by: str
) -> None:
    accounts = {mapped: ACCOUNTS[mapped]}
    both: Json = {
        "external_id": "TR-7",
        "booked_on": "2026-11-12",
        "accounts": accounts,
    }
    legs = [
        stated(
            1,
            type="transfer",
            direction="out",
            counter_account_ref="savings",
            **both,
        ),
        stated(
            2,
            type="transfer",
            direction="in",
            account_ref="savings",
            counter_account_ref="current",
            **both,
        ),
    ]
    direction = "out" if mapped == "current" else "in"
    records = Records(
        legs=through_transit(received=received),
        sources=(SourceRef(RECORD, ACCOUNTS[mapped], "TR-7"),),
    )
    if found_by == "reupload":
        item = committed(
            RECORD,
            1 if direction == "out" else 2,
            type="transfer",
            direction=direction,
            external_id="TR-7",
            booked_on="2026-11-12",
            counter_account_ref="savings" if direction == "out" else "current",
            account_ref=mapped,
        )
        records = Records(legs=records.legs, committed=(item,))

    outcomes = matched(*legs, records=records)

    mapped_seq, unmapped_seq = (1, 2) if direction == "out" else (2, 1)
    rule = Rule.EXTERNAL_ID if found_by == "external_id" else Rule.REUPLOAD
    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        mapped_seq: [record(rule), other_leg(unmapped_seq)],
        unmapped_seq: [other_leg(mapped_seq)],
    }


def test_amounts_of_no_known_currency_have_no_difference() -> None:
    outcomes = matched(
        sent(1, external_id="TR-7", currency=None),
        received(2, external_id="TR-7", currency=None, amount="37"),
    )

    assert candidates(outcomes) == {1: [other_leg(2)], 2: [other_leg(1)]}


def test_an_unmapped_entry_is_offered_no_units_in_transit() -> None:
    """A transit leg has no account either."""
    records = Records(
        legs=(leg(RECORD, "-100", account=None),),
        committed=(committed(RECORD, 1, type="cash_out", direction="out"),),
    )

    outcomes = matched(cash(1, accounts={}), records=records)

    assert candidates(outcomes) == {1: []}


@pytest.mark.parametrize(
    "item",
    [
        stated(1, kind="balance_snapshot", external_id="T-1"),
        stated(
            1,
            kind="contract_terms",
            direction="out",
            terms={"effective_on": "2026-11-10"},
        ),
    ],
    ids=["balance-with-an-id", "terms"],
)
def test_a_balance_or_terms_are_offered_no_movement(item: ItemFacts) -> None:
    records = Records(
        legs=(leg(RECORD, "-100"), leg(RECORD, "100")),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(item, records=records)

    assert candidates(outcomes) == {1: []}


# Rule 1: an exact re-upload.


def test_an_item_links_to_what_the_same_file_committed() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        committed=(committed(RECORD, 1, type="cash_out", direction="out"),),
    )

    outcomes = matched(cash(1), records=records)

    assert proposals(outcomes) == {1: link(RECORD)}
    assert candidates(outcomes) == {1: [record(Rule.REUPLOAD)]}


@pytest.mark.parametrize(
    "records",
    [
        Records(
            legs=(leg(RECORD, "-90"),),
            committed=(
                committed(RECORD, 1, type="cash_out", direction="out", amount="90"),
            ),
        ),
        Records(
            legs=(leg(RECORD, "-100", account=SAVINGS),),
            committed=(committed(RECORD, 1, type="cash_out", direction="out"),),
        ),
        Records(committed=(committed(RECORD, 1, type="cash_out", direction="out"),)),
    ],
    ids=["other-facts", "other-account", "voided"],
)
def test_a_re_upload_offers_only_the_record_of_the_same_fact(
    records: Records,
) -> None:
    outcomes = matched(cash(1), records=records)

    assert proposals(outcomes) == {1: create()}
    assert candidates(outcomes) == {1: []}


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "unclassified"},
        {"type": "cash_out"},
        {"booked_on": "2026-11-11"},
        {"value_on": "2026-11-11"},
        {"document_date": "2026-11-11"},
        {"amount": "99"},
        {"currency": "USD"},
        {"asset_hint": "XS0000000017"},
        {"quantity": "1"},
        {"price": "1"},
        {"direction": "in"},
        {"balance_role": "closing"},
        {"external_id": "T-1"},
        {"components": [{"component": "fee", "amount": "1", "currency": "GEL"}]},
        {"terms": {"rate": "4"}},
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_re_upload_matches_only_the_same_facts(change: Json) -> None:
    """The record holds another amount, as the owner corrected it, so no other
    rule finds it."""
    fee: Json = {"type": "fee", "direction": "out"}
    records = Records(
        legs=(leg(RECORD, "-90"),),
        committed=(committed(RECORD, 1, **{**fee, **change}),),
    )

    outcomes = matched(stated(1, **fee), records=records)

    assert candidates(outcomes) == {1: []}


def test_a_re_upload_compares_numbers_as_numbers() -> None:
    records = Records(
        legs=(leg(RECORD, "-90"),),
        committed=(
            committed(RECORD, 1, type="cash_out", direction="out", amount="100"),
        ),
    )

    outcomes = matched(cash(1, amount="100.00"), records=records)

    assert proposals(outcomes) == {1: link(RECORD)}


def test_the_same_facts_at_two_accounts_need_no_rows_to_tell_them_apart() -> None:
    payment: Json = {"type": "cash_out", "direction": "out"}
    records = Records(
        legs=(leg(RECORD, "-100"), leg(OTHER_RECORD, "-100", account=SAVINGS)),
        committed=(
            committed(RECORD, 8, **payment),
            committed(OTHER_RECORD, 9, account_ref="savings", **payment),
        ),
    )

    outcomes = matched(cash(1), cash(2, account_ref="savings"), records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: link(OTHER_RECORD)}


def test_the_rows_of_an_item_are_all_its_fragments() -> None:
    """Both rows cite one heading, so only their own rows tell them apart."""
    heading = Row("h", fields=("account_ref",))
    records = Records(
        legs=(leg(RECORD, "-100"),),
        committed=(
            committed(
                RECORD,
                9,
                rows=[Row("r2"), heading],
                type="cash_out",
                direction="out",
            ),
        ),
    )

    outcomes = matched(
        cash(1, rows=[Row("r1"), heading]),
        cash(2, rows=[Row("r2"), heading]),
        records=records,
    )

    assert proposals(outcomes) == {1: None, 2: link(RECORD)}


@pytest.mark.parametrize(
    "kind, linked_as, records",
    [
        (
            "balance_snapshot",
            TargetKind.BALANCE_SNAPSHOT,
            Records(
                snapshots=(
                    RecordedSnapshot(
                        RECORD, SAVINGS, GEL, Decimal(100), date(2026, 11, 10)
                    ),
                )
            ),
        ),
        (
            "contract_terms",
            TargetKind.DEPOSIT_TERMS,
            Records(terms_accounts={RECORD: SAVINGS}),
        ),
    ],
    ids=["balance", "terms"],
)
def test_a_balance_or_terms_of_another_account_are_not_offered(
    kind: str, linked_as: TargetKind, records: Records
) -> None:
    records = replace(
        records,
        committed=(committed(RECORD, 1, linked_as=linked_as, kind=kind),),
    )

    outcomes = matched(stated(1, kind=kind), records=records)

    assert candidates(outcomes) == {1: []}


def test_of_two_identical_rows_only_the_committed_one_claims_the_record() -> None:
    """The second was skipped, so one record was committed."""
    records = Records(
        legs=(leg(RECORD, "-100"),),
        committed=(committed(RECORD, 1, type="cash_out", direction="out"),),
    )

    outcomes = matched(cash(1), cash(2), records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: None}
    assert candidates(outcomes)[2] == [record(Rule.REUPLOAD)]


@pytest.mark.parametrize(
    "items, expected",
    [
        ((cash(1),), {1: link(RECORD)}),
        ((cash(1), cash(2)), {1: None, 2: None}),
    ],
    ids=["one-row", "identical-rows"],
)
def test_a_row_cited_otherwise_claims_a_record_only_when_it_is_alone(
    items: tuple[ItemFacts, ...], expected: dict[int, ProposedDecision | None]
) -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        committed=(committed(RECORD, 9, type="cash_out", direction="out"),),
    )

    outcomes = matched(*items, records=records)

    assert proposals(outcomes) == expected


def test_the_row_tells_otherwise_identical_entries_apart() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"), leg(OTHER_RECORD, "-100")),
        committed=(
            committed(RECORD, 1, type="cash_out", direction="out"),
            committed(OTHER_RECORD, 2, type="cash_out", direction="out"),
        ),
    )

    outcomes = matched(cash(1), cash(2), records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: link(OTHER_RECORD)}


def test_the_proposed_record_is_offered_however_many_share_its_facts() -> None:
    others = [uid(3100 + number) for number in range(CANDIDATES_PER_ITEM + 1)]
    proposed = uid(3999)
    payment: Json = {"type": "cash_out", "direction": "out"}
    records = Records(
        legs=tuple(leg(operation, "-100") for operation in [*others, proposed]),
        committed=(
            *(
                committed(operation, 100 + number, **payment)
                for number, operation in enumerate(others)
            ),
            committed(proposed, 1, **payment),
        ),
    )

    [outcome] = matched(cash(1), records=records).values()

    assert outcome.proposal == link(proposed)
    assert outcome.candidates[0] == record(Rule.REUPLOAD, proposed)
    assert len(outcome.candidates) == CANDIDATES_PER_ITEM


def test_identical_entries_no_row_tells_apart_are_only_candidates() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"), leg(OTHER_RECORD, "-100")),
        committed=(
            committed(RECORD, 3, type="cash_out", direction="out"),
            committed(OTHER_RECORD, 3, type="cash_out", direction="out"),
        ),
    )

    outcomes = matched(cash(3), records=records)

    assert proposals(outcomes) == {3: None}
    assert candidates(outcomes) == {
        3: [record(Rule.REUPLOAD), record(Rule.REUPLOAD, OTHER_RECORD)]
    }


def test_a_re_uploaded_pair_links_once_to_its_one_operation() -> None:
    transfer: Json = {"type": "transfer", "external_id": "TR-7"}
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
        ),
        committed=(
            committed(
                RECORD,
                1,
                direction="out",
                counter_account_ref="savings",
                **transfer,
            ),
            committed(
                RECORD,
                2,
                direction="in",
                account_ref="savings",
                counter_account_ref="current",
                **transfer,
            ),
        ),
    )

    outcomes = matched(
        sent(1, external_id="TR-7"), received(2, external_id="TR-7"), records=records
    )

    assert proposals(outcomes) == {1: link(RECORD, 2), 2: link(RECORD, 1)}


@pytest.mark.parametrize(
    "kind, target_kind, records",
    [
        (
            "balance_snapshot",
            TargetKind.BALANCE_SNAPSHOT,
            Records(
                snapshots=(
                    RecordedSnapshot(
                        RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 10)
                    ),
                )
            ),
        ),
        (
            "contract_terms",
            TargetKind.DEPOSIT_TERMS,
            Records(terms_accounts={RECORD: CURRENT}),
        ),
    ],
    ids=["balance", "terms"],
)
def test_a_re_upload_links_balances_and_terms(
    kind: str, target_kind: TargetKind, records: Records
) -> None:
    records = replace(
        records,
        committed=(committed(RECORD, 1, linked_as=target_kind, kind=kind),),
    )

    outcomes = matched(stated(1, kind=kind), records=records)

    assert proposals(outcomes) == {1: link(RECORD)}
    assert candidates(outcomes) == {1: [record(Rule.REUPLOAD, RECORD, target_kind)]}


@pytest.mark.parametrize(
    ("item", "target_kind", "records"),
    [
        (
            replace(cash(1), kind="balance_snapshot"),
            TargetKind.OPERATION,
            Records(
                legs=(leg(RECORD, "-100"),),
                committed=(committed(RECORD, 1, type="cash_out", direction="out"),),
            ),
        ),
        (
            stated(1, kind="unclassified"),
            TargetKind.BALANCE_SNAPSHOT,
            Records(
                snapshots=(
                    RecordedSnapshot(
                        RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 10)
                    ),
                ),
                committed=(
                    committed(
                        RECORD,
                        1,
                        linked_as=TargetKind.BALANCE_SNAPSHOT,
                        kind="unclassified",
                    ),
                ),
            ),
        ),
    ],
    ids=["a-payment-edited-to-a-balance", "a-row-once-committed-as-a-balance"],
)
def test_a_re_uploaded_record_of_another_kind_is_only_a_candidate(
    item: ItemFacts, target_kind: TargetKind, records: Records
) -> None:
    """The document's facts are the same, but the item can't link the record. It may
    still be recorded already, so nothing is created."""
    outcomes = matched(item, records=records)

    assert outcomes[1].proposal is None
    assert candidates(outcomes) == {1: [record(Rule.REUPLOAD, RECORD, target_kind)]}


def test_a_row_once_committed_as_a_balance_links_it_when_edited_to_one() -> None:
    snapshot = RecordedSnapshot(RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 10))
    earlier = committed(
        RECORD, 1, linked_as=TargetKind.BALANCE_SNAPSHOT, kind="unclassified"
    )
    records = Records(snapshots=(snapshot,), committed=(earlier,))
    edited = replace(stated(1, kind="unclassified"), kind="balance_snapshot")

    assert matched(edited, records=records)[1].proposal == link(RECORD)


# Rule 2: a stable external ID.


def test_an_external_id_links_the_operation_that_moved_the_same_amount() -> None:
    records = Records(
        legs=(leg(RECORD, "-100", on="2026-10-01"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), records=records)

    assert proposals(outcomes) == {1: link(RECORD)}
    assert candidates(outcomes) == {1: [record(Rule.EXTERNAL_ID)]}


def test_one_id_reused_for_a_payment_and_its_fee_links_the_payment_only() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(
        cash(1, external_id="T-1"),
        stated(2, type="fee", direction="out", amount="2", external_id="T-1"),
        records=records,
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: None}
    assert candidates(outcomes)[2] == [record(Rule.EXTERNAL_ID)]


@pytest.mark.parametrize(
    "item",
    [
        cash(1, "in", external_id="T-1"),
        cash(1, external_id="T-1", currency="USD"),
        stated(1, kind="unclassified", direction="out", external_id="T-1"),
    ],
    ids=["direction", "asset", "unclassified"],
)
def test_an_external_id_alone_never_proposes_a_link(item: ItemFacts) -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(item, records=records)

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {1: [record(Rule.EXTERNAL_ID)]}


def test_an_external_id_of_another_account_finds_nothing() -> None:
    records = Records(
        legs=(leg(RECORD, "-100", account=SAVINGS),),
        sources=(SourceRef(RECORD, SAVINGS, "T-1"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), records=records)

    assert candidates(outcomes) == {1: []}


def test_an_external_id_is_compared_exactly() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "t-1"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), records=records)

    assert candidates(outcomes) == {1: []}


# Rule 3: the receiving side of a pending transfer.


@pytest.mark.parametrize("kind", ["transfer", "cash_in"])
@pytest.mark.parametrize("sent_on", ["2026-11-10", "2026-10-31"], ids=["same", "tenth"])
def test_an_incoming_item_receives_the_one_pending_transfer(
    kind: str, sent_on: str
) -> None:
    records = Records(pending=(pending(RECORD, sent_on=sent_on, revision=3),))

    outcomes = matched(
        stated(1, type=kind, direction="in", account_ref="savings"), records=records
    )

    assert proposals(outcomes) == {
        1: link(RECORD, received_on="2026-11-10", revision=3)
    }
    assert candidates(outcomes) == {1: [record(Rule.PENDING_TRANSFER)]}


@pytest.mark.parametrize(
    "found, fields",
    [
        (pending(RECORD, sent_on="2026-11-11"), {}),
        (pending(RECORD, sent_on="2026-10-30"), {}),
        (pending(RECORD, to=BROKER), {}),
        (pending(RECORD, "99"), {}),
        (pending(RECORD), {"currency": "USD"}),
        (pending(RECORD), {"type": "interest"}),
        (pending(RECORD), {"direction": "out"}),
    ],
    ids=[
        "sent-after",
        "eleventh-day",
        "receiver",
        "quantity",
        "asset",
        "type",
        "outgoing",
    ],
)
def test_a_pending_transfer_that_does_not_fit_is_not_offered(
    found: PendingTransfer, fields: Json
) -> None:
    given: Json = {
        "type": "transfer",
        "direction": "in",
        "account_ref": "savings",
        **fields,
    }
    item = stated(1, **given)

    outcomes = matched(item, records=Records(pending=(found,)))

    assert candidates(outcomes) == {1: []}


@pytest.mark.parametrize(
    "item",
    [received(1), cash(1, "in", account_ref="savings")],
    ids=["transfer", "cash-in"],
)
def test_two_pending_transfers_are_only_candidates(item: ItemFacts) -> None:
    records = Records(pending=(pending(RECORD), pending(OTHER_RECORD)))

    outcomes = matched(item, records=records)

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {
        1: [
            record(Rule.PENDING_TRANSFER),
            record(Rule.PENDING_TRANSFER, OTHER_RECORD),
        ]
    }


# Rule 4: the same account, asset and amount.


@pytest.mark.parametrize("day", ["2026-11-07", "2026-11-13"])
def test_the_same_amount_nearby_is_a_candidate_and_never_proposed(day: str) -> None:
    records = Records(legs=(leg(RECORD, "-100", on=day),))

    outcomes = matched(cash(1), records=records)

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


@pytest.mark.parametrize(
    "found",
    [
        leg(RECORD, "-100", on="2026-11-06"),
        leg(RECORD, "-100", on="2026-11-14"),
        leg(RECORD, "100"),
        leg(RECORD, "-100", account=SAVINGS),
        leg(RECORD, "-100", asset=USD),
        leg(RECORD, "-100", role="restrict"),
    ],
    ids=["before", "after", "incoming", "account", "asset", "blocked-units"],
)
def test_another_amount_account_or_day_is_no_candidate(found: RecordedLeg) -> None:
    outcomes = matched(cash(1), records=Records(legs=(found,)))

    assert proposals(outcomes) == {1: create()}
    assert candidates(outcomes) == {1: []}


def test_a_restriction_is_found_only_among_restrictions() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="restrict"),
            leg(RECORD, "100", role="restrict"),
            leg(OTHER_RECORD, "100"),
        )
    )

    outcomes = matched(stated(1, type="restrict"), records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_a_balance_already_observed_is_a_candidate() -> None:
    observed = RecordedSnapshot(RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 9))

    outcomes = matched(
        stated(1, kind="balance_snapshot"), records=Records(snapshots=(observed,))
    )

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {
        1: [record(Rule.SAME_AMOUNT, RECORD, TargetKind.BALANCE_SNAPSHOT)]
    }


@pytest.mark.parametrize(
    "on, expected",
    [(7, True), (13, True), (6, False), (14, False)],
    ids=["three-before", "three-after", "four-before", "four-after"],
)
def test_a_balance_is_found_within_three_days(on: int, expected: bool) -> None:
    observed = RecordedSnapshot(RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, on))

    outcomes = matched(
        stated(1, kind="balance_snapshot"), records=Records(snapshots=(observed,))
    )

    assert bool(candidates(outcomes)[1]) is expected


def test_balances_and_movements_are_compared_with_their_own_kind() -> None:
    records = Records(
        legs=(leg(RECORD, "100"),),
        snapshots=(
            RecordedSnapshot(
                OTHER_RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 10)
            ),
        ),
    )

    outcomes = matched(
        stated(1, kind="balance_snapshot"), cash(2, "in"), records=records
    )

    assert candidates(outcomes) == {
        1: [record(Rule.SAME_AMOUNT, OTHER_RECORD, TargetKind.BALANCE_SNAPSHOT)],
        2: [record(Rule.SAME_AMOUNT)],
    }


@pytest.mark.parametrize(
    "amount, expected",
    [("50", RECORD), ("-50", OTHER_RECORD)],
    ids=["positive", "negative"],
)
def test_a_balance_keeps_the_sign_it_states(amount: str, expected: UUID) -> None:
    observed = tuple(
        RecordedSnapshot(found, CURRENT, GEL, Decimal(quantity), date(2026, 11, 10))
        for found, quantity in ((RECORD, "50"), (OTHER_RECORD, "-50"))
    )

    outcomes = matched(
        stated(1, kind="balance_snapshot", amount=amount),
        records=Records(snapshots=observed),
    )

    assert candidates(outcomes) == {
        1: [record(Rule.SAME_AMOUNT, expected, TargetKind.BALANCE_SNAPSHOT)]
    }


def test_two_genuine_entries_of_one_day_stay_apart() -> None:
    """The record has another external ID than the second entry, and the first
    entry links it."""
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(
        cash(1, external_id="T-1"), cash(2, external_id="T-2"), records=records
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: create()}
    assert candidates(outcomes) == {1: [record(Rule.EXTERNAL_ID)], 2: []}


def test_a_record_without_an_external_id_is_a_candidate_for_an_entry_with_one() -> None:
    records = Records(legs=(leg(RECORD, "-100"),))

    outcomes = matched(cash(1, external_id="T-2"), records=records)

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_a_record_with_another_external_id_is_no_candidate() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(cash(1, external_id="T-2"), records=records)

    assert proposals(outcomes) == {1: create()}
    assert candidates(outcomes) == {1: []}


def test_an_id_the_record_has_at_another_account_leaves_it_a_candidate() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, SAVINGS, "T-9"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), records=records)

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


def test_a_record_that_another_item_links_is_no_candidate() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), cash(2), records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: create()}
    assert candidates(outcomes)[2] == []


# One target, one unit.


def transfer_records(operation: UUID, *more: RecordedLeg) -> Records:
    """A recorded transfer of 500 from current to savings, with TR-7 at current,
    and ``more`` legs of it."""
    return Records(
        legs=(
            leg(operation, "-500", role="transfer_out"),
            leg(operation, "500", account=SAVINGS, role="transfer_in"),
            *more,
        ),
        sources=(SourceRef(operation, CURRENT, "TR-7"),),
    )


WAITING = Records(
    legs=(leg(RECORD, "-500", role="transfer_out"),),
    pending=(pending(RECORD, "500"),),
)
SENDING = {"amount": "500", "external_id": "TR-7"}


@pytest.mark.parametrize(
    "linking, other, records",
    [
        (
            sent(1, **SENDING),
            stated(2, type="fee", direction="out", amount="2"),
            transfer_records(RECORD, leg(RECORD, "-2", role="fee")),
        ),
        (
            cash(1, **SENDING),
            cash(2, "in", account_ref="savings", amount="500"),
            transfer_records(RECORD),
        ),
        (
            cash(1, "in", account_ref="savings", amount="500"),
            sent(2, amount="500"),
            WAITING,
        ),
        (
            received(1, amount="500"),
            cash(2, amount="500"),
            WAITING,
        ),
        (
            stated(
                1,
                type="buy",
                direction="out",
                asset_hint="XS0000000017",
                quantity="2",
                external_id="B-1",
            ),
            stated(2, type="fee", direction="out", amount="3"),
            Records(
                legs=(
                    leg(RECORD, "-100", role="payment"),
                    leg(RECORD, "2", asset=SHARE, role="purchase"),
                    leg(RECORD, "-3", role="fee"),
                ),
                sources=(SourceRef(RECORD, CURRENT, "B-1"),),
            ),
        ),
    ],
    ids=[
        "transfer-and-its-fee",
        "payment-and-the-receipt",
        "cash-in-and-the-sending",
        "receipt-and-the-payment",
        "buy-and-its-commission",
    ],
)
def test_a_linked_record_stays_a_candidate_for_its_other_legs(
    linking: ItemFacts, other: ItemFacts, records: Records
) -> None:
    outcomes = matched(linking, other, records=records)

    linked_to = outcomes[1].proposal
    assert linked_to is not None and linked_to.target_id == RECORD
    assert proposals(outcomes)[2] is None
    assert [found.target_id for found in outcomes[2].candidates] == [RECORD]


def test_a_fee_row_with_an_id_of_its_own_is_offered_the_record_that_paid_it() -> None:
    records = transfer_records(RECORD, leg(RECORD, "-2", role="fee"))
    fee = stated(2, type="fee", direction="out", amount="2", external_id="F-1")

    together = matched(sent(1, **SENDING), fee, records=records)
    alone = matched(fee, records=records)

    assert proposals(together)[2] is None
    assert candidates(together)[2] == [record(Rule.SAME_AMOUNT)]
    assert proposals(alone) == {2: None}
    assert candidates(alone) == {2: [record(Rule.SAME_AMOUNT)]}


@pytest.mark.parametrize("of", ["transfer", "fx", "buy", "sell"])
def test_the_itemised_fee_of_any_operation_is_offered_to_a_row_with_its_own_id(
    of: OperationType,
) -> None:
    records = Records(
        legs=(leg(RECORD, "-2", role="fee", of=of),),
        sources=(SourceRef(RECORD, CURRENT, "TR-7"),),
    )

    outcomes = matched(
        stated(1, type="fee", direction="out", amount="2", external_id="F-1"),
        records=records,
    )

    assert candidates(outcomes) == {1: [record(Rule.SAME_AMOUNT)]}


@pytest.mark.parametrize("fee_first", [True, False], ids=["fee-first", "fee-last"])
def test_the_row_that_links_a_transfer_leaves_its_equal_fee_a_candidate(
    fee_first: bool,
) -> None:
    fee_leg = leg(RECORD, "-2", role="fee", number=3)
    sending = leg(RECORD, "-2", role="transfer_out")
    records = Records(
        legs=(fee_leg, sending) if fee_first else (sending, fee_leg),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )
    transfer = sent(1, amount="2", external_id="T-1")
    fee = stated(2, type="fee", direction="out", amount="2", external_id="F-1")

    outcomes = matched(transfer, fee, records=records)

    assert proposals(outcomes) == {1: link(RECORD), 2: None}
    assert candidates(outcomes)[2] == [record(Rule.SAME_AMOUNT)]


def test_a_fee_stated_as_a_payment_takes_the_only_leg_of_its_record() -> None:
    """The second row is another entry, as two genuine ones of a day are."""
    records = Records(
        legs=(leg(RECORD, "-2", role="fee", of="fee"),),
        sources=(SourceRef(RECORD, CURRENT, "F-9"),),
    )

    outcomes = matched(
        cash(1, amount="2", external_id="F-9"),
        cash(2, amount="2"),
        records=records,
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: create()}


@pytest.mark.parametrize("of", ["fee", "tax_withheld"])
def test_two_fees_of_their_own_with_different_ids_stay_apart(
    of: Literal["fee", "tax_withheld"],
) -> None:
    records = Records(
        legs=(leg(RECORD, "-2", role=of, of=of),),
        sources=(SourceRef(RECORD, CURRENT, "F-9"),),
    )

    outcomes = matched(
        stated(1, type=of, direction="out", amount="2", external_id="F-1"),
        records=records,
    )

    assert proposals(outcomes) == {1: create()}
    assert candidates(outcomes) == {1: []}


def test_of_two_equal_legs_of_a_linked_record_one_stays_a_candidate() -> None:
    records = Records(
        legs=(leg(RECORD, "-2", role="fee"), leg(RECORD, "-2", role="fee", number=2)),
        sources=(SourceRef(RECORD, CURRENT, "F-1"),),
    )
    fee: Json = {"type": "fee", "direction": "out", "amount": "2"}

    outcomes = matched(
        stated(1, external_id="F-1", **fee), stated(2, **fee), records=records
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: None}


def test_a_balance_linked_under_another_amount_stays_a_candidate_for_its_own() -> None:
    """The owner corrected 100 to 120 when committing it."""
    kind = TargetKind.BALANCE_SNAPSHOT
    records = Records(
        snapshots=(
            RecordedSnapshot(RECORD, CURRENT, GEL, Decimal(120), date(2026, 11, 10)),
        ),
        committed=(committed(RECORD, 1, linked_as=kind, kind="balance_snapshot"),),
    )

    outcomes = matched(
        stated(1, kind="balance_snapshot"),
        stated(2, kind="balance_snapshot", amount="120"),
        records=records,
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: None}


def test_a_balance_that_another_item_links_is_no_candidate() -> None:
    kind = TargetKind.BALANCE_SNAPSHOT
    records = Records(
        snapshots=(
            RecordedSnapshot(RECORD, CURRENT, GEL, Decimal(100), date(2026, 11, 10)),
        ),
        committed=(committed(RECORD, 1, linked_as=kind, kind="balance_snapshot"),),
    )

    outcomes = matched(
        stated(1, kind="balance_snapshot"),
        stated(2, kind="balance_snapshot", balance_role="closing"),
        records=records,
    )

    assert proposals(outcomes) == {1: link(RECORD), 2: create()}
    assert candidates(outcomes)[2] == []


def test_two_items_that_claim_one_record_are_only_offered_it() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(
        cash(1, external_id="T-1"), cash(2, external_id="T-1"), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        1: [record(Rule.EXTERNAL_ID)],
        2: [record(Rule.EXTERNAL_ID)],
    }


def test_legs_that_point_at_different_records_are_not_proposed() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100"),
            leg(OTHER_RECORD, "100", account=SAVINGS),
        ),
        sources=(
            SourceRef(RECORD, CURRENT, "TR-7"),
            SourceRef(OTHER_RECORD, SAVINGS, "TR-7"),
        ),
    )

    outcomes = matched(
        sent(1, external_id="TR-7"), received(2, external_id="TR-7"), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        1: [record(Rule.EXTERNAL_ID), other_leg(2)],
        2: [record(Rule.EXTERNAL_ID, OTHER_RECORD), other_leg(1)],
    }


def test_a_pair_whose_legs_claim_different_records_links_neither() -> None:
    """The receipt's facts were committed to both records, and its row tells that
    it claims the second."""
    transfer: Json = {"type": "transfer", "external_id": "TR-7"}
    out: Json = {
        "direction": "out",
        "counter_account_ref": "savings",
        **transfer,
    }
    into: Json = {
        "direction": "in",
        "account_ref": "savings",
        "counter_account_ref": "current",
        **transfer,
    }
    records = Records(
        legs=tuple(
            leg(each, quantity, account=account)
            for each in (RECORD, OTHER_RECORD)
            for quantity, account in (("-100", CURRENT), ("100", SAVINGS))
        ),
        committed=(
            committed(RECORD, 1, **out),
            committed(RECORD, 9, **into),
            committed(OTHER_RECORD, 2, **into),
        ),
    )

    outcomes = matched(
        sent(1, external_id="TR-7"), received(2, external_id="TR-7"), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_record_that_the_other_leg_does_not_fit_is_not_proposed() -> None:
    records = Records(
        legs=(leg(RECORD, "-100"),),
        sources=(SourceRef(RECORD, CURRENT, "TR-7"),),
    )

    outcomes = matched(sent(1, external_id="TR-7"), received(2), records=records)

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_shared_id_is_not_enough_for_the_other_leg_to_fit_a_record() -> None:
    """The record moved another amount into savings than the statement shows."""
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "98", account=SAVINGS, role="transfer_in"),
        ),
        sources=(
            SourceRef(RECORD, CURRENT, "TR-7"),
            SourceRef(RECORD, SAVINGS, "TR-7"),
        ),
    )

    outcomes = matched(
        sent(1, external_id="TR-7"), received(2, external_id="TR-7"), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_record_that_the_other_leg_fits_links_the_pair() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(sent(1, external_id="T-1"), received(2), records=records)

    assert proposals(outcomes) == {1: link(RECORD, 2), 2: link(RECORD, 1)}
    assert candidates(outcomes)[2] == [record(Rule.SAME_AMOUNT)]


@pytest.mark.parametrize(
    "sending, receipt, records",
    [
        (
            {"external_id": "T-1"},
            {},
            Records(
                legs=(
                    leg(OTHER_RECORD, "-98"),
                    leg(RECORD, "-100", on="2026-11-09", role="transfer_out"),
                ),
                sources=(SourceRef(OTHER_RECORD, CURRENT, "T-1"),),
                pending=(pending(RECORD, sent_on="2026-11-09"),),
            ),
        ),
        (
            {"external_id": "T-1"},
            {"external_id": "T-9"},
            Records(
                legs=(
                    leg(RECORD, "-100", role="transfer_out"),
                    leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
                    leg(OTHER_RECORD, "98", account=SAVINGS),
                ),
                sources=(
                    SourceRef(RECORD, CURRENT, "T-1"),
                    SourceRef(OTHER_RECORD, SAVINGS, "T-9"),
                ),
            ),
        ),
        (
            {"external_id": "T-1"},
            {"external_id": "T-9"},
            Records(
                legs=(
                    leg(RECORD, "-100", on="2026-11-09", role="transfer_out"),
                    leg(OTHER_RECORD, "98", account=SAVINGS),
                ),
                sources=(
                    SourceRef(RECORD, CURRENT, "T-1"),
                    SourceRef(OTHER_RECORD, SAVINGS, "T-9"),
                ),
                pending=(pending(RECORD, sent_on="2026-11-09"),),
            ),
        ),
    ],
    ids=[
        "the-sending-leg-elsewhere",
        "the-receipt-elsewhere",
        "the-receipt-found-another-record-first",
    ],
)
def test_a_pair_is_not_linked_past_what_one_leg_found(
    sending: Json, receipt: Json, records: Records
) -> None:
    outcomes = matched(sent(1, **sending), received(2, **receipt), records=records)

    assert proposals(outcomes) == {1: None, 2: None}


# Rule 3 and the sender.


@pytest.mark.parametrize(
    "item",
    [
        received(1, counter_account_ref="broker"),
        cash(1, "in", account_ref="savings", counter_account_ref="broker"),
    ],
    ids=["transfer", "cash-in"],
)
def test_a_receipt_that_names_another_sender_is_only_offered_the_transfer(
    item: ItemFacts,
) -> None:
    outcomes = matched(item, records=Records(pending=(pending(RECORD),)))

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {1: [record(Rule.PENDING_TRANSFER)]}


@pytest.mark.parametrize("counter", ["current", "elsewhere", None])
def test_a_receipt_that_names_the_sender_or_nobody_known_links(
    counter: str | None,
) -> None:
    item = received(1, counter_account_ref=counter)

    outcomes = matched(item, records=Records(pending=(pending(RECORD),)))

    assert proposals(outcomes) == {
        1: link(RECORD, received_on="2026-11-10", revision=1)
    }


# Rule 3's single match: a recorded entry that states the row too is another one.

RECEIPT = link(RECORD, received_on="2026-11-10", revision=1)


def arrival(external_id: str | None = None) -> ItemFacts:
    return cash(1, "in", account_ref="savings", external_id=external_id)


def waiting(*legs: RecordedLeg, sources: Sequence[SourceRef] = ()) -> Records:
    """A transfer of 100 pending to savings, beside what ``legs`` record."""
    return Records(legs=legs, sources=sources, pending=(pending(RECORD),))


def entry(on: str = "2026-11-10") -> RecordedLeg:
    return leg(OTHER_RECORD, "100", account=SAVINGS, on=on)


def test_a_receipt_that_a_recorded_entry_states_too_is_only_offered_both() -> None:
    outcomes = matched(arrival(), records=waiting(entry()))

    assert proposals(outcomes) == {1: None}
    assert candidates(outcomes) == {
        1: [record(Rule.PENDING_TRANSFER), record(Rule.SAME_AMOUNT, OTHER_RECORD)]
    }


@pytest.mark.parametrize(
    "on, expected",
    [
        ("2026-11-07", None),
        ("2026-11-13", None),
        ("2026-11-06", RECEIPT),
        ("2026-11-14", RECEIPT),
    ],
    ids=["three-before", "three-after", "four-before", "four-after"],
)
def test_an_entry_within_three_days_of_the_row_withdraws_its_receipt(
    on: str, expected: ProposedDecision | None
) -> None:
    outcomes = matched(arrival(), records=waiting(entry(on)))

    assert proposals(outcomes) == {1: expected}


def test_an_entry_of_another_external_id_leaves_the_receipt_proposed() -> None:
    records = waiting(entry(), sources=(SourceRef(OTHER_RECORD, SAVINGS, "T-1"),))

    outcomes = matched(arrival("T-2"), records=records)

    assert proposals(outcomes) == {1: RECEIPT}


def test_an_entry_that_another_row_links_leaves_the_receipt_proposed() -> None:
    records = waiting(entry(), sources=(SourceRef(OTHER_RECORD, SAVINGS, "T-1"),))
    rows = (arrival(), cash(2, "in", account_ref="savings", external_id="T-1"))

    for order in permutations(rows):
        outcomes = matched(*order, records=records)

        assert proposals(outcomes) == {1: RECEIPT, 2: link(OTHER_RECORD)}


def test_an_entry_that_two_rows_claim_is_stated_by_neither() -> None:
    records = waiting(entry(), sources=(SourceRef(OTHER_RECORD, SAVINGS, "T-1"),))
    claiming: Json = {"account_ref": "savings", "external_id": "T-1"}

    outcomes = matched(
        arrival(), cash(2, "in", **claiming), cash(3, "in", **claiming), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


def test_a_pair_whose_receipt_a_recorded_entry_states_too_is_not_proposed() -> None:
    records = waiting(leg(RECORD, "-100", role="transfer_out"), entry())

    for order in permutations((sent(1), received(2))):
        outcomes = matched(*order, records=records)

        assert proposals(outcomes) == {1: None, 2: None}
        assert candidates(outcomes) == {
            1: [record(Rule.SAME_AMOUNT), other_leg(2)],
            2: [
                record(Rule.PENDING_TRANSFER),
                record(Rule.SAME_AMOUNT, OTHER_RECORD),
                other_leg(1),
            ],
        }


def test_a_pair_is_withdrawn_by_no_rival_of_its_sending() -> None:
    """The receipt is what rule 3 proposes, and nothing else states it."""
    records = waiting(
        leg(RECORD, "-100", role="transfer_out"), leg(OTHER_RECORD, "-100")
    )

    outcomes = matched(sent(1), received(2), records=records)

    both: Json = {"received_on": "2026-11-10", "revision": 1}
    assert proposals(outcomes) == {
        1: link(RECORD, 2, **both),
        2: link(RECORD, 1, **both),
    }


def test_a_sending_leg_that_only_lists_the_transfer_does_not_keep_its_receipt() -> None:
    """The sending row's re-upload matches two records, so it claims neither."""
    sending: Json = {
        "type": "transfer",
        "direction": "out",
        "counter_account_ref": "savings",
    }
    records = replace(
        waiting(
            leg(RECORD, "-100", role="transfer_out"),
            leg(uid(3003), "-100"),
            entry(),
        ),
        committed=(
            committed(RECORD, 1, **sending),
            committed(uid(3003), 1, **sending),
        ),
    )

    outcomes = matched(sent(1), received(2), records=records)

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_pair_that_an_external_id_links_keeps_its_receipt() -> None:
    records = waiting(
        leg(RECORD, "-100", role="transfer_out"),
        entry(),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(sent(1, external_id="T-1"), received(2), records=records)

    both: Json = {"received_on": "2026-11-10", "revision": 1}
    assert proposals(outcomes) == {
        1: link(RECORD, 2, **both),
        2: link(RECORD, 1, **both),
    }


def test_two_receipts_and_the_entries_they_leave_are_decided_in_any_order() -> None:
    """One entry is linked by its ID, which leaves its row's twin a receipt, and
    the other entry withdraws the receipt at the broker."""
    records = Records(
        legs=(entry(), leg(uid(3003), "100", account=BROKER)),
        sources=(SourceRef(OTHER_RECORD, SAVINGS, "T-1"),),
        pending=(pending(RECORD), pending(uid(3004), to=BROKER)),
    )
    rows = (
        arrival(),
        cash(2, "in", account_ref="savings", external_id="T-1"),
        cash(3, "in", account_ref="broker"),
    )

    for order in permutations(rows):
        outcomes = matched(*order, records=records)

        assert proposals(outcomes) == {1: RECEIPT, 2: link(OTHER_RECORD), 3: None}


def test_a_transfer_from_another_sender_leaves_the_fitting_one_single() -> None:
    records = Records(
        pending=(pending(RECORD), pending(OTHER_RECORD, sender=BROKER)),
    )

    outcomes = matched(received(1), records=records)

    assert proposals(outcomes) == {
        1: link(RECORD, received_on="2026-11-10", revision=1)
    }
    assert candidates(outcomes) == {
        1: [
            record(Rule.PENDING_TRANSFER),
            record(Rule.PENDING_TRANSFER, OTHER_RECORD),
        ]
    }


@pytest.mark.parametrize(
    "other_senders, fitting, expected",
    [
        (10, ["2026-11-09"], link(RECORD, received_on="2026-11-10", revision=1)),
        (9, ["2026-11-09", "2026-11-01"], None),
    ],
    ids=["one-that-fits", "two-that-fit"],
)
def test_many_transfers_of_other_senders_hide_no_fitting_one(
    other_senders: int, fitting: list[str], expected: ProposedDecision | None
) -> None:
    """More transfers wait than an item is offered."""
    others = [
        pending(uid(4100 + number), sender=BROKER) for number in range(other_senders)
    ]
    mine = [
        pending(operation, sent_on=sent_on)
        for operation, sent_on in zip((RECORD, OTHER_RECORD), fitting, strict=False)
    ]

    outcomes = matched(received(1), records=Records(pending=(*others, *mine)))

    assert proposals(outcomes) == {1: expected}


def test_a_record_that_the_other_leg_moved_days_apart_is_not_proposed() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, on="2026-11-20", role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(sent(1, external_id="T-1"), received(2), records=records)

    assert proposals(outcomes) == {1: None, 2: None}


def test_a_record_with_another_id_at_the_receiver_does_not_fit_the_receipt() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
        ),
        sources=(
            SourceRef(RECORD, CURRENT, "T-1"),
            SourceRef(RECORD, SAVINGS, "Z-9"),
        ),
    )

    outcomes = matched(
        sent(1, external_id="T-1"), received(2, external_id="T-8"), records=records
    )

    assert proposals(outcomes) == {1: None, 2: None}


def a_pair_that_only_fits_the_sending() -> tuple[ItemFacts, ItemFacts]:
    """The receipt claims a transfer pending since 8 November by rule 3, and its
    sending leg, two days later, only fits that transfer."""
    later: Json = {"booked_on": "2026-11-10", "external_id": "TR-9"}
    return sent(2, **later), received(3, **later)


SINCE_THE_8TH = Records(
    legs=(leg(RECORD, "-100", on="2026-11-08", role="transfer_out"),),
    pending=(pending(RECORD, sent_on="2026-11-08"),),
)


def test_a_pair_takes_no_transfer_that_another_row_could_be_the_sending_of() -> None:
    row = sent(1, booked_on="2026-11-08", external_id="TR-8")

    outcomes = matched(row, *a_pair_that_only_fits_the_sending(), records=SINCE_THE_8TH)

    assert proposals(outcomes) == {1: None, 2: None, 3: None}
    assert candidates(outcomes) == {
        1: [record(Rule.SAME_AMOUNT)],
        2: [record(Rule.SAME_AMOUNT), other_leg(3)],
        3: [record(Rule.PENDING_TRANSFER), other_leg(2)],
    }


@pytest.mark.parametrize(
    "other",
    [
        cash(1, booked_on="2026-11-08"),
        cash(1, booked_on="2026-11-05"),
    ],
    ids=["a-payment", "three-days-before-the-record"],
)
def test_any_row_that_fits_the_leg_stands_in_the_pairs_way(other: ItemFacts) -> None:
    outcomes = matched(
        other, *a_pair_that_only_fits_the_sending(), records=SINCE_THE_8TH
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


@pytest.mark.parametrize(
    "other",
    [
        cash(1, booked_on="2026-11-04"),
        cash(1, "in", booked_on="2026-11-08"),
        cash(1, booked_on="2026-11-08", amount="99"),
        cash(1, booked_on="2026-11-08", account_ref="savings"),
        stated(1, type="restrict", booked_on="2026-11-08"),
    ],
    ids=["too-early", "incoming", "amount", "account", "restriction"],
)
def test_a_row_that_does_not_fit_the_leg_stands_in_no_way(other: ItemFacts) -> None:
    outcomes = matched(
        other, *a_pair_that_only_fits_the_sending(), records=SINCE_THE_8TH
    )

    assert proposals(outcomes)[2] == link(
        RECORD, 3, received_on="2026-11-10", revision=1
    )


@pytest.mark.parametrize(
    "external_id, expected",
    [("OTHER-1", True), ("T-1", False), (None, False)],
    ids=["another-id", "the-record's-id", "no-id"],
)
def test_a_row_with_another_id_than_the_record_stands_in_no_way(
    external_id: str | None, expected: bool
) -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
        ),
        sources=(
            SourceRef(RECORD, CURRENT, "T-1"),
            SourceRef(RECORD, SAVINGS, "T-1"),
        ),
    )
    other = cash(3, "in", account_ref="savings", external_id=external_id)

    outcomes = matched(sent(1, external_id="T-1"), received(2), other, records=records)

    assert (proposals(outcomes)[1] == link(RECORD, 2)) is expected


def test_a_row_listed_after_the_pair_stands_in_its_way_too() -> None:
    later: Json = {"booked_on": "2026-11-10", "external_id": "TR-9"}

    outcomes = matched(
        sent(1, **later),
        received(2, **later),
        cash(3, booked_on="2026-11-10"),
        records=SINCE_THE_8TH,
    )

    assert proposals(outcomes) == {1: None, 2: None, 3: None}


@pytest.mark.parametrize(
    "other",
    [
        cash(3, booked_on="2026-11-20"),
        stated(3, kind="balance_snapshot", amount="-100"),
        cash(3, "in", account_ref="savings", booked_on="2026-11-20"),
    ],
    ids=["near-a-later-fee", "a-balance", "near-the-receipt-days-later"],
)
def test_a_row_near_no_leg_the_pair_only_fits_stands_in_no_way(
    other: ItemFacts,
) -> None:
    """The record's later legs are a fee of the same amount and, ten days on, the
    receipt."""
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "-100", on="2026-11-20", role="fee", number=3),
            leg(RECORD, "100", account=SAVINGS, on="2026-11-20", role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, SAVINGS, "T-1"),),
    )

    outcomes = matched(
        sent(1),
        received(2, booked_on="2026-11-20", external_id="T-1"),
        other,
        records=records,
    )

    assert proposals(outcomes)[1] == link(RECORD, 2)


def test_only_the_legs_a_row_fits_say_where_its_rivals_are_listed() -> None:
    """The payment is within three days of the receiving leg, and not of the
    sending one."""
    records = Records(
        legs=(
            leg(RECORD, "-100", on="2026-11-08", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, on="2026-11-12", role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, SAVINGS, "T-1"),),
    )

    outcomes = matched(
        sent(1),
        received(2, external_id="T-1"),
        cash(3, booked_on="2026-11-14"),
        records=records,
    )

    assert proposals(outcomes)[1] == link(RECORD, 2)


def test_a_restriction_stands_in_no_receipts_way() -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )
    restriction = stated(3, type="restrict", account_ref="savings")

    outcomes = matched(
        sent(1, external_id="T-1"), received(2), restriction, records=records
    )

    assert proposals(outcomes)[1] == link(RECORD, 2)


@pytest.mark.parametrize(
    "received_on, expected",
    [
        ("2026-11-07", True),
        ("2026-11-13", True),
        ("2026-11-06", False),
        ("2026-11-14", False),
    ],
    ids=["three-before", "three-after", "four-before", "four-after"],
)
def test_a_leg_fits_a_record_within_three_days(
    received_on: str, expected: bool
) -> None:
    records = Records(
        legs=(
            leg(RECORD, "-100", role="transfer_out"),
            leg(RECORD, "100", account=SAVINGS, on=received_on, role="transfer_in"),
        ),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(sent(1, external_id="T-1"), received(2), records=records)

    assert (proposals(outcomes)[1] == link(RECORD, 2)) is expected


@pytest.mark.parametrize(
    "rival_on, expected",
    [("2026-11-05", False), ("2026-11-11", False), ("2026-11-12", True)],
    ids=["three-before-the-record", "three-after-it", "four-after-it"],
)
def test_a_row_rivals_a_leg_three_days_from_it_that_fits_three_days_off(
    rival_on: str, expected: bool
) -> None:
    """The sending row is dated three days after the record's sending leg."""
    later: Json = {"booked_on": "2026-11-11", "external_id": "TR-9"}

    outcomes = matched(
        cash(1, booked_on=rival_on),
        sent(2, **later),
        received(3, **later),
        records=SINCE_THE_8TH,
    )

    assert (proposals(outcomes)[2] is not None) is expected


def test_a_pair_that_receives_a_pending_transfer_links_it_with_its_receipt() -> None:
    records = Records(
        legs=(leg(RECORD, "-100", role="transfer_out"),),
        pending=(pending(RECORD, revision=2),),
    )

    outcomes = matched(sent(1), received(2, booked_on="2026-11-12"), records=records)

    both: Json = {"received_on": "2026-11-12", "revision": 2}
    assert proposals(outcomes) == {
        1: link(RECORD, 2, **both),
        2: link(RECORD, 1, **both),
    }


@pytest.mark.parametrize("named", [RECORD, OTHER_RECORD], ids=["first", "second"])
def test_the_sending_leg_says_which_pending_transfer_a_pair_receives(
    named: UUID,
) -> None:
    other = OTHER_RECORD if named == RECORD else RECORD
    records = Records(
        legs=tuple(leg(each, "-100", role="transfer_out") for each in (named, other)),
        sources=(SourceRef(named, CURRENT, "TR-7"),),
        pending=(pending(named, revision=2), pending(other, revision=5)),
    )

    outcomes = matched(sent(1, external_id="TR-7"), received(2), records=records)

    both: Json = {"received_on": "2026-11-10", "revision": 2}
    assert proposals(outcomes) == {
        1: link(named, 2, **both),
        2: link(named, 1, **both),
    }


def test_a_pair_with_a_candidate_on_one_leg_is_not_created() -> None:
    records = Records(legs=(leg(RECORD, "-100"),))

    outcomes = matched(sent(1), received(2), records=records)

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes) == {
        1: [record(Rule.SAME_AMOUNT), other_leg(2)],
        2: [other_leg(1)],
    }


# The list is bounded, and the searches are what the rules need.


def test_an_item_keeps_only_its_nearest_candidates() -> None:
    legs = [
        leg(uid(4000 + number), "-100", on=f"2026-11-{7 + number % 7:02}")
        for number in range(3 * CANDIDATES_PER_ITEM)
    ]

    [outcome] = matched(cash(1), records=Records(legs=tuple(legs))).values()

    days = {found.operation_id: found.effective_on for found in legs}
    distances = [
        abs((days[found.target_id] - date(2026, 11, 10)).days)
        for found in outcome.candidates
        if found.target_id is not None
    ]
    assert len(outcome.candidates) == CANDIDATES_PER_ITEM
    assert distances == sorted(distances)
    assert max(distances) == 1


type Crowd = tuple[list[ItemFacts], Records]

# Ten that are farther, listed and dated first, and the two nearest.
FAR, NEAR = range(2, 12), range(12, 14)


def dated(number: int, far: str, near: str = "2026-11-10") -> str:
    return far if number in FAR else near


def pending_transfers_to_receive() -> Crowd:
    waiting = tuple(
        pending(uid(number), sent_on=dated(number, "2026-11-01"))
        for number in (*FAR, *NEAR)
    )
    return [received(1)], Records(pending=waiting)


def balances_observed() -> Crowd:
    observed = tuple(
        RecordedSnapshot(
            uid(number),
            CURRENT,
            GEL,
            Decimal(100),
            date.fromisoformat(dated(number, "2026-11-07")),
        )
        for number in (*FAR, *NEAR)
    )
    return [stated(1, kind="balance_snapshot")], Records(snapshots=observed)


def receipts_that_name_the_sender() -> Crowd:
    others = [
        received(number, booked_on=dated(number, "2026-11-18"))
        for number in (*FAR, *NEAR)
    ]
    return [sent(1), *others], NOTHING


def exchange_legs() -> Crowd:
    others = [
        exchanged(number, "in", "GEL", booked_on=dated(number, "2026-11-13"))
        for number in (*FAR, *NEAR)
    ]
    return [exchanged(1, "out", "USD"), *others], NOTHING


def legs_of_one_reference() -> Crowd:
    """All too far to be candidates but for the reference."""
    others = [
        exchanged(
            number,
            "in",
            "GEL",
            external_id="X-1",
            booked_on=dated(number, "2026-10-10", "2026-11-05"),
        )
        for number in (*FAR, *NEAR)
    ]
    return [exchanged(1, "out", "USD", external_id="X-1"), *others], NOTHING


@pytest.mark.parametrize(
    "crowd",
    [
        pending_transfers_to_receive,
        balances_observed,
        receipts_that_name_the_sender,
        exchange_legs,
        legs_of_one_reference,
    ],
)
def test_of_more_than_ten_the_nearest_are_offered(crowd: Callable[[], Crowd]) -> None:
    items, records = crowd()

    offered_ids = [
        found.target_id or found.item_id
        for found in matched(*items, records=records)[1].candidates
    ]

    assert len(offered_ids) == CANDIDATES_PER_ITEM
    assert offered_ids[:2] == [uid(number) for number in NEAR]


def test_the_candidates_of_an_earlier_rule_come_first_however_far() -> None:
    records = Records(
        legs=(leg(RECORD, "-90", on="2026-11-03"), leg(OTHER_RECORD, "-100")),
        sources=(SourceRef(RECORD, CURRENT, "T-1"),),
    )

    outcomes = matched(cash(1, external_id="T-1"), records=records)

    assert candidates(outcomes) == {
        1: [record(Rule.EXTERNAL_ID), record(Rule.SAME_AMOUNT, OTHER_RECORD)]
    }


def test_the_nearest_other_legs_come_first_whatever_their_order() -> None:
    outcomes = matched(
        exchanged(1, "out", "USD"),
        exchanged(2, "in", "GEL", booked_on="2026-11-13"),
        exchanged(3, "in", "GEL"),
    )

    assert candidates(outcomes)[1] == [other_leg(3), other_leg(2)]


def test_the_searches_stay_within_the_calendar() -> None:
    wanted = searches(
        [
            received(1, booked_on="0001-01-02"),
            cash(2, booked_on="9999-12-31"),
        ]
    )

    assert wanted.receipts[0].first_day == date.min
    assert wanted.moved[1].last_day == date.max


def unnamed_legs(type_: str, count: int, accounts: int) -> list[ItemFacts]:
    """Legs that name no counter account, spread over ``accounts`` accounts each
    way. The exchange legs are all in one currency, so none can be another's."""
    template = stated(1, type=type_, direction="out")
    legs: list[ItemFacts] = []
    for seq in range(1, count + 1):
        outgoing = seq % 2 == 1
        account = uid(60_000 + (seq // 2) % accounts + (0 if outgoing else accounts))
        legs.append(
            replace(
                template,
                seq=seq,
                item_id=uid(seq),
                direction="out" if outgoing else "in",
                account=str(account),
                account_id=account,
            )
        )
    return legs


def cpu_seconds(legs: Sequence[ItemFacts]) -> float:
    started = process_time()
    match(legs, NOTHING)
    return process_time() - started


@pytest.mark.parametrize(
    "type_, count, accounts",
    [("transfer", 2000, 1000), ("fx", 16000, 8000)],
    ids=["transfers", "exchanges"],
)
def test_matching_legs_costs_no_more_over_many_accounts(
    type_: str, count: int, accounts: int
) -> None:
    few = cpu_seconds(unnamed_legs(type_, count, 2))
    many = cpu_seconds(unnamed_legs(type_, count, accounts))

    assert many < 5 * few + 0.5


def paid_rows(
    count: int,
    *,
    to: UUID = SAVINGS,
    late: int = 0,
    taken: int = 0,
    named: bool = False,
) -> list[ItemFacts]:
    """Sendings from the current account and ``cash_in`` rows of ``to``, all of one
    reference. A receipt is ``late`` days after them, has ``taken`` more than was
    sent, and, with ``named``, names a third account."""
    out, into = sending(external_id="TR-1", **UNNAMED), paid_in(external_id="TR-1")
    assert out.day is not None
    assert into.quantity is not None
    received = replace(
        into,
        account=str(to),
        account_id=to,
        day=date.fromordinal(out.day.toordinal() + late),
        quantity=into.quantity + taken,
        counter=str(BROKER) if named else None,
    )
    return [
        replace(out if seq % 2 else received, seq=seq, item_id=uid(seq))
        for seq in range(1, count + 1)
    ]


@pytest.mark.parametrize(
    "case",
    [{"to": CURRENT}, {"late": RECEIPT_DAYS + 1}, {"taken": 1}, {"named": True}],
    ids=["one-account", "too-late", "more-received", "a-third-named"],
)
def test_rows_of_one_reference_that_cannot_be_tied_are_not_read_one_by_one(
    case: Json,
) -> None:
    """A bank may repeat one reference on every row."""
    tied = cpu_seconds(paid_rows(6000))
    untied = cpu_seconds(paid_rows(6000, **case))

    assert untied < 5 * tied + 0.5


@pytest.mark.parametrize(
    "first, second, at",
    [
        ("2026-11-09", "2026-11-08", paid_in(external_id="TR-1")),
        ("2026-11-11", "2026-11-12", sending(external_id="TR-1", **UNNAMED)),
    ],
    ids=["a-receipt", "a-sending"],
)
def test_a_row_is_offered_the_nearest_of_many_that_share_its_reference(
    first: str, second: str, at: ItemFacts
) -> None:
    sends = at.direction == "out"
    other = paid_in if sends else sending
    others: list[ItemFacts] = [
        replace(
            other(external_id="TR-1", booked_on=first if seq < 9 else second),
            seq=seq,
            item_id=uid(seq),
        )
        for seq in range(3, 15)
    ]
    row = replace(at, seq=1, item_id=uid(1))

    outcomes = matched(row, *others)

    offered_ids = [found.item_id for found in outcomes[1].candidates]
    assert len(offered_ids) == CANDIDATES_PER_ITEM
    assert offered_ids[:6] == [uid(seq) for seq in range(3, 9)]
    assert set(offered_ids[6:]) < {uid(seq) for seq in range(9, 15)}


def test_the_searches_cover_each_rules_days() -> None:
    wanted = searches(
        [
            cash(1, external_id="T-1"),
            cash(2, booked_on="2026-11-20"),
            received(3),
            stated(4, kind="balance_snapshot"),
            cash(5, accounts={}),
        ]
    )

    assert wanted.moved == [
        SearchedQuantity(
            CURRENT, GEL, Decimal("-100.00"), date(2026, 11, 7), date(2026, 11, 23)
        ),
        SearchedQuantity(
            SAVINGS, GEL, Decimal("100.00"), date(2026, 11, 7), date(2026, 11, 13)
        ),
    ]
    assert wanted.stood == [
        SearchedQuantity(
            CURRENT, GEL, Decimal("100.00"), date(2026, 11, 7), date(2026, 11, 13)
        )
    ]
    assert wanted.receipts == [
        SearchedQuantity(
            SAVINGS, GEL, Decimal("100.00"), date(2026, 10, 31), date(2026, 11, 10)
        )
    ]
    assert wanted.external_ids == [(CURRENT, "T-1")]


# What the owner has decided (docs/import-pipeline.md#what-a-decision-changes).

SKIP = Decision("skip", 2, reason="Not mine")
CREATED = Decision("create", 2)


def linked_to(target: UUID) -> Decision:
    return Decision("link", 2, Target(TargetKind.OPERATION, target))


def paired(*seqs: int, decision: Decision = CREATED) -> dict[int, Decision]:
    first, second = seqs
    return {
        first: replace(decision, with_seq=second),
        second: replace(decision, with_seq=first),
    }


PAID = Records(
    legs=[leg(RECORD, "-100.00", of="cash_out")],
    sources=[SourceRef(RECORD, CURRENT, "T-1")],
)


def test_a_decided_link_withdraws_a_rivals_proposal() -> None:
    items = [cash(1, external_id="T-1"), cash(2, amount="70")]

    undecided = matched(*items, records=PAID)
    decided = matched(*items, records=PAID, decisions={2: linked_to(RECORD)})

    assert undecided[1].proposal == link(RECORD)
    assert decided[1].proposal is None
    assert candidates(decided)[1] == [record(Rule.EXTERNAL_ID)]


def test_what_a_decided_link_states_is_offered_to_no_other_row() -> None:
    items = [cash(1), cash(2)]
    records = Records(legs=PAID.legs)

    undecided = matched(*items, records=records)
    decided = matched(*items, records=records, decisions={1: linked_to(RECORD)})

    assert candidates(undecided)[2] == [record(Rule.SAME_AMOUNT)]
    assert proposals(decided) == {1: link(RECORD), 2: create()}


@pytest.mark.parametrize(
    "decision", [SKIP, CREATED, linked_to(OTHER_RECORD)], ids=["skip", "new", "other"]
)
def test_a_rival_decided_otherwise_leaves_the_record_to_the_other_claimant(
    decision: Decision,
) -> None:
    items = [cash(1, external_id="T-1"), cash(2, external_id="T-1")]

    undecided = matched(*items, records=PAID)
    decided = matched(*items, records=PAID, decisions={2: decision})

    assert proposals(undecided) == {1: None, 2: None}
    assert decided[1].proposal == link(RECORD)


def test_a_skipped_item_keeps_its_records_and_gets_no_proposal() -> None:
    items = [cash(1, external_id="T-1"), cash(2, amount="70")]

    outcomes = matched(*items, records=PAID, decisions={1: SKIP, 2: SKIP})

    assert proposals(outcomes) == {1: None, 2: None}
    assert candidates(outcomes)[1] == [record(Rule.EXTERNAL_ID)]


def test_a_skipped_sending_no_longer_holds_back_a_cash_in() -> None:
    items = [sent(1), cash(2, "in", account_ref="savings")]

    skipped = matched(*items, decisions={1: SKIP})

    assert matched(*items)[2].candidates == (other_leg(1),)
    assert skipped[2] == Outcome(uid(2), (), create())
    # The owner may still change their mind.
    assert skipped[1] == Outcome(uid(1), (other_leg(2),), None)


def test_a_skipped_leg_keeps_its_own_possible_legs_and_is_no_others() -> None:
    items = [sent(1, **UNNAMED), received(2, **UNNAMED), received(3, **UNNAMED)]

    outcomes = matched(*items, decisions={2: SKIP})

    assert candidates(outcomes) == {
        1: [other_leg(3)],
        2: [other_leg(1)],
        3: [other_leg(1)],
    }
    # A pair the owner joined is taken.
    taken = matched(*items, decisions={2: SKIP, **paired(1, 3)})
    assert candidates(taken)[2] == []


def test_two_legs_skipped_as_a_pair_are_each_others_possible_leg() -> None:
    items = [sent(1), received(2)]

    outcomes = matched(*items, decisions=paired(1, 2, decision=SKIP))

    assert outcomes == {
        1: Outcome(uid(1), (other_leg(2),), None),
        2: Outcome(uid(2), (other_leg(1),), None),
    }


def test_a_balance_linked_to_its_snapshot_keeps_it_as_a_candidate() -> None:
    snapshots = [
        RecordedSnapshot(target, CURRENT, GEL, Decimal(100), date(2026, 11, day))
        for target, day in ((RECORD, 10), (OTHER_RECORD, 11))
    ]
    kind = TargetKind.BALANCE_SNAPSHOT
    decision = replace(CREATED, decision="link", target=Target(kind, RECORD))
    items = [stated(seq, kind="balance_snapshot") for seq in (1, 2)]

    outcomes = matched(
        *items, records=Records(snapshots=snapshots), decisions={1: decision}
    )

    here, other = (
        record(Rule.SAME_AMOUNT, target, kind) for target in (RECORD, OTHER_RECORD)
    )
    assert candidates(outcomes) == {1: [here, other], 2: [other]}
    assert outcomes[1].proposal == link(RECORD)


def test_a_sending_created_alone_still_holds_back_its_possible_receipt() -> None:
    """The owner called it a pending transfer, which says nothing of the cash_in."""
    items = [sent(1), cash(2, "in", account_ref="savings")]

    outcomes = matched(*items, decisions={1: CREATED})

    assert outcomes[2] == Outcome(uid(2), (other_leg(1),), None)


def test_a_pair_the_owner_joined_is_no_other_items_possible_leg() -> None:
    """One sending and two equal receipts: the owner chose the second."""
    items = [
        sent(1, counter_account_ref=None),
        received(2, counter_account_ref=None),
        received(3, counter_account_ref=None),
    ]

    undecided = matched(*items)
    decided = matched(*items, decisions=paired(1, 3))

    assert candidates(undecided)[1] == [other_leg(2), other_leg(3)]
    assert proposals(decided) == {1: create(3), 2: None, 3: create(1)}
    assert candidates(decided) == {1: [], 2: [], 3: []}


def test_a_leg_decided_alone_is_joined_to_none_but_still_offered() -> None:
    items = [sent(1), received(2)]

    outcomes = matched(*items, decisions={1: CREATED})

    assert proposals(matched(*items)) == {1: create(2), 2: create(1)}
    assert outcomes[2] == Outcome(uid(2), (other_leg(1),), None)


def test_two_legs_with_one_reference_decided_alone_are_not_joined() -> None:
    items = [sent(1, external_id="TR-7"), received(2, external_id="TR-7")]

    outcomes = matched(*items, decisions={1: CREATED, 2: linked_to(RECORD)})

    assert proposals(outcomes) == {1: None, 2: link(RECORD)}


def test_a_link_of_a_pair_to_a_pending_transfer_keeps_what_its_receipt_states() -> None:
    records = Records(pending=[pending(RECORD), pending(OTHER_RECORD)])
    items = [sent(1), received(2, booked_on="2026-11-12")]

    outcomes = matched(
        *items, records=records, decisions=paired(1, 2, decision=linked_to(RECORD))
    )

    assert outcomes[1].proposal == link(RECORD, 2, received_on="2026-11-12", revision=1)
    assert outcomes[2].proposal == link(RECORD, 1, received_on="2026-11-12", revision=1)


def test_a_row_decided_otherwise_stands_in_no_pairs_way() -> None:
    """Row 3 could be the transfer's sending, until the owner says it is not."""
    records = Records(
        legs=[
            leg(RECORD, "-100.00", role="transfer_out"),
            leg(RECORD, "100.00", account=SAVINGS, role="transfer_in", number=2),
        ],
        sources=[SourceRef(RECORD, SAVINGS, "TR-1")],
    )
    items = [sent(1), received(2, external_id="TR-1"), cash(3)]

    undecided = matched(*items, records=records)
    decided = matched(*items, records=records, decisions={3: CREATED})

    assert undecided[1].proposal is None
    assert decided[1].proposal == link(RECORD, 2)


# Which legs the owner may join.


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (sent(1), received(2)),
        (sent(1), received(2, booked_on="2026-11-20")),
        (sent(1), received(2, amount="98")),
        (sent(1, **UNNAMED), received(2, **UNNAMED)),
        (sent(1, **UNNAMED), received(2, amount="98", **UNNAMED)),
        (sent(1), received(2, booked_on="2026-11-21")),
        (sent(1), received(2, booked_on="2026-11-09")),
        (sent(1), received(2, amount="101")),
        (sent(1), received(2, currency="USD")),
        (sent(1), received(2, account_ref="broker")),
        (sent(1), received(2, account_ref="current")),
        (sent(1), received(2, counter_account_ref="broker")),
        (sent(1), received(2, currency=None)),
        (sent(1), sent(2, account_ref="savings")),
        (sent(1), exchanged(2, "in", "GEL", account_ref="savings")),
        (exchanged(1, "out", "GEL"), exchanged(2, "in", "USD")),
        (
            exchanged(1, "out", "GEL"),
            exchanged(2, "in", "USD", booked_on="2026-11-13"),
        ),
        (
            exchanged(1, "out", "GEL"),
            exchanged(2, "in", "USD", booked_on="2026-11-14"),
        ),
        (exchanged(1, "out", "GEL"), exchanged(2, "in", "GEL")),
        (
            exchanged(1, "out", "GEL", counter_account_ref="broker"),
            exchanged(2, "in", "USD"),
        ),
        (sent(1), cash(2, "in", account_ref="savings", external_id="X")),
    ],
    ids=[
        "named",
        "ten-days-later",
        "named-with-a-fee",
        "unnamed",
        "unnamed-with-a-fee",
        "eleven-days-later",
        "received-before-sent",
        "more-received",
        "another-asset",
        "not-the-named-account",
        "one-account",
        "names-a-third-account",
        "no-asset",
        "two-sendings",
        "two-types",
        "exchange",
        "exchange-three-days-apart",
        "exchange-four-days-apart",
        "exchange-of-one-currency",
        "exchange-that-names-a-third-account",
        "a-cash-in",
    ],
)
def test_the_owner_may_join_exactly_the_legs_matching_joins_or_offers(
    first: ItemFacts, second: ItemFacts
) -> None:
    outcomes = matched(first, second)
    joined = outcomes[1].proposal == create(2)
    offered_legs = {found.item_id for found in outcomes[1].candidates}
    # A cash_in may be a receipt, but a join takes one type: the owner edits it.
    offered = second.item_id in offered_legs and second.is_leg

    assert may_join(first, second) == (joined or offered)
    assert may_join(second, first) == may_join(first, second)


@pytest.mark.parametrize("shared", [{"external_id": "X-1"}, {"rows": [Row("x")]}])
def test_shared_evidence_joins_legs_that_one_operation_can_post(shared: Json) -> None:
    sending = sent(1, **shared)

    assert may_join(sending, received(2, booked_on="2026-12-24", **shared))
    assert may_join(
        sending, received(2, amount="98", counter_account_ref="broker", **shared)
    )
    assert not may_join(sending, received(2, amount="101", **shared))
    assert not may_join(sending, received(2, booked_on="2026-11-09", **shared))
    assert not may_join(sending, received(2, currency="USD", **shared))
    assert may_join(
        exchanged(1, "out", "GEL", **shared),
        exchanged(2, "in", "USD", booked_on="2026-12-24", **shared),
    )
    assert not may_join(
        exchanged(1, "out", "GEL", **shared), exchanged(2, "in", "GEL", **shared)
    )
