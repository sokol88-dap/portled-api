"""Reconciling each section's opening balance and movements with its closing
balance, per account and currency, across chunks (docs/import-pipeline.md#
validation-checks)."""

import json
from typing import Any

from src.imports.core.checks import Cited, DraftContext, ItemIssue, counted
from src.imports.core.reconciliation import Reconciliation
from src.imports.core.results import (
    CarryContext,
    ChunkDraft,
    DraftMerge,
    Fragment,
    MergedItem,
)
from support.controlled_extractor import CSV_BANK_A, recorded_chunks

type Json = dict[str, Any]


def draft(body: Json) -> ChunkDraft:
    return ChunkDraft.model_validate(
        {
            name: body[name]
            for name in ("chunk_no", "carry_out", "sections", "accounts", "items")
        }
    )


def reconciliation_of(*chunks: Json) -> Reconciliation:
    """The chunks' items fed one chunk at a time, once the chunks are merged, each
    with what its evidence supports of it, read with the conventions of the chunk
    that sent it."""
    merging = DraftMerge()
    for body in chunks:
        merging.add(draft(body))
    context = DraftContext(
        sections={section.ref: section for section in merging.sections},
        accounts={account.ref: account for account in merging.accounts},
        mapped_refs=frozenset(),
        spreadsheet=False,
    )
    numbering = DraftMerge()
    reconciliation = Reconciliation()
    cited: dict[str, Cited] = {}
    for body in chunks:
        carry = CarryContext.model_validate(body["carry_out"])
        cited |= {
            fragment["ref"]: Cited(Fragment.model_validate(fragment), carry)
            for fragment in body["fragments"]
        }
        for entry in numbering.add(draft(body)):
            reconciliation.add(entry, counted(entry.item, cited, context))
    return reconciliation


def reconciled(*chunks: Json) -> dict[int, list[ItemIssue]]:
    return reconciliation_of(*chunks).issues()


def shown_for(amount: str | None, direction: str | None, currency: str | None) -> str:
    """How a statement shows the amount: negative when it goes out, and in its
    currency."""
    if amount is None:
        return "x"
    signed = "-" + amount.lstrip("-") if direction == "out" else amount
    return signed if currency is None else f"{signed} {currency}"


def item(
    item_no: int,
    kind: str,
    amount: str | None,
    shown: str | None = None,
    **fields: Any,
) -> Json:
    """An item whose evidence shows ``shown`` for its amount, or else the amount
    signed by its direction."""
    stated: Json = {
        "item_no": item_no,
        "section_ref": "s1",
        "kind": kind,
        "account_ref": "acc-1",
        "booked_on": "2026-11-30",
        "amount": amount,
        "currency": "GEL",
        **fields,
    }
    excerpt = (
        shown_for(amount, stated.get("direction"), stated["currency"])
        if shown is None
        else shown
    )
    stated["evidence"] = [
        {
            "fields": ["kind", "amount", "direction", "currency"],
            "fragment_refs": ["r1"],
            "excerpt": excerpt,
        }
    ]
    return stated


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


def chunk(chunk_no: int, *items: Json, kind: str = "text") -> Json:
    """A chunk of the CSV's recordings with other items, each citing a fragment of
    its own that holds just its excerpt: text in no column, unless ``kind`` says
    it is a row."""
    body = recorded_chunks(CSV_BANK_A)[0]
    fragments: list[Json] = []
    cited: list[Json] = []
    for entry in items:
        ref = f"c{chunk_no}-{entry['item_no']}"
        (evidence,) = entry["evidence"]
        fragments.append(
            {
                "ref": ref,
                "kind": kind,
                "locator": f"rows:{entry['item_no']}",
                "text": evidence["excerpt"],
                "ocr": False,
            }
        )
        cited.append({**entry, "evidence": [{**evidence, "fragment_refs": [ref]}]})
    # A section without a currency of its own: each item's evidence states its.
    sections = [{"ref": "s1", "account_refs": ["acc-1"]}]
    return {
        **body,
        "chunk_no": chunk_no,
        "sections": sections,
        "fragments": fragments,
        "items": cited,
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
    closing_row = "30.11.2026 | Closing balance | 1356.00 | GEL"
    second["fragments"][-1]["text"] = closing_row
    second["items"][-1]["amount"] = "1356.00"
    second["items"][-1]["evidence"][0]["excerpt"] = closing_row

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


def test_movements_count_by_their_direction_or_by_their_evidences_sign() -> None:
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "30.00", "in"),
            moved(3, "-10.00", "out"),
            moved(4, "5.00", None, shown="5.00 GEL"),
            moved(5, "1.00", None, shown="-1.00 GEL"),
            closing(6, "124.00"),
        )
    )

    assert found == {}


