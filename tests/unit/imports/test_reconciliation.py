"""Reconciling each section's opening balance and movements with its closing
balance, per account and currency, across chunks (docs/import-pipeline.md#
validation-checks)."""

import json
import sys
from decimal import Decimal
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from src.imports.core import reconciliation as reconciliation_module
from src.imports.core.checks import Counted, DraftContext, ItemIssue, counted
from src.imports.core.reconciliation import Reconciliation
from src.imports.core.results import (
    ChunkDraft,
    DraftItem,
    DraftMerge,
    MergedItem,
)
from support.controlled_extractor import CSV_BANK_A, recorded_chunks

type Json = dict[str, Any]


def draft(body: Json) -> ChunkDraft:
    return ChunkDraft.model_validate(
        {name: body[name] for name in ("chunk_no", "sections", "accounts", "items")}
    )


def reconciliation_of(*chunks: Json) -> Reconciliation:
    """The chunks' items fed one chunk at a time, once the chunks are merged, each
    with what may be counted of it."""
    merging = DraftMerge()
    for body in chunks:
        merging.add(draft(body))
    context = DraftContext(
        sections={section.ref: section for section in merging.sections},
        accounts={account.ref: account for account in merging.accounts},
        mapped_refs=frozenset(),
    )
    numbering = DraftMerge()
    reconciliation = Reconciliation(context.sections)
    for body in chunks:
        for entry in numbering.add(draft(body)):
            reconciliation.add(entry, counted(entry.item, context))
    return reconciliation


def reconciled(*chunks: Json) -> dict[int, list[ItemIssue]]:
    return reconciliation_of(*chunks).issues()


def item(item_no: int, kind: str, amount: str | None, **fields: Any) -> Json:
    return {
        "item_no": item_no,
        "section_ref": "s1",
        "kind": kind,
        "account_ref": "acc-1",
        "booked_on": "2026-11-30",
        "amount": amount,
        "currency": "GEL",
        "evidence": [{"fields": ["kind"], "fragment_refs": ["r1"], "excerpt": "x"}],
        **fields,
    }


def opening(item_no: int, amount: str | None, **fields: Any) -> Json:
    return item(item_no, "balance_snapshot", amount, balance_role="opening", **fields)


def closing(item_no: int, amount: str | None, **fields: Any) -> Json:
    return item(item_no, "balance_snapshot", amount, balance_role="closing", **fields)


def moved(
    item_no: int, amount: str | None, direction: str | None, **fields: Any
) -> Json:
    moving: Json = {"type": "cash_in", "direction": direction}
    return item(item_no, "operation", amount, **(moving | fields))


def component(kind: str, amount: str, currency: str = "GEL") -> Json:
    return {"component": kind, "amount": amount, "currency": currency}


def chunk(chunk_no: int, *items: Json) -> Json:
    """A chunk that names every section its items are in, without a currency of
    its own."""
    refs = dict.fromkeys(
        entry["section_ref"] for entry in items if entry.get("section_ref")
    )
    return {
        "chunk_no": chunk_no,
        "sections": [{"ref": ref, "account_refs": ["acc-1"]} for ref in refs or ["s1"]],
        "accounts": [],
        "items": list(items),
    }


def without_the_hold() -> list[Json]:
    """The CSV's recordings without the pending card hold in "$"."""
    first, second = recorded_chunks(CSV_BANK_A)
    items = [entry for entry in second["items"] if entry["kind"] != "unclassified"]
    second["items"] = [
        {**entry, "item_no": item_no} for item_no, entry in enumerate(items, start=1)
    ]
    return [first, second]


def dumped(issues: dict[int, list[ItemIssue]]) -> dict[int, list[Json]]:
    return {
        seq: [issue.model_dump(mode="json", exclude_none=True) for issue in found]
        for seq, found in issues.items()
    }


def insufficient(**detail: str) -> Json:
    """A ledger's insufficient data, of acc-1 in GEL in s1 unless named."""
    return {
        "code": "reconciliation_insufficient_data",
        "severity": "warning",
        "source": "api",
        "fields": [],
        "detail": {
            "section_ref": "s1",
            "account_ref": "acc-1",
            "currency": "GEL",
            **detail,
        },
    }


