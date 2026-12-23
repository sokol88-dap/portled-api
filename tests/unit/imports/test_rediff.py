"""What a re-extraction keeps of the owner's review (docs/import-pipeline.md
#re-extraction): each row of its table, and what counts as the same item."""

from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from src.imports.core.matching import Decision, Target, TargetKind
from src.imports.core.rediff import (
    Extracted,
    Rediff,
    Reviewed,
    as_stated,
    carried_over,
    extracted,
    rediff,
    remapped_accounts,
    restated_accounts,
)
from src.imports.core.results import (
    DraftAccount,
    DraftItem,
    Fragment,
    MergedItem,
    evidence_of,
)

type Json = dict[str, Any]

CURRENT, SAVINGS = UUID(int=101), UUID(int=102)
ACCOUNTS = {"current": CURRENT, "savings": SAVINGS}
# The import's revision when it was extracted again.
REVISION = 7
CREATE = Decision("create", 3)
SKIP = Decision("skip", 4, reason="Not mine")
LINK = Decision("link", 5, Target(TargetKind.OPERATION, UUID(int=301)))
NOTHING_REVIEWED = Reviewed({}, {}, {})


def item(
    seq: int = 1,
    *,
    row: int = 1,
    ref: str | None = None,
    text: str = "10.11.2026 | Rent | 100.00",
    locator: str | None = None,
    accounts: dict[str, UUID] | None = None,
    listed: DraftAccount | None = None,
    **fields: object,
) -> Extracted:
    """A payment of 100 GEL from the current account on a ``row`` of its own, unless
    ``fields`` say otherwise. The document may state one account, ``listed``."""
    fragment = Fragment(
        ref=ref or f"r{row}",
        kind="rows",
        locator=locator or f"rows:{row}",
        text=text,
        ocr=False,
    )
    stated: Json = {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "operation",
        "type": "cash_out",
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": "100",
        "currency": "GEL",
        "direction": "out",
        "description": "Rent",
        "evidence": [
            {"fields": ["amount"], "fragment_refs": [fragment.ref], "excerpt": text}
        ],
        **fields,
    }
    draft_item = DraftItem.model_validate(stated)
    entry = MergedItem(seq, 1, draft_item, evidence_of(draft_item))
    return extracted(
        entry,
        {fragment.ref: fragment},
        ACCOUNTS if accounts is None else accounts,
        as_stated({} if listed is None else {listed.ref: listed}),
    )


def carried(
    found: Rediff, reviewed: Reviewed, moved: frozenset[str] = frozenset()
) -> Reviewed:
    return carried_over(found, reviewed, REVISION, moved)


def pair(first: int, second: int, decision: Decision = CREATE) -> dict[int, Decision]:
    return {
        first: replace(decision, with_seq=second),
        second: replace(decision, with_seq=first),
    }


# Same fingerprint and same evidence: the decision and the edits are kept.


@pytest.mark.parametrize("decision", [CREATE, SKIP, LINK], ids=lambda d: d.decision)
def test_an_unchanged_item_keeps_its_decision_and_its_edits(decision: Decision) -> None:
    found = rediff([item(1)], [item(1)])

    kept = carried(found, Reviewed({1: {"amount": "120"}}, {1: decision}, {}))

    assert found == Rediff(unchanged={1: 1}, changed=frozenset(), withdrawn=frozenset())
    assert kept == Reviewed({1: {"amount": "120"}}, {1: decision}, {})


def test_an_unchanged_item_keeps_them_at_another_place_in_the_draft() -> None:
    found = rediff([item(1, row=1), item(2, row=2)], [item(1, row=2), item(2, row=1)])

    kept = carried(found, Reviewed({2: {"amount": "120"}}, {1: SKIP}, {}))

    assert kept == Reviewed({1: {"amount": "120"}}, {2: SKIP}, {})


def test_an_unchanged_undecided_item_stays_undecided() -> None:
    kept = carried(rediff([item()], [item()]), NOTHING_REVIEWED)

    assert kept == NOTHING_REVIEWED


