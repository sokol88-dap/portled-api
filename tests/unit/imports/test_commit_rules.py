"""What an import's commit posts (docs/import-pipeline.md#commit): the decision that
stands for each item, the ledger command it becomes, and the order of the postings."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from src.catalog.core.deposit_terms import DepositTerms, ExpectedPayment
from src.common.errors import InvalidFields, UnresolvedItems
from src.imports.core.checks import DraftContext
from src.imports.core.commit import (
    Completion,
    NewTerms,
    Posting,
    Receipt,
    Standing,
    Stated,
    Unit,
    accepted,
    cash_currencies,
    colliding_terms,
    completion,
    outdated,
    posting,
    reproposed,
    units,
)
from src.imports.core.commit_order import in_order
from src.imports.core.facts import Assets, ItemContext, item_facts
from src.imports.core.matching import (
    Decision,
    Outcome,
    ProposedDecision,
    Target,
    TargetKind,
)
from src.imports.core.results import DraftItem, Fragment, MergedItem, evidence_of
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    DisclosedAmount,
    Dividend,
    Fee,
    FiatAsset,
    Fx,
    FxLeg,
    IncomeComponents,
    Interest,
    ItemisedFee,
    RecordSnapshot,
    Release,
    Restrict,
    Sell,
    TaxWithheld,
    Transfer,
)
from src.ledger.core.corrections import Correction

type Json = dict[str, Any]

CURRENT, SAVINGS, THIRD = UUID(int=101), UUID(int=102), UUID(int=103)
GEL, USD, SHARE = UUID(int=201), UUID(int=202), UUID(int=203)
RECORD = Target(TargetKind.OPERATION, UUID(int=301))
ASSETS = Assets({"GEL": GEL, "USD": USD}, {"XS0000000017": SHARE})
ACCOUNTS = {"current": CURRENT, "savings": SAVINGS, "third": THIRD}
BOOKED = date(2026, 11, 10)
CREATE = ProposedDecision(decision="create")
ROW = Fragment(ref="r1", kind="rows", locator="rows:1", text="a row", ocr=False)


def item_id(seq: int) -> UUID:
    return UUID(int=seq)


def stated(seq: int = 1, **fields: object) -> Stated:
    """A payment of 100 GEL from the current account, unless ``fields`` say
    otherwise."""
    item = DraftItem.model_validate(
        {
            "item_no": 1,
            "kind": "operation",
            "type": "cash_out",
            "account_ref": "current",
            "booked_on": "2026-11-10",
            "amount": "100",
            "currency": "GEL",
            "direction": "out",
            "evidence": [
                {"fields": ["amount"], "fragment_refs": ["r1"], "excerpt": "a row"}
            ],
            **fields,
        }
    )
    entry = MergedItem(seq, 1, item, evidence_of(item))
    context = ItemContext(DraftContext({}, {}, frozenset()), ACCOUNTS, ASSETS)
    return Stated(item, item_facts(item_id(seq), entry, {"r1": ROW}, context))


def planned(*legs: Stated, adopt_as_opening: bool = False) -> Posting:
    by_seq = {leg.facts.seq: leg for leg in legs}
    unit = Unit(
        tuple(by_seq), "create", is_decided=True, adopt_as_opening=adopt_as_opening
    )
    return posting(unit, by_seq, ASSETS, "statement.csv")


def refused(*legs: Stated) -> list[tuple[str, str]]:
    with pytest.raises(InvalidFields) as refusal:
        planned(*legs)
    return list(refusal.value.fields)


# Which decision stands.


def standing(
    proposal: ProposedDecision | None = CREATE,
    *,
    seq: int = 1,
    is_blocked: bool = False,
    kind: str = "operation",
) -> Standing:
    return Standing(item_id(seq), kind, is_blocked, proposal)


def joined(first: int, second: int) -> dict[int, Standing]:
    return {
        seq: standing(
            ProposedDecision(decision="create", with_item_id=item_id(other)), seq=seq
        )
        for seq, other in ((first, second), (second, first))
    }


def unresolved(
    items: Mapping[int, Standing], decisions: Mapping[int, Decision]
) -> list[UUID]:
    with pytest.raises(UnresolvedItems) as refusal:
        units(items, decisions)
    return list(refusal.value.item_ids)


def test_a_clear_item_nobody_decided_takes_its_proposal() -> None:
    link = ProposedDecision(
        decision="link",
        target_id=RECORD.id,
        received_on=BOOKED,
        expected_revision=3,
    )

    found = units({1: standing(), 2: standing(link, seq=2)}, {})

    assert found == [
        Unit((1,), "create", is_decided=False),
        Unit(
            (2,),
            "link",
            is_decided=False,
            target=RECORD,
            receipt=Receipt(BOOKED, 3),
        ),
    ]


def test_an_item_with_a_blocking_issue_or_no_proposal_is_unresolved() -> None:
    items = {
        1: standing(),
        2: standing(seq=2, is_blocked=True),
        3: standing(None, seq=3),
    }

    assert unresolved(items, {}) == [item_id(2), item_id(3)]


def test_the_owners_decision_stands_over_an_issue_and_a_proposal() -> None:
    items = {
        1: standing(None, is_blocked=True),
        2: standing(seq=2),
        3: standing(None, seq=3, kind="contract_terms"),
    }
    terms = Target(TargetKind.DEPOSIT_TERMS, UUID(int=9))
    decisions = {
        1: Decision("create", 2, adopt_as_opening=True),
        2: Decision("skip", 2, reason="Not mine"),
        3: Decision("link", 2, terms),
    }

    assert units(items, decisions) == [
        Unit((1,), "create", is_decided=True, adopt_as_opening=True),
        Unit((2,), "skip", is_decided=True),
        Unit((3,), "link", is_decided=True, target=terms),
    ]


def test_a_decided_link_keeps_the_receipt_the_last_matching_found() -> None:
    found = ProposedDecision(
        decision="link", target_id=RECORD.id, received_on=BOOKED, expected_revision=2
    )

    [unit] = units({1: standing(found)}, {1: Decision("link", 2, RECORD)})

    assert unit.receipt == Receipt(BOOKED, 2)


def test_a_joined_pair_is_one_unit_and_clear_only_when_both_legs_are() -> None:
    items = joined(1, 2)

    assert units(items, {}) == [Unit((1, 2), "create", is_decided=False)]
    items[2] = replace(items[2], is_blocked=True)
    assert unresolved(items, {}) == [item_id(1), item_id(2)]


def test_a_pair_the_owner_joined_is_one_unit() -> None:
    items = {1: standing(None), 2: standing(None, seq=2)}
    decisions = {
        1: Decision("create", 2, with_seq=2),
        2: Decision("create", 2, with_seq=1),
    }

    assert units(items, decisions) == [Unit((1, 2), "create", is_decided=True)]


def test_only_an_accepted_proposal_becomes_a_decision_of_the_commit() -> None:
    items = {
        **joined(1, 2),
        3: standing(ProposedDecision(decision="link", target_id=RECORD.id), seq=3),
        4: standing(None, seq=4),
    }
    found = units(items, {4: Decision("skip", 2, reason="Not mine")})

    assert accepted(found, 5) == {
        1: Decision("create", 5, with_seq=2),
        2: Decision("create", 5, with_seq=1),
        3: Decision("link", 5, RECORD),
    }


# Whether matching still says what the decisions rest on.


def outcome(seq: int, proposal: ProposedDecision | None) -> Outcome:
    return Outcome(item_id(seq), (), proposal)


def test_only_a_changed_proposal_of_an_undecided_item_is_outdated() -> None:
    link = ProposedDecision(decision="link", target_id=RECORD.id)
    items = {seq: standing(seq=seq) for seq in (1, 2, 3)}
    found = units(items, {3: Decision("create", 2)})

    changed = outdated(
        found, items, [outcome(1, CREATE), outcome(2, link), outcome(3, link)]
    )

    assert changed.undecided == (item_id(2),)
    assert not changed.receipts


def test_an_undecided_item_is_named_when_its_proposal_comes_goes_or_changes() -> None:
    link = ProposedDecision(decision="link", target_id=RECORD.id)
    items = {
        1: standing(None),
        2: standing(seq=2),
        3: standing(seq=3),
        4: standing(seq=4),
        5: standing(seq=5),
    }
    now = [
        outcome(1, link),
        outcome(2, None),
        outcome(3, link),
        outcome(4, CREATE),
        outcome(5, link),
    ]

    changed = reproposed(items, {5: Decision("create", 2)}, now)

    assert changed == {item_id(1), item_id(2), item_id(3)}


def test_a_decided_links_receipt_that_matching_no_longer_finds_is_outdated() -> None:
    def receipt(revision: int) -> ProposedDecision:
        return ProposedDecision(
            decision="link",
            target_id=RECORD.id,
            received_on=BOOKED,
            expected_revision=revision,
        )

    items = {1: standing(receipt(1))}
    found = units(items, {1: Decision("link", 2, RECORD)})

    same = outdated(found, items, [outcome(1, receipt(1))])
    changed = outdated(found, items, [outcome(1, receipt(2))])

    assert not same
    assert changed.receipts and changed.undecided == ()


# What an item becomes.


@pytest.mark.parametrize(
    ("fields", "command"),
    [
        ({}, CashOut(CURRENT, GEL, Decimal(100), BOOKED)),
        (
            {"type": "cash_in", "direction": "in", "amount": "12.50"},
            CashIn(CURRENT, GEL, Decimal("12.50"), BOOKED),
        ),
        ({"amount": "-100"}, CashOut(CURRENT, GEL, Decimal(100), BOOKED)),
        (
            {"booked_on": None, "value_on": "2026-11-12"},
            CashOut(CURRENT, GEL, Decimal(100), date(2026, 11, 12)),
        ),
        (
            {
                "type": "cash_in",
                "direction": "in",
                "amount": None,
                "currency": None,
                "asset_hint": "XS0000000017",
                "quantity": "3",
            },
            CashIn(CURRENT, SHARE, Decimal(3), BOOKED),
        ),
        (
            {"type": "transfer", "counter_account_ref": "savings"},
            Transfer(CURRENT, SAVINGS, GEL, Decimal(100), BOOKED),
        ),
        ({"type": "fee"}, Fee(CURRENT, GEL, Decimal(100), BOOKED)),
        ({"type": "tax_withheld"}, TaxWithheld(CURRENT, GEL, Decimal(100), BOOKED)),
        (
            {"type": "interest", "direction": "in"},
            Interest(CURRENT, GEL, Decimal(100), BOOKED),
        ),
        (
            {
                "type": "dividend",
                "direction": "in",
                "amount": "85",
                "asset_hint": "XS0000000017",
                "components": [
                    {"component": "gross", "amount": "100", "currency": "GEL"},
                    {"component": "withholding", "amount": "-10", "currency": "GEL"},
                    {"component": "fee", "amount": "5", "currency": "GEL"},
                ],
            },
            Dividend(
                CURRENT,
                GEL,
                Decimal(85),
                BOOKED,
                IncomeComponents(
                    DisclosedAmount(GEL, Decimal(100)),
                    (DisclosedAmount(GEL, Decimal(10)),),
                    (DisclosedAmount(GEL, Decimal(5)),),
                ),
                related_asset_id=SHARE,
            ),
        ),
        (
            {"type": "buy", "asset_hint": "XS0000000017", "quantity": "4"},
            Buy(
                custody_account_id=CURRENT,
                asset_id=SHARE,
                units=Decimal(4),
                cash_account_id=CURRENT,
                trade_currency=FiatAsset(GEL, "GEL"),
                trade_amount=Decimal(100),
                trade_on=BOOKED,
            ),
        ),
        (
            {
                "type": "sell",
                "direction": "in",
                "asset_hint": "XS0000000017",
                "quantity": "-4",
            },
            Sell(
                custody_account_id=CURRENT,
                asset_id=SHARE,
                units=Decimal(4),
                cash_account_id=CURRENT,
                cash_asset_id=GEL,
                proceeds=Decimal(100),
                trade_on=BOOKED,
            ),
        ),
        (
            {"type": "restrict", "direction": None, "description": "Card hold"},
            Restrict(CURRENT, GEL, Decimal(100), BOOKED, "Card hold"),
        ),
        (
            {"type": "release", "direction": None},
            Release(CURRENT, GEL, Decimal(100), BOOKED, "a row"),
        ),
    ],
    ids=[
        "payment",
        "credit",
        "negative-amount",
        "value-date",
        "units",
        "pending-transfer",
        "fee",
        "tax",
        "interest",
        "net-dividend",
        "buy",
        "sell",
        "restrict",
        "release-without-description",
    ],
)
def test_an_item_becomes_the_command_of_its_type(fields: Json, command: object) -> None:
    assert planned(stated(**fields)).record == command


SENDING: Json = {"type": "transfer"}
RECEIVING: Json = {"type": "transfer", "account_ref": "savings", "direction": "in"}


def test_a_joined_transfer_is_one_operation_with_each_legs_own_date() -> None:
    sent = stated(1, **SENDING)
    received = stated(2, **RECEIVING, booked_on="2026-11-12")

    expected = Transfer(CURRENT, SAVINGS, GEL, Decimal(100), BOOKED, date(2026, 11, 12))

    assert planned(sent, received).record == expected
    # Whichever leg the document lists first.
    first = stated(1, **RECEIVING, booked_on="2026-11-12")
    assert planned(first, stated(2, **SENDING)).record == expected


def test_a_smaller_receipt_posts_the_difference_as_a_fee_at_the_sender() -> None:
    sent = stated(1, **SENDING)
    received = stated(2, **RECEIVING, amount="97.50")

    assert planned(sent, received).record == Transfer(
        CURRENT,
        SAVINGS,
        GEL,
        Decimal("97.50"),
        BOOKED,
        BOOKED,
        fees=(ItemisedFee(CURRENT, GEL, Decimal("2.50")),),
    )


def test_a_joined_exchange_keeps_each_legs_amount_and_date() -> None:
    given = stated(1, type="fx")
    got = stated(
        2,
        type="fx",
        direction="in",
        currency="USD",
        amount="37",
        booked_on="2026-11-11",
    )

    assert planned(given, got).record == Fx(
        FxLeg(CURRENT, GEL, Decimal(100), BOOKED),
        FxLeg(CURRENT, USD, Decimal(37), date(2026, 11, 11)),
    )


def balance(seq: int = 1, **fields: object) -> Stated:
    given: Json = {
        "kind": "balance_snapshot",
        "type": None,
        "direction": None,
        "amount": "-20",
        "document_date": "2026-11-30",
        **fields,
    }
    return stated(seq, **given)


@pytest.mark.parametrize(
    ("role", "adopted", "on", "purpose"),
    [
        ("closing", False, BOOKED, "statement"),
        (None, False, BOOKED, "statement"),
        ("opening", False, date(2026, 11, 9), "statement"),
        ("opening", True, date(2026, 11, 9), "opening"),
        ("closing", True, BOOKED, "opening"),
    ],
)
def test_a_balance_is_observed_at_the_end_of_a_day(
    role: str | None, adopted: bool, on: date, purpose: Any
) -> None:
    """One at the start of a day is the end of the day before
    (docs/accounting.md#statement-checkpoints)."""
    found = planned(balance(balance_role=role), adopt_as_opening=adopted)

    assert found.record == RecordSnapshot(
        CURRENT,
        GEL,
        on,
        Decimal(-20),
        purpose,
        "statement.csv",
        document_date=date(2026, 11, 30),
        adopt_as_opening=adopted,
    )


def terms(**fields: object) -> Stated:
    given: Json = {
        "effective_on": "2026-11-10",
        "rate": "4.25",
        "rate_unit": "percent_per_year",
        **fields,
    }
    return stated(
        kind="contract_terms",
        type=None,
        direction=None,
        amount=None,
        currency=None,
        booked_on=None,
        terms=given,
    )


def test_contract_terms_keep_their_top_ups_as_the_document_words_them() -> None:
    """The API never interprets text (ADR-0024)."""
    found = planned(
        terms(
            maturity_on="2027-11-10",
            compounding="monthly",
            top_ups="in the first 30 days",
            renewal="automatic",
            early_withdrawal="with_penalty",
            expected_payments=[
                {
                    "due_on": "2027-11-10",
                    "amount": "80",
                    "currency": "GEL",
                    "kind": "interest",
                }
            ],
        )
    )

    assert found.record == NewTerms(
        CURRENT,
        DepositTerms(
            effective_on=BOOKED,
            rate=Decimal("4.25"),
            rate_unit="percent_per_year",
            maturity_on=date(2027, 11, 10),
            compounding="monthly",
            top_ups=None,
            renewal="automatic",
            early_withdrawal="with_penalty",
            notes="in the first 30 days",
            expected_payments=(
                ExpectedPayment(date(2027, 11, 10), Decimal(80), "GEL", "interest"),
            ),
        ),
    )


# What can't be posted.

NET: Json = {"type": "interest", "direction": "in", "amount": "90"}
GROSS: Json = {"component": "gross", "amount": "100", "currency": "GEL"}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (stated(account_ref="unknown"), [("account_id", "missing")]),
        (stated(account_ref=None), [("account_id", "missing")]),
        (stated(booked_on=None), [("booked_on", "missing")]),
        (stated(booked_on="2026-02-30"), [("booked_on", "invalid_date")]),
        (
            stated(booked_on=None, value_on="2026-02-30"),
            [("value_on", "invalid_date")],
        ),
        (stated(document_date="2026-02-30"), [("document_date", "invalid_date")]),
        (stated(amount=None), [("amount", "missing")]),
        (stated(amount="1" * 21), [("amount", "scale_exceeded")]),
        (stated(amount="0"), [("amount", "not_positive")]),
        (stated(currency=None), [("currency", "missing")]),
        (stated(currency="ZZZ"), [("currency", "unknown_currency")]),
        (stated(direction=None), [("direction", "missing")]),
        (stated(direction="in"), [("direction", "not_applicable")]),
        (
            stated(amount=None, currency=None, asset_hint="Share S", quantity="1"),
            [("asset_hint", "unknown_asset")],
        ),
        (
            stated(type="dividend", direction="in", asset_hint="Share S"),
            [("asset_hint", "unknown_asset")],
        ),
        (
            stated(type="interest", direction="in", asset_hint="Bond B", amount=None),
            [("amount", "missing"), ("asset_hint", "unknown_asset")],
        ),
        (
            stated(type="buy"),
            [("asset_hint", "missing"), ("quantity", "missing")],
        ),
        (
            stated(type="buy", asset_hint="XS0000000017", quantity="0"),
            [("quantity", "not_positive")],
        ),
        (
            stated(type="buy", currency=None, asset_hint="Share S", quantity="1"),
            [("currency", "missing"), ("asset_hint", "unknown_asset")],
        ),
        (stated(type="transfer"), [("counter_account_id", "missing")]),
        (
            stated(type="transfer", counter_account_ref="current"),
            [("counter_account_id", "same_account")],
        ),
        (stated(type="fx"), [("with_item_id", "missing")]),
        (stated(components=[GROSS]), [("components", "not_applicable")]),
        (stated(**NET, components=[GROSS]), [("components", "not_applicable")]),
        (balance(currency=None), [("currency", "missing")]),
        (
            balance(balance_role="opening", booked_on="0001-01-01"),
            [("booked_on", "invalid_date")],
        ),
        (
            terms(effective_on=None, rate=None, rate_unit=None),
            [
                ("terms.effective_on", "missing"),
                ("terms.rate", "missing"),
                ("terms.rate_unit", "missing"),
            ],
        ),
        (
            terms(rate="4.123456789", maturity_on="2027-02-30"),
            [
                ("terms.maturity_on", "invalid_date"),
                ("terms.rate", "scale_exceeded"),
            ],
        ),
        (
            stated(kind="contract_terms", type=None, direction=None),
            [("terms", "missing")],
        ),
        (
            terms(
                expected_payments=[
                    {
                        "due_on": "2027-02-30",
                        "amount": "1" * 21,
                        "currency": "ZZZ",
                        "kind": "interest",
                    }
                ]
            ),
            [
                ("terms.expected_payments.0.due_on", "invalid_date"),
                ("terms.expected_payments.0.amount", "scale_exceeded"),
                ("terms.expected_payments.0.currency", "unknown_currency"),
            ],
        ),
    ],
    ids=[
        "unmapped-account",
        "no-account",
        "no-date",
        "no-calendar-date",
        "no-calendar-value-date",
        "no-calendar-document-date",
        "no-amount",
        "too-many-digits",
        "zero",
        "no-currency",
        "unknown-currency",
        "no-direction",
        "direction-against-type",
        "unknown-asset",
        "dividend-on-an-unknown-asset",
        "interest-on-an-unknown-asset",
        "trade-without-units",
        "trade-of-nothing",
        "trade-without-currency",
        "sending-to-nowhere",
        "sending-to-itself",
        "lone-exchange-leg",
        "components-of-a-payment",
        "components-that-are-not-net",
        "balance-without-currency",
        "balance-before-every-day",
        "terms-without-a-rate",
        "terms-with-invalid-values",
        "no-terms",
        "terms-with-an-invalid-payment",
    ],
)
def test_what_cannot_be_posted_names_the_item_and_the_field(
    item: Stated, expected: Sequence[tuple[str, str]]
) -> None:
    assert refused(item) == [
        (f"items.{item_id(1)}.{field}", reason) for field, reason in expected
    ]