def uncounted(reason: str, **where: str) -> Json:
    """An item that could move a balance, but that no ledger can count."""
    return {
        "code": "reconciliation_insufficient_data",
        "severity": "warning",
        "source": "api",
        "fields": [],
        "detail": {"section_ref": "s1", **where, "uncounted": reason},
    }


def test_the_csvs_section_reconciles_across_its_chunks_without_its_hold() -> None:
    """500.00 + 1200.00 - 45.50 - 300.00 + 2.15 = 1356.65."""
    assert reconciled(*without_the_hold()) == {}


def test_the_csvs_hold_in_an_unknown_currency_leaves_its_section_unreconciled() -> None:
    """The hold may or may not have moved the GEL balance: nothing can tell."""
    found = dumped(reconciled(*recorded_chunks(CSV_BANK_A)))

    ledger = insufficient(account_ref="acc-1234", uncounted_items="1")
    assert found == {
        1: [ledger],
        5: [uncounted("unclassified", account_ref="acc-1234")],
        7: [ledger],
    }


def test_a_closing_balance_that_differs_is_a_discrepancy_with_its_difference() -> None:
    first, second = without_the_hold()
    second["items"][-1]["amount"] = "1356.00"

    found = dumped(reconciled(first, second))

    discrepancy = {
        "code": "reconciliation_discrepancy",
        "severity": "blocking",
        "source": "api",
        "fields": ["amount"],
        "detail": {
            "section_ref": "s1",
            "account_ref": "acc-1234",
            "currency": "GEL",
            "opening": "500.00",
            "movements": "856.65",
            "closing": "1356.00",
            "difference": "-0.65",
        },
    }
    assert found == {1: [discrepancy], 6: [discrepancy]}


def test_movements_count_by_their_direction() -> None:
    """Their magnitude, whatever sign the amount is written with."""
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "30.00", "in"),
            moved(3, "-10.00", "out"),
            moved(4, "1.00", "out"),
            closing(5, "119.00"),
        )
    )

    assert found == {}


@pytest.mark.parametrize("amount", ["45.50", "-45.50"], ids=["positive", "negative"])
def test_an_operation_without_a_direction_is_uncounted(amount: str) -> None:
    """The API never infers it, not from the amount's sign either."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                moved(2, amount, None, type="cash_out"),
                closing(3, "54.50"),
            )
        )
    )

    ledger = insufficient(uncounted_items="1")
    assert found == {
        1: [ledger],
        2: [uncounted("sign", account_ref="acc-1", currency="GEL")],
        3: [ledger],
    }


def test_restrictions_and_releases_move_no_balance() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "40.00", "out", type="restrict"),
            moved(3, "40.00", "in", type="release"),
            closing(4, "100.00"),
        )
    )

    assert found == {}


def test_without_a_closing_balance_the_section_has_insufficient_data() -> None:
    found = dumped(reconciled(chunk(1, opening(1, "100.00"), moved(2, "5.00", "in"))))

    assert found == {1: [insufficient(unstated="closing")]}


def test_without_any_balance_each_movement_has_insufficient_data() -> None:
    found = dumped(
        reconciled(chunk(1, moved(1, "5.00", "in"), moved(2, "7.00", "out")))
    )

    unstated = insufficient(unstated="opening_and_closing")
    assert found == {1: [unstated], 2: [unstated]}


def test_a_balance_without_a_role_alone_has_insufficient_data() -> None:
    """A stated balance that is neither the opening nor the closing one."""
    found = dumped(reconciled(chunk(1, item(1, "balance_snapshot", "100.00"))))

    assert found == {1: [insufficient(unstated="opening_and_closing")]}


def test_a_balance_without_a_role_or_an_amount_alone_is_uncounted() -> None:
    found = dumped(reconciled(chunk(1, item(1, "balance_snapshot", None))))

    assert found == {1: [uncounted("amount", account_ref="acc-1", currency="GEL")]}


def test_a_balance_without_a_role_between_the_bounds_is_left_out() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "5.00", "in"),
            item(3, "balance_snapshot", "105.00"),
            item(4, "balance_snapshot", None),
            closing(5, "105.00"),
        )
    )

    assert found == {}


def test_each_currency_of_an_account_is_reconciled_apart() -> None:
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                moved(2, "5.00", "in"),
                moved(3, "9.00", "in", currency="USD"),
                closing(4, "105.00"),
            )
        )
    )

    assert found == {3: [insufficient(currency="USD", unstated="opening_and_closing")]}


def test_each_account_of_a_section_is_reconciled_apart() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "5.00", "in", account_ref="acc-2"),
            closing(3, "100.00"),
        )
    )

    assert [issue.code for issue in found[2]] == ["reconciliation_insufficient_data"]
    assert list(found) == [2]


def test_each_section_is_reconciled_apart() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            closing(2, "100.00"),
            opening(3, "50.00", section_ref="s2"),
            moved(4, "1.00", "in", section_ref="s2"),
            closing(5, "50.00", section_ref="s2"),
        )
    )

    assert list(found) == [3, 5]
    assert found[5][0].detail == {
        "section_ref": "s2",
        "account_ref": "acc-1",
        "currency": "GEL",
        "opening": "50.00",
        "movements": "1.00",
        "closing": "50.00",
        "difference": "-1.00",
    }


def test_the_first_opening_and_the_last_closing_bound_a_section() -> None:
    """A statement of two months states a balance at each month's end and start."""
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00", booked_on="2026-10-01"),
            moved(2, "10.00", "in"),
            closing(3, "110.00", booked_on="2026-10-31"),
        ),
        chunk(
            2,
            opening(1, "110.00", booked_on="2026-11-01"),
            moved(2, "5.00", "out"),
            closing(3, "105.00", booked_on="2026-11-30"),
        ),
    )

    assert found == {}