def test_a_movement_without_a_direction_is_signed_by_its_evidence() -> None:
    """A card payment of 45.50, shown as -45.50, takes 45.50 out."""
    found = reconciled(
        chunk(
            1,
            opening(1, "100.00"),
            moved(2, "45.50", None, type="cash_out", shown="-45.50 GEL"),
            closing(3, "54.50"),
        )
    )

    assert found == {}


def unsigned_between_bounds(*between: Json) -> dict[int, list[Json]]:
    return dumped(
        reconciled(chunk(1, opening(1, "100.00"), *between, closing(3, "54.50")))
    )


def test_a_movement_neither_its_direction_nor_its_evidence_signs_is_uncounted() -> None:
    found = unsigned_between_bounds(moved(2, "45.50", None, shown="GEL"))

    ledger = insufficient(uncounted_items="1")
    assert found == {
        1: [ledger],
        2: [uncounted("sign", account_ref="acc-1", currency="GEL")],
        3: [ledger],
    }


def test_a_movement_whose_evidence_contradicts_its_direction_is_uncounted() -> None:
    found = unsigned_between_bounds(moved(2, "45.50", "in", shown="-45.50 GEL"))

    assert found[2] == [uncounted("sign", account_ref="acc-1", currency="GEL")]


def test_a_movement_with_a_direction_its_evidence_does_not_show_is_uncounted() -> None:
    """No sign in the evidence never agrees with a direction."""
    found = unsigned_between_bounds(moved(2, "45.50", "out", shown="GEL"))

    assert found[2] == [uncounted("sign", account_ref="acc-1", currency="GEL")]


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

    assert found == {1: [uncounted("amount", account_ref="acc-1")]}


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
        chunk(1, opening(1, "100.00"), moved(2, "10.00", "in"), closing(3, "110.00")),
        chunk(2, opening(1, "110.00"), moved(2, "5.00", "out"), closing(3, "105.00")),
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
            2: [uncounted("amount", account_ref="acc-1")],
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


def test_a_balance_its_evidence_signs_otherwise_is_uncounted() -> None:
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "100.00", shown="-100.00 GEL"),
                moved(2, "5.00", "in"),
                closing(3, "105.00"),
            )
        )
    )

    assert found == {
        1: [uncounted("sign", account_ref="acc-1", currency="GEL")],
        3: [insufficient(unstated="opening", uncounted_items="1")],
    }


def test_an_amount_no_ledger_column_holds_is_never_summed() -> None:
    """A million digits would overflow the context, and 30 decimal places would
    round in it: neither reaches the sum."""
    for amount in ("1" * 1_000_001, "0." + "0" * 29 + "1"):
        found = dumped(
            reconciled(
                chunk(
                    1,
                    opening(1, "100.00"),
                    moved(2, amount, "in", shown="x"),
                    closing(3, "100.00"),
                )
            )
        )

        assert found[2] == [uncounted("amount", account_ref="acc-1")], len(amount)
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


def test_net_income_its_components_add_up_to_counts_once() -> None:
    """A dividend of 100 with 15 withheld credits 85."""
    found = reconciled(
        chunk(
            1,
            opening(1, "0.00"),
            moved(
                2,
                "85.00",
                "in",
                type="dividend",
                components=[
                    component("gross", "100.00"),
                    component("withholding", "15.00"),
                ],
            ),
            closing(3, "85.00"),
        )
    )

    assert found == {}