UNITS: Json = {"asset_hint": "XS0000000017", "quantity": "4"}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (stated(currency="USD"), {"USD"}),
        (stated(type="buy", currency="USD", **UNITS), {"USD"}),
        (
            stated(type="dividend", direction="in", currency="USD", **UNITS),
            {"USD"},
        ),
        (balance(currency="USD"), {"USD"}),
        (stated(type="transfer", currency="USD", **UNITS), set[str]()),
        (stated(type="restrict", currency="USD", **UNITS), set[str]()),
        (balance(currency="USD", **UNITS), set[str]()),
        (
            stated(kind="contract_terms", type=None, direction=None, currency="USD"),
            set[str](),
        ),
        (stated(currency="ZZZ"), set[str]()),
        (stated(currency=None), set[str]()),
    ],
    ids=[
        "payment",
        "trade",
        "cash-income",
        "cash-balance",
        "transfer-of-units",
        "restriction-of-units",
        "balance-of-units",
        "terms",
        "unknown-currency",
        "no-currency",
    ],
)
def test_only_the_currency_of_cash_needs_an_asset(
    item: Stated, expected: set[str]
) -> None:
    assert cash_currencies([item.item]) == expected


def test_a_refused_pair_names_the_leg_at_fault() -> None:
    sent = stated(1, **SENDING, account_ref=None)
    received = stated(2, **RECEIVING, booked_on=None)

    assert refused(sent, received) == [
        (f"items.{item_id(1)}.account_id", "missing"),
        (f"items.{item_id(2)}.booked_on", "missing"),
    ]


