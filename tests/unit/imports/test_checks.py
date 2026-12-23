"""The API's checks of one draft item's structured data against its citations, its
section and the ledger's columns, and the issues the extractor reported, kept as
they came (docs/import-pipeline.md#validation-checks)."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest

from src.imports.core.checks import (
    SEVERITIES,
    Counted,
    DraftContext,
    IssueCode,
    ItemIssue,
    check_item,
    counted,
)
from src.imports.core.results import DraftAccount, DraftItem, DraftSection, Fragment
from support.contract import operation as contract_operation

type Json = dict[str, Any]

ROW = "12.11.2026 | Card payment | -45.50 | GEL"
MATERIAL = ["kind", "type", "booked_on", "amount", "currency", "direction"]
GEL_SECTION = DraftSection(ref="s1", account_refs=["acc-1"], currency="GEL")
NO_CURRENCY_SECTION = DraftSection(ref="s1", account_refs=["acc-1"])
ACCOUNT = DraftAccount(ref="acc-1")
# NUMERIC(38,18) holds 20 digits before the point and 18 after it, and a rate's
# NUMERIC(12,8) 4 and 8.
LONG = "12345678901234567890.123456789012345678"
TOO_LARGE = "1" * 21
TOO_PRECISE = "0." + "0" * 18 + "1"


def row(text: str, ref: str = "r1") -> Fragment:
    return Fragment.model_validate(
        {"ref": ref, "kind": "rows", "locator": "rows:12", "text": text, "ocr": False}
    )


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
        "evidence": cited(ROW),
        **changes,
    }


def cited(text: str, fields: Sequence[str] = MATERIAL) -> list[Json]:
    return [{"fields": list(fields), "fragment_refs": ["r1"], "excerpt": text}]


def draft_of(
    section: DraftSection = GEL_SECTION,
    account: DraftAccount = ACCOUNT,
    *,
    mapped: bool = True,
) -> DraftContext:
    return DraftContext(
        sections={section.ref: section},
        accounts={account.ref: account},
        mapped_refs=frozenset({account.ref} if mapped else ()),
    )


IN_GEL = draft_of()


def issues_of(
    body: Json,
    fragments: Sequence[Fragment] = (row(ROW),),
    draft: DraftContext = IN_GEL,
    edited: frozenset[str] = frozenset(),
) -> list[ItemIssue]:
    return check_item(
        DraftItem.model_validate(body),
        {fragment.ref: fragment for fragment in fragments},
        draft,
        edited,
    )


def counted_of(body: Json, draft: DraftContext = IN_GEL) -> Counted:
    """What reconciliation counts of the item."""
    return counted(DraftItem.model_validate(body), draft)


def codes(issues: Sequence[ItemIssue]) -> list[str]:
    return [issue.code for issue in issues]


def only(code: IssueCode, issues: Sequence[ItemIssue]) -> ItemIssue:
    (found,) = [issue for issue in issues if issue.code == code]
    return found


def component(kind: str, amount: str, currency: str = "GEL") -> Json:
    return {"component": kind, "amount": amount, "currency": currency}


def payment(**changes: Any) -> Json:
    return {
        "due_on": "2026-12-01",
        "amount": "20.00",
        "currency": "GEL",
        "kind": "interest",
        **changes,
    }


TERMS_ROW = (
    "Term deposit 41 | 01.11.2026 | 01.02.2027 | 12.00 % | 20.00 GEL on 01.12.2026"
)
ROW_AND_TERMS = row(f"{ROW}\n{TERMS_ROW}")


def terms(**changes: Any) -> Json:
    return {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "contract_terms",
        "account_ref": "acc-1",
        "terms": {
            "effective_on": "2026-11-01",
            "maturity_on": "2027-02-01",
            "rate": "12.00",
            "rate_unit": "percent_per_year",
            "expected_payments": [payment()],
            **changes,
        },
        "evidence": cited(TERMS_ROW, ["kind", "terms"]),
    }


def balance(amount: str, booked_on: str | None = "2026-11-01") -> Json:
    text = "Opening balance"
    return {
        "item_no": 1,
        "section_ref": "s1",
        "kind": "balance_snapshot",
        "account_ref": "acc-1",
        "booked_on": booked_on,
        "amount": amount,
        "currency": "GEL",
        "balance_role": "opening",
        "evidence": cited(text, ["kind", "booked_on", "amount", "currency"]),
    }


def test_a_card_payment_its_row_supports_raises_nothing() -> None:
    assert issues_of(operation()) == []


def test_terms_their_excerpt_states_raise_nothing() -> None:
    assert issues_of(terms(), [row(TERMS_ROW)]) == []


def test_every_code_has_the_severity_of_the_validation_table() -> None:
    assert {code.value: severity.value for code, severity in SEVERITIES.items()} == {
        "invalid_value": "blocking",
        "currency_ambiguous": "blocking",
        "sign_mismatch": "blocking",
        "reconciliation_discrepancy": "blocking",
        "reconciliation_insufficient_data": "warning",
        "evidence_missing": "blocking",
        "account_unmapped": "blocking",
        "ocr_correction_unconfirmed": "blocking",
        "model_retry_exhausted": "blocking",
        "ambiguous_layout": "warning",
    }


def test_the_contracts_own_example_raises_nothing() -> None:
    example = contract_operation("/jobs/{job_id}/chunks/{chunk_no}", "put")[
        "requestBody"
    ]["content"]["application/json"]["example"]
    (body,) = example["items"]
    section = DraftSection.model_validate(example["sections"][0])
    draft = draft_of(section, DraftAccount(ref="dep-01"))

    found = issues_of(body, [Fragment.model_validate(example["fragments"][0])], draft)

    assert found == []


# The API never reads the document's language


@pytest.mark.parametrize(
    "excerpt",
    [
        "30.11.2026 | Interest | 2.15 | GEL",
        "30.11.2026 | Проценты | 2,15 | GEL",
        "30.11.2026 | პროცენტი | 2,15 | ლარი",
    ],
    ids=["english", "russian", "georgian"],
)
def test_interest_gets_the_same_issues_in_any_language(excerpt: str) -> None:
    interest = operation(
        type="interest",
        booked_on="2026-11-30",
        amount="2.15",
        direction="in",
        evidence=cited(excerpt),
    )

    assert issues_of(interest, [row(excerpt)]) == []
    assert codes(issues_of({**interest, "currency": None}, [row(excerpt)])) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]


@pytest.mark.parametrize(
    "excerpt",
    [
        "20.11.2026 | Transfer to deposit | -300.00 | fee 1.50 | GEL",
        "20.11.2026 | Перевод на вклад | -300,00 | комиссия 1,50 | GEL",
        "20.11.2026 | გადარიცხვა ანაბარზე | -300,00 | საკომისიო 1,50 | GEL",
    ],
    ids=["english", "russian", "georgian"],
)
def test_a_transfer_with_a_fee_gets_the_same_issues_in_any_language(
    excerpt: str,
) -> None:
    transfer = operation(
        type="transfer",
        booked_on="2026-11-20",
        amount="300.00",
        components=[component("fee", "1.50")],
        evidence=cited(excerpt, [*MATERIAL, "components"]),
    )

    assert issues_of(transfer, [row(excerpt)]) == []
    assert codes(issues_of({**transfer, "currency": None}, [row(excerpt)])) == [
        IssueCode.CURRENCY_AMBIGUOUS
    ]


# invalid_value


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (operation(amount=TOO_LARGE), "amount"),
        (operation(amount=TOO_PRECISE), "amount"),
        (operation(quantity=TOO_LARGE), "quantity"),
        (operation(price=TOO_PRECISE), "price"),
        (operation(components=[component("fee", TOO_LARGE)]), "components"),
        (terms(expected_payments=[payment(amount=TOO_LARGE)]), "terms"),
        (terms(rate="12345"), "terms"),
        (terms(rate="1.123456789"), "terms"),
    ],
    ids=[
        "amount-digits",
        "amount-places",
        "quantity",
        "price",
        "component",
        "payment",
        "rate-digits",
        "rate-places",
    ],
)
def test_a_number_its_column_cant_hold_is_invalid(body: Json, field: str) -> None:
    issue = only(IssueCode.INVALID_VALUE, issues_of(body, [ROW_AND_TERMS]))

    assert (issue.severity, issue.source, issue.fields, issue.detail) == (
        "blocking",
        "api",
        (field,),
        {"reason": "scale_exceeded"},
    )


def test_numbers_that_fill_their_columns_raise_nothing() -> None:
    longest = operation(
        amount=LONG,
        quantity=f"-{LONG}",
        price=f"000{LONG}",
        components=[component("fee", LONG)],
        evidence=cited(ROW, [*MATERIAL, "components"]),
    )
    widest = terms(rate="1234.12345678", expected_payments=[payment(amount=LONG)])

    assert issues_of(longest) == []
    assert issues_of(widest, [row(TERMS_ROW)]) == []


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (operation(booked_on="2026-02-30"), "booked_on"),
        (operation(value_on="2026-13-01"), "value_on"),
        (operation(document_date="0000-01-01"), "document_date"),
        (terms(effective_on="2026-02-30"), "terms"),
        (terms(maturity_on="2027-02-29"), "terms"),
        (terms(expected_payments=[payment(due_on="2026-11-31")]), "terms"),
    ],
    ids=["booked-on", "value-on", "document-date", "effective", "maturity", "due"],
)
def test_a_date_that_is_no_calendar_date_is_invalid(body: Json, field: str) -> None:
    """The contract's pattern lets 2026-02-30 through."""
    issue = only(IssueCode.INVALID_VALUE, issues_of(body, [ROW_AND_TERMS]))

    assert (issue.severity, issue.source, issue.fields, issue.detail) == (
        "blocking",
        "api",
        (field,),
        {"reason": "invalid_date"},
    )