def test_a_movement_without_an_amount_leaves_its_ledger_unresolved() -> None:
    """Opening 100 and closing 100 or 125: the missing amount could be 0 or 25."""
    for closed in ("100.00", "125.00"):
        found = dumped(
            reconciled(
                chunk(
                    1,
                    opening(1, "100.00"),
                    moved(2, None, "in"),
                    closing(3, closed),
                )
            )
        )

        ledger = insufficient(uncounted_items="1")
        assert found == {
            1: [ledger],
            2: [uncounted("amount", account_ref="acc-1", currency="GEL")],
            3: [ledger],
        }, closed


def test_a_movement_in_an_unknown_currency_leaves_each_currency_unresolved() -> None:
    """The movement has one issue of its own, whatever ledgers it could be in."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                moved(2, "20.00", "out", currency=None),
                closing(3, "100.00"),
                opening(4, "10.00", currency="USD"),
                closing(5, "10.00", currency="USD"),
            )
        )
    )

    gel = insufficient(uncounted_items="1")
    usd = insufficient(currency="USD", uncounted_items="1")
    assert found == {
        1: [gel],
        2: [uncounted("currency", account_ref="acc-1")],
        3: [gel],
        4: [usd],
        5: [usd],
    }


def test_a_movement_of_an_unknown_account_leaves_each_account_unresolved() -> None:
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                moved(2, "20.00", "out", account_ref=None),
                closing(3, "100.00"),
            )
        )
    )

    assert found[2] == [uncounted("account", currency="GEL")]
    assert found[1] == [insufficient(uncounted_items="1")]


def test_a_balance_keeps_its_stated_sign() -> None:
    """An overdraft of 100 paid down by 5."""
    found = reconciled(
        chunk(1, opening(1, "-100.00"), moved(2, "5.00", "in"), closing(3, "-95.00"))
    )

    assert found == {}


def test_an_amount_no_ledger_column_holds_is_never_summed() -> None:
    """A million digits would overflow the context, and 30 decimal places would
    round in it: neither reaches the sum."""
    for amount in ("1" * 1_000_001, "0." + "0" * 29 + "1"):
        found = dumped(
            reconciled(
                chunk(
                    1,
                    opening(1, "100.00"),
                    moved(2, amount, "in"),
                    closing(3, "100.00"),
                )
            )
        )

        why = uncounted("amount", account_ref="acc-1", currency="GEL")
        assert found[2] == [why], len(amount)
        assert found[1] == [insufficient(uncounted_items="1")], len(amount)


def test_a_fee_beside_a_transfer_leaves_its_ledger_unresolved() -> None:
    """500 - 300 - 1.50 = 198.50, if the fee was charged on top. Nothing in a
    component says whether it was, or whether another line books it."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "500.00"),
                moved(
                    2,
                    "300.00",
                    "out",
                    type="transfer",
                    components=[component("fee", "1.50")],
                ),
                closing(3, "198.50"),
            )
        )
    )

    ledger = insufficient(uncounted_items="1")
    assert found == {
        1: [ledger],
        2: [uncounted("components", account_ref="acc-1", currency="GEL")],
        3: [ledger],
    }