def test_a_ledger_refusal_names_the_item_and_its_own_field() -> None:
    sent = stated(1, **SENDING)
    received = stated(2, **RECEIVING, booked_on=None, value_on="2026-11-12")

    found = planned(sent, received)

    assert found.path("sent_on") == f"items.{item_id(1)}.booked_on"
    assert found.path("received_on") == f"items.{item_id(2)}.value_on"
    # A field that no item states is the first item's.
    assert found.path("lots") == f"items.{item_id(1)}.lots"


# A receipt, and the order.


def order_of(
    *postings: Posting, unexplained: Collection[tuple[UUID, UUID]] = ()
) -> list[int]:
    return [each.seq for each in in_order(postings, {GEL, USD}, unexplained)]


def test_a_receipt_completes_the_recorded_transfer_as_it_was_recorded() -> None:
    recorded = Transfer(
        CURRENT,
        SAVINGS,
        GEL,
        Decimal(100),
        BOOKED,
        fees=(ItemisedFee(CURRENT, GEL, Decimal(1)),),
    )
    unit = Unit(
        (1,),
        "link",
        is_decided=False,
        target=RECORD,
        receipt=Receipt(date(2026, 11, 14), 3),
    )
    received = stated(1, **RECEIVING, booked_on="2026-11-14")

    found = completion(unit, recorded, {1: received})

    assert isinstance(found.record, Completion)
    assert found.record.operation_id == RECORD.id
    assert found.record.correction == Correction(
        3,
        "The receipt is documented by an imported statement.",
        replace(recorded, received_on=date(2026, 11, 14)),
    )
    assert found.path("received_on") == f"items.{item_id(1)}.booked_on"