def test_an_unchanged_item_that_changed_before_still_says_since_when() -> None:
    """Nobody has looked at it since: extracting it again settles nothing."""
    kept = carried(rediff([item()], [item()]), Reviewed({}, {}, {1: 2}))

    assert kept == Reviewed({}, {}, {1: 2})


@pytest.mark.parametrize(
    "again",
    [
        item(ref="fragment-9"),
        item(section_ref="part-2"),
        item(amount="100.00"),
        item(item_no=5),
        item(
            extractor_issues=[
                {"code": "ambiguous_layout", "fields": ["amount"], "detail_code": None}
            ]
        ),
        item(account_ref="acc-1", accounts={"acc-1": CURRENT}),
    ],
    ids=[
        "fragment-ref",
        "section-ref",
        "trailing-zeros",
        "number-in-its-chunk",
        "extractor-issue",
        "account-ref-of-the-same-account",
    ],
)
def test_what_only_one_attempt_gives_its_parts_changes_no_item(
    again: Extracted,
) -> None:
    assert rediff([item()], [again]).unchanged == {1: 1}


# Same item, but a field or the evidence changed: back to review.


@pytest.mark.parametrize(
    "again",
    [
        item(kind="unclassified", reason="A hold"),
        item(type="fee"),
        item(account_ref="savings"),
        item(accounts={}),
        item(booked_on="2026-11-11"),
        item(value_on="2026-11-11"),
        item(document_date="2026-11-30"),
        item(amount="101"),
        item(currency="USD"),
        item(direction="in"),
        item(external_id="T-1"),
        item(counter_account_ref="savings"),
        item(asset_hint="XS0000000017", quantity="4"),
        item(description="Rent for November"),
        item(locator="rows:9"),
        item(text="10.11.2026 | Rent for the flat | 100.00"),
        item(
            evidence=[
                {
                    "fields": ["amount", "booked_on"],
                    "fragment_refs": ["r1"],
                    "excerpt": "10.11.2026 | Rent | 100.00",
                }
            ]
        ),
    ],
    ids=[
        "kind",
        "type",
        "account",
        "account-no-longer-mapped",
        "booked-on",
        "value-on",
        "document-date",
        "amount",
        "currency",
        "direction",
        "external-id",
        "counter-account",
        "units",
        "description",
        "locator",
        "excerpt",
        "cited-fields",
    ],
)
def test_a_changed_item_loses_its_decision_and_goes_back_to_review(
    again: Extracted,
) -> None:
    found = rediff([item()], [again])

    kept = carried(found, Reviewed({1: {"amount": "120"}}, {1: SKIP}, {}))

    assert found == Rediff(unchanged={}, changed=frozenset({1}), withdrawn=frozenset())
    assert kept == Reviewed({}, {}, {1: REVISION})


def test_a_changed_item_that_changed_before_names_the_latest_revision() -> None:
    kept = carried(rediff([item()], [item(amount="101")]), Reviewed({}, {}, {1: 2}))

    assert kept.changed_since == {1: REVISION}


def test_a_changed_item_is_found_by_its_facts_before_its_place() -> None:
    """A row was put in above, so each row of the statement moved down by one."""
    found = rediff(
        [item(1, row=1), item(2, row=2, amount="7")],
        [item(1, row=2), item(2, row=3, amount="7")],
    )

    assert found == Rediff({}, frozenset({1, 2}), frozenset())


def test_a_row_that_moved_is_not_taken_for_the_one_it_replaced() -> None:
    found = rediff([item(1, row=1), item(2, row=2, amount="7")], [item(1, row=2)])

    assert found == Rediff({}, frozenset({1}), frozenset({2}))


# In the old draft but missing from the new one: withdrawn.


def test_an_item_missing_from_the_new_draft_is_withdrawn() -> None:
    found = rediff([item(1, row=1), item(2, row=2, amount="7")], [item(1, row=1)])

    kept = carried(found, Reviewed({}, {1: CREATE, 2: CREATE}, {}))

    assert found == Rediff(
        unchanged={1: 1}, changed=frozenset(), withdrawn=frozenset({2})
    )
    assert kept == Reviewed({}, {1: CREATE}, {})


