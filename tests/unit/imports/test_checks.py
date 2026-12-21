"""The API's checks of one draft item against its stored evidence, and the issues
the extractor reported, kept as they came (docs/import-pipeline.md#validation-
checks)."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest

from src.imports.core.checks import (
    SEVERITIES,
    Cited,
    Counted,
    DraftContext,
    IssueCode,
    ItemIssue,
    check_item,
    counted,
)
from src.imports.core.results import (
    CarryContext,
    DraftAccount,
    DraftItem,
    DraftSection,
    Fragment,
)
from support.contract import operation as contract_operation
from support.controlled_extractor import CSV_BANK_A, recorded

type Json = dict[str, Any]

ROW = "12.11.2026 | Card payment | -45.50 | GEL"
MATERIAL = ["kind", "type", "booked_on", "amount", "currency", "direction"]
GEL_SECTION = DraftSection(ref="s1", account_refs=["acc-1"], currency="GEL")
NO_CURRENCY_SECTION = DraftSection(ref="s1", account_refs=["acc-1"])
ACCOUNT = DraftAccount(ref="acc-1")


def carry(**changes: Any) -> CarryContext:
    """The CSV's conventions: a decimal point, a minus sign, DMY with dots."""
    body = recorded(CSV_BANK_A, "chunk-1")["carry_out"]
    for name, value in changes.items():
        body[name] = {**body[name], **value} if isinstance(value, dict) else value
    return CarryContext.model_validate(body)


def row(text: str, ref: str = "r1", cells: Sequence[Json] = ()) -> Fragment:
    return Fragment.model_validate(
        {
            "ref": ref,
            "kind": "cells" if cells else "rows",
            "locator": "rows:12",
            "text": text,
            "cells": list(cells),
            "ocr": False,
        }
    )


# A chunk that declares no column's meaning: any layout holds any value.
NO_COLUMNS: Json = {"column_meanings": []}


def operation(**changes: Any) -> Json:
    """Alice's card payment, as the CSV's rows state it."""
    return {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "operation",
        "type": "cash_out",
        "account_ref": "acc-1",
        "booked_on": "2026-11-12",
        "amount": "45.50",
        "currency": "GEL",
        "direction": "out",
        "evidence": [{"fields": MATERIAL, "fragment_refs": ["r1"], "excerpt": ROW}],
        **changes,
    }


def cited(text: str, fields: Sequence[str] = MATERIAL) -> list[Json]:
    return [{"fields": list(fields), "fragment_refs": ["r1"], "excerpt": text}]


def issues_of(
    body: Json,
    fragments: Sequence[Fragment] = (row(ROW),),
    *,
    conventions: CarryContext | None = None,
    section: DraftSection = GEL_SECTION,
    mapped: bool = True,
    spreadsheet: bool = False,
) -> list[ItemIssue]:
    item = DraftItem.model_validate(body)
    draft = DraftContext(
        sections={section.ref: section},
        accounts={ACCOUNT.ref: ACCOUNT},
        mapped_refs=frozenset({"acc-1"} if mapped else ()),
        spreadsheet=spreadsheet,
    )
    read_with = conventions or carry()
    return check_item(
        item,
        {fragment.ref: Cited(fragment, read_with) for fragment in fragments},
        draft,
    )


def counted_of(
    body: Json,
    fragments: Sequence[Fragment] = (row(ROW),),
    *,
    conventions: CarryContext | None = None,
    spreadsheet: bool = False,
) -> Counted:
    """What reconciliation counts of the item."""
    draft = DraftContext(
        sections={GEL_SECTION.ref: GEL_SECTION},
        accounts={ACCOUNT.ref: ACCOUNT},
        mapped_refs=frozenset({"acc-1"}),
        spreadsheet=spreadsheet,
    )
    read_with = conventions or carry()
    return counted(
        DraftItem.model_validate(body),
        {fragment.ref: Cited(fragment, read_with) for fragment in fragments},
        draft,
    )


def codes(issues: Sequence[ItemIssue]) -> list[str]:
    return [issue.code for issue in issues]


def only(code: IssueCode, issues: Sequence[ItemIssue]) -> ItemIssue:
    (found,) = [issue for issue in issues if issue.code == code]
    return found


def test_a_card_payment_its_row_supports_raises_nothing() -> None:
    assert issues_of(operation()) == []


def test_every_code_has_the_severity_of_the_validation_table() -> None:
    assert {code.value: severity.value for code, severity in SEVERITIES.items()} == {
        "amount_not_in_excerpt": "blocking",
        "date_not_in_excerpt": "blocking",
        "currency_ambiguous": "blocking",
        "currency_not_in_excerpt": "warning",
        "sign_mismatch": "blocking",
        "classification_unverified": "warning",
        "fee_mismatch": "blocking",
        "reconciliation_discrepancy": "blocking",
        "reconciliation_insufficient_data": "warning",
        "evidence_missing": "blocking",
        "account_unmapped": "blocking",
        "ocr_correction_unconfirmed": "blocking",
        "model_retry_exhausted": "blocking",
        "ambiguous_layout": "warning",
    }


# amount_not_in_excerpt


def test_an_amount_the_excerpt_does_not_state_is_blocking() -> None:
    issue = only(IssueCode.AMOUNT_NOT_IN_EXCERPT, issues_of(operation(amount="54.50")))

    assert (issue.severity, issue.source, issue.fields) == (
        "blocking",
        "api",
        ("amount",),
    )


def test_an_amount_is_read_with_the_documents_decimal_comma() -> None:
    text = "12.11.2026 | Card payment | -1 045,50 | GEL"
    comma = carry(
        number_convention={"decimal_separator": ",", "thousands_separator": " "}
    )

    found = issues_of(
        operation(amount="1045.50", evidence=cited(text)),
        [row(text)],
        conventions=comma,
    )

    assert found == []


def test_an_amount_in_another_number_convention_is_not_read_into_the_excerpt() -> None:
    text = "12.11.2026 | Card payment | -45,50 | GEL"

    found = issues_of(operation(evidence=cited(text)), [row(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


def test_an_excerpt_the_fragment_does_not_hold_is_not_trusted() -> None:
    """The extractor's excerpt says 54.50, but its fragment, the source, says
    45.50."""
    made_up = "12.11.2026 | Card payment | -54.50 | GEL"

    found = issues_of(operation(amount="54.50", evidence=cited(made_up)))

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def spreadsheet_row(amount_cell: str) -> Fragment:
    return row(
        f"2026-11-12 | Card payment | {amount_cell} | GEL",
        cells=[
            {"cell": "A12", "value": "2026-11-12", "value_type": "date"},
            {"cell": "B12", "value": "Card payment", "value_type": "text"},
            {"cell": "C12", "value": amount_cell, "value_type": "number"},
            {"cell": "D12", "value": "GEL", "value_type": "text"},
        ],
    )


def test_a_spreadsheet_amount_equal_to_its_cell_raises_nothing() -> None:
    fragment = spreadsheet_row("-45.5")

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert found == []


def test_a_spreadsheet_amount_must_equal_its_cells_stored_value() -> None:
    """The text says 45.50, but the cell holds 45.55."""
    fragment = spreadsheet_row("-45.55").model_copy(
        update={"text": "2026-11-12 | Card payment | -45.50 | GEL"}
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    # Shown otherwise than stored, its sign is unclear too.
    assert codes(found) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.SIGN_MISMATCH,
    ]


def test_a_spreadsheet_value_without_cells_is_not_supported() -> None:
    """A spreadsheet's values are its cells' stored ones: a row without cells holds
    none."""
    assert codes(issues_of(operation(), spreadsheet=True)) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.DATE_NOT_IN_EXCERPT,
        IssueCode.SIGN_MISMATCH,
    ]


LONG = "12345678901234567890.123456789012345678"


def test_an_amount_differing_past_the_28th_digit_is_not_in_its_excerpt() -> None:
    """A 28-digit context would round both to one number."""
    text = f"12.11.2026 | Card payment | -{LONG} | GEL"

    found = issues_of(
        operation(amount=LONG[:-1] + "9", evidence=cited(text)), [row(text)]
    )

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


def test_an_amount_of_38_digits_its_excerpt_states_raises_nothing() -> None:
    text = f"12.11.2026 | Card payment | -{LONG} | GEL"

    assert issues_of(operation(amount=LONG, evidence=cited(text)), [row(text)]) == []


def test_a_spreadsheet_cell_differing_past_the_28th_digit_is_not_the_amount() -> None:
    fragment = spreadsheet_row(f"-{LONG}")

    found = issues_of(
        operation(amount=LONG[:-1] + "9", evidence=cited(fragment.text)),
        [fragment],
        spreadsheet=True,
    )

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


def test_an_amount_no_ledger_column_can_hold_is_not_supported() -> None:
    """NUMERIC(38,18) holds 20 integer digits: this amount can't be posted, and is
    never summed."""
    huge = "1" * 25
    text = f"12.11.2026 | Card payment | -{huge} | GEL"

    found = issues_of(operation(amount=huge, evidence=cited(text)), [row(text)])

    issue = only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found)
    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert issue.detail == {"reason": "scale_exceeded"}


def split_cites(amount_excerpt: str) -> list[Json]:
    """The card payment cited field by field, each with its own excerpt."""
    return [
        {
            "fields": ["kind", "type"],
            "fragment_refs": ["r1"],
            "excerpt": "Card payment",
        },
        {"fields": ["booked_on"], "fragment_refs": ["r1"], "excerpt": "12.11.2026"},
        {
            "fields": ["amount", "direction"],
            "fragment_refs": ["r1"],
            "excerpt": amount_excerpt,
        },
        {"fields": ["currency"], "fragment_refs": ["r1"], "excerpt": "GEL"},
    ]


def test_fields_cited_each_with_its_own_excerpt_raise_nothing() -> None:
    assert issues_of(operation(evidence=split_cites("-45.50"))) == []


@pytest.mark.parametrize(
    ("text", "excerpt"),
    [
        ("12.11.2026 | Card payment | -145.50 | GEL", "45.50 | GEL"),
        (ROW, "45.50 | GEL"),
        ("12.11.2026 | Card payment | (45.50) | GEL", "45.50"),
    ],
    ids=["cut-digits", "cut-minus", "cut-parentheses"],
)
def test_an_excerpt_that_cuts_a_number_supports_nothing(
    text: str, excerpt: str
) -> None:
    found = issues_of(operation(evidence=split_cites(excerpt)), [row(text)])

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_an_amount_is_read_only_in_the_excerpt_that_cites_it() -> None:
    """The row's 999.00 is its balance. The amount's own excerpt says -45.50, and
    the other excerpts of the row cite other fields."""
    text = "12.11.2026 | Card payment | -45.50 | 999.00 | GEL"

    found = issues_of(
        operation(amount="999.00", evidence=split_cites("-45.50")), [row(text)]
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_an_excerpt_spanning_two_fragments_supports_nothing() -> None:
    """No fragment holds it word for word, and the API never joins them."""
    evidence = [
        {
            "fields": MATERIAL,
            "fragment_refs": ["r1", "r2"],
            "excerpt": "12.11.2026 | Card payment | -45.50 GEL",
        }
    ]

    found = issues_of(
        operation(evidence=evidence),
        [row("12.11.2026 | Card payment | -45.50"), row("GEL", ref="r2")],
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def cells_row(cells: list[tuple[str, str, str]], text: str | None = None) -> Fragment:
    """A spreadsheet row of (cell, stored value, type), shown as its stored values
    unless ``text`` shows them otherwise."""
    shown = " | ".join(value for _, value, _ in cells) if text is None else text
    return row(
        shown,
        cells=[
            {"cell": cell, "value": value, "value_type": value_type}
            for cell, value, value_type in cells
        ],
    )


def test_a_displayed_amount_must_be_the_value_of_its_own_cell() -> None:
    """C12 shows -45.50 but holds -45.504. D12, a balance, holds 45.50: it is
    not the cell the excerpt shows the amount in."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.504", "number"),
            ("D12", "45.50", "number"),
            ("E12", "GEL", "text"),
        ],
        "2026-11-12 | Card payment | -45.50 | 999.00 | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    # Shown otherwise than stored, its sign is unclear too.
    assert codes(found) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.SIGN_MISMATCH,
    ]


def test_a_cell_showing_the_amount_with_another_value_makes_it_ambiguous() -> None:
    """Two cells show 45.50: one holds it, the other holds 45.504."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", "45.504", "number"),
            ("E12", "GEL", "text"),
        ],
        "2026-11-12 | Card payment | -45.50 | 45.50 | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)),
        [fragment],
        conventions=carry(**NO_COLUMNS),
        spreadsheet=True,
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_a_row_whose_text_does_not_split_into_its_cells_is_not_supported() -> None:
    """Three cells, but four parts of text: no part can be told to be a cell."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("C12", "-45.50", "number"),
            ("D12", "GEL", "text"),
        ],
        "2026-11-12 | Card payment | -45.50 | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


# date_not_in_excerpt


def test_a_date_the_excerpt_does_not_state_is_blocking() -> None:
    issue = only(
        IssueCode.DATE_NOT_IN_EXCERPT, issues_of(operation(booked_on="2026-11-13"))
    )

    assert (issue.severity, issue.fields) == ("blocking", ("booked_on",))


def test_a_date_is_read_in_the_documents_date_order() -> None:
    """In an MDY document, 12.11.2026 is the 11th of December."""
    mdy = carry(date_convention={"order": "MDY"})

    assert codes(issues_of(operation(), conventions=mdy)) == [
        IssueCode.DATE_NOT_IN_EXCERPT
    ]


def test_a_date_that_is_no_day_is_not_supported() -> None:
    """The contract's pattern lets 2026-02-31 through. No excerpt can state it."""
    text = "31.02.2026 | Card payment | -45.50 | GEL"

    found = issues_of(
        operation(booked_on="2026-02-31", evidence=cited(text)), [row(text)]
    )

    assert codes(found) == [IssueCode.DATE_NOT_IN_EXCERPT]


def test_a_spreadsheet_date_may_be_its_cells_stored_value() -> None:
    fragment = spreadsheet_row("-45.5")

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert IssueCode.DATE_NOT_IN_EXCERPT not in codes(found)


def date_cells(booked: str, valued: str) -> Fragment:
    return cells_row(
        [
            ("A12", booked, "date"),
            ("B12", valued, "date"),
            ("C12", "Card payment", "text"),
            ("D12", "-45.50", "number"),
            ("E12", "GEL", "text"),
        ],
    )


def test_a_spreadsheet_date_must_be_in_the_cells_its_excerpt_cites() -> None:
    """The booking date cited is the 12th. The 13th is another cell's, the value
    date's."""
    fragment = date_cells("2026-11-12", "2026-11-13")
    evidence = [
        {"fields": ["booked_on"], "fragment_refs": ["r1"], "excerpt": "2026-11-12"},
        {
            "fields": ["kind", "type", "amount", "currency", "direction"],
            "fragment_refs": ["r1"],
            "excerpt": "Card payment | -45.50 | GEL",
        },
    ]

    found = issues_of(
        operation(booked_on="2026-11-13", evidence=evidence),
        [fragment],
        conventions=carry(**NO_COLUMNS),
        spreadsheet=True,
    )

    assert codes(found) == [IssueCode.DATE_NOT_IN_EXCERPT]


def test_a_date_cell_shown_as_another_day_is_not_supported() -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-13", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", "GEL", "text"),
        ],
        "12.11.2026 | Card payment | -45.50 | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert codes(found) == [IssueCode.DATE_NOT_IN_EXCERPT]