def test_a_fee_booked_on_its_own_line_counts_once() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "500.00"),
            moved(2, "300.00", "out", type="transfer"),
            moved(3, "1.50", "out", type="fee"),
            closing(4, "198.50"),
        )
    )

    assert found == {}


def income_reconciled(
    credited: str,
    *components: Json,
    kind_of: str = "dividend",
    direction: str = "in",
) -> dict[int, list[Json]]:
    """Income of ``credited``, between the balances that takes."""
    income = moved(2, credited, direction, type=kind_of, components=components)
    return dumped(
        reconciled(chunk(1, opening(1, "0.00"), income, closing(3, credited)))
    )


@pytest.mark.parametrize("kind_of", ["dividend", "interest"])
@pytest.mark.parametrize(
    "deductions",
    [
        [component("withholding", "15.00")],
        [component("fee", "15.00")],
        [component("withholding", "10.00"), component("fee", "5.00")],
        [component("withholding", "-15.00")],
    ],
    ids=["withholding", "fee", "both", "written-negative"],
)
def test_net_income_its_components_add_up_to_counts_once(
    kind_of: str, deductions: list[Json]
) -> None:
    """A gross of 100 less 15 credits 85. A deduction is its magnitude."""
    found = income_reconciled(
        "85.00", component("gross", "100.00"), *deductions, kind_of=kind_of
    )

    assert found == {}


@pytest.mark.parametrize(
    ("credited", "components"),
    [
        ("100.00", [component("gross", "100.00"), component("withholding", "15.00")]),
        ("85.00", [component("gross", "100.00"), component("fee", "15.00", "USD")]),
        ("85.00", [component("withholding", "15.00")]),
        ("115.00", [component("gross", "100.00"), component("withholding", "-15.00")]),
        ("115.00", [component("gross", "100.00"), component("fee", "-15.00")]),
    ],
    ids=[
        "credited-gross",
        "another-currency",
        "no-gross",
        "negative-withholding",
        "negative-fee",
    ],
)
def test_income_its_components_do_not_add_up_to_is_uncounted(
    credited: str, components: list[Json]
) -> None:
    """Credited as the gross 100, the 15 withheld may be booked elsewhere. A
    negative deduction never raises the net above the gross."""
    found = income_reconciled(credited, *components)

    ledger = insufficient(uncounted_items="1")
    assert found == {
        1: [ledger],
        2: [uncounted("components", account_ref="acc-1", currency="GEL")],
        3: [ledger],
    }


def test_outgoing_income_with_components_is_uncounted() -> None:
    """Nothing says how the components of a reversed credit add up."""
    found = income_reconciled(
        "85.00",
        component("gross", "100.00"),
        component("withholding", "15.00"),
        direction="out",
    )

    assert found[2] == [uncounted("components", account_ref="acc-1", currency="GEL")]


def test_issues_can_be_read_twice_and_stay_the_same() -> None:
    reconciliation = reconciliation_of(*recorded_chunks(CSV_BANK_A))

    first = dumped(reconciliation.issues())

    assert dumped(reconciliation.issues()) == first


def test_many_uncounted_items_give_each_item_a_bounded_issue() -> None:
    """500 movements in an unknown currency beside two ledgers: each has one
    issue of its own, and each balance one, which names how many there are."""
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            closing(2, "100.00"),
            *(
                moved(item_no, "1.00", "out", currency=None)
                for item_no in range(3, 501)
            ),
        ),
        chunk(
            2,
            moved(1, "1.00", "out", currency=None),
            moved(2, "1.00", "out", currency=None),
            opening(3, "10.00", currency="USD"),
            closing(4, "10.00", currency="USD"),
        ),
    )

    stored = {seq: json.dumps(issues) for seq, issues in dumped(found).items()}
    assert all(len(issues) == 1 for issues in found.values())
    assert max(len(text) for text in stored.values()) < 300
    assert found[1][0].detail == {
        "section_ref": "s1",
        "account_ref": "acc-1",
        "currency": "GEL",
        "uncounted_items": "500",
    }