def test_postings_go_by_day_and_within_a_day_what_brings_units_goes_first() -> None:
    """A statement lists its newest row first as often as its oldest."""
    share: Json = {"asset_hint": "XS0000000017", "quantity": "4"}
    listed = [
        stated(1, booked_on="2026-11-11", type="cash_in", direction="in"),
        stated(2),
        stated(3, type="sell", direction="in", **share),
        stated(4, type="transfer", counter_account_ref="savings"),
        stated(5, type="buy", **share),
        stated(6, type="interest", direction="in"),
        stated(7, type="cash_in", direction="in"),
        balance(seq=8),
        stated(9, booked_on="2026-11-09"),
    ]

    assert order_of(*(planned(item) for item in listed)) == [9, 8, 6, 7, 5, 4, 3, 2, 1]


def units_leg(
    seq: int, type_: str, direction: str, account: str, **fields: Any
) -> Stated:
    """One leg that moves 4 units, unless ``fields`` say otherwise."""
    given: Json = {
        "type": type_,
        "direction": direction,
        "account_ref": account,
        "amount": None,
        "currency": None,
        "asset_hint": "XS0000000017",
        "quantity": "4",
        **fields,
    }
    return stated(seq, **given)


def transfer(seq: int, sender: str, receiver: str, **fields: Any) -> Posting:
    """Of units, listed from row ``seq`` on."""
    return planned(
        units_leg(seq, "transfer", "out", sender, **fields),
        units_leg(seq + 1, "transfer", "in", receiver, **fields),
    )