@pytest.mark.parametrize(
    ("shown", "stored"),
    [("-45.50", "45.50"), ("45.50", "-45.50")],
    ids=["shown-negative-stored-positive", "shown-positive-stored-negative"],
)
def test_a_cell_must_show_its_stored_amount_with_its_sign(
    shown: str, stored: str
) -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", stored, "number"),
            ("D12", "GEL", "text"),
        ],
        f"2026-11-12 | Card payment | {shown} | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_a_balance_cell_must_show_its_stored_sign() -> None:
    fragment = cells_row(
        [
            ("A1", "2026-11-01", "date"),
            ("B1", "Opening balance", "text"),
            ("C1", "-500.00", "number"),
            ("D1", "GEL", "text"),
        ],
        "2026-11-01 | Opening balance | 500.00 | GEL",
    )
    body = {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "balance_snapshot",
        "account_ref": "acc-1",
        "booked_on": "2026-11-01",
        "amount": "500.00",
        "currency": "GEL",
        "balance_role": "opening",
        "evidence": cited(fragment.text, ["kind", "booked_on", "amount", "currency"]),
    }

    found = issues_of(body, [fragment], spreadsheet=True)

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


@pytest.mark.parametrize(
    ("shown", "stored", "found"),
    [
        ("45.50", "45.50", []),
        ("45.50", "-45.50", [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
    ],
    ids=["stored-as-shown", "stored-negative"],
)
def test_a_debit_cell_shows_and_stores_the_amount_unsigned(
    shown: str, stored: str, found: list[IssueCode]
) -> None:
    """A debit column carries the direction: its cell holds the magnitude."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", stored, "number"),
            ("D12", "", "empty"),
            ("E12", "GEL", "text"),
        ],
        f"2026-11-12 | Card payment | {shown} |  | GEL",
    )
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)

    issues = issues_of(
        operation(evidence=cited(fragment.text)),
        [fragment],
        conventions=columns,
        spreadsheet=True,
    )

    assert [code for code in codes(issues) if code != IssueCode.SIGN_MISMATCH] == found


@pytest.mark.parametrize(
    "shown",
    ["####", "", "12.11.26"],
    ids=["too-narrow", "blank", "two-digit-year"],
)
def test_a_date_cell_must_show_the_date_it_stores(shown: str) -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", "GEL", "text"),
        ],
        f"{shown} | Card payment | -45.50 | GEL",
    )

    found = issues_of(
        operation(evidence=cited(fragment.text)), [fragment], spreadsheet=True
    )

    assert codes(found) == [IssueCode.DATE_NOT_IN_EXCERPT]


# currency_ambiguous and currency_not_in_excerpt


def test_an_amount_without_a_currency_is_ambiguous() -> None:
    issue = only(IssueCode.CURRENCY_AMBIGUOUS, issues_of(operation(currency=None)))

    assert (issue.severity, issue.fields) == ("blocking", ("currency",))


def test_a_dollar_sign_is_ambiguous_whatever_currency_was_read() -> None:
    text = "12.11.2026 | Card payment | -45.50 | $"

    found = issues_of(
        operation(currency="USD", evidence=cited(text)),
        [row(text)],
        section=NO_CURRENCY_SECTION,
    )

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


def test_a_currency_that_conflicts_with_its_section_is_ambiguous() -> None:
    text = "12.11.2026 | Card payment | -45.50 | USD"

    found = issues_of(operation(currency="USD", evidence=cited(text)), [row(text)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


def test_a_currency_only_its_section_states_is_a_warning() -> None:
    text = "12.11.2026 | Card payment | -45.50"

    found = issues_of(operation(evidence=cited(text)), [row(text)])

    issue = only(IssueCode.CURRENCY_NOT_IN_EXCERPT, found)
    assert codes(found) == [IssueCode.CURRENCY_NOT_IN_EXCERPT]
    assert (issue.severity, issue.fields) == ("warning", ("currency",))


def test_a_currency_the_account_states_is_context_too() -> None:
    text = "12.11.2026 | Card payment | -45.50"
    in_gel = DraftAccount(ref="acc-1", currency="GEL")
    item = DraftItem.model_validate(operation(evidence=cited(text)))

    found = check_item(
        item,
        {"r1": Cited(row(text), carry())},
        DraftContext(
            sections={"s1": NO_CURRENCY_SECTION},
            accounts={"acc-1": in_gel},
            mapped_refs=frozenset({"acc-1"}),
            spreadsheet=False,
        ),
    )

    assert codes(found) == [IssueCode.CURRENCY_NOT_IN_EXCERPT]


def test_a_currency_no_excerpt_or_context_states_is_ambiguous() -> None:
    text = "12.11.2026 | Card payment | -45.50"

    found = issues_of(
        operation(evidence=cited(text)), [row(text)], section=NO_CURRENCY_SECTION
    )

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


@pytest.mark.parametrize(
    "stated",
    ["USD", "€"],
    ids=["code", "own-symbol"],
)
def test_a_currency_the_excerpt_contradicts_is_ambiguous_not_a_warning(
    stated: str,
) -> None:
    """The section says GEL, and so does the item. The row says otherwise."""
    text = f"12.11.2026 | Card payment | -45.50 | {stated}"

    found = issues_of(operation(evidence=cited(text)), [row(text)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


# sign_mismatch


def test_an_incoming_direction_for_a_negative_amount_is_a_sign_mismatch() -> None:
    issue = only(IssueCode.SIGN_MISMATCH, issues_of(operation(direction="in")))

    assert (issue.severity, issue.fields) == ("blocking", ("direction",))


def test_a_negative_amount_with_an_incoming_direction_is_a_sign_mismatch() -> None:
    text = "12.11.2026 | Refund | 45.50 | GEL"

    found = issues_of(
        operation(
            type="cash_in", amount="-45.50", direction="in", evidence=cited(text)
        ),
        [row(text)],
    )

    assert codes(found) == [IssueCode.SIGN_MISMATCH]


DEBIT_CREDIT = {
    "negative_style": "debit_credit_columns",
}
COLUMNS = [
    {"column": "A", "meaning": "booked_on"},
    {"column": "B", "meaning": "description"},
    {"column": "C", "meaning": "debit"},
    {"column": "D", "meaning": "credit"},
    {"column": "E", "meaning": "currency"},
]
DEBITED = "12.11.2026 | Card payment | 45.50 |  | GEL"


@pytest.mark.parametrize(
    ("direction", "found"),
    [("out", []), ("in", [IssueCode.SIGN_MISMATCH])],
    ids=["debit-out", "debit-in"],
)
def test_a_debit_column_means_out(direction: str, found: list[IssueCode]) -> None:
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)

    issues = issues_of(
        operation(direction=direction, evidence=cited(DEBITED)),
        [row(DEBITED)],
        conventions=columns,
    )

    assert codes(issues) == found


def test_a_credit_column_means_in() -> None:
    credited = "12.11.2026 | Refund |  | 45.50 | GEL"
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)

    issues = issues_of(
        operation(type="cash_in", direction="out", evidence=cited(credited)),
        [row(credited)],
        conventions=columns,
    )

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


def opening(text: str, amount: str) -> Json:
    return {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "balance_snapshot",
        "account_ref": "acc-1",
        "booked_on": "2026-11-01",
        "amount": amount,
        "currency": "GEL",
        "balance_role": "opening",
        "evidence": cited(text, ["kind", "booked_on", "amount", "currency"]),
    }


@pytest.mark.parametrize(
    ("shown", "amount", "found"),
    [
        ("500.00", "500.00", []),
        ("-500.00", "-500.00", []),
        ("-500.00", "500.00", [IssueCode.SIGN_MISMATCH]),
        ("500.00", "-500.00", [IssueCode.SIGN_MISMATCH]),
    ],
    ids=["positive", "negative", "minus-read-as-plus", "plus-read-as-minus"],
)
def test_a_balance_keeps_the_sign_its_excerpt_shows(
    shown: str, amount: str, found: list[IssueCode]
) -> None:
    text = f"01.11.2026 | Opening balance | {shown} | GEL"

    issues = issues_of(opening(text, amount), [row(text)])

    assert codes(issues) == found
    assert all(issue.fields == ("amount",) for issue in issues)


def test_an_amount_cited_alone_in_a_debit_column_means_out() -> None:
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)
    evidence = split_cites("45.50")

    issues = issues_of(
        operation(direction="in", evidence=evidence),
        [row(DEBITED)],
        conventions=columns,
    )

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


def test_the_same_amount_as_a_debit_and_a_credit_is_a_sign_mismatch() -> None:
    text = "12.11.2026 | Card payment | 45.50 | 45.50 | GEL"
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)

    issues = issues_of(
        operation(evidence=cited(text)), [row(text)], conventions=columns
    )

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


@pytest.mark.parametrize(
    "shown",
    ["- 45.50", "(45.50", "(45.50)"],
    ids=["detached-minus", "unmatched-parenthesis", "undeclared-parentheses"],
)
def test_an_unclear_sign_never_confirms_a_direction(shown: str) -> None:
    text = f"12.11.2026 | Card payment | {shown} | GEL"

    issues = issues_of(operation(evidence=cited(text)), [row(text)])

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


@pytest.mark.parametrize(
    "shown",
    ["-₾45.50", "-\u00a045.50", "- GEL 45.50"],
    ids=["minus-before-a-symbol", "minus-and-no-break-space", "minus-before-a-code"],
)
def test_a_sign_apart_from_its_amount_never_confirms_a_direction(shown: str) -> None:
    text = f"12.11.2026 | Card payment | {shown} | GEL"

    issues = issues_of(operation(evidence=cited(text)), [row(text)])

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


def test_an_excerpt_leaving_out_a_sign_apart_from_its_amount_supports_nothing() -> None:
    text = "12.11.2026 | Card payment | -₾45.50 | GEL"

    found = issues_of(operation(evidence=split_cites("₾45.50")), [row(text)])

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


@pytest.mark.parametrize(
    "meanings",
    [
        [
            {"column": "C", "meaning": "debit"},
            {"column": "C", "meaning": "credit"},
        ],
        [{"column": "D", "meaning": "credit"}],
        [{"column": "C", "meaning": "amount"}],
    ],
    ids=["debit-and-credit", "no-meaning", "neither-debit-nor-credit"],
)
def test_a_column_that_is_not_one_debit_or_credit_is_a_sign_mismatch(
    meanings: list[Json],
) -> None:
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=meanings)

    issues = issues_of(
        operation(evidence=cited(DEBITED)), [row(DEBITED)], conventions=columns
    )

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


def test_an_amount_shown_with_both_signs_and_no_direction_is_a_sign_mismatch() -> None:
    text = "12.11.2026 | Card payment | -45.50 | 45.50 | GEL"

    issues = issues_of(
        operation(direction=None, evidence=cited(text)),
        [row(text)],
        conventions=carry(**NO_COLUMNS),
    )

    assert codes(issues) == [IssueCode.SIGN_MISMATCH]


def test_a_fee_of_the_same_amount_is_not_the_amounts_evidence() -> None:
    """The transfer moves -1.50, and its fee of 1.50 is not a credit of 1.50."""
    text = "20.11.2026 | Transfer to deposit | -1.50 | fee 1.50 | GEL"

    issues = issues_of(
        operation(
            type="transfer",
            booked_on="2026-11-20",
            amount="1.50",
            components=[{"component": "fee", "amount": "1.50", "currency": "GEL"}],
            evidence=cited(text, [*MATERIAL, "components"]),
        ),
        [row(text)],
    )

    assert issues == []


def test_an_earlier_chunks_fragment_is_read_with_that_chunks_conventions() -> None:
    """The row came in a chunk where C was the debit column, written DMY. The
    item's own chunk reads C as credit, MDY: that never applies to the row."""
    earlier = carry(number_convention=DEBIT_CREDIT, column_meanings=COLUMNS)
    later = carry(
        number_convention=DEBIT_CREDIT,
        column_meanings=[
            {"column": "C", "meaning": "credit"},
            {"column": "D", "meaning": "debit"},
        ],
        date_convention={"order": "MDY"},
    )
    item = DraftItem.model_validate(operation(evidence=cited(DEBITED)))
    draft = DraftContext(
        sections={"s1": GEL_SECTION},
        accounts={"acc-1": ACCOUNT},
        mapped_refs=frozenset({"acc-1"}),
        spreadsheet=False,
    )

    as_sent = check_item(item, {"r1": Cited(row(DEBITED), earlier)}, draft)
    misread = check_item(item, {"r1": Cited(row(DEBITED), later)}, draft)

    assert as_sent == []
    assert codes(misread) == [IssueCode.DATE_NOT_IN_EXCERPT, IssueCode.SIGN_MISMATCH]


# classification_unverified


@pytest.mark.parametrize(
    ("kind_of", "text"),
    [
        ("cash_out", "30.11.2026 | Interest | 2.15 | GEL"),
        ("interest", "30.11.2026 | Card payment | 2.15 | GEL"),
    ],
    ids=["words-of-another-type", "no-words-of-its-type"],
)
def test_a_type_the_excerpts_words_do_not_support_is_a_warning(
    kind_of: str, text: str
) -> None:
    body = operation(
        type=kind_of,
        booked_on="2026-11-30",
        amount="2.15",
        direction="in",
        evidence=cited(text),
    )

    found = issues_of(body, [row(text)])

    issue = only(IssueCode.CLASSIFICATION_UNVERIFIED, found)
    assert codes(found) == [IssueCode.CLASSIFICATION_UNVERIFIED]
    assert (issue.severity, issue.fields) == ("warning", ("type",))


@pytest.mark.parametrize(
    "text",
    [
        "30.11.2026 | Interest | 2.15 | GEL",
        "30.11.2026 | Проценты по вкладу | 2.15 | GEL",
    ],
    ids=["english", "russian"],
)
def test_interest_in_the_excerpts_words_is_verified(text: str) -> None:
    body = operation(
        type="interest",
        booked_on="2026-11-30",
        amount="2.15",
        direction="in",
        evidence=cited(text),
    )

    assert issues_of(body, [row(text)]) == []


@pytest.mark.parametrize(
    ("kind_of", "text"),
    [
        ("cash_out", "30.11.2026 | Taxi ride | 2.15 | GEL"),
        ("cash_out", "30.11.2026 | Feed purchase | 2.15 | GEL"),
        ("cash_out", "30.11.2026 | Interesting gift | 2.15 | GEL"),
    ],
    ids=["taxi", "feed", "interesting"],
)
def test_a_word_that_only_begins_like_a_types_word_is_not_it(
    kind_of: str, text: str
) -> None:
    body = operation(
        type=kind_of,
        booked_on="2026-11-30",
        amount="2.15",
        direction="in",
        evidence=cited(text),
    )

    assert issues_of(body, [row(text)]) == []


@pytest.mark.parametrize(
    ("kind_of", "text"),
    [
        ("tax_withheld", "30.11.2026 | Taxes withheld | -2.15 | GEL"),
        ("fee", "30.11.2026 | Monthly fees | -2.15 | GEL"),
        ("tax_withheld", "30.11.2026 | Налоги удержаны | -2.15 | GEL"),
    ],
    ids=["taxes", "fees", "russian-inflection"],
)
def test_a_types_word_may_be_inflected(kind_of: str, text: str) -> None:
    body = operation(
        type=kind_of,
        booked_on="2026-11-30",
        amount="2.15",
        evidence=cited(text),
    )

    assert IssueCode.CLASSIFICATION_UNVERIFIED not in codes(
        issues_of(body, [row(text)])
    )


# fee_mismatch

TRANSFER_WITH_FEE = "20.11.2026 | Transfer to deposit | -300.00 | fee 1.50 | GEL"


def transfer(components: list[Json]) -> Json:
    return operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=components,
        evidence=cited(TRANSFER_WITH_FEE, [*MATERIAL, "components"]),
    )


def fee(amount: str, currency: str = "GEL") -> Json:
    return {"component": "fee", "amount": amount, "currency": currency}


def test_a_fee_component_the_excerpt_states_raises_nothing() -> None:
    assert issues_of(transfer([fee("1.50")]), [row(TRANSFER_WITH_FEE)]) == []


@pytest.mark.parametrize(
    "components",
    [
        [fee("2.00")],
        [],
        [fee("1.50"), fee("1.50")],
        [fee("1.50", "USD")],
        [fee("1.50"), fee("300.00")],
    ],
    ids=["other-fee", "fee-left-out", "fee-twice", "other-currency", "amount-as-fee"],
)
def test_fees_that_differ_from_the_excerpts_are_blocking(
    components: list[Json],
) -> None:
    found = issues_of(transfer(components), [row(TRANSFER_WITH_FEE)])

    issue = only(IssueCode.FEE_MISMATCH, found)
    assert codes(found) == [IssueCode.FEE_MISMATCH]
    assert (issue.severity, issue.fields) == ("blocking", ("components",))


def test_a_fee_item_is_its_own_fee() -> None:
    text = "30.11.2026 | Account fee | -5.00 | GEL"

    found = issues_of(
        operation(
            type="fee", booked_on="2026-11-30", amount="5.00", evidence=cited(text)
        ),
        [row(text)],
    )

    assert found == []


def test_a_fee_cell_must_hold_the_fee_it_shows() -> None:
    """The cell shows 2.00 and holds 20.00."""
    fragment = cells_row(
        [
            ("A20", "2026-11-20", "date"),
            ("B20", "Transfer to deposit", "text"),
            ("C20", "-300.00", "number"),
            ("D20", "fee", "text"),
            ("E20", "20.00", "number"),
            ("F20", "GEL", "text"),
        ],
        "2026-11-20 | Transfer to deposit | -300.00 | fee | 2.00 | GEL",
    )
    body = operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=[fee("2.00")],
        evidence=cited(fragment.text, [*MATERIAL, "components"]),
    )

    found = issues_of(body, [fragment], spreadsheet=True)

    assert codes(found) == [IssueCode.FEE_MISMATCH]