# Only in the new draft: pending.


def test_an_item_only_in_the_new_draft_is_pending() -> None:
    found = rediff([item(1, row=1)], [item(1, row=1), item(2, row=2, amount="7")])

    kept = carried(found, Reviewed({}, {1: CREATE}, {}))

    assert found == Rediff(unchanged={1: 1}, changed=frozenset(), withdrawn=frozenset())
    assert kept == Reviewed({}, {1: CREATE}, {})


# Rows that nothing tells apart.


def test_two_identical_rows_each_keep_their_own_decision() -> None:
    twice = [item(1), item(2)]

    kept = carried(rediff(twice, twice), Reviewed({}, {1: SKIP, 2: CREATE}, {}))

    assert kept.decisions == {1: SKIP, 2: CREATE}


def test_one_of_two_identical_rows_goes_back_to_review() -> None:
    """Either decision could be the row's: keeping the skip would lose a payment."""
    found = rediff([item(1), item(2)], [item(1)])

    kept = carried(found, Reviewed({}, {1: SKIP, 2: CREATE}, {}))

    assert found == Rediff(
        unchanged={}, changed=frozenset({1}), withdrawn=frozenset({2})
    )
    assert kept == Reviewed({}, {}, {1: REVISION})


# One row that comes back as several items.


@pytest.mark.parametrize(
    "later",
    [
        [item(1), item(2)],
        [item(1, type="fee", amount="1"), item(2, amount="99")],
        [item(1, row=2), item(2, row=2)],
        [item(1, row=2), item(2, row=3)],
    ],
    ids=["twice", "split", "twice-and-moved", "twice-in-two-places"],
)
def test_every_item_of_a_reviewed_row_goes_back_to_review(
    later: list[Extracted],
) -> None:
    """The owner refused the whole row, so a part of it is no new item."""
    found = rediff([item(1)], later)

    kept = carried(found, Reviewed({}, {1: SKIP}, {}))

    assert found == Rediff({}, frozenset({1, 2}), frozenset())
    assert kept == Reviewed({}, {}, {1: REVISION, 2: REVISION})


def test_an_item_added_to_an_unchanged_row_goes_back_to_review() -> None:
    found = rediff([item(1)], [item(1), item(2, type="fee", amount="1")])

    kept = carried(found, Reviewed({}, {1: SKIP}, {}))

    assert kept == Reviewed({}, {1: SKIP}, {2: REVISION})


@pytest.mark.parametrize("shown", ["amount", "quantity"])
def test_an_items_place_is_the_row_of_its_amount_not_of_its_heading(
    shown: str,
) -> None:
    """Whichever of its citations comes first."""
    heading = Fragment(
        ref="h1", kind="rows", locator="rows:1", text="Account 1234", ocr=False
    )
    row = Fragment(ref="r6", kind="rows", locator="rows:6", text="Rent", ocr=False)
    evidence = [
        {"fields": ["account_ref"], "fragment_refs": ["h1"], "excerpt": "Account"},
        {"fields": [shown], "fragment_refs": ["r6"], "excerpt": "Rent"},
    ]
    found: list[Extracted] = []
    for cites in (evidence, evidence[::-1]):
        draft_item = DraftItem.model_validate(
            {"item_no": 1, "kind": "operation", "evidence": cites}
        )
        entry = MergedItem(1, 1, draft_item, evidence_of(draft_item))
        found.append(extracted(entry, {"h1": heading, "r6": row}, {}, {}))

    assert [each.fingerprint.locator for each in found] == ["rows:6", "rows:6"]


# A joined pair.


def test_a_pair_of_unchanged_legs_keeps_its_decision() -> None:
    earlier = [item(1, row=1), item(2, row=2, direction="in")]
    later = [
        item(1, row=5, amount="7"),
        item(2, row=1),
        item(3, row=2, direction="in"),
    ]

    kept = carried(rediff(earlier, later), Reviewed({}, pair(1, 2), {}))

    assert kept == Reviewed({}, pair(2, 3), {})