def test_a_leap_day_is_a_calendar_date() -> None:
    assert issues_of(operation(booked_on="2028-02-29")) == []


def test_each_reason_has_one_issue_naming_every_field() -> None:
    body = operation(
        booked_on="2026-02-30",
        value_on="2026-02-31",
        amount=TOO_LARGE,
        price=TOO_LARGE,
        components=[component("fee", TOO_LARGE), component("gross", TOO_LARGE)],
        evidence=cited(ROW, [*MATERIAL, "value_on", "components"]),
    )

    found = issues_of(body)

    assert [(issue.code, issue.detail, issue.fields) for issue in found] == [
        (
            IssueCode.INVALID_VALUE,
            {"reason": "scale_exceeded"},
            ("amount", "price", "components"),
        ),
        (
            IssueCode.INVALID_VALUE,
            {"reason": "invalid_date"},
            ("booked_on", "value_on"),
        ),
    ]


# currency_ambiguous


def test_an_amount_without_a_currency_is_ambiguous() -> None:
    issue = only(IssueCode.CURRENCY_AMBIGUOUS, issues_of(operation(currency=None)))

    assert (issue.severity, issue.fields) == ("blocking", ("currency",))


def test_an_item_without_an_amount_needs_no_currency() -> None:
    assert issues_of(operation(amount=None, currency=None)) == []