def test_a_fee_in_an_ambiguous_symbol_is_no_fee_in_the_items_currency() -> None:
    """The fee is cited apart, as "$2.00": it could be any dollar."""
    text = "20.11.2026 | Transfer to deposit | -300.00 | GEL | fee $2.00"
    evidence = [
        *cited(text[: text.index(" | fee")], MATERIAL),
        {"fields": ["components"], "fragment_refs": ["r1"], "excerpt": "fee $2.00"},
    ]
    body = operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=[fee("2.00")],
        evidence=evidence,
    )

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.FEE_MISMATCH]


def test_a_fee_in_its_own_currency_is_not_the_amounts_currency() -> None:
    """The GEL transfer's fee is in USD: only the fee says USD."""
    text = "20.11.2026 | Transfer to deposit | -300.00 | fee 1.50 USD | GEL"

    found = issues_of(
        operation(
            type="transfer",
            booked_on="2026-11-20",
            amount="300.00",
            components=[fee("1.50", "USD")],
            evidence=cited(text, [*MATERIAL, "components"]),
        ),
        [row(text)],
    )

    assert found == []


# evidence_missing


def test_a_material_field_without_evidence_is_blocking() -> None:
    body = operation(evidence=cited(ROW, ["kind", "booked_on", "direction"]))

    issue = only(IssueCode.EVIDENCE_MISSING, issues_of(body))

    assert (issue.severity, issue.fields) == (
        "blocking",
        ("type", "amount", "currency"),
    )


def test_a_field_the_document_does_not_state_needs_no_evidence() -> None:
    body = operation(value_on=None, document_date=None, evidence=cited(ROW, MATERIAL))

    assert IssueCode.EVIDENCE_MISSING not in codes(issues_of(body))


# account_unmapped


def test_an_account_ref_not_mapped_to_the_owners_account_is_blocking() -> None:
    issue = only(IssueCode.ACCOUNT_UNMAPPED, issues_of(operation(), mapped=False))

    assert (issue.severity, issue.fields) == ("blocking", ("account_ref",))


def test_an_item_without_an_account_ref_is_unmapped() -> None:
    assert codes(issues_of(operation(account_ref=None))) == [IssueCode.ACCOUNT_UNMAPPED]


# The extractor's issues


def test_the_extractors_issues_are_kept_as_reported_and_the_checks_still_run() -> None:
    reported: list[Json] = [
        {
            "code": "ocr_correction_unconfirmed",
            "fields": ["amount"],
            "detail_code": "low_confidence",
        },
        {"code": "model_retry_exhausted", "fields": ["booked_on"]},
        {"code": "ambiguous_layout", "fields": []},
    ]

    found = issues_of(operation(amount="54.50", extractor_issues=reported))

    assert [issue.model_dump(mode="json", exclude_none=True) for issue in found] == [
        {
            "code": "ocr_correction_unconfirmed",
            "severity": "blocking",
            "source": "extractor",
            "fields": ["amount"],
            "detail_code": "low_confidence",
        },
        {
            "code": "model_retry_exhausted",
            "severity": "blocking",
            "source": "extractor",
            "fields": ["booked_on"],
        },
        {
            "code": "ambiguous_layout",
            "severity": "warning",
            "source": "extractor",
            "fields": [],
        },
        {
            "code": "amount_not_in_excerpt",
            "severity": "blocking",
            "source": "api",
            "fields": ["amount"],
        },
    ]


def test_the_extractors_verdict_does_not_replace_the_apis() -> None:
    """The extractor reports nothing wrong, and the amount is still checked."""
    found = issues_of(operation(amount="54.50", extractor_issues=[]))

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


# Columns: what each one means, in the chunk that sent the row

LEDGER_COLUMNS = [
    {"column": "A", "meaning": "booked_on"},
    {"column": "B", "meaning": "description"},
    {"column": "C", "meaning": "debit"},
    {"column": "D", "meaning": "credit"},
    {"column": "E", "meaning": "balance"},
]


def test_a_balance_in_its_balance_column_keeps_its_sign_with_debit_columns() -> None:
    text = "01.11.2026 | Opening balance |  |  | 100.00"
    columns = carry(number_convention=DEBIT_CREDIT, column_meanings=LEDGER_COLUMNS)
    body = opening(text, "100.00")

    assert counted_of(body, [row(text)], conventions=columns).signed == Decimal(
        "100.00"
    )
    assert codes(issues_of(body, [row(text)], conventions=columns)) == [
        IssueCode.CURRENCY_NOT_IN_EXCERPT
    ]


def test_a_balance_column_is_no_movements_amount() -> None:
    """The row's balance is 954.50, and its debit 45.50."""
    text = "12.11.2026 | Card payment | 45.50 |  | 954.50 | GEL"
    columns = carry(
        number_convention=DEBIT_CREDIT,
        column_meanings=[*LEDGER_COLUMNS, {"column": "F", "meaning": "currency"}],
    )

    found = issues_of(
        operation(amount="954.50", direction="in", evidence=cited(text)),
        [row(text)],
        conventions=columns,
    )
    debit = issues_of(operation(evidence=cited(text)), [row(text)], conventions=columns)

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)
    assert debit == []


DATED_COLUMNS = [
    {"column": "A", "meaning": "booked_on"},
    {"column": "B", "meaning": "value_on"},
    {"column": "C", "meaning": "description"},
    {"column": "D", "meaning": "amount"},
    {"column": "E", "meaning": "currency"},
]
DATED = "12.11.2026 | 13.11.2026 | Card payment | -45.50 | GEL"


