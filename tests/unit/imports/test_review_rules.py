"""The owner's review of a draft (docs/import-pipeline.md#review): their edits laid
over what was extracted, and which decisions an item or a pair can have and keep."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from src.imports.core.checks import DraftContext
from src.imports.core.facts import Assets, ItemContext, ItemFacts, item_facts
from src.imports.core.matching import Decision, Target, TargetKind
from src.imports.core.results import DraftItem, MergedItem, evidence_of
from src.imports.core.review import (
    decide,
    is_linked_elsewhere,
    refusal,
    still_held,
    with_edits,
)

type Json = dict[str, Any]

CREATE = Decision("create", 2)
SKIP = Decision("skip", 2, reason="Not mine")
RECORD = Target(TargetKind.OPERATION, UUID(int=9))
LINK = Decision("link", 2, RECORD)


def merged(**fields: object) -> MergedItem:
    item = DraftItem.model_validate(
        {
            "item_no": 1,
            "kind": "operation",
            "type": "cash_out",
            "amount": "45.50",
            "direction": "out",
            "evidence": [
                {"fields": ["amount"], "fragment_refs": ["r1"], "excerpt": "45.50"}
            ],
            **fields,
        }
    )
    return MergedItem(1, 1, item, evidence_of(item))


def facts(seq: int, type_: str | None, direction: str, **fields: Any) -> ItemFacts:
    """A leg of 100 between two accounts, or another item with ``fields``."""
    leg = ItemFacts(
        seq=seq,
        item_id=UUID(int=seq),
        kind="operation",
        type=type_,
        direction=direction,
        account="current" if direction == "out" else "savings",
        account_id=None,
        counter=None,
        counter_id=None,
        asset="currency:GEL",
        asset_id=None,
        quantity=Decimal(100),
        units=False,
        day=date(2026, 11, 10),
        external_id=None,
        rows=(),
        locators=frozenset(),
        reupload_key=(),
        postable=True,
    )
    return replace(leg, **fields)


SENT = facts(1, "transfer", "out")
RECEIVED = facts(2, "transfer", "in")


def pair(first: int, second: int, decision: Decision = CREATE) -> dict[int, Decision]:
    return {
        first: replace(decision, with_seq=second),
        second: replace(decision, with_seq=first),
    }


def test_edits_are_laid_over_the_extracted_values() -> None:
    extracted = merged(currency="USD", booked_on="2026-11-12")

    edited = with_edits(extracted, {"currency": "GEL", "booked_on": None})

    assert (edited.item.currency, edited.item.booked_on) == ("GEL", None)
    assert edited.item.amount == "45.50"
    assert edited.edited == {"currency", "booked_on"}
    assert edited.extracted == extracted.item
    assert edited.evidence == extracted.evidence


def test_an_unedited_item_stays_as_it_was_extracted() -> None:
    extracted = merged()

    assert with_edits(extracted, {}) is extracted


def test_a_re_upload_is_recognised_by_what_the_document_states_not_by_the_edit() -> (
    None
):
    nothing = ItemContext(DraftContext({}, {}, frozenset()), {}, Assets({}, {}))
    extracted = merged()
    edited = with_edits(extracted, {"currency": "GEL"})

    keys = [
        item_facts(UUID(int=1), replace(entry, evidence=()), {}, nothing).reupload_key
        for entry in (extracted, edited)
    ]

    assert keys[0] == keys[1]


@pytest.mark.parametrize(
    ("item", "refused"),
    [
        (facts(1, "cash_out", "out"), None),
        (SENT, None),
        (RECEIVED, ("with_item_id", "missing")),
        (facts(1, "fx", "out"), ("with_item_id", "missing")),
        (facts(1, None, "out"), ("decision", "not_classified")),
        (
            facts(1, "cash_out", "out", kind="unclassified"),
            ("decision", "not_classified"),
        ),
        (facts(1, None, "in", kind="balance_snapshot"), None),
        (facts(1, None, "in", kind="contract_terms"), None),
        (facts(1, "cash_out", "out", postable=False), None),
    ],
    ids=[
        "payment",
        "pending-transfer",
        "lone-receipt",
        "lone-exchange-leg",
        "no-type",
        "unclassified",
        "balance",
        "terms",
        "nothing-else-is-refused",
    ],
)
def test_only_what_no_operation_can_post_is_refused_a_create(
    item: ItemFacts, refused: tuple[str, str] | None
) -> None:
    assert refusal(CREATE, item, None) == refused


def test_a_lone_leg_may_be_linked_or_skipped() -> None:
    assert refusal(LINK, RECEIVED, None) is None
    assert refusal(SKIP, RECEIVED, None) is None


def test_two_legs_that_cannot_be_one_operation_are_not_joined() -> None:
    larger = replace(RECEIVED, quantity=Decimal(101))

    assert refusal(CREATE, SENT, RECEIVED) is None
    assert refusal(CREATE, SENT, larger) == ("with_item_id", "not_joinable")


def test_only_a_created_balance_is_adopted_as_an_opening() -> None:
    adopting = replace(CREATE, adopt_as_opening=True)
    balance = facts(1, None, "in", kind="balance_snapshot")

    assert refusal(adopting, balance, None) is None
    assert refusal(adopting, SENT, None) == ("adopt_as_opening", "not_applicable")


def test_a_pair_takes_one_decision_on_both_its_legs() -> None:
    assert decide({}, (1, 2), CREATE) == pair(1, 2)
    assert decide(pair(1, 2), (2, 1), LINK) == pair(1, 2, LINK)


def test_a_new_partner_leaves_the_former_one_undecided() -> None:
    decisions = {**pair(1, 2), 4: CREATE}

    assert decide(decisions, (1, 3), CREATE) == {**pair(1, 3), 4: CREATE}


def test_joining_a_leg_of_another_pair_parts_both_pairs() -> None:
    decisions = {**pair(1, 2), **pair(3, 4)}

    assert decide(decisions, (1, 4), CREATE) == pair(1, 4)


def test_a_leg_decided_alone_leaves_its_former_partner_undecided() -> None:
    assert decide(pair(1, 2), (1,), LINK) == {1: LINK}


def test_a_former_partner_that_was_skipped_stays_skipped_alone() -> None:
    assert decide(pair(1, 2, SKIP), (1,), CREATE) == {1: CREATE, 2: SKIP}


def test_the_two_legs_of_a_pair_are_one_unit_to_the_record_they_link() -> None:
    decisions = pair(1, 2, LINK)

    assert not is_linked_elsewhere(decisions, RECORD, (1, 2))
    assert is_linked_elsewhere(decisions, RECORD, (3,))
    assert not is_linked_elsewhere(decisions, Target(RECORD.kind, UUID(int=8)), (3,))


@pytest.mark.parametrize("decision", [CREATE, LINK], ids=["create", "link"])
def test_a_pair_that_can_no_longer_be_joined_loses_its_decision(
    decision: Decision,
) -> None:
    decisions = pair(1, 2, decision)
    one_account = replace(RECEIVED, account=SENT.account)

    assert still_held(decisions, {1: SENT, 2: RECEIVED}) == decisions
    assert still_held(decisions, {1: SENT, 2: one_account}) == {}


def test_a_create_goes_when_nothing_can_post_the_item_any_more() -> None:
    kept = still_held({1: CREATE, 2: CREATE}, {1: SENT, 2: RECEIVED})

    assert kept == {1: CREATE}


def test_legs_that_can_no_longer_be_joined_stay_skipped() -> None:
    as_payment = replace(RECEIVED, type="cash_in")

    kept = still_held(pair(1, 2, SKIP), {1: SENT, 2: as_payment})

    assert kept == {1: SKIP, 2: SKIP}


def test_a_link_goes_when_the_item_no_longer_states_that_kind_of_record() -> None:
    payment = facts(1, "cash_out", "out")

    assert still_held({1: LINK}, {1: replace(payment, kind="unclassified")}) == {
        1: LINK
    }
    assert still_held({1: LINK}, {1: replace(payment, kind="contract_terms")}) == {}