def exchange(seq: int, *, sold: Json, got: Json) -> Posting:
    legs = [
        units_leg(at, "fx", direction, "current", **side)
        if "quantity" in side
        else stated(at, type="fx", direction=direction, **side)
        for at, direction, side in ((seq, "out", sold), (seq + 1, "in", got))
    ]
    return planned(*legs)


def test_a_transfer_of_units_waits_for_those_that_bring_them_the_same_day() -> None:
    last, middle, first = (
        transfer(1, "savings", "third"),
        transfer(3, "current", "savings"),
        exchange(5, sold={}, got={"quantity": "4"}),
    )

    assert order_of(last, middle, first) == [5, 3, 1]


def test_an_exchange_waits_for_what_its_units_may_come_from_when_they_leave() -> None:
    """Its cash came first, so its earliest leg says nothing of its units."""
    listed = exchange(1, sold={"quantity": "4", "booked_on": "2026-11-12"}, got={})
    purchase = planned(units_buy(3, "2026-11-11"))
    earlier_sale = planned(
        stated(
            4,
            type="sell",
            direction="in",
            asset_hint="XS0000000017",
            quantity="1",
            booked_on="2026-11-11",
        )
    )
    unrelated = planned(stated(5, booked_on="2026-11-11"))

    # Only what its units need goes before it.
    assert order_of(listed, purchase, earlier_sale, unrelated) == [3, 4, 1, 5]