@pytest.mark.parametrize(
    ("booked_on", "value_on", "found"),
    [
        ("2026-11-12", "2026-11-13", []),
        ("2026-11-13", "2026-11-12", [IssueCode.DATE_NOT_IN_EXCERPT]),
    ],
    ids=["as-the-columns-say", "swapped"],
)
def test_a_date_is_read_only_in_its_own_column(
    booked_on: str, value_on: str, found: list[IssueCode]
) -> None:
    columns = carry(column_meanings=DATED_COLUMNS)
    body = operation(
        booked_on=booked_on,
        value_on=value_on,
        evidence=cited(DATED, [*MATERIAL, "value_on"]),
    )

    assert codes(issues_of(body, [row(DATED)], conventions=columns)) == found


# Cells mapped by their coordinates


def test_the_contracts_own_example_raises_nothing() -> None:
    """Its row A8:D8 shows four parts, and stores only A8 and C8."""
    example = contract_operation("/jobs/{job_id}/chunks/{chunk_no}", "put")[
        "requestBody"
    ]["content"]["application/json"]["example"]
    (fragment,) = example["fragments"]
    (body,) = example["items"]
    section = DraftSection.model_validate(example["sections"][0])
    draft = DraftContext(
        sections={section.ref: section},
        accounts={},
        mapped_refs=frozenset({"dep-01"}),
        spreadsheet=True,
    )

    found = check_item(
        DraftItem.model_validate(body),
        {
            fragment["ref"]: Cited(
                Fragment.model_validate(fragment),
                CarryContext.model_validate(example["carry_out"]),
            )
        },
        draft,
    )

    assert found == []


def sparse_row(cell_range: str | None, cells: list[Json]) -> Fragment:
    return Fragment.model_validate(
        {
            "ref": "r1",
            "kind": "cells",
            "locator": "Sheet1!B12:E12",
            "cell_range": cell_range,
            "text": "12.11.2026 | Card payment | -45.50 | GEL",
            "cells": cells,
            "ocr": False,
        }
    )


AMOUNT_CELL = {"cell": "D12", "value": "-45.50", "value_type": "number"}
DATE_CELL = {"cell": "B12", "value": "2026-11-12", "value_type": "date"}


def test_cells_listed_out_of_order_in_an_offset_range_are_mapped_by_column() -> None:
    fragment = sparse_row("B12:E12", [AMOUNT_CELL, DATE_CELL])

    found = issues_of(
        operation(evidence=cited(fragment.text)),
        [fragment],
        conventions=carry(**NO_COLUMNS),
        spreadsheet=True,
    )

    assert found == []


