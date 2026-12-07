"""A deposit's contract terms, versioned by the date each version takes effect
(docs/api.md#catalog-and-settings). The tests' clock says it is 1 December 2026.

Decimals come back with the precision they are stored with: NUMERIC(12,8) for a
rate and NUMERIC(38,18) for an amount (docs/api.md#conventions).
"""

import re
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine

from src.catalog import schemas, service
from src.common.ids import new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
TODAY = date(2026, 12, 1)
# A01's deposit: 2,000 GEL at 4% for a year, which pays 80 GEL of interest.
OPENING_TERMS: dict[str, object] = {
    "effective_on": "2026-10-02",
    "maturity_on": "2027-10-02",
    "rate": "4.00",
    "rate_unit": "percent_per_year",
    "compounding": "none",
    "expected_payments": [
        {
            "due_on": "2027-10-02",
            "amount": "80.00",
            "currency": "GEL",
            "kind": "interest",
        }
    ],
}
# The same terms as they are stored and returned.
STORED_OPENING_TERMS: dict[str, object] = {
    **OPENING_TERMS,
    "rate": "4.00000000",
    "top_ups": None,
    "renewal": None,
    "early_withdrawal": None,
    "notes": None,
    "expected_payments": [
        {
            "due_on": "2027-10-02",
            "amount": "80.000000000000000000",
            "currency": "GEL",
            "kind": "interest",
        }
    ],
}
RENEWED_TERMS: dict[str, object] = {
    "effective_on": "2027-10-02",
    "maturity_on": "2028-10-02",
    "rate": "3.5",
    "rate_unit": "percent_per_year",
    "compounding": "monthly",
    "top_ups": False,
    "renewal": "automatic",
    "early_withdrawal": "not_allowed",
    "notes": "Renewed for a year",
}
STORED_RENEWED_TERMS: dict[str, object] = {
    **RENEWED_TERMS,
    "rate": "3.50000000",
    "expected_payments": [],
}


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def ok(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def ok_list(response: httpx2.Response) -> list[dict[str, object]]:
    assert response.status_code == 200, response.text
    body: list[dict[str, object]] = response.json()
    return body


def invalid_fields(response: httpx2.Response) -> tuple[int, list[dict[str, str]]]:
    fields: list[dict[str, str]] = response.json()["error"]["fields"]
    return response.status_code, fields


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def deposit(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    """Alice's term deposit at Bank A, in GEL, without terms."""
    bank_a = {"name": "Bank A", "type": "bank", "country": "GE"}
    bank_a_id = created(client.post(INSTITUTIONS, json=bank_a, headers=alice))["id"]
    body = {
        "kind": "term_deposit",
        "label": "Term deposit 41",
        "tracking_mode": "ledger",
        "institution_id": bank_a_id,
        "currencies": ["GEL"],
        "opened_on": "2026-10-02",
    }
    return created(client.post(ACCOUNTS, json=body, headers=alice))


def put_terms(
    client: TestClient,
    headers: dict[str, str],
    account_id: object,
    terms: dict[str, object],
) -> httpx2.Response:
    return client.patch(
        f"{ACCOUNTS}/{account_id}", json={"terms": terms}, headers=headers
    )


def terms_on(
    client: TestClient, headers: dict[str, str], account_id: object, on: str
) -> object:
    account = ok(
        client.get(f"{ACCOUNTS}/{account_id}", params={"as_of": on}, headers=headers)
    )
    return account["terms"]


def test_a_new_account_has_no_terms(deposit: dict[str, object]) -> None:
    assert deposit["terms"] is None


def test_terms_sent_with_a_change_are_in_effect_from_their_date(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    changed = ok(put_terms(client, alice, deposit["id"], OPENING_TERMS))

    assert changed == {**deposit, "terms": STORED_OPENING_TERMS}
    assert ok(client.get(f"{ACCOUNTS}/{deposit['id']}", headers=alice)) == changed
    assert terms_on(client, alice, deposit["id"], "2026-10-02") == STORED_OPENING_TERMS
    assert terms_on(client, alice, deposit["id"], "2026-10-01") is None


def test_a_later_version_takes_effect_on_its_date(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    ok(put_terms(client, alice, deposit["id"], OPENING_TERMS))

    renewed = ok(put_terms(client, alice, deposit["id"], RENEWED_TERMS))

    # Today, 1 December 2026, the opening terms are still in effect.
    assert renewed["terms"] == STORED_OPENING_TERMS
    assert terms_on(client, alice, deposit["id"], "2027-10-01") == STORED_OPENING_TERMS
    assert terms_on(client, alice, deposit["id"], "2027-10-02") == STORED_RENEWED_TERMS
    assert terms_on(client, alice, deposit["id"], "2030-01-01") == STORED_RENEWED_TERMS


def test_terms_sent_again_for_the_same_date_replace_that_version(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    ok(put_terms(client, alice, deposit["id"], OPENING_TERMS))
    corrected: dict[str, object] = {
        **OPENING_TERMS,
        "rate": "4.5",
        "expected_payments": [],
    }

    first = ok(put_terms(client, alice, deposit["id"], corrected))
    again = ok(put_terms(client, alice, deposit["id"], corrected))

    stored: dict[str, object] = {
        **STORED_OPENING_TERMS,
        "rate": "4.50000000",
        "expected_payments": [],
    }
    assert first["terms"] == stored
    assert again == first
    assert terms_on(client, alice, deposit["id"], "2026-10-02") == stored


def test_the_label_and_the_terms_change_together(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    change = {"label": "Deposit 41", "terms": OPENING_TERMS}

    changed = ok(
        client.patch(f"{ACCOUNTS}/{deposit['id']}", json=change, headers=alice)
    )

    assert changed == {**deposit, "label": "Deposit 41", "terms": STORED_OPENING_TERMS}


def test_the_list_shows_the_terms_in_effect_today(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    ok(put_terms(client, alice, deposit["id"], OPENING_TERMS))
    ok(put_terms(client, alice, deposit["id"], RENEWED_TERMS))

    listed = ok_list(client.get(ACCOUNTS, headers=alice))

    assert [account["terms"] for account in listed] == [STORED_OPENING_TERMS]


def test_an_expected_payment_in_an_unknown_currency_is_refused(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object]
) -> None:
    payments = [
        {"due_on": "2027-04-02", "amount": "40", "currency": "GEL", "kind": "interest"},
        {"due_on": "2027-10-02", "amount": "40", "currency": "ZZZ", "kind": "interest"},
    ]
    terms = {**OPENING_TERMS, "expected_payments": payments}

    response = put_terms(client, alice, deposit["id"], terms)

    assert invalid_fields(response) == (
        422,
        [{"path": "terms.expected_payments.1.currency", "reason": "unknown_currency"}],
    )
    assert terms_on(client, alice, deposit["id"], "2026-10-02") is None


# The statements a write sends begin with the table they write.
_WRITE = re.compile(r"(?:INSERT INTO|UPDATE|DELETE FROM) (\S+)")


@contextmanager
def tables_written(engine: AsyncEngine) -> Generator[set[str]]:
    """The tables that statements sent on ``engine`` insert into, update or
    delete from, while the block runs."""
    written: set[str] = set()

    def record(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        match = _WRITE.match(statement)
        if match is not None:
            written.add(match.group(1))

    # An async engine's events are those of the sync engine it wraps.
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield written
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_terms_and_their_expected_payments_write_only_the_terms_tables(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """An expected payment, such as A01's 80 GEL of interest, is stored with the
    terms only, and never posts anything (spec §8, A01)."""
    owner = await make_user("alice")
    bank_a = await service.create_institution(
        api_uow,
        owner,
        schemas.NewInstitution(name="Bank A", type="bank", country="GE"),
    )
    deposit = schemas.NewAccount.model_validate(
        {
            "kind": "term_deposit",
            "label": "Term deposit 41",
            "tracking_mode": "ledger",
            "institution_id": str(bank_a.id),
        }
    )
    account = await service.create_account(api_uow, owner, deposit, TODAY)
    change = schemas.AccountChanges.model_validate({"terms": OPENING_TERMS})

    with tables_written(api_engine) as written:
        await service.change_account(api_uow, owner, account.id, change, TODAY)

    assert written == {
        "portled.deposit_terms",
        "portled.deposit_expected_payments",
    }


@pytest.mark.parametrize(
    ("terms", "field"),
    [
        (
            {
                key: value
                for key, value in OPENING_TERMS.items()
                if key != "effective_on"
            },
            {"path": "terms.effective_on", "reason": "missing"},
        ),
        (
            {key: value for key, value in OPENING_TERMS.items() if key != "rate_unit"},
            {"path": "terms.rate_unit", "reason": "missing"},
        ),
        (
            {**OPENING_TERMS, "rate": "4.123456789"},
            {"path": "terms.rate", "reason": "scale_exceeded"},
        ),
        (
            {**OPENING_TERMS, "rate": "10000"},
            {"path": "terms.rate", "reason": "scale_exceeded"},
        ),
        (
            {**OPENING_TERMS, "rate": 4},
            {"path": "terms.rate", "reason": "invalid_decimal"},
        ),
        (
            {**OPENING_TERMS, "rate_unit": "percent_per_month"},
            {"path": "terms.rate_unit", "reason": "literal_error"},
        ),
        (
            {**OPENING_TERMS, "compounding": "hourly"},
            {"path": "terms.compounding", "reason": "literal_error"},
        ),
        (
            {**OPENING_TERMS, "top_ups": "yes"},
            {"path": "terms.top_ups", "reason": "bool_type"},
        ),
        (
            {**OPENING_TERMS, "maturity_on": "2027-02-30"},
            {"path": "terms.maturity_on", "reason": "invalid_date"},
        ),
        (
            {**OPENING_TERMS, "notes": ""},
            {"path": "terms.notes", "reason": "string_too_short"},
        ),
        (
            {
                **OPENING_TERMS,
                "expected_payments": [
                    {
                        "due_on": "2027-10-02",
                        "amount": 80,
                        "currency": "GEL",
                        "kind": "interest",
                    }
                ],
            },
            {"path": "terms.expected_payments.0.amount", "reason": "invalid_decimal"},
        ),
        (
            {
                **OPENING_TERMS,
                "expected_payments": [
                    {
                        "due_on": "2027-10-02",
                        "amount": "80",
                        "currency": "GEL",
                        "kind": "bonus",
                    }
                ],
            },
            {"path": "terms.expected_payments.0.kind", "reason": "literal_error"},
        ),
        (
            {**OPENING_TERMS, "penalty": "1%"},
            {"path": "terms.penalty", "reason": "extra_forbidden"},
        ),
    ],
    ids=[
        "no-effective-date",
        "no-rate-unit",
        "rate-with-9-places",
        "rate-with-5-digits",
        "rate-as-number",
        "unknown-rate-unit",
        "unknown-compounding",
        "top-ups-as-text",
        "impossible-maturity",
        "empty-notes",
        "amount-as-number",
        "unknown-payment-kind",
        "unknown-field",
    ],
)
def test_invalid_terms_are_refused(
    client: TestClient,
    alice: dict[str, str],
    deposit: dict[str, object],
    terms: dict[str, object],
    field: dict[str, str],
) -> None:
    response = put_terms(client, alice, deposit["id"], terms)

    assert invalid_fields(response) == (422, [field])
    assert terms_on(client, alice, deposit["id"], "2026-10-02") is None


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"as_of": "2026-02-30"}, {"path": "as_of", "reason": "invalid_date"}),
        ({"as_on": "2026-10-02"}, {"path": "as_on", "reason": "extra_forbidden"}),
    ],
    ids=["impossible-date", "unknown-parameter"],
)
def test_an_invalid_date_to_read_the_account_on_is_refused(
    client: TestClient,
    alice: dict[str, str],
    deposit: dict[str, object],
    params: dict[str, str],
    field: dict[str, str],
) -> None:
    response = client.get(f"{ACCOUNTS}/{deposit['id']}", params=params, headers=alice)

    assert invalid_fields(response) == (422, [field])


@pytest.mark.parametrize("kind", ["bank", "wallet", "exchange", "brokerage", "pension"])
def test_only_a_term_deposit_takes_terms(
    client: TestClient, alice: dict[str, str], deposit: dict[str, object], kind: str
) -> None:
    """Deposit terms belong to a deposit (spec §3). Terms on any other account
    would make it mature, and a version is never removed."""
    body = {"kind": kind, "label": "Account", "tracking_mode": "ledger"}
    if kind not in ("wallet", "pension"):
        body["institution_id"] = str(deposit["institution_id"])
    account = created(client.post(ACCOUNTS, json=body, headers=alice))
    change = {"label": "Renamed", "terms": OPENING_TERMS}

    response = client.patch(f"{ACCOUNTS}/{account['id']}", json=change, headers=alice)

    assert invalid_fields(response) == (
        422,
        [{"path": "terms", "reason": "not_a_term_deposit"}],
    )
    unchanged = client.get(
        f"{ACCOUNTS}/{account['id']}", params={"as_of": "2026-10-02"}, headers=alice
    )
    assert ok(unchanged) == account


def test_terms_of_an_account_that_does_not_exist_get_404(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = put_terms(client, alice, new_id(), OPENING_TERMS)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def terms_maturing_on(maturity_on: str, effective_on: str) -> dict[str, object]:
    return {
        "effective_on": effective_on,
        "maturity_on": maturity_on,
        "rate": "4",
        "rate_unit": "percent_per_year",
    }


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, ["Year", "Half year", "Future", "Wallet"]),
        ({"maturity_from": "2027-05-01"}, ["Year", "Half year"]),
        ({"maturity_from": "2027-05-02"}, ["Year"]),
        ({"maturity_to": "2027-05-01"}, ["Half year"]),
        ({"maturity_to": "2027-04-30"}, []),
        (
            {"maturity_from": "2027-05-01", "maturity_to": "2027-10-02"},
            ["Year", "Half year"],
        ),
        (
            {"maturity_from": "2027-01-01", "kind": "term_deposit"},
            ["Year", "Half year"],
        ),
        ({"maturity_from": "2027-10-03", "maturity_to": "2027-05-01"}, []),
    ],
    ids=[
        "all",
        "from-a-maturity-date",
        "from-the-day-after",
        "to-a-maturity-date",
        "to-the-day-before",
        "both-bounds",
        "with-kind",
        "empty-range",
    ],
)
def test_the_list_filters_by_the_maturity_of_the_terms_in_effect_today(
    client: TestClient,
    alice: dict[str, str],
    deposit: dict[str, object],
    query: dict[str, str],
    expected: list[str],
) -> None:
    """Today is 1 December 2026. "Future" has terms only from 2027, so none are
    in effect yet, and the wallet has none at all."""
    at_bank_a = {
        "kind": "term_deposit",
        "tracking_mode": "ledger",
        "institution_id": deposit["institution_id"],
    }
    year = deposit["id"]
    ok(
        client.patch(
            f"{ACCOUNTS}/{year}",
            json={
                "label": "Year",
                "terms": terms_maturing_on("2027-10-02", "2026-10-02"),
            },
            headers=alice,
        )
    )
    for label, terms in (
        ("Half year", terms_maturing_on("2027-05-01", "2026-11-01")),
        ("Future", terms_maturing_on("2027-06-01", "2027-01-01")),
    ):
        account = created(
            client.post(ACCOUNTS, json={**at_bank_a, "label": label}, headers=alice)
        )
        ok(put_terms(client, alice, account["id"], terms))
    wallet = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
    created(client.post(ACCOUNTS, json=wallet, headers=alice))

    listed = ok_list(client.get(ACCOUNTS, params=query, headers=alice))

    assert [account["label"] for account in listed] == expected


@pytest.mark.parametrize("bound", ["maturity_from", "maturity_to"])
def test_a_maturity_bound_is_a_date(
    client: TestClient, alice: dict[str, str], bound: str
) -> None:
    response = client.get(ACCOUNTS, params={bound: "2027-13-01"}, headers=alice)

    assert invalid_fields(response) == (
        422,
        [{"path": bound, "reason": "invalid_date"}],
    )