def merged_seqs(*chunks: Json) -> list[int]:
    merging = DraftMerge()
    items: list[MergedItem] = [
        entry for body in chunks for entry in merging.add(draft(body))
    ]
    return [entry.seq for entry in items]


def test_issues_are_keyed_by_the_items_seq_across_chunks() -> None:
    chunks = (
        chunk(1, opening(1, "100.00")),
        chunk(2, moved(1, "1.00", "in"), closing(2, "100.00")),
    )

    found = reconciled(*chunks)

    assert merged_seqs(*chunks) == [1, 2, 3]
    assert list(found) == [1, 3]


def test_an_exchange_reconciles_with_an_item_for_each_leg() -> None:
    """1,000 USD to 2,700 GEL in one account. An item moves one currency only, so
    the contract asks for one per leg."""
    in_usd: Json = {"currency": "USD"}
    found = reconciled(
        chunk(
            1,
            opening(1, "1000.00", **in_usd),
            opening(2, "0.00"),
            moved(3, "1000.00", "out", type="fx", **in_usd),
            moved(4, "2700.00", "in", type="fx"),
            closing(5, "0.00", **in_usd),
            closing(6, "2700.00"),
        )
    )

    assert found == {}


def test_a_transfer_between_two_accounts_reconciles_with_an_item_for_each() -> None:
    in_the_other: Json = {"account_ref": "acc-2"}
    found = reconciled(
        chunk(
            1,
            opening(1, "500.00"),
            opening(2, "0.00", **in_the_other),
            moved(3, "300.00", "out", type="transfer", counter_account_ref="acc-2"),
            moved(4, "300.00", "in", type="transfer", **in_the_other),
            closing(5, "200.00"),
            closing(6, "300.00", **in_the_other),
        )
    )

    assert found == {}


def test_the_legs_of_an_exchange_reconcile_each_in_its_own_section() -> None:
    in_usd: Json = {"currency": "USD", "section_ref": "s2"}
    body = chunk(
        1,
        opening(1, "1000.00", **in_usd),
        opening(2, "0.00"),
        moved(3, "1000.00", "out", type="fx", **in_usd),
        moved(4, "2700.00", "in", type="fx"),
        closing(5, "0.00", **in_usd),
        closing(6, "2700.00"),
    )
    currencies = {"s1": "GEL", "s2": "USD"}
    for section in body["sections"]:
        section["currency"] = currencies[section["ref"]]

    assert reconciled(body) == {}


def test_a_cancelled_trade_sent_as_unclassified_leaves_its_ledger_unresolved() -> None:
    """45.50 came back, so 100 to 145.50 is right, and nothing calls it wrong."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                item(2, "unclassified", "45.50", direction="in", reason="Cancelled"),
                closing(3, "145.50"),
            )
        )
    )

    ledger = insufficient(uncounted_items="1")
    assert found == {
        1: [ledger],
        2: [uncounted("unclassified", account_ref="acc-1", currency="GEL")],
        3: [ledger],
    }


def test_a_transfer_in_another_currency_than_its_section_is_no_discrepancy() -> None:
    """Counted in USD, it would leave the GEL ledger 300 short."""
    first, second = without_the_hold()
    second["items"][0]["currency"] = "USD"

    found = dumped(reconciled(first, second))

    ledger = insufficient(account_ref="acc-1234", uncounted_items="1")
    assert found == {
        1: [ledger],
        4: [uncounted("currency", account_ref="acc-1234")],
        6: [ledger],
    }


def test_an_unclassified_item_in_a_supported_currency_leaves_others_reconciled() -> (
    None
):
    """A GEL amount nobody classified can't hide the USD ledger's 5 short."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00", currency="USD"),
                item(2, "unclassified", "10.00", reason="Unclear row"),
                closing(3, "105.00", currency="USD"),
            )
        )
    )

    assert found[2] == [uncounted("unclassified", account_ref="acc-1", currency="GEL")]
    assert [issue["code"] for issue in found[1]] == ["reconciliation_discrepancy"]