@pytest.mark.parametrize(
    ("cell_range", "cells"),
    [
        ("B12:E12", [AMOUNT_CELL, {**DATE_CELL, "cell": "B13"}]),
        ("B12:D12", [AMOUNT_CELL, DATE_CELL]),
        ("B12:E12", [AMOUNT_CELL, {**AMOUNT_CELL, "value": "-45.5"}, DATE_CELL]),
        (None, [AMOUNT_CELL, DATE_CELL]),
    ],
    ids=["cell-outside-the-row", "range-of-other-width", "cell-twice", "no-range"],
)
def test_cells_that_cant_be_placed_in_the_row_support_nothing(
    cell_range: str | None, cells: list[Json]
) -> None:
    fragment = sparse_row(cell_range, cells)

    found = issues_of(
        operation(evidence=cited(fragment.text)),
        [fragment],
        conventions=carry(**NO_COLUMNS),
        spreadsheet=True,
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_a_spreadsheet_without_cells_signs_nothing() -> None:
    assert counted_of(operation(), spreadsheet=True).signed is None


def test_a_spreadsheet_fee_without_its_cell_supports_no_component() -> None:
    found = issues_of(
        transfer([fee("1.50")]), [row(TRANSFER_WITH_FEE)], spreadsheet=True
    )

    assert IssueCode.FEE_MISMATCH in codes(found)


def test_a_spreadsheet_reads_no_number_where_the_convention_reads_none() -> None:
    """The document's point both separates decimals and groups thousands: its
    1.234 can't be read, even as a reader writes a stored number."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-1.234", "number"),
            ("D12", "GEL", "text"),
        ]
    )
    same = carry(number_convention={"thousands_separator": "."})

    found = issues_of(
        operation(amount="1.234", evidence=cited(fragment.text)),
        [fragment],
        conventions=same,
        spreadsheet=True,
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


# Grouping the convention doesn't declare


@pytest.mark.parametrize(
    ("amount", "excerpt"),
    [
        ("234.50", "12.11.2026 | Card payment | -1'234.50 | GEL"),
        ("234.50", "234.50"),
        ("1234.50", "12.11.2026 | Card payment | -1'234.50 | GEL"),
    ],
    ids=["part-in-a-full-cite", "short-cite", "whole"],
)
def test_a_number_grouped_otherwise_than_declared_supports_no_amount(
    amount: str, excerpt: str
) -> None:
    text = "12.11.2026 | Card payment | -1'234.50 | GEL"

    found = issues_of(
        operation(amount=amount, evidence=split_cites(excerpt)), [row(text)]
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


# Currencies


@pytest.mark.parametrize("shown", ["XCG", "£"], ids=["iso-code", "unresolved-symbol"])
def test_a_currency_the_row_shows_otherwise_is_ambiguous(shown: str) -> None:
    text = f"12.11.2026 | Card payment | -45.50 | {shown}"

    found = issues_of(operation(evidence=cited(text)), [row(text)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


def test_a_fee_in_an_unresolved_symbol_matches_no_component() -> None:
    text = "20.11.2026 | Transfer to deposit | -300.00 | fee £1.50 | GEL"

    found = issues_of(
        operation(
            type="transfer",
            booked_on="2026-11-20",
            amount="300.00",
            components=[fee("1.50")],
            evidence=cited(text, [*MATERIAL, "components"]),
        ),
        [row(text)],
    )

    assert codes(found) == [IssueCode.FEE_MISMATCH]


@pytest.mark.parametrize(
    ("currency", "shown"),
    [("GEL", "$"), ("USD", "GEL")],
    ids=["ambiguous-symbol", "other-currency"],
)
def test_a_currency_its_evidence_does_not_support_is_not_counted(
    currency: str, shown: str
) -> None:
    text = f"12.11.2026 | Card payment | -45.50 | {shown}"

    found = counted_of(operation(currency=currency, evidence=cited(text)), [row(text)])

    assert found == Counted(Decimal("-45.50"), None)


def test_a_currency_its_evidence_supports_is_counted() -> None:
    assert counted_of(operation()) == Counted(Decimal("-45.50"), "GEL")


# Material evidence must be real


def test_type_and_currency_cited_only_by_invented_excerpts_are_missing() -> None:
    evidence = [
        *cited(ROW, ["kind", "booked_on", "amount", "direction"]),
        {
            "fields": ["type", "currency"],
            "fragment_refs": ["r1"],
            "excerpt": "Interest credited in GEL",
        },
    ]

    found = issues_of(operation(evidence=evidence))

    issue = only(IssueCode.EVIDENCE_MISSING, found)
    assert issue.fields == ("type", "currency")
    assert IssueCode.CLASSIFICATION_UNVERIFIED not in codes(found)
    assert IssueCode.CURRENCY_NOT_IN_EXCERPT not in codes(found)


def test_a_fee_in_any_excerpt_of_the_item_must_be_a_component() -> None:
    """The amount cites -45.50 alone. The type cites the whole row, fee and all."""
    text = "12.11.2026 | Card payment | -45.50 | fee 2.00 | GEL"
    evidence = [
        {"fields": ["kind", "type"], "fragment_refs": ["r1"], "excerpt": text},
        *split_cites("-45.50")[1:],
    ]

    found = issues_of(operation(evidence=evidence), [row(text)])

    assert IssueCode.FEE_MISMATCH in codes(found)


# Contract terms

TERMS_ROW = (
    "Term deposit 41 | 01.11.2026 | 01.02.2027 | 12.00 % | 20.00 GEL on 01.12.2026"
)


def terms(**changes: Any) -> Json:
    stated: Json = {
        "effective_on": "2026-11-01",
        "maturity_on": "2027-02-01",
        "rate": "12.00",
        "rate_unit": "percent_per_year",
        "expected_payments": [
            {
                "due_on": "2026-12-01",
                "amount": "20.00",
                "currency": "GEL",
                "kind": "interest",
            }
        ],
        **changes,
    }
    return {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "contract_terms",
        "account_ref": "acc-1",
        "terms": stated,
        "evidence": [
            {"fields": ["kind", "terms"], "fragment_refs": ["r1"], "excerpt": TERMS_ROW}
        ],
    }


def test_terms_their_excerpt_states_raise_nothing() -> None:
    assert issues_of(terms(), [row(TERMS_ROW)]) == []


def test_a_term_date_that_is_no_day_is_not_supported() -> None:
    found = issues_of(terms(maturity_on="2027-02-31"), [row(TERMS_ROW)])

    issue = only(IssueCode.DATE_NOT_IN_EXCERPT, found)
    assert (codes(found), issue.fields) == ([IssueCode.DATE_NOT_IN_EXCERPT], ("terms",))


def test_an_invented_expected_payment_is_not_supported() -> None:
    invented = {
        "due_on": "2026-12-01",
        "amount": "5000.00",
        "currency": "USD",
        "kind": "interest",
    }

    found = issues_of(terms(expected_payments=[invented]), [row(TERMS_ROW)])

    assert codes(found) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.CURRENCY_AMBIGUOUS,
    ]
    assert all(issue.fields == ("terms",) for issue in found)


def test_terms_no_excerpt_cites_are_missing() -> None:
    body = {**terms(), "evidence": cited(TERMS_ROW, ["kind"])}

    found = issues_of(body, [row(TERMS_ROW)])

    assert only(IssueCode.EVIDENCE_MISSING, found).fields == ("terms",)


# Review 4: support that every check and every count share


@pytest.mark.parametrize(
    "cell_range", ["C12", "C12:C12"], ids=["one-cell", "one-cell-range"]
)
def test_a_range_of_one_cell_places_its_cell(cell_range: str) -> None:
    amount = Fragment.model_validate(
        {
            "ref": "r2",
            "kind": "cells",
            "locator": f"Sheet1!{cell_range}",
            "cell_range": cell_range,
            "text": "-45.50",
            "cells": [{"cell": "C12", "value": "-45.50", "value_type": "number"}],
            "ocr": False,
        }
    )
    evidence = [
        *split_cites("-45.50")[:2],
        {
            "fields": ["amount", "direction"],
            "fragment_refs": ["r2"],
            "excerpt": "-45.50",
        },
        split_cites("-45.50")[3],
    ]

    found = issues_of(operation(evidence=evidence), [row(ROW), amount])

    assert found == []


def test_a_range_that_runs_backwards_places_no_cell() -> None:
    fragment = sparse_row("E12:B12", [AMOUNT_CELL, DATE_CELL])

    found = issues_of(
        operation(evidence=cited(fragment.text)),
        [fragment],
        conventions=carry(**NO_COLUMNS),
        spreadsheet=True,
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)


def test_a_direction_citation_is_no_evidence_of_the_amount() -> None:
    """The amount's own excerpt says 10.00. Another, for the direction only, says
    5.00, the amount the item states: nothing counts."""
    note = row("Paid out -5.00 GEL", ref="r2").model_copy(update={"kind": "text"})
    text = "12.11.2026 | Card payment | -10.00 | GEL"
    evidence = [
        *cited(text, ["kind", "type", "booked_on", "amount", "currency"]),
        {"fields": ["direction"], "fragment_refs": ["r2"], "excerpt": note.text},
    ]
    body = operation(amount="5.00", evidence=evidence)

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(issues_of(body, [row(text), note]))
    assert counted_of(body, [row(text), note]).signed is None


def test_a_debit_column_means_out_whatever_the_negative_style() -> None:
    text = "5.00 | Card refund | GEL"
    columns = carry(
        column_meanings=[
            {"column": "A", "meaning": "debit"},
            {"column": "B", "meaning": "description"},
            {"column": "C", "meaning": "currency"},
        ]
    )
    body = operation(
        type="cash_in",
        amount="5.00",
        direction="in",
        evidence=cited(text, ["kind", "type", "amount", "currency", "direction"]),
    )

    assert codes(issues_of(body, [row(text)], conventions=columns)) == [
        IssueCode.EVIDENCE_MISSING,
        IssueCode.SIGN_MISMATCH,
    ]
    assert counted_of(body, [row(text)], conventions=columns).signed is None


def test_a_currency_that_is_no_iso_code_is_ambiguous_and_never_counts() -> None:
    text = "12.11.2026 | Card payment | -45.50 | ATM"
    body = operation(currency="ATM", evidence=cited(text))
    atm = DraftSection(ref="s1", account_refs=["acc-1"], currency="ATM")

    assert codes(issues_of(body, [row(text)], section=atm)) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]
    assert counted_of(body, [row(text)]).currency is None


@pytest.mark.parametrize(
    ("text", "convention"),
    [
        ("12.11.2026 | Card payment | -45.50 | fee 2,50 | GEL", {}),
        ("12.11.2026 | Card payment | -45.50 | fee 1'234.50 | GEL", {}),
    ],
    ids=["decimal-comma", "undeclared-grouping"],
)
def test_a_fee_whose_amount_cant_be_read_matches_no_component(
    text: str, convention: Json
) -> None:
    found = issues_of(
        operation(evidence=cited(text, [*MATERIAL, "components"])),
        [row(text)],
        conventions=carry(**convention),
    )

    assert IssueCode.FEE_MISMATCH in codes(found)


def test_a_currency_cell_storing_another_currency_than_shown_is_ambiguous() -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", "USD", "text"),
        ],
        "2026-11-12 | Card payment | -45.50 | GEL",
    )
    body = operation(evidence=cited(fragment.text))

    found = issues_of(body, [fragment], spreadsheet=True)

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert counted_of(body, [fragment], spreadsheet=True).currency is None


def terms_cells(due: str, amount: str) -> Fragment:
    return cells_row(
        [
            ("A3", "Term deposit 41", "text"),
            ("B3", "2026-11-01", "date"),
            ("C3", "2027-02-01", "date"),
            ("D3", "12.00 %", "text"),
            ("E3", due, "date"),
            ("F3", amount, "number"),
            ("G3", "GEL", "text"),
        ],
        "Term deposit 41 | 01.11.2026 | 01.02.2027 | 12.00 % | 01.12.2026 | 20.00 | GEL",
    )


def terms_cited(fragment: Fragment) -> Json:
    body = terms()
    body["evidence"] = cited(fragment.text, ["kind", "terms"])
    return body


def test_terms_their_cells_store_raise_nothing() -> None:
    fragment = terms_cells("2026-12-01", "20.00")

    assert issues_of(terms_cited(fragment), [fragment], spreadsheet=True) == []


def test_terms_cells_storing_other_values_than_shown_support_nothing() -> None:
    fragment = terms_cells("2026-12-11", "200.00")

    found = issues_of(terms_cited(fragment), [fragment], spreadsheet=True)

    assert codes(found) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.DATE_NOT_IN_EXCERPT,
    ]


def test_terms_of_a_spreadsheet_without_cells_support_nothing() -> None:
    found = issues_of(terms(), [row(TERMS_ROW)], spreadsheet=True)

    assert codes(found) == [
        IssueCode.AMOUNT_NOT_IN_EXCERPT,
        IssueCode.DATE_NOT_IN_EXCERPT,
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"rate": "99.99"},
        {
            "expected_payments": [
                {
                    "due_on": "2026-12-01",
                    "amount": "12.00",
                    "currency": "GEL",
                    "kind": "interest",
                }
            ]
        },
    ],
    ids=["other-rate", "rate-read-as-a-payment"],
)
def test_a_rate_and_a_payment_are_each_their_own_number(changes: Json) -> None:
    """The row's 12.00 % is the rate, and its 20.00 GEL the payment."""
    found = issues_of(terms(**changes), [row(TERMS_ROW)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


def test_a_payment_in_another_currency_than_the_terms_state_is_ambiguous() -> None:
    text = TERMS_ROW.replace("20.00 GEL", "20.00 USD")
    body = {**terms(), "evidence": cited(text, ["kind", "terms"])}

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


def test_a_rate_a_cell_stores_as_a_fraction_is_supported() -> None:
    fragment = cells_row(
        [
            ("A3", "Term deposit 41", "text"),
            ("B3", "2026-11-01", "date"),
            ("C3", "2027-02-01", "date"),
            ("D3", "0.12", "number"),
            ("E3", "2026-12-01", "date"),
            ("F3", "20.00", "number"),
            ("G3", "GEL", "text"),
        ],
        "Term deposit 41 | 01.11.2026 | 01.02.2027 | 12.00% | 01.12.2026 | 20.00 | GEL",
    )
    percent = fragment.model_copy(
        update={
            "cells": [
                cell.model_copy(update={"number_format": "0.00%"})
                if cell.cell == "D3"
                else cell
                for cell in fragment.cells
            ]
        }
    )

    assert issues_of(terms_cited(percent), [percent], spreadsheet=True) == []


# Step 3.6.1: values their evidence leaves unsupported, ambiguous or contradicted


def interest_shown(text: str, **changes: Any) -> Json:
    """The CSV's interest of 2.15, cited by ``text``."""
    return operation(
        type="interest",
        booked_on="2026-11-30",
        amount="2.15",
        direction="in",
        evidence=cited(text),
        **changes,
    )


@pytest.mark.parametrize("shown", ["2.15%", "2.15 %"], ids=["percent", "spaced"])
def test_a_number_a_percent_sign_follows_is_a_rate_never_the_amount(
    shown: str,
) -> None:
    text = f"30.11.2026 | Interest | {shown} | GEL"
    body = interest_shown(text)

    assert codes(issues_of(body, [row(text)])) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert counted_of(body, [row(text)]).signed is None


def test_the_interest_its_row_shows_as_money_is_supported_and_counted() -> None:
    text = "30.11.2026 | Interest | 2.15 | GEL"
    body = interest_shown(text)

    assert issues_of(body, [row(text)]) == []
    assert counted_of(body, [row(text)]) == Counted(Decimal("2.15"), "GEL")


def test_a_fee_a_percent_sign_follows_is_a_rate_matching_no_component() -> None:
    text = "20.11.2026 | Transfer to deposit | -300.00 | fee 1.50% | GEL"

    found = issues_of(
        operation(
            type="transfer",
            booked_on="2026-11-20",
            amount="300.00",
            components=[fee("1.50")],
            evidence=cited(text, [*MATERIAL, "components"]),
        ),
        [row(text)],
    )

    assert codes(found) == [IssueCode.FEE_MISMATCH]


@pytest.mark.parametrize(
    "shown",
    ["\u201345.50", "\u201445.50", "\u2013 45.50"],
    ids=["en-dash", "em-dash", "en-dash-apart"],
)
def test_a_dash_other_than_the_minus_is_an_unclear_sign_never_counted(
    shown: str,
) -> None:
    """Without a direction, the dash alone would sign it."""
    text = f"12.11.2026 | Card payment | {shown} | GEL"
    body = operation(direction=None, evidence=cited(text))

    assert codes(issues_of(body, [row(text)])) == [IssueCode.SIGN_MISMATCH]
    assert counted_of(body, [row(text)]).signed is None


@pytest.mark.parametrize(
    "amount", ["234.50", "1234.50"], ids=["the-last-group", "the-whole"]
)
def test_a_number_grouped_by_a_run_of_spaces_is_unread_never_counted(
    amount: str,
) -> None:
    text = "12.11.2026 | Card payment | -1  234.50 | GEL"
    body = operation(amount=amount, evidence=cited(text))

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).signed is None


REFUND = "12.11.2026 | Refund | 45.50 | GEL"


def refund_columns(*amount_meanings: str) -> CarryContext:
    """The CSV's columns, with C meaning each of ``amount_meanings``, in a
    document that writes a minus sign."""
    return carry(
        column_meanings=[
            {"column": "A", "meaning": "booked_on"},
            {"column": "B", "meaning": "description"},
            *({"column": "C", "meaning": meaning} for meaning in amount_meanings),
            {"column": "D", "meaning": "currency"},
        ]
    )


@pytest.mark.parametrize(
    "meanings",
    [("debit", "credit"), ("debit", "amount"), ("credit", "amount")],
    ids=["debit-and-credit", "debit-and-amount", "credit-and-amount"],
)
def test_a_column_of_several_meanings_gives_no_direction_whatever_the_style(
    meanings: tuple[str, ...],
) -> None:
    body = operation(type="cash_in", direction="in", evidence=cited(REFUND))
    columns = refund_columns(*meanings)

    assert codes(issues_of(body, [row(REFUND)], conventions=columns)) == [
        IssueCode.SIGN_MISMATCH
    ]
    assert counted_of(body, [row(REFUND)], conventions=columns).signed is None


def test_a_column_of_one_amount_meaning_signs_by_the_minus_sign() -> None:
    body = operation(type="cash_in", direction="in", evidence=cited(REFUND))
    columns = refund_columns("amount")

    assert issues_of(body, [row(REFUND)], conventions=columns) == []
    assert counted_of(body, [row(REFUND)], conventions=columns).signed == Decimal(
        "45.50"
    )


HEADING = row("Currency: GEL", ref="r2").model_copy(update={"kind": "text"})


def interest_in_its_row(shown: str) -> tuple[Json, list[Fragment]]:
    """Interest of 45.50, its amount cited by its row, which shows ``shown`` in
    its currency column, and its currency by the GEL section's heading."""
    text = f"12.11.2026 | Interest | 45.50 | {shown}"
    body = operation(
        type="interest",
        direction="in",
        evidence=[
            *cited(text, ["kind", "type", "booked_on", "amount", "direction"]),
            {"fields": ["currency"], "fragment_refs": ["r2"], "excerpt": "GEL"},
        ],
    )
    return body, [row(text), HEADING]


@pytest.mark.parametrize("shown", ["USD", "$"], ids=["other-code", "dollar-sign"])
def test_a_currency_the_amounts_own_row_contradicts_is_ambiguous(shown: str) -> None:
    body, fragments = interest_in_its_row(shown)

    issue = only(IssueCode.CURRENCY_AMBIGUOUS, issues_of(body, fragments))
    assert codes(issues_of(body, fragments)) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert issue.severity == "blocking"
    assert counted_of(body, fragments).currency is None


def test_a_currency_the_amounts_own_row_agrees_with_is_counted() -> None:
    body, fragments = interest_in_its_row("GEL")

    assert issues_of(body, fragments) == []
    assert counted_of(body, fragments) == Counted(Decimal("45.50"), "GEL")


CLIPPED_FEE = "20.11.2026 | Transfer to deposit | -300.00 | GEL | fee 2.00 USD"


def clipped_transfer(components: list[Json]) -> Json:
    """The transfer's excerpt stops after its fee's amount, before its currency."""
    excerpt = CLIPPED_FEE[: CLIPPED_FEE.index(" USD")]
    return operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=components,
        evidence=cited(excerpt, [*MATERIAL, "components"]),
    )


def test_a_fee_clause_an_excerpt_clips_still_states_its_fee() -> None:
    found = issues_of(clipped_transfer([]), [row(CLIPPED_FEE)])

    assert codes(found) == [IssueCode.FEE_MISMATCH]


def test_a_clipped_fee_clause_keeps_the_currency_its_fragment_writes() -> None:
    found = issues_of(clipped_transfer([fee("2.00", "USD")]), [row(CLIPPED_FEE)])

    assert found == []


def test_a_rate_shown_negative_is_not_a_positive_rate() -> None:
    text = TERMS_ROW.replace("12.00 %", "-12.00 %")
    body = {**terms(), "evidence": cited(text, ["kind", "terms"])}

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("terms",)


def test_a_rate_shown_negative_supports_a_negative_rate() -> None:
    text = TERMS_ROW.replace("12.00 %", "-12.00 %")
    body = {**terms(rate="-12.00"), "evidence": cited(text, ["kind", "terms"])}

    assert issues_of(body, [row(text)]) == []


def payment(due_on: str, amount: str) -> Json:
    return {"due_on": due_on, "amount": amount, "currency": "GEL", "kind": "interest"}


def test_a_payment_shown_negative_is_not_a_positive_payment() -> None:
    text = TERMS_ROW.replace("20.00 GEL", "-20.00 GEL")
    body = {**terms(), "evidence": cited(text, ["kind", "terms"])}

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("terms",)


def test_a_number_in_a_label_is_no_payment() -> None:
    """41 stands in "Term deposit 41", not beside the payment's due date."""
    body = terms(expected_payments=[payment("2026-12-01", "41")])

    found = issues_of(body, [row(TERMS_ROW)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("terms",)


TWO_PAYMENTS = (
    "Term deposit 41 | 01.11.2026 | 01.02.2027 | 12.00 % | "
    "20.00 GEL on 01.12.2026 | 30.00 GEL on 01.01.2027"
)


@pytest.mark.parametrize(
    ("payments", "found"),
    [
        (
            [payment("2026-12-01", "20.00"), payment("2027-01-01", "30.00")],
            [],
        ),
        (
            [payment("2026-12-01", "30.00"), payment("2027-01-01", "20.00")],
            [IssueCode.AMOUNT_NOT_IN_EXCERPT],
        ),
    ],
    ids=["each-with-its-due-date", "amounts-swapped"],
)
def test_each_payment_stands_in_its_own_evidence_with_its_due_date(
    payments: list[Json], found: list[IssueCode]
) -> None:
    body = {
        **terms(expected_payments=payments),
        "evidence": cited(TWO_PAYMENTS, ["kind", "terms"]),
    }

    assert codes(issues_of(body, [row(TWO_PAYMENTS)])) == found


@pytest.mark.parametrize(
    ("stored", "value_type"),
    [("", "empty"), ("ATM", "text"), ("USD", "text")],
    ids=["empty", "unknown-code", "other-currency"],
)
def test_a_currency_cell_must_store_the_currency_it_shows(
    stored: str, value_type: str
) -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", stored, value_type),
        ],
        "2026-11-12 | Card payment | -45.50 | GEL",
    )
    body = operation(evidence=cited(fragment.text))

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]
    assert counted_of(body, [fragment], spreadsheet=True).currency is None