def test_a_currency_that_conflicts_with_its_section_is_ambiguous() -> None:
    assert codes(issues_of(operation(currency="USD"))) == [IssueCode.CURRENCY_AMBIGUOUS]


@pytest.mark.parametrize(
    ("section", "found"),
    [
        (NO_CURRENCY_SECTION, [IssueCode.CURRENCY_AMBIGUOUS]),
        (GEL_SECTION, []),
    ],
    ids=["account-decides", "section-decides"],
)
def test_an_accounts_currency_is_the_context_without_the_sections(
    section: DraftSection, found: list[IssueCode]
) -> None:
    in_usd = draft_of(section, DraftAccount(ref="acc-1", currency="USD"))

    assert codes(issues_of(operation(), draft=in_usd)) == found


def test_a_currency_without_any_context_is_the_items_own() -> None:
    body = operation(currency="USD")

    assert issues_of(body, draft=draft_of(NO_CURRENCY_SECTION)) == []


def test_a_currency_that_is_no_iso_code_is_ambiguous_and_never_counts() -> None:
    atm = draft_of(DraftSection(ref="s1", account_refs=["acc-1"], currency="ATM"))
    body = operation(currency="ATM")

    assert codes(issues_of(body, draft=atm)) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert counted_of(body, atm).currency is None