def outside_any_section(reason: str, **where: str) -> Json:
    """An item of no named section that no ledger can count."""
    return {
        "code": "reconciliation_insufficient_data",
        "severity": "warning",
        "source": "api",
        "fields": [],
        "detail": {**where, "uncounted": reason},
    }


@pytest.mark.parametrize("section_ref", [None, "s9"], ids=["none", "unnamed"])
def test_a_transfer_of_no_named_section_leaves_the_section_unreconciled(
    section_ref: str | None,
) -> None:
    """It could be in s1 or not: no false discrepancy of -300."""
    first, second = without_the_hold()
    second["items"][0]["section_ref"] = section_ref

    found = dumped(reconciled(first, second))

    ledger = insufficient(account_ref="acc-1234", uncounted_items="1")
    assert found == {
        1: [ledger],
        4: [outside_any_section("section", account_ref="acc-1234", currency="GEL")],
        6: [ledger],
    }


def test_the_hold_of_no_named_section_leaves_the_section_unreconciled() -> None:
    """It could be in s1 or not: no false clean result."""
    first, second = recorded_chunks(CSV_BANK_A)
    second["items"][1]["section_ref"] = None

    found = dumped(reconciled(first, second))

    ledger = insufficient(account_ref="acc-1234", uncounted_items="1")
    assert found == {
        1: [ledger],
        5: [outside_any_section("unclassified", account_ref="acc-1234")],
        7: [ledger],
    }


def test_a_document_without_sections_reconciles_its_items_together() -> None:
    """No section names an account: every item is in the one ledger it can be."""
    chunks = without_the_hold()
    for body in chunks:
        body["sections"] = []
        body["items"] = [{**entry, "section_ref": None} for entry in body["items"]]

    assert reconciled(*chunks) == {}


def conflict(role: str) -> Json:
    return {
        "code": "reconciliation_discrepancy",
        "severity": "blocking",
        "source": "api",
        "fields": ["amount"],
        "detail": {
            "section_ref": "s1",
            "account_ref": "acc-1",
            "currency": "GEL",
            "conflicting": role,
            "on": "2026-11-30",
        },
    }


def test_two_closing_balances_of_one_date_that_differ_are_a_conflict() -> None:
    """The later 1356.65 matches the movements, the earlier 500.00 doesn't:
    neither silently replaces the other."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "500.00", booked_on="2026-11-01"),
                moved(2, "856.65", "in"),
                closing(3, "500.00"),
                closing(4, "1356.65"),
            )
        )
    )

    assert found == {
        1: [conflict("closing")],
        3: [conflict("closing")],
        4: [conflict("closing")],
    }


def test_two_opening_balances_of_one_date_that_differ_are_a_conflict() -> None:
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00"),
                opening(2, "500.00"),
                moved(3, "5.00", "in"),
                closing(4, "105.00", booked_on="2026-12-01"),
            )
        )
    )

    assert found == {
        1: [conflict("opening")],
        2: [conflict("opening")],
        4: [conflict("opening")],
    }


def test_one_balance_stated_twice_alike_is_no_conflict() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "500.00", booked_on="2026-11-01"),
            moved(2, "856.65", "in"),
            closing(3, "1356.65"),
            closing(4, "1356.65"),
        )
    )

    assert found == {}


@pytest.mark.parametrize("booked_on", [None, "2026-11-31"], ids=["none", "no-date"])
def test_closings_not_both_dated_are_a_conflict(booked_on: str | None) -> None:
    """The first closing, 500.00, has no real date: it can't be told to be of
    another period than the 105.00 that 100 + 5 makes."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00", booked_on="2026-11-01"),
                moved(2, "5.00", "in"),
                closing(3, "500.00", booked_on=booked_on),
                closing(4, "105.00"),
            )
        )
    )

    assert [issue["code"] for issue in found[1]] == ["reconciliation_discrepancy"]
    assert found[1][0]["detail"]["conflicting"] == "closing"
    assert found[1] == found[3] == found[4]


def test_ledgers_are_reconciled_in_time_linear_in_their_number() -> None:
    """Twice the ledgers, each of a named section and one of none that it could
    hold, take about twice the steps, not four times: counted as the calls
    reconciliation makes, so the measure doesn't depend on the machine."""
    assert _steps(400) <= 2.5 * _steps(200)