def units_buy(seq: int, on: str) -> Stated:
    return stated(
        seq, type="buy", asset_hint="XS0000000017", quantity="10", booked_on=on
    )


def test_a_draw_waits_for_the_opening_it_is_counted_from() -> None:
    draws_later = exchange(
        1,
        sold={"quantity": "4", "booked_on": "2026-11-12"},
        got={"booked_on": "2026-11-08"},
    )
    opening = planned(
        balance(
            3,
            balance_role="closing",
            amount=None,
            currency=None,
            asset_hint="XS0000000017",
            quantity="10",
        ),
        adopt_as_opening=True,
    )

    assert order_of(draws_later, opening) == [3, 1]


def test_an_opening_the_rows_do_not_explain_goes_before_all_of_them() -> None:
    """Its units of no lot may have been there before any draw."""
    purchase = planned(units_buy(1, "2026-11-01"))
    closing = planned(
        balance(
            2,
            amount=None,
            currency=None,
            asset_hint="XS0000000017",
            quantity="10",
        ),
        adopt_as_opening=True,
    )

    same_day_sale = planned(
        stated(
            3,
            type="sell",
            direction="in",
            asset_hint="XS0000000017",
            quantity="1",
        )
    )

    # Explained, it is the balance at the end of its day.
    assert order_of(closing, same_day_sale, purchase) == [1, 3, 2]
    assert order_of(purchase, closing, unexplained={(CURRENT, SHARE)}) == [2, 1]
    assert order_of(purchase, closing, unexplained={(SAVINGS, SHARE)}) == [1, 2]