@pytest.mark.parametrize("code", ["XXX", "XTS"])
def test_a_code_that_names_no_currency_is_ambiguous(code: str) -> None:
    """ISO 4217 has a code for no currency, and one for testing."""
    no_context = draft_of(NO_CURRENCY_SECTION)
    item = operation(currency=code)
    fee = operation(
        components=[component("fee", "1.50", code)],
        evidence=cited(ROW, [*MATERIAL, "components"]),
    )
    paid = terms(expected_payments=[payment(currency=code)])

    found = [
        *issues_of(item, draft=no_context),
        *issues_of(fee),
        *issues_of(paid, [row(TERMS_ROW)]),
    ]

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS] * 3
    assert [issue.fields for issue in found] == [
        ("currency",),
        ("components",),
        ("terms",),
    ]
    assert counted_of(item, no_context).currency is None


def test_a_component_in_no_iso_currency_is_ambiguous() -> None:
    """The item's own currency is still counted."""
    body = operation(components=[component("fee", "1.50", "ATM")])

    issue = only(IssueCode.CURRENCY_AMBIGUOUS, issues_of(body))

    assert issue.fields == ("components",)
    assert counted_of(body).currency == "GEL"


def test_an_expected_payment_in_no_iso_currency_is_ambiguous() -> None:
    body = terms(expected_payments=[payment(), payment(currency="ATM")])

    found = issues_of(body, [row(TERMS_ROW)])

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert found[0].fields == ("terms",)


def test_a_component_and_a_payment_may_be_in_another_currency() -> None:
    fee_in_usd = operation(
        components=[component("fee", "1.50", "USD")],
        evidence=cited(ROW, [*MATERIAL, "components"]),
    )
    paid_in_usd = terms(expected_payments=[payment(currency="USD")])

    assert issues_of(fee_in_usd) == []
    assert issues_of(paid_in_usd, [row(TERMS_ROW)]) == []


# sign_mismatch


def test_a_negative_amount_with_an_incoming_direction_is_a_sign_mismatch() -> None:
    found = issues_of(operation(type="cash_in", amount="-45.50", direction="in"))

    assert codes(found) == [IssueCode.SIGN_MISMATCH]
    assert (found[0].severity, found[0].fields) == ("blocking", ("direction",))


@pytest.mark.parametrize(
    "body",
    [
        operation(amount="-45.50", direction="out"),
        operation(type="cash_in", amount="45.50", direction="in"),
        operation(amount="-45.50", direction=None),
        operation(type="cash_in", amount="-0.00", direction="in"),
        operation(type="transfer", direction="in"),
        operation(type="transfer", direction="out"),
        operation(type="fx", direction="in"),
        operation(type="fx", direction="out"),
        operation(type="sell", direction="in"),
        operation(type="buy", direction="out"),
        operation(type=None, direction="in"),
    ],
    ids=[
        "negative-out",
        "positive-in",
        "no-direction",
        "zero",
        "transfer-in",
        "transfer-out",
        "fx-in",
        "fx-out",
        "sell-in",
        "buy-out",
        "no-type",
    ],
)
def test_a_direction_its_sign_and_type_allow_is_no_mismatch(body: Json) -> None:
    assert issues_of(body) == []


@pytest.mark.parametrize(
    ("kind_of", "direction"),
    [
        ("cash_in", "out"),
        ("interest", "out"),
        ("dividend", "out"),
        ("sell", "out"),
        ("cash_out", "in"),
        ("buy", "in"),
        ("fee", "in"),
        ("tax_withheld", "in"),
    ],
)
def test_a_direction_its_type_contradicts_is_a_sign_mismatch(
    kind_of: str, direction: str
) -> None:
    found = issues_of(operation(type=kind_of, direction=direction))

    assert codes(found) == [IssueCode.SIGN_MISMATCH]
    assert found[0].fields == ("type", "direction")


def test_a_direction_its_sign_and_type_contradict_is_one_sign_mismatch() -> None:
    found = issues_of(operation(amount="-45.50", direction="in"))

    assert codes(found) == [IssueCode.SIGN_MISMATCH]
    assert found[0].fields == ("type", "direction")