def _steps(accounts: int) -> int:
    reconciliation = Reconciliation(["s1"])
    seq = 0
    for number in range(accounts):
        account = f"acc-{number}"
        for section_ref, role in (("s1", "opening"), ("s1", "closing"), (None, None)):
            seq += 1
            kind = "operation" if role is None else "balance_snapshot"
            body: Json = {
                "item_no": 1,
                "section_ref": section_ref,
                "kind": kind,
                "account_ref": account,
                "amount": "1.00",
                "currency": "GEL",
                "balance_role": role,
                "evidence": [
                    {"fields": ["amount"], "fragment_refs": ["r1"], "excerpt": "1.00"}
                ],
            }
            if role is None:
                body |= {"type": "cash_in", "direction": "in"}
            reconciliation.add(
                MergedItem(seq, 1, DraftItem.model_validate(body), ()),
                Counted(Decimal("1.00"), "GEL"),
            )
    calls = 0
    module = Path(reconciliation_module.__file__)

    def count(frame: FrameType, event: str, _: object) -> None:
        nonlocal calls
        if event == "call" and Path(frame.f_code.co_filename) == module:
            calls += 1

    sys.setprofile(count)
    try:
        found = reconciliation.issues()
    finally:
        sys.setprofile(None)
    assert len(found) == 3 * accounts
    return calls


def october(chunk_no: int) -> Json:
    return chunk(
        chunk_no,
        opening(1, "100.00", booked_on="2026-10-01"),
        moved(2, "10.00", "in"),
        closing(3, "110.00", booked_on="2026-10-31"),
    )


def november(chunk_no: int) -> Json:
    return chunk(
        chunk_no,
        opening(1, "110.00", booked_on="2026-11-01"),
        moved(2, "5.00", "out"),
        closing(3, "105.00", booked_on="2026-11-30"),
    )


@pytest.mark.parametrize(
    "chunks",
    [(october(1), november(2)), (november(1), october(2))],
    ids=["in-order", "november-first"],
)
def test_successive_periods_reconcile_from_the_earliest_to_the_latest(
    chunks: tuple[Json, ...],
) -> None:
    """100 + 10 - 5 = 105, whichever period the statement states first."""
    assert reconciled(*chunks) == {}


def closings_of_one_day(first: Json, second: Json) -> dict[int, list[Json]]:
    return dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00", booked_on="2026-11-01"),
                moved(2, "5.00", "in"),
                {**first, "item_no": 3},
                {**second, "item_no": 4},
            )
        )
    )


def test_a_conflict_is_on_the_date_one_of_its_balances_has() -> None:
    of_nov_30 = closing(3, "500.00")
    undated = closing(4, "105.00", booked_on=None)
    for order in ((of_nov_30, undated), (undated, of_nov_30)):
        found = closings_of_one_day(*order)

        (issue,) = found[1]
        assert issue["code"] == "reconciliation_discrepancy", order
        assert issue["detail"]["on"] == "2026-11-30", order


def test_a_conflict_of_undated_balances_names_no_date() -> None:
    found = closings_of_one_day(
        closing(3, "500.00", booked_on=None), closing(4, "105.00", booked_on=None)
    )

    (issue,) = found[1]
    assert issue["code"] == "reconciliation_discrepancy"
    assert "on" not in issue["detail"]


def test_a_conflict_keeps_its_ledgers_insufficient_data() -> None:
    """Opening 100, closings 100 and 105 on one day, and 5 in no named section."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00", booked_on="2026-11-01"),
                moved(2, "5.00", "in", section_ref=None),
                closing(3, "100.00", booked_on="2026-11-30"),
                closing(4, "105.00", booked_on="2026-11-30"),
            )
        )
    )

    codes_on_balances = [[issue["code"] for issue in found[seq]] for seq in (1, 3, 4)]
    assert (
        codes_on_balances
        == [["reconciliation_discrepancy", "reconciliation_insufficient_data"]] * 3
    )
    assert found[1][1]["detail"]["uncounted_items"] == "1"
    assert found[2] == [
        outside_any_section("section", account_ref="acc-1", currency="GEL")
    ]