def test_terms_collide_only_on_one_account_and_day() -> None:
    def version(seq: int, on: str, account: str = "current") -> Posting:
        found = terms(effective_on=on)
        return planned(
            stated(
                seq,
                **{
                    **found.item.model_dump(mode="json", exclude={"item_no"}),
                    "account_ref": account,
                },
            )
        )

    first, again = version(1, "2026-11-02"), version(4, "2026-11-02")
    others = [
        version(2, "2026-11-03"),
        version(3, "2026-11-02", "savings"),
        planned(stated(5)),
    ]

    assert colliding_terms([first, *others]) == []
    assert colliding_terms([first, *others, again]) == [
        (f"items.{item_id(seq)}.terms.effective_on", "duplicate_terms")
        for seq in (1, 4)
    ]


def test_cash_is_in_no_lot_so_it_keeps_the_order_of_the_statement() -> None:
    onwards = planned(
        stated(1, **SENDING, account_ref="savings"),
        stated(2, **{**RECEIVING, "account_ref": "third"}),
    )
    first = planned(stated(3, **SENDING), stated(4, **RECEIVING))

    assert order_of(onwards, first) == [1, 3]


def test_units_that_go_round_in_a_day_are_taken_in_the_order_of_the_statement() -> None:
    """No order suits both. What only follows them still waits for them."""
    onwards = transfer(1, "savings", "third")
    there, back = (
        transfer(3, "current", "savings"),
        transfer(5, "savings", "current"),
    )

    assert order_of(back, there, onwards) == [3, 1, 5]


def test_a_long_chain_listed_backwards_is_put_in_order() -> None:
    names = ("current", "savings")
    days = range(1, 29)
    chain = [
        transfer(
            1000 - day,
            names[day % 2],
            names[1 - day % 2],
            booked_on=f"2026-11-{day:02}",
        )
        for day in days
    ]

    assert order_of(*reversed(chain)) == [1000 - day for day in days]