def test_a_currency_cell_storing_the_currency_it_shows_is_counted() -> None:
    fragment = spreadsheet_row("-45.5")
    body = operation(evidence=cited(fragment.text))

    assert issues_of(body, [fragment], spreadsheet=True) == []
    assert counted_of(body, [fragment], spreadsheet=True).currency == "GEL"


def test_a_payments_currency_cell_must_store_the_currency_it_shows() -> None:
    fragment = terms_cells("2026-12-01", "20.00")
    usd = fragment.model_copy(
        update={
            "cells": [
                cell.model_copy(update={"value": "USD"}) if cell.cell == "G3" else cell
                for cell in fragment.cells
            ]
        }
    )

    found = issues_of(terms_cited(usd), [usd], spreadsheet=True)

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert only(IssueCode.CURRENCY_AMBIGUOUS, found).fields == ("terms",)


def net_interest(text: str) -> Json:
    """Interest of 45.50, net of a gross of 50.00 and 4.50 withheld."""
    return operation(
        type="interest",
        booked_on="2026-11-30",
        direction="in",
        components=[
            {"component": "gross", "amount": "50.00", "currency": "GEL"},
            {"component": "withholding", "amount": "4.50", "currency": "GEL"},
        ],
        evidence=cited(text, [*MATERIAL, "components"]),
    )


def test_components_their_excerpt_does_not_show_are_unsupported() -> None:
    text = "30.11.2026 | Interest | 45.50 | GEL"
    body = net_interest(text)

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("components",)
    assert counted_of(body, [row(text)]).components_shown is False


def test_components_their_excerpt_shows_are_supported() -> None:
    text = "30.11.2026 | Interest 50.00 less tax 4.50 | 45.50 | GEL"
    body = net_interest(text)

    assert issues_of(body, [row(text)]) == []
    assert counted_of(body, [row(text)]) == Counted(
        Decimal("45.50"), "GEL", components_shown=True
    )


# Review 1 of step 3.6.1


def payments_only(text: str, payments: list[Json]) -> Json:
    """Terms of expected payments alone, cited by ``text``."""
    body = terms(
        effective_on=None,
        maturity_on=None,
        rate=None,
        rate_unit=None,
        expected_payments=payments,
    )
    return {**body, "evidence": cited(text, ["kind", "terms"])}


def payments_cells() -> Fragment:
    return cells_row(
        [
            ("A3", "2026-12-01", "date"),
            ("B3", "20.00", "number"),
            ("C3", "GEL", "text"),
            ("D3", "2027-01-01", "date"),
            ("E3", "30.00", "number"),
            ("F3", "GEL", "text"),
        ],
        "01.12.2026 | 20.00 | GEL | 01.01.2027 | 30.00 | GEL",
    )


@pytest.mark.parametrize(
    ("payments", "found"),
    [
        ([payment("2026-12-01", "20.00"), payment("2027-01-01", "30.00")], []),
        (
            [payment("2026-12-01", "30.00"), payment("2027-01-01", "20.00")],
            [IssueCode.AMOUNT_NOT_IN_EXCERPT],
        ),
        (
            [payment("2026-12-01", "20.00"), payment("2027-01-01", "20.00")],
            [IssueCode.AMOUNT_NOT_IN_EXCERPT],
        ),
        (
            [payment("2026-12-01", "20.00"), payment("2026-12-01", "20.00")],
            [IssueCode.AMOUNT_NOT_IN_EXCERPT],
        ),
    ],
    ids=["each-with-its-due-date", "swapped", "reused-for-another-date", "twice"],
)
def test_a_spreadsheets_payment_is_bound_to_the_due_date_beside_it(
    payments: list[Json], found: list[IssueCode]
) -> None:
    fragment = payments_cells()
    body = payments_only(fragment.text, payments)

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == found


def test_payments_no_layout_binds_to_one_due_date_are_unsupported() -> None:
    """20.00 and 30.00 both follow 01.12.2026: neither can be told to be its."""
    text = "01.12.2026 | 20.00 | 30.00 | 01.01.2027"
    body = payments_only(
        text, [payment("2026-12-01", "20.00"), payment("2027-01-01", "30.00")]
    )

    assert codes(issues_of(body, [row(text)])) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Term deposit 41 payable 01.12.2026", [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
        ("Interest 41.00 GEL payable 01.12.2026", []),
    ],
    ids=["label-beside-the-date", "amount-in-its-currency"],
)
def test_a_number_in_a_label_beside_a_due_date_is_no_payment(
    text: str, found: list[IssueCode]
) -> None:
    amount = "41" if "41 " in text else "41.00"
    body = payments_only(text, [payment("2026-12-01", amount)])

    assert codes(issues_of(body, [row(text)])) == found


def paid_in(due_on: str, amount: str, currency: str) -> Json:
    return {**payment(due_on, amount), "currency": currency}


MIXED = "20.00 GEL on 01.12.2026 | 30.00 USD on 01.01.2027"


@pytest.mark.parametrize(
    ("payments", "found"),
    [
        (
            [
                paid_in("2026-12-01", "20.00", "GEL"),
                paid_in("2027-01-01", "30.00", "USD"),
            ],
            [],
        ),
        (
            [
                paid_in("2026-12-01", "20.00", "USD"),
                paid_in("2027-01-01", "30.00", "GEL"),
            ],
            [IssueCode.CURRENCY_AMBIGUOUS],
        ),
    ],
    ids=["each-in-its-currency", "currencies-swapped"],
)
def test_each_payment_is_in_the_currency_written_beside_it(
    payments: list[Json], found: list[IssueCode]
) -> None:
    body = payments_only(MIXED, payments)

    issues = issues_of(body, [row(MIXED)], section=NO_CURRENCY_SECTION)

    assert codes(issues) == found
    assert all(issue.fields == ("terms",) for issue in issues)


def test_a_payment_without_a_currency_beside_it_takes_its_context() -> None:
    text = "01.12.2026 | 20.00"

    assert (
        issues_of(payments_only(text, [payment("2026-12-01", "20.00")]), [row(text)])
        == []
    )


def iso_terms_cells(stored_due: str) -> Fragment:
    """The terms row, its dates shown as a reader writes ISO dates."""
    return cells_row(
        [
            ("A3", "Term deposit 41", "text"),
            ("B3", "2026-11-01", "date"),
            ("C3", "2027-02-01", "date"),
            ("D3", "12.00 %", "text"),
            ("E3", stored_due, "date"),
            ("F3", "20.00", "number"),
            ("G3", "GEL", "text"),
        ],
        "Term deposit 41 | 2026-11-01 | 2027-02-01 | 12.00 % | 2026-12-01 | 20.00 | GEL",
    )


@pytest.mark.parametrize(
    ("stored_due", "found"),
    [
        ("2026-12-01", []),
        (
            "2026-12-11",
            [IssueCode.AMOUNT_NOT_IN_EXCERPT, IssueCode.DATE_NOT_IN_EXCERPT],
        ),
    ],
    ids=["stored-as-shown", "stored-otherwise"],
)
def test_a_payments_due_date_cell_may_show_its_date_as_iso(
    stored_due: str, found: list[IssueCode]
) -> None:
    """In a DMY document, a spreadsheet's date cell may show 2026-12-01."""
    fragment = iso_terms_cells(stored_due)

    found_issues = issues_of(terms_cited(fragment), [fragment], spreadsheet=True)

    assert codes(found_issues) == found


@pytest.mark.parametrize(
    "shown",
    [
        "Interest 50.00 USD less tax 4.50 USD",
        "Interest \u201350.00 less tax 4.50",
        "Interest gross 4.50 tax 50.00",
    ],
    ids=["other-currency", "unclear-sign", "roles-swapped"],
)
def test_components_need_evidence_of_their_own_role_sign_and_currency(
    shown: str,
) -> None:
    text = f"30.11.2026 | {shown} | 45.50 | GEL"
    body = net_interest(text)

    found = issues_of(body, [row(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("components",)
    assert counted_of(body, [row(text)]).components_shown is False


def test_a_fee_no_component_names_is_carried_to_the_count() -> None:
    body = clipped_transfer([])

    assert counted_of(body, [row(CLIPPED_FEE)]).fees_agree is False


def test_a_fee_item_agrees_with_its_own_fee() -> None:
    text = "30.11.2026 | Account fee | -5.00 | GEL"
    body = operation(
        type="fee", booked_on="2026-11-30", amount="5.00", evidence=cited(text)
    )

    assert counted_of(body, [row(text)]).fees_agree is True


@pytest.mark.parametrize(
    ("stored", "value_type"),
    [("0", "number"), ("true", "boolean"), ("2026-11-12", "date")],
    ids=["number", "boolean", "date"],
)
def test_a_currency_cell_of_any_type_must_store_the_currency_it_shows(
    stored: str, value_type: str
) -> None:
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", stored, value_type),
        ],
        "2026-11-12 | Card payment | -45.50 | GEL",
    )
    body = operation(evidence=cited(fragment.text))

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]
    assert counted_of(body, [fragment], spreadsheet=True).currency is None


@pytest.mark.parametrize(
    ("cells", "text"),
    [
        (
            [
                ("A12", "2026-11-12", "date"),
                ("B12", "Card payment", "text"),
                ("C12", "-45.50", "number"),
            ],
            "2026-11-12 | Card payment | -45.50 GEL",
        ),
        (
            [
                ("A12", "2026-11-12", "date"),
                ("B12", "Card payment", "text"),
                ("C12", "-45.50", "number"),
            ],
            "2026-11-12 | Card payment | -45.50 | GEL",
        ),
    ],
    ids=["amount-cell-showing-its-currency", "currency-cell-left-out"],
)
def test_an_amount_cell_or_a_currency_cell_left_out_is_read_from_its_text(
    cells: list[tuple[str, str, str]], text: str
) -> None:
    fragment = cells_row(cells, text).model_copy(
        update={"cell_range": "A12:D12" if text.count("|") == 3 else "A12:C12"}
    )
    body = operation(evidence=cited(fragment.text))

    assert issues_of(body, [fragment], spreadsheet=True) == []
    assert counted_of(body, [fragment], spreadsheet=True).currency == "GEL"


@pytest.mark.parametrize(
    "also",
    ["description", "amount"],
    ids=["currency-and-description", "currency-and-amount"],
)
def test_a_column_that_may_hold_a_currency_contradicts_the_amounts(also: str) -> None:
    body, fragments = interest_in_its_row("USD")
    columns = carry(
        column_meanings=[
            {"column": "A", "meaning": "booked_on"},
            {"column": "B", "meaning": "description"},
            {"column": "C", "meaning": "amount"},
            {"column": "D", "meaning": "currency"},
            {"column": "D", "meaning": also},
        ]
    )

    assert codes(issues_of(body, fragments, conventions=columns)) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]
    assert counted_of(body, fragments, conventions=columns).currency is None


def test_a_number_grouped_by_thin_spaces_is_unread_never_counted() -> None:
    text = "12.11.2026 | Card payment | -1\u2009\u2009234.50 | GEL"
    body = operation(amount="234.50", evidence=cited(text))

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).signed is None


# Review 2 of step 3.6.1


@pytest.mark.parametrize(
    ("shown", "amount"),
    [
        ("-1234  567.89", "567.89"),
        ("-1234  567.89", "1234"),
        ("-1234\u2009\u2009567.89", "567.89"),
    ],
    ids=["suffix", "prefix", "thin-spaces"],
)
def test_no_part_of_a_number_with_a_long_first_group_counts(
    shown: str, amount: str
) -> None:
    text = f"12.11.2026 | Refund | {shown} | GEL"
    body = operation(
        type="cash_in", amount=amount, direction="in", evidence=cited(text)
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).signed is None


@pytest.mark.parametrize(
    "meanings",
    [("debit", "description"), ("amount", "currency")],
    ids=["debit-and-description", "amount-and-currency"],
)
@pytest.mark.parametrize(
    "text",
    ["12.11.2026 | Refund | 45.50 | GEL | 45.50", REFUND],
    ids=["shown-again-in-e", "shown-once"],
)
def test_a_column_of_mixed_meanings_showing_the_amount_leaves_its_sign_unclear(
    meanings: tuple[str, ...], text: str
) -> None:
    body = operation(type="cash_in", direction="in", evidence=cited(text))
    columns = refund_columns(*meanings)

    assert IssueCode.SIGN_MISMATCH in codes(
        issues_of(body, [row(text)], conventions=columns)
    )
    assert counted_of(body, [row(text)], conventions=columns).signed is None


def interest_net_of_a_fee(text: str) -> Json:
    return operation(
        type="interest",
        booked_on="2026-11-30",
        direction="in",
        components=[
            {"component": "gross", "amount": "50.00", "currency": "GEL"},
            {"component": "fee", "amount": "4.50", "currency": "GEL"},
        ],
        evidence=cited(text, [*MATERIAL, "components"]),
    )