def test_a_cancelled_trade_sent_as_unclassified_is_no_mismatch() -> None:
    cancelled = operation(
        kind="unclassified", type="buy", direction="in", reason="A cancelled purchase."
    )

    assert issues_of(cancelled) == []


def test_a_negative_balance_is_no_mismatch() -> None:
    assert issues_of(balance("-500.00"), [row("Opening balance")]) == []


# evidence_missing


def test_a_material_field_without_evidence_is_blocking() -> None:
    body = operation(evidence=cited(ROW, ["kind", "booked_on", "direction"]))

    issue = only(IssueCode.EVIDENCE_MISSING, issues_of(body))

    assert (issue.severity, issue.fields) == (
        "blocking",
        ("type", "amount", "currency"),
    )


def test_a_direction_and_components_without_evidence_are_blocking() -> None:
    """Reconciliation counts by them, so an invented one must not pass."""
    body = operation(
        type="interest",
        direction="in",
        components=[component("gross", "50.00"), component("withholding", "4.50")],
        evidence=cited(ROW, ["kind", "type", "booked_on", "amount", "currency"]),
    )

    found = issues_of(body)

    assert codes(found) == [IssueCode.EVIDENCE_MISSING]
    assert found[0].fields == ("direction", "components")


def test_a_field_the_document_does_not_state_needs_no_evidence() -> None:
    assert issues_of(operation(value_on=None, document_date=None)) == []


def test_an_excerpt_the_fragment_does_not_hold_is_not_trusted() -> None:
    """The extractor's excerpt says 54.50, but its fragment, the source, says
    45.50."""
    made_up = "12.11.2026 | Card payment | -54.50 | GEL"

    found = issues_of(operation(amount="54.50", evidence=cited(made_up)))

    assert codes(found) == [IssueCode.EVIDENCE_MISSING]
    assert found[0].fields == ("type", "booked_on", "amount", "currency", "direction")


def test_type_and_currency_cited_only_by_invented_excerpts_are_missing() -> None:
    evidence = [
        *cited(ROW, ["kind", "booked_on", "amount", "direction"]),
        *cited("Interest credited in GEL", ["type", "currency"]),
    ]

    found = issues_of(operation(evidence=evidence))

    assert codes(found) == [IssueCode.EVIDENCE_MISSING]
    assert found[0].fields == ("type", "currency")


def test_a_field_one_of_its_excerpts_supports_is_not_missing() -> None:
    evidence = [*cited("nowhere", ["amount"]), *cited(ROW)]

    assert issues_of(operation(evidence=evidence)) == []


def test_fields_cited_each_with_its_own_excerpt_raise_nothing() -> None:
    evidence = [
        *cited("Card payment", ["kind", "type"]),
        *cited("12.11.2026", ["booked_on"]),
        *cited("-45.50", ["amount", "direction"]),
        *cited("GEL", ["currency"]),
    ]

    assert issues_of(operation(evidence=evidence)) == []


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

    assert codes(found) == [IssueCode.EVIDENCE_MISSING]


def test_an_excerpt_any_of_its_fragments_holds_is_evidence() -> None:
    evidence = [{"fields": MATERIAL, "fragment_refs": ["r2", "r1"], "excerpt": ROW}]

    found = issues_of(operation(evidence=evidence), [row(ROW), row("GEL", ref="r2")])

    assert found == []


def test_terms_no_excerpt_cites_are_missing() -> None:
    body = {**terms(), "evidence": cited(TERMS_ROW, ["kind"])}

    found = issues_of(body, [row(TERMS_ROW)])

    assert only(IssueCode.EVIDENCE_MISSING, found).fields == ("terms",)


# account_unmapped


def test_an_account_ref_not_mapped_to_the_owners_account_is_blocking() -> None:
    unmapped = draft_of(mapped=False)

    issue = only(IssueCode.ACCOUNT_UNMAPPED, issues_of(operation(), draft=unmapped))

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

    found = issues_of(operation(currency=None, extractor_issues=reported))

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
            "code": "currency_ambiguous",
            "severity": "blocking",
            "source": "api",
            "fields": ["currency"],
        },
    ]