def test_income_its_components_do_not_add_up_to_is_uncounted() -> None:
    """Credited as the gross 100, the 15 withheld may be booked elsewhere."""
    found = dumped(
        reconciled(
            chunk(
                1,
                opening(1, "0.00"),
                moved(
                    2,
                    "100.00",
                    "in",
                    type="dividend",
                    components=[
                        component("gross", "100.00"),
                        component("withholding", "15.00"),
                    ],
                ),
                closing(3, "85.00"),
            )
        )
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


def test_debits_and_credits_between_balances_in_their_column_reconcile() -> None:
    """A statement with debit, credit and balance columns: 100 - 10 = 90."""
    body = chunk(
        1,
        opening(1, "100.00", shown="01.11.2026 | Opening balance |  |  | 100.00 | GEL"),
        moved(
            2,
            "10.00",
            "out",
            type="cash_out",
            shown="05.11.2026 | Card payment | 10.00 |  | 90.00 | GEL",
        ),
        closing(3, "90.00", shown="30.11.2026 | Closing balance |  |  | 90.00 | GEL"),
        kind="rows",
    )
    body["carry_out"] = {
        **body["carry_out"],
        "number_convention": {
            "decimal_separator": ".",
            "thousands_separator": None,
            "negative_style": "debit_credit_columns",
        },
        "column_meanings": [
            {"column": "A", "meaning": "booked_on"},
            {"column": "B", "meaning": "description"},
            {"column": "C", "meaning": "debit"},
            {"column": "D", "meaning": "credit"},
            {"column": "E", "meaning": "balance"},
            {"column": "F", "meaning": "currency"},
        ],
    }

    assert reconciled(body) == {}


def the_transfer_shown_in(shown: str, currency: str) -> list[Json]:
    """The CSV without its hold, with its transfer of 300 shown in ``shown`` and
    read as ``currency``."""
    first, second = without_the_hold()
    row = f"20.11.2026 | Transfer to deposit | -300.00 | {shown}"
    second["fragments"][0]["text"] = row
    transfer = second["items"][0]
    transfer["currency"] = currency
    transfer["evidence"][0]["excerpt"] = row
    return [first, second]


def test_a_transfer_in_an_ambiguous_symbol_leaves_its_section_unreconciled() -> None:
    """Read as GEL, the "$" transfer would make the balances look clean."""
    found = dumped(reconciled(*the_transfer_shown_in("$", "GEL")))

    ledger = insufficient(account_ref="acc-1234", uncounted_items="1")
    assert found == {
        1: [ledger],
        4: [uncounted("currency", account_ref="acc-1234")],
        6: [ledger],
    }


def test_a_transfer_read_in_another_currency_than_shown_is_no_discrepancy() -> None:
    """Read as USD in a GEL section, it would leave GEL 300 short."""
    found = dumped(reconciled(*the_transfer_shown_in("GEL", "USD")))

    assert found[4] == [uncounted("currency", account_ref="acc-1234")]
    assert found[1] == [insufficient(account_ref="acc-1234", uncounted_items="1")]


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


def test_an_amount_its_own_excerpt_does_not_show_is_never_counted() -> None:
    """Opening and closing 100. The amount's excerpt shows 10.00 GEL. The
    direction's, a note apart, shows the 5.00 the item states."""
    body = chunk(
        1,
        opening(1, "100.00"),
        moved(2, "5.00", "out", shown="-10.00 GEL"),
        closing(3, "100.00"),
    )
    body["fragments"].append(
        {
            "ref": "note",
            "kind": "text",
            "locator": "p1-t2",
            "text": "-5.00 GEL",
            "ocr": False,
        }
    )
    body["items"][1]["evidence"].append(
        {"fields": ["direction"], "fragment_refs": ["note"], "excerpt": "-5.00 GEL"}
    )

    found = dumped(reconciled(body))

    assert found[2] == [uncounted("sign", account_ref="acc-1", currency="GEL")]
    assert found[1] == [insufficient(uncounted_items="1")]