@pytest.mark.parametrize("decision", [CREATE, SKIP], ids=lambda d: d.decision)
@pytest.mark.parametrize(
    "later",
    [
        [item(1, row=1), item(2, row=2, direction="in", amount="101")],
        [item(1, row=1)],
    ],
    ids=["changed", "withdrawn"],
)
def test_both_legs_lose_their_decision_when_one_is_not_as_it_was(
    decision: Decision, later: list[Extracted]
) -> None:
    earlier = [item(1, row=1), item(2, row=2, direction="in")]
    edits: dict[int, dict[str, object]] = {
        1: {"amount": "120"},
        2: {"amount": "120"},
    }

    kept = carried(rediff(earlier, later), Reviewed(edits, pair(1, 2, decision), {}))

    assert kept.decisions == {}
    assert set(kept.changed_since) == {each.seq for each in later}
    # The unchanged leg is still what the owner corrected.
    assert kept.edits == {1: {"amount": "120"}}


# The accounts the document names.


def test_an_account_stated_as_before_is_not_restated() -> None:
    before = DraftAccount(ref="acc-1", label="Current", number_tail="1234")
    after = before.model_copy(update={"suggested_account_id": CURRENT})

    assert restated_accounts({"acc-1": before}, {"acc-1": after}) == frozenset()


def test_a_ref_that_names_another_account_now_is_restated() -> None:
    current = DraftAccount(ref="acc-1", number_tail="1234")
    savings = DraftAccount(ref="acc-1", number_tail="8765")
    added = DraftAccount(ref="acc-2", number_tail="1234")

    restated = restated_accounts({"acc-1": current}, {"acc-1": savings, "acc-2": added})

    assert restated == {"acc-1", "acc-2"}


def test_a_ref_mapped_to_another_account_is_remapped() -> None:
    before = {"kept": CURRENT, "moved": CURRENT, "dropped": CURRENT}
    after = {"kept": CURRENT, "moved": SAVINGS, "added": SAVINGS}

    assert remapped_accounts(before, after) == {"moved", "dropped", "added"}


UNMAPPED = DraftAccount(
    ref="acc-1",
    label="Current",
    number_tail="1234",
    currency="GEL",
    institution_hint="Bank A",
)


@pytest.mark.parametrize("field", ["account_ref", "counter_account_ref"])
@pytest.mark.parametrize(
    "restated",
    [
        {"label": "Card"},
        {"number_tail": "5555"},
        {"currency": "USD"},
        {"institution_hint": "Bank B"},
    ],
    ids=lambda restated: next(iter(restated)),
)
def test_an_item_of_an_unmapped_account_stated_differently_is_changed(
    field: str, restated: dict[str, str]
) -> None:
    named: Json = {field: "acc-1"}
    before = item(listed=UNMAPPED, **named)
    after = item(listed=UNMAPPED.model_copy(update=restated), **named)

    assert rediff([before], [after]).changed == {1}


@pytest.mark.parametrize("field", ["account_ref", "counter_account_ref"])
def test_an_item_of_an_unmapped_account_stated_alike_is_unchanged(field: str) -> None:
    """A suggestion the owner has no account for maps nothing, and changes nothing."""
    named: Json = {field: "acc-1"}
    suggesting = UNMAPPED.model_copy(update={"suggested_account_id": UUID(int=999)})

    found = rediff([item(listed=UNMAPPED, **named)], [item(listed=suggesting, **named)])

    assert found.unchanged == {1: 1}


@pytest.mark.parametrize("field", ["account_ref", "counter_account_ref"])
def test_an_edit_naming_an_account_that_moved_is_not_kept(field: str) -> None:
    """The ref would send the item to an account the owner never chose."""
    reviewed = Reviewed({1: {field: "acc-1"}}, {1: CREATE}, {})
    found = rediff([item()], [item()])

    assert carried(found, reviewed) == reviewed
    assert carried(found, reviewed, frozenset({"acc-1"})) == Reviewed(
        {}, {}, {1: REVISION}
    )