def test_the_extractors_verdict_does_not_replace_the_apis() -> None:
    """The extractor reports nothing wrong, and the item is still checked."""
    found = issues_of(operation(amount=TOO_LARGE, extractor_issues=[]))

    assert codes(found) == [IssueCode.INVALID_VALUE]


# What reconciliation may count


@pytest.mark.parametrize(
    ("amount", "direction", "signed"),
    [
        ("45.50", "in", Decimal("45.50")),
        ("45.50", "out", Decimal("-45.50")),
        ("-45.50", "out", Decimal("-45.50")),
        ("-45.50", None, None),
        (TOO_LARGE, "in", None),
        (None, "in", None),
    ],
    ids=["in", "out", "negative-out", "no-direction", "too-large", "no-amount"],
)
def test_an_operation_moves_its_magnitude_by_its_direction(
    amount: str | None, direction: str | None, signed: Decimal | None
) -> None:
    body = operation(amount=amount, direction=direction)

    assert counted_of(body) == Counted(signed, "GEL")


def test_a_balance_keeps_its_stated_sign_and_its_date() -> None:
    assert counted_of(balance("-500.00")) == Counted(
        Decimal("-500.00"), "GEL", balance_on="2026-11-01"
    )


@pytest.mark.parametrize("booked_on", [None, "2026-02-30"], ids=["none", "no-date"])
def test_a_balance_without_a_real_date_is_on_none(booked_on: str | None) -> None:
    assert counted_of(balance("500.00", booked_on)).balance_on is None


@pytest.mark.parametrize("currency", [None, "USD"], ids=["none", "conflicting"])
def test_an_ambiguous_currency_is_never_counted(currency: str | None) -> None:
    assert counted_of(operation(currency=currency)).currency is None


def test_an_issue_the_extractor_reports_changes_nothing_counted() -> None:
    reported = [{"code": "ambiguous_layout", "fields": ["direction"]}]

    assert counted_of(operation(extractor_issues=reported)) == counted_of(operation())


# What the owner states at review (docs/import-pipeline.md#what-an-edit-settles).


def test_a_field_the_owner_edited_needs_no_citation() -> None:
    uncited = operation(evidence=cited(ROW, ["kind", "type", "booked_on"]))

    [missing] = issues_of(uncited, edited=frozenset({"currency"}))

    assert (missing.code, missing.fields) == (
        IssueCode.EVIDENCE_MISSING,
        ("amount", "direction"),
    )


def test_the_owners_currency_wins_over_the_items_context() -> None:
    stated = operation(currency="USD")
    by_owner = frozenset({"currency"})

    assert codes(issues_of(stated)) == [IssueCode.CURRENCY_AMBIGUOUS]
    assert issues_of(stated, edited=by_owner) == []
    assert counted(DraftItem.model_validate(stated), IN_GEL).currency is None
    assert counted(DraftItem.model_validate(stated), IN_GEL, by_owner).currency == "USD"


def test_an_amount_whose_currency_the_owner_cleared_is_ambiguous() -> None:
    found = issues_of(operation(currency=None), edited=frozenset({"currency"}))

    assert codes(found) == [IssueCode.CURRENCY_AMBIGUOUS]


def test_edits_that_contradict_each_other_are_a_sign_mismatch() -> None:
    found = issues_of(
        operation(type="cash_in"), edited=frozenset({"type", "direction"})
    )

    assert codes(found) == [IssueCode.SIGN_MISMATCH]


@pytest.mark.parametrize(
    ("named", "edited", "remains"),
    [
        (["amount"], {"amount"}, False),
        (["amount", "currency"], {"amount", "currency", "type"}, False),
        (["amount", "currency"], {"amount"}, True),
        (["amount"], {"currency"}, True),
        ([], {"amount"}, True),
    ],
    ids=["its-field", "every-field", "one-of-two", "another-field", "names-none"],
)
def test_an_extractors_issue_is_settled_once_the_owner_states_every_field_it_names(
    named: list[str], edited: set[str], remains: bool
) -> None:
    reported: Json = {"code": "model_retry_exhausted", "fields": named}

    found = issues_of(operation(extractor_issues=[reported]), edited=frozenset(edited))

    assert codes(found) == ([IssueCode.MODEL_RETRY_EXHAUSTED] if remains else [])
