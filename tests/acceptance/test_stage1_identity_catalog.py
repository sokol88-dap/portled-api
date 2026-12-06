"""The outcome of Stage 1, and the automated twin of its demo
(docs/development-plan.md#stage-1-demo).

Two people sign in separately. Each one creates and closes accounts, changes
preferences and versions deposit terms, in a portfolio of their own. The tests'
clock says it is 1 December 2026.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

API = "/api/v1"
ME = f"{API}/auth/me"
INSTITUTIONS = f"{API}/institutions"
ACCOUNTS = f"{API}/accounts"
SETTINGS = f"{API}/settings"
BANK_A = {"name": "Bank A", "type": "bank", "country": "GE"}
# A01's deposit: 2,000 GEL at 4% for a year, whose contract quotes 80 GEL of
# interest at maturity.
ALICES_TERMS: dict[str, object] = {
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
ALICES_RENEWAL: dict[str, object] = {
    "effective_on": "2027-10-02",
    "maturity_on": "2028-10-02",
    "rate": "3.75",
    "rate_unit": "percent_per_year",
    "renewal": "automatic",
}
BORISS_TERMS: dict[str, object] = {
    "effective_on": "2026-11-15",
    "maturity_on": "2027-05-15",
    "rate": "2.10",
    "rate_unit": "percent_per_year",
}


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def ok(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


@dataclass(frozen=True)
class Portfolio:
    """What one person made in the demo: their user, bank, a current account
    they closed, and a deposit with terms."""

    headers: dict[str, str]
    user_id: object
    bank: dict[str, object]
    closed: dict[str, object]
    deposit: dict[str, object]


def build_portfolio(
    client: TestClient,
    headers: dict[str, str],
    currency: str,
    terms: dict[str, object],
    display_currency: str,
) -> Portfolio:
    """Run the demo for one person: sign in, add Bank A, open and close a
    current account, open a deposit, give it terms and set the display
    currency."""
    user_id = ok(client.get(ME, headers=headers))["id"]
    bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=headers))
    at_bank = {"tracking_mode": "ledger", "institution_id": bank["id"]}
    current = created(
        client.post(
            ACCOUNTS,
            json={
                **at_bank,
                "kind": "bank",
                "label": "Current",
                "currencies": ["USD", currency],
            },
            headers=headers,
        )
    )
    closed = ok(
        client.patch(
            f"{ACCOUNTS}/{current['id']}",
            json={"closed_on": "2026-11-30"},
            headers=headers,
        )
    )
    deposit = created(
        client.post(
            ACCOUNTS,
            json={
                **at_bank,
                "kind": "term_deposit",
                "label": "Term deposit 41",
                "currencies": [currency],
            },
            headers=headers,
        )
    )
    deposit = ok(
        client.patch(
            f"{ACCOUNTS}/{deposit['id']}", json={"terms": terms}, headers=headers
        )
    )
    ok(
        client.patch(
            SETTINGS, json={"display_currency": display_currency}, headers=headers
        )
    )
    return Portfolio(headers, user_id, bank, closed, deposit)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Portfolio:
    return build_portfolio(
        client, identity_provider.bearer("alice"), "GEL", ALICES_TERMS, "GEL"
    )


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Portfolio:
    return build_portfolio(
        client, identity_provider.bearer("boris"), "CAD", BORISS_TERMS, "CAD"
    )


def test_each_person_signs_in_as_a_user_of_their_own(
    alice: Portfolio, boris: Portfolio
) -> None:
    assert alice.user_id != boris.user_id


def test_each_person_creates_and_closes_accounts_in_their_own_catalog(
    client: TestClient, alice: Portfolio, boris: Portfolio
) -> None:
    for person in (alice, boris):
        assert person.closed["status"] == "closed"
        assert person.deposit["status"] == "open"
        assert client.get(INSTITUTIONS, headers=person.headers).json() == [person.bank]
        assert client.get(ACCOUNTS, headers=person.headers).json() == [
            person.closed,
            person.deposit,
        ]


def test_the_contracts_expected_interest_is_stored_with_the_terms(
    alice: Portfolio,
) -> None:
    terms = alice.deposit["terms"]

    assert isinstance(terms, dict)
    assert terms["expected_payments"] == [
        {
            "due_on": "2027-10-02",
            "amount": "80.000000000000000000",
            "currency": "GEL",
            "kind": "interest",
        }
    ]


def test_deposit_terms_are_versioned_by_the_date_they_take_effect(
    client: TestClient, alice: Portfolio, boris: Portfolio
) -> None:
    deposit = f"{ACCOUNTS}/{alice.deposit['id']}"
    ok(client.patch(deposit, json={"terms": ALICES_RENEWAL}, headers=alice.headers))

    def rate_on(as_of: str) -> object:
        response = client.get(deposit, params={"as_of": as_of}, headers=alice.headers)
        assert response.status_code == 200, response.text
        terms = response.json()["terms"]
        return None if terms is None else terms["rate"]

    assert rate_on("2026-10-01") is None
    assert rate_on("2026-10-02") == "4.00000000"
    assert rate_on("2027-10-01") == "4.00000000"
    assert rate_on("2027-10-02") == "3.75000000"
    assert ok(client.get(deposit, headers=alice.headers)) == alice.deposit
    boriss_deposit = f"{ACCOUNTS}/{boris.deposit['id']}"
    assert ok(client.get(boriss_deposit, headers=boris.headers)) == boris.deposit


def test_preferences_are_each_persons_own_and_last_across_sign_ins(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: Portfolio,
    boris: Portfolio,
) -> None:
    ok(client.patch(SETTINGS, json={"spending_currency": "RUB"}, headers=alice.headers))

    alice_again = identity_provider.bearer("alice")

    assert ok(client.get(SETTINGS, headers=alice_again)) == {
        "display_currency": "GEL",
        "goal_currency": "USD",
        "spending_currency": "RUB",
        "spending_country": None,
        "allow_cloud_processing": False,
    }
    assert ok(client.get(SETTINGS, headers=boris.headers)) == {
        "display_currency": "CAD",
        "goal_currency": "USD",
        "spending_currency": None,
        "spending_country": None,
        "allow_cloud_processing": False,
    }


@pytest.mark.parametrize(
    ("method", "record", "change"),
    [
        ("GET", "bank", None),
        ("GET", "closed", None),
        ("GET", "deposit", None),
        ("PATCH", "deposit", {"terms": BORISS_TERMS}),
        ("PATCH", "deposit", {"closed_on": "2026-12-01"}),
    ],
    ids=["bank", "closed-account", "deposit", "deposit-terms", "close-deposit"],
)
def test_boris_gets_404_for_each_of_alices_records(
    client: TestClient,
    alice: Portfolio,
    boris: Portfolio,
    method: str,
    record: str,
    change: dict[str, object] | None,
) -> None:
    alices = {"bank": alice.bank, "closed": alice.closed, "deposit": alice.deposit}
    path = INSTITUTIONS if record == "bank" else ACCOUNTS
    url = f"{path}/{alices[record]['id']}"

    response = client.request(method, url, json=change, headers=boris.headers)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"
    assert ok(client.get(url, headers=alice.headers)) == alices[record]