@pytest.mark.parametrize(
    "fee_shown", ["\u20134.50", "- 4.50"], ids=["en-dash", "minus-apart"]
)
def test_a_fee_of_an_unclear_sign_matches_no_component(fee_shown: str) -> None:
    text = f"30.11.2026 | Interest 50.00 less fee {fee_shown} | 45.50 | GEL"
    body = interest_net_of_a_fee(text)

    assert IssueCode.FEE_MISMATCH in codes(issues_of(body, [row(text)]))
    found = counted_of(body, [row(text)])
    assert (found.fees_agree, found.components_shown) == (False, False)


@pytest.mark.parametrize("fee_shown", ["4.50", "-4.50"], ids=["unsigned", "minus"])
def test_a_fee_of_a_clear_sign_matches_its_component(fee_shown: str) -> None:
    text = f"30.11.2026 | Interest 50.00 less fee {fee_shown} | 45.50 | GEL"
    body = interest_net_of_a_fee(text)

    assert issues_of(body, [row(text)]) == []
    assert counted_of(body, [row(text)]).components_shown is True


def gross_fee_and_tax(*excerpts: str) -> Json:
    """Interest of 41.00: 50.00 gross, less a fee of 4.50 and 4.50 withheld."""
    return operation(
        type="interest",
        booked_on="2026-11-30",
        amount="41.00",
        direction="in",
        components=[
            {"component": "gross", "amount": "50.00", "currency": "GEL"},
            {"component": "fee", "amount": "4.50", "currency": "GEL"},
            {"component": "withholding", "amount": "4.50", "currency": "GEL"},
        ],
        evidence=[
            {
                "fields": [*MATERIAL, "components"] if index == 0 else ["components"],
                "fragment_refs": ["r1"],
                "excerpt": excerpt,
            }
            for index, excerpt in enumerate(excerpts)
        ],
    )


ONE_FOR_TWO = "30.11.2026 | Interest 50.00 less fee tax 4.50 | 41.00 | GEL"


@pytest.mark.parametrize(
    "excerpts",
    [(ONE_FOR_TWO, "tax 4.50"), (ONE_FOR_TWO, "fee tax 4.50")],
    ids=["with-the-tax-cited-apart", "with-the-fee-cited-apart"],
)
def test_one_number_is_never_two_components_whatever_the_citations(
    excerpts: tuple[str, ...],
) -> None:
    for order in (excerpts, excerpts[::-1]):
        body = gross_fee_and_tax(*order)
        body["evidence"][0]["fields"] = [*MATERIAL, "components"]

        found = codes(issues_of(body, [row(ONE_FOR_TWO)]))

        assert IssueCode.FEE_MISMATCH in found, order
        assert counted_of(body, [row(ONE_FOR_TWO)]).components_shown is False, order


def test_two_numbers_of_one_amount_are_two_components() -> None:
    text = "30.11.2026 | Interest 50.00 less fee 4.50 tax 4.50 | 41.00 | GEL"
    body = gross_fee_and_tax(text)

    assert issues_of(body, [row(text)]) == []
    assert counted_of(body, [row(text)]).components_shown is True


def terms_cited_by(fragment: Fragment, payments: list[Json], *excerpts: str) -> Json:
    body = payments_only(fragment.text, payments)
    body["evidence"] = [
        {"fields": ["kind", "terms"], "fragment_refs": ["r1"], "excerpt": excerpt}
        for excerpt in excerpts
    ]
    return body


def test_a_label_an_excerpt_clips_is_still_a_label() -> None:
    fragment = row("Term deposit 41 | 01.12.2026")
    body = terms_cited_by(fragment, [payment("2026-12-01", "41")], "41 | 01.12.2026")

    assert codes(issues_of(body, [fragment])) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]


CLIPPED_SCHEDULE = "20.00 | GEL | 01.01.2027"


@pytest.mark.parametrize(
    ("payments", "found"),
    [
        ([payment("2027-01-01", "20.00")], [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
        ([payment("2026-12-01", "20.00"), payment("2027-01-01", "30.00")], []),
    ],
    ids=["rebound-by-a-clip", "as-the-row-binds-them"],
)
def test_a_payment_is_bound_by_its_row_whatever_the_citations(
    payments: list[Json], found: list[IssueCode]
) -> None:
    fragment = payments_cells()
    for order in ((fragment.text, CLIPPED_SCHEDULE), (CLIPPED_SCHEDULE, fragment.text)):
        body = terms_cited_by(fragment, payments, *order)

        assert codes(issues_of(body, [fragment], spreadsheet=True)) == found, order


def test_payments_shown_negative_are_negative_payments() -> None:
    fragment = cells_row(
        [
            ("A3", "2026-12-01", "date"),
            ("B3", "-20.00", "number"),
            ("C3", "GEL", "text"),
            ("D3", "2027-01-01", "date"),
            ("E3", "-30.00", "number"),
            ("F3", "GEL", "text"),
        ],
        "01.12.2026 | -20.00 | GEL | 01.01.2027 | -30.00 | GEL",
    )
    payments = [payment("2026-12-01", "-20.00"), payment("2027-01-01", "-30.00")]

    body = terms_cited_by(fragment, payments, fragment.text)

    assert issues_of(body, [fragment], spreadsheet=True) == []


def payment_row(stored: str | None) -> Fragment:
    """01.12.2026 | 20.00 | GEL, its currency cell storing ``stored``, or left out."""
    cells = [("A3", "2026-12-01", "date"), ("B3", "20.00", "number")]
    if stored is not None:
        cells.append(("C3", stored, "empty" if stored == "" else "text"))
    fragment = cells_row(cells, "01.12.2026 | 20.00 | GEL")
    return fragment.model_copy(update={"cell_range": "A3:C3"})


@pytest.mark.parametrize(
    ("stored", "found"),
    [
        ("USD", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("ATM", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("GEL", []),
        (None, []),
    ],
    ids=["other-currency", "unknown-code", "empty", "as-shown", "left-out"],
)
def test_a_payments_currency_cell_counts_however_little_the_excerpt_quotes(
    stored: str | None, found: list[IssueCode]
) -> None:
    fragment = payment_row(stored)
    body = terms_cited_by(
        fragment, [payment("2026-12-01", "20.00")], "01.12.2026 | 20.00"
    )

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == found


def test_a_payment_between_two_currencies_is_in_neither() -> None:
    text = "USD 20.00 GEL on 01.12.2026 | 30.00 USD on 01.01.2027"
    payments = [
        paid_in("2026-12-01", "20.00", "GEL"),
        paid_in("2027-01-01", "30.00", "USD"),
    ]

    found = issues_of(payments_only(text, payments), [row(text)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


TWINS = "01.12.2026 | 20.00 GEL | 01.12.2026 | 20.00 USD"


@pytest.mark.parametrize(
    ("currencies", "found"),
    [
        (("GEL", "USD"), []),
        (("GEL", "GEL"), [IssueCode.CURRENCY_AMBIGUOUS]),
    ],
    ids=["one-in-each", "both-in-gel"],
)
def test_payments_alike_but_for_their_currency_each_take_their_own(
    currencies: tuple[str, str], found: list[IssueCode]
) -> None:
    payments = [paid_in("2026-12-01", "20.00", currency) for currency in currencies]

    issues = issues_of(payments_only(TWINS, payments), [row(TWINS)])

    assert codes(issues) == found


def test_a_number_beside_the_currency_cells_shown_text_is_no_amount_cell() -> None:
    """D, the currency column, shows "1 GEL" and stores 999."""
    fragment = cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", "999", "number"),
        ],
        "2026-11-12 | Card payment | -45.50 | 1 GEL",
    )
    body = operation(evidence=cited(fragment.text))

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]
    assert counted_of(body, [fragment], spreadsheet=True).currency is None


def fee_cells(label: str | None) -> Fragment:
    """A GEL transfer with its fee in USD, the fee's label cell storing ``label``,
    or left out."""
    cells = [
        ("A20", "2026-11-20", "date"),
        ("B20", "Transfer to deposit", "text"),
        ("C20", "-300.00", "number"),
        ("D20", "GEL", "text"),
    ]
    if label is not None:
        cells.append(("E20", label, "text"))
    cells.append(("F20", "2.00", "number"))
    fragment = cells_row(
        cells, "2026-11-20 | Transfer to deposit | -300.00 | GEL | fee USD | 2.00"
    )
    return fragment.model_copy(update={"cell_range": "A20:F20"})


@pytest.mark.parametrize(
    ("label", "found"),
    [
        ("fee USD", []),
        (None, []),
        ("fee GEL", [IssueCode.FEE_MISMATCH]),
        ("fee", [IssueCode.FEE_MISMATCH]),
    ],
    ids=["stored-as-shown", "left-out", "stored-in-another", "stored-without"],
)
def test_a_spreadsheet_fee_is_in_the_currency_its_cells_show_and_store(
    label: str | None, found: list[IssueCode]
) -> None:
    fragment = fee_cells(label)
    body = operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=[fee("2.00", "USD")],
        evidence=cited(fragment.text, [*MATERIAL, "components"]),
    )

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == found


@pytest.mark.parametrize(
    ("convention", "shown"),
    [
        ({"order": "DMY", "separator": "."}, "2026-12-01"),
        ({"order": "YMD", "separator": "-"}, "2026-12-01"),
    ],
    ids=["dmy-document", "ymd-document"],
)
def test_a_payments_iso_date_cell_binds_once_in_any_convention(
    convention: Json, shown: str
) -> None:
    fragment = cells_row(
        [
            ("A3", "2026-12-01", "date"),
            ("B3", "20.00", "number"),
            ("C3", "GEL", "text"),
        ],
        f"{shown} | 20.00 | GEL",
    )
    body = payments_only(fragment.text, [payment("2026-12-01", "20.00")])

    found = issues_of(
        body,
        [fragment],
        conventions=carry(date_convention=convention),
        spreadsheet=True,
    )

    assert found == []


@pytest.mark.parametrize(
    ("stored", "found"),
    [
        ("-12% plus 12", [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
        ("12.00 %", []),
    ],
    ids=["another-signed-rate", "the-rate-shown"],
)
def test_a_rate_cell_must_store_the_signed_rate_it_shows(
    stored: str, found: list[IssueCode]
) -> None:
    fragment = terms_cells("2026-12-01", "20.00")
    changed = fragment.model_copy(
        update={
            "cells": [
                cell.model_copy(update={"value": stored}) if cell.cell == "D3" else cell
                for cell in fragment.cells
            ]
        }
    )

    assert codes(issues_of(terms_cited(changed), [changed], spreadsheet=True)) == found


# Review 3 of step 3.6.1


def text_fragment(text: str, ref: str = "r1") -> Fragment:
    return row(text, ref=ref).model_copy(update={"kind": "text"})


YMD_DASHED = carry(date_convention={"order": "YMD", "separator": "-"})


@pytest.mark.parametrize(
    ("text", "amount", "conventions"),
    [
        ("2026-11-12 123  456.50 GEL", "456.50", YMD_DASHED),
        ("12.11.2026 Refund -1234,567  890.50 GEL", "890.50", None),
        ("12.11.2026 Refund -1  23.50 GEL", "23.50", None),
    ],
    ids=["after-a-date", "comma-then-spaces", "short-group"],
)
def test_no_part_of_a_run_the_convention_cant_read_counts(
    text: str, amount: str, conventions: CarryContext | None
) -> None:
    body = operation(
        type="cash_in", amount=amount, direction="in", evidence=cited(text)
    )
    fragment = text_fragment(text)

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(
        issues_of(body, [fragment], conventions=conventions)
    )
    assert counted_of(body, [fragment], conventions=conventions).signed is None


def test_an_amount_after_a_date_of_the_convention_counts() -> None:
    text = "2026-11-12 456.50 GEL"
    body = operation(
        type="cash_in", amount="456.50", direction="in", evidence=cited(text)
    )
    fragment = text_fragment(text)

    assert issues_of(body, [fragment], conventions=YMD_DASHED) == []
    assert counted_of(body, [fragment], conventions=YMD_DASHED).signed == Decimal(
        "456.50"
    )


@pytest.mark.parametrize(
    ("shown", "found"),
    [
        ("\u2013+45.50", [IssueCode.SIGN_MISMATCH]),
        ("- +45.50", [IssueCode.SIGN_MISMATCH]),
        ("+45.50", []),
    ],
    ids=["en-dash-then-plus", "minus-apart-then-plus", "plus"],
)
def test_a_plus_beside_another_sign_never_confirms_an_income(
    shown: str, found: list[IssueCode]
) -> None:
    text = f"12.11.2026 | Refund | {shown} | GEL"
    body = operation(type="cash_in", direction="in", evidence=cited(text))

    assert codes(issues_of(body, [row(text)])) == found
    expected = None if found else Decimal("45.50")
    assert counted_of(body, [row(text)]).signed == expected


def interest_net_of(text: str, amount: str, *deductions: Json) -> Json:
    return operation(
        type="interest",
        booked_on="2026-11-30",
        amount=amount,
        direction="in",
        components=[
            {"component": "gross", "amount": "50.00", "currency": "GEL"},
            *deductions,
        ],
        evidence=cited(text, [*MATERIAL, "components"]),
    )


WITHHELD = "30.11.2026 Interest gross 50.00 less tax 4.50, net 45.50 GEL"
TAX = {"component": "withholding", "amount": "4.50", "currency": "GEL"}


def test_a_withholding_the_evidence_states_must_be_a_component() -> None:
    """Claimed as its gross of 50.00, the interest leaves out the 4.50 withheld."""
    body = interest_net_of(WITHHELD, "50.00")

    found = issues_of(body, [text_fragment(WITHHELD)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("components",)
    assert counted_of(body, [text_fragment(WITHHELD)]).components_shown is False


def test_a_net_with_every_stated_deduction_is_shown() -> None:
    body = interest_net_of(WITHHELD, "45.50", TAX)

    assert issues_of(body, [text_fragment(WITHHELD)]) == []
    assert counted_of(body, [text_fragment(WITHHELD)]).components_shown is True


@pytest.mark.parametrize(
    ("clause", "deduction", "code"),
    [
        ("fee 4.50 kr", fee("4.50"), IssueCode.FEE_MISMATCH),
        ("tax 4.50 kr", TAX, IssueCode.AMOUNT_NOT_IN_EXCERPT),
    ],
    ids=["fee", "tax"],
)
def test_a_deduction_in_kr_is_in_no_one_currency(
    clause: str, deduction: Json, code: IssueCode
) -> None:
    text = f"30.11.2026 | Interest 50.00 {clause} | 45.50 | GEL"
    body = interest_net_of(text, "45.50", deduction)

    assert code in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).components_shown is False


@pytest.mark.parametrize(
    ("clause", "deduction"),
    [("fee 4.50 GEL", fee("4.50")), ("tax 4.50 GEL", TAX)],
    ids=["fee", "tax"],
)
def test_a_deduction_in_its_code_is_in_that_currency(
    clause: str, deduction: Json
) -> None:
    text = f"30.11.2026 | Interest 50.00 {clause} | 45.50 | GEL"
    body = interest_net_of(text, "45.50", deduction)

    assert issues_of(body, [row(text)]) == []
    assert counted_of(body, [row(text)]).components_shown is True


@pytest.mark.parametrize(
    ("mark", "found"),
    [("kr", [IssueCode.CURRENCY_AMBIGUOUS]), ("GEL", [])],
    ids=["kr", "gel"],
)
def test_a_payments_neighbouring_kr_is_in_no_one_currency(
    mark: str, found: list[IssueCode]
) -> None:
    fragment = row(f"01.12.2026 | 20.00 | {mark}")
    body = terms_cited_by(
        fragment, [payment("2026-12-01", "20.00")], "01.12.2026 | 20.00"
    )

    assert codes(issues_of(body, [fragment])) == found


def cell_with_fee(stored: str, value_type: str = "text") -> Fragment:
    return cells_row(
        [
            ("A12", "2026-11-12", "date"),
            ("B12", "Card payment", "text"),
            ("C12", "-45.50", "number"),
            ("D12", stored, value_type),
        ],
        "2026-11-12 | Card payment | -45.50 | GEL fee 2.00 USD",
    )


def cited_apart_through_gel() -> list[Json]:
    return [
        {
            "fields": ["kind", "type"],
            "fragment_refs": ["r1"],
            "excerpt": "Card payment",
        },
        {"fields": ["booked_on"], "fragment_refs": ["r1"], "excerpt": "2026-11-12"},
        {
            "fields": ["amount", "direction"],
            "fragment_refs": ["r1"],
            "excerpt": "-45.50",
        },
        {"fields": ["currency"], "fragment_refs": ["r1"], "excerpt": "GEL"},
    ]


@pytest.mark.parametrize(
    ("stored", "value_type", "found"),
    [
        ("", "empty", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("ATM", "text", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("USD", "text", [IssueCode.CURRENCY_AMBIGUOUS]),
        ("GEL fee 2.00 USD", "text", []),
    ],
    ids=["empty", "unknown-code", "the-fees-currency", "as-shown"],
)
def test_a_cell_of_the_items_currency_and_a_fee_stores_both(
    stored: str, value_type: str, found: list[IssueCode]
) -> None:
    fragment = cell_with_fee(stored, value_type)
    body = operation(evidence=cited_apart_through_gel())

    assert codes(issues_of(body, [fragment], spreadsheet=True)) == found
    expected = None if found else "GEL"
    assert counted_of(body, [fragment], spreadsheet=True).currency == expected


def payments_cells_storing(**stored: str) -> Fragment:
    fragment = payments_cells()
    return fragment.model_copy(
        update={
            "cells": [
                cell.model_copy(update={"value": stored[cell.cell]})
                if cell.cell in stored
                else cell
                for cell in fragment.cells
            ]
        }
    )


@pytest.mark.parametrize(
    "stored",
    [
        {"B3": "999", "D3": "2027-01-03"},
        {"B3": "999"},
        {"D3": "2027-01-03"},
    ],
    ids=["both", "amount-alone", "date-alone"],
)
def test_cells_storing_otherwise_bind_nothing_else(stored: dict[str, str]) -> None:
    """The row binds 30.00 to 1 January, whatever its other cells store."""
    fragment = payments_cells_storing(**stored)
    body = terms_cited_by(fragment, [payment("2026-12-01", "30.00")], fragment.text)

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(
        issues_of(body, [fragment], spreadsheet=True)
    )


SCHEDULE = [
    row("01.12.2026 | 20.00 | USD", ref="r1"),
    row("01.01.2027 | 30.00", ref="r2"),
    row("01.02.2027 | 40.00 | GEL", ref="r3"),
]


def schedule(middle: str, fragments: Sequence[Fragment] = SCHEDULE) -> Json:
    body = payments_only(
        "",
        [
            paid_in("2026-12-01", "20.00", "USD"),
            paid_in("2027-01-01", "30.00", middle),
            paid_in("2027-02-01", "40.00", "GEL"),
        ],
    )
    body["evidence"] = [
        {"fields": ["kind", "terms"], "fragment_refs": [f.ref], "excerpt": f.text}
        for f in fragments
    ]
    return body


@pytest.mark.parametrize("middle", ["USD", "GEL"], ids=["usd", "gel"])
def test_a_payment_borrows_no_currency_from_another_payment(middle: str) -> None:
    for order in (SCHEDULE, SCHEDULE[::-1]):
        found = issues_of(
            schedule(middle, order), list(order), section=NO_CURRENCY_SECTION
        )

        assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS], order


def test_a_payment_in_its_own_currency_is_supported() -> None:
    own = [*SCHEDULE[:1], row("01.01.2027 | 30.00 | USD", ref="r2"), SCHEDULE[2]]

    found = issues_of(schedule("USD", own), own, section=NO_CURRENCY_SECTION)

    assert found == []


def test_a_payment_without_its_own_currency_takes_the_sections() -> None:
    assert issues_of(schedule("GEL"), SCHEDULE) == []


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Maturity 01.12.2026 | 20.00 | GEL", [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
        ("01.12.2026 | account fee 20.00 GEL", [IssueCode.AMOUNT_NOT_IN_EXCERPT]),
        ("01.12.2026 | 20.00 | GEL", []),
        ("Interest 20.00 GEL payable 01.12.2026", []),
    ],
    ids=["labelled-date", "worded-amount", "standalone-parts", "one-part"],
)
def test_parts_bind_a_payment_only_standing_alone(
    text: str, found: list[IssueCode]
) -> None:
    body = payments_only(text, [payment("2026-12-01", "20.00")])

    assert codes(issues_of(body, [row(text)])) == found


# Review 4 of step 3.6.1


@pytest.mark.parametrize(
    "shown", ["\u00b145.50", "- + 45.50"], ids=["plus-minus", "minus-and-plus-apart"]
)
def test_a_sign_the_number_cant_take_never_confirms_an_income(shown: str) -> None:
    text = f"12.11.2026 | Refund | {shown} | GEL"
    body = operation(type="cash_in", direction="in", evidence=cited(text))

    assert IssueCode.SIGN_MISMATCH in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).signed is None


def test_no_part_of_a_run_after_a_currency_code_counts() -> None:
    text = "12.11.2026 | Refund | -GEL1  234.50 | GEL"
    body = operation(
        type="cash_in", amount="234.50", direction="in", evidence=cited(text)
    )

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(issues_of(body, [row(text)]))
    assert counted_of(body, [row(text)]).signed is None


def test_a_cell_storing_the_items_and_the_fees_currencies_swapped_supports_neither() -> (
    None
):
    """It shows GEL fee 2.00 USD, and stores USD fee 2.00 GEL."""
    fragment = cell_with_fee("USD fee 2.00 GEL")
    apart = operation(evidence=cited_apart_through_gel())
    whole = operation(
        components=[fee("2.00", "USD")],
        evidence=cited(fragment.text, [*MATERIAL, "components"]),
    )

    for body in (apart, whole):
        found = codes(issues_of(body, [fragment], spreadsheet=True))

        assert IssueCode.CURRENCY_AMBIGUOUS in found
        assert counted_of(body, [fragment], spreadsheet=True).currency is None


@pytest.mark.parametrize(
    "withheld",
    ["\u20134.50", "- 4.50", "1  234.50"],
    ids=["en-dash", "minus-apart", "malformed-grouping"],
)
def test_a_withholding_stated_unclearly_is_still_stated(withheld: str) -> None:
    text = f"30.11.2026 Interest gross 50.00 less tax {withheld}, net 45.50 GEL"
    body = interest_net_of(text, "50.00")

    found = issues_of(body, [text_fragment(text)])

    assert IssueCode.AMOUNT_NOT_IN_EXCERPT in codes(found)
    assert ("components",) in [issue.fields for issue in found]
    assert counted_of(body, [text_fragment(text)]).components_shown is False


NET_FIRST = "30.11.2026 Interest net 45.50 GEL, gross 50.00 GEL"
GROSS_FIRST = "30.11.2026 Interest gross 50.00 GEL, net 45.50 GEL"


def interest_of(text: str, amount: str, *components: Json) -> Json:
    return operation(
        type="interest",
        booked_on="2026-11-30",
        amount=amount,
        direction="in",
        components=list(components),
        evidence=cited(text, [*MATERIAL, "components"]),
    )


def gross_of(amount: str) -> Json:
    return {"component": "gross", "amount": amount, "currency": "GEL"}


@pytest.mark.parametrize(
    "text", [NET_FIRST, GROSS_FIRST], ids=["net-first", "gross-first"]
)
def test_a_net_is_never_the_gross(text: str) -> None:
    body = interest_of(text, "45.50", gross_of("45.50"))

    found = issues_of(body, [text_fragment(text)])

    assert codes(found) == [IssueCode.AMOUNT_NOT_IN_EXCERPT]
    assert only(IssueCode.AMOUNT_NOT_IN_EXCERPT, found).fields == ("components",)
    assert counted_of(body, [text_fragment(text)]).components_shown is False


@pytest.mark.parametrize(
    "text",
    [f"{NET_FIRST}, tax 4.50 GEL", f"{GROSS_FIRST}, tax 4.50 GEL"],
    ids=["net-first", "gross-first"],
)
def test_a_gross_and_a_net_labelled_so_are_each_their_own(text: str) -> None:
    body = interest_of(text, "45.50", gross_of("50.00"), TAX)

    assert issues_of(body, [text_fragment(text)]) == []
    assert counted_of(body, [text_fragment(text)]).components_shown is True


@pytest.mark.parametrize(
    ("net", "found"),
    [("25.00%", [IssueCode.AMOUNT_NOT_IN_EXCERPT]), ("25.00", [])],
    ids=["net-as-a-rate", "net-as-money"],
)
def test_a_withholdings_number_is_never_the_incomes_amount(
    net: str, found: list[IssueCode]
) -> None:
    text = f"30.11.2026 Interest gross 50.00 tax 25.00, net {net} GEL"
    withheld = {**TAX, "amount": "25.00"}
    body = interest_of(text, "25.00", gross_of("50.00"), withheld)

    issues = issues_of(body, [text_fragment(text)])

    assert codes(issues) == found
    assert all(issue.fields == ("amount",) for issue in issues)
    expected = None if found else Decimal("25.00")
    assert counted_of(body, [text_fragment(text)]).signed == expected


@pytest.mark.parametrize("label", ["REF", "Ref"], ids=["capitals", "mixed-case"])
@pytest.mark.parametrize(
    ("amount", "found"),
    [("41", [IssueCode.AMOUNT_NOT_IN_EXCERPT]), ("20.00", [])],
    ids=["the-label", "the-payment"],
)
def test_a_reference_beside_a_payment_is_a_label(
    label: str, amount: str, found: list[IssueCode]
) -> None:
    text = f"01.12.2026 | {label} 41 | 20.00 GEL"
    body = payments_only(text, [payment("2026-12-01", amount)])

    assert codes(issues_of(body, [row(text)])) == found


def test_a_payment_after_its_currency_code_is_supported() -> None:
    text = "01.12.2026 | GEL 20.00"
    body = payments_only(text, [payment("2026-12-01", "20.00")])

    assert issues_of(body, [row(text)]) == []
