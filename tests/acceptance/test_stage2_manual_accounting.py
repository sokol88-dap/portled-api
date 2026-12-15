"""Stage 2's outcome, and the automated twin of its demo. Today is 1 December 2026.

It continues from Stage 1's portfolio: Alice's current account at Bank A, in USD and
GEL, closed on 30 November, and her term deposit 41 with its terms. A01 is then
entered by hand, and every figure comes from the shared ledger.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

API = "/api/v1"
INSTITUTIONS = f"{API}/institutions"
ACCOUNTS = f"{API}/accounts"
ASSETS = f"{API}/assets"
SETTINGS = f"{API}/settings"
OPERATIONS = f"{API}/operations"
SNAPSHOTS = f"{API}/balance-snapshots"
POSITIONS = f"{API}/positions"
SUMMARY = f"{API}/portfolio/summary"
AS_OF = "2026-10-31"
CLOSED_ON = "2026-11-30"
TERMS: dict[str, object] = {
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

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def ok(response: httpx2.Response) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


@dataclass(frozen=True, slots=True)
class Portfolio:
    """One person's Stage 1 portfolio, with A01 entered into its ledger."""

    client: TestClient
    headers: dict[str, str]
    current: str
    deposit: str
    usd: str
    gel: str
    interest: str

    def get(self, path: str, **params: str) -> Any:
        return ok(self.client.get(path, params=params, headers=self.headers))

    def held(self, as_of: str) -> dict[tuple[str, str], Decimal]:
        """Each account and asset's quantity at the end of ``as_of``."""
        return {
            (position["holder"]["account_id"], position["asset_id"]): Decimal(
                position["quantity"]
            )
            for position in self.get(POSITIONS, as_of=as_of)["positions"]
        }


def stage_1_portfolio(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    """Bank A, the current account closed on 30 November, the deposit with its
    terms, and lari as the display currency. Returns the two accounts' IDs."""

    def post(path: str, body: Json) -> str:
        id_: str = created(client.post(path, json=body, headers=headers))["id"]
        return id_

    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    at_bank = {"tracking_mode": "ledger", "institution_id": bank}
    current = post(
        ACCOUNTS,
        {**at_bank, "kind": "bank", "label": "Current", "currencies": ["USD", "GEL"]},
    )
    deposit = post(
        ACCOUNTS,
        {
            **at_bank,
            "kind": "term_deposit",
            "label": "Term deposit 41",
            "currencies": ["GEL"],
        },
    )
    for path, change in (
        (f"{ACCOUNTS}/{current}", {"closed_on": CLOSED_ON}),
        (f"{ACCOUNTS}/{deposit}", {"terms": TERMS}),
        (SETTINGS, {"display_currency": "GEL"}),
    ):
        ok(client.patch(path, json=change, headers=headers))
    return current, deposit


def enter_a01(client: TestClient, headers: dict[str, str]) -> Portfolio:
    """The Stage 2 demo's four steps."""

    def post(path: str, body: Json) -> str:
        id_: str = created(client.post(path, json=body, headers=headers))["id"]
        return id_

    current, deposit = stage_1_portfolio(client, headers)
    usd, gel = (
        ok(client.get(ASSETS, params={"identifier": code}, headers=headers))[0]["id"]
        for code in ("USD", "GEL")
    )
    for asset_id, quantity in ((usd, "1000"), (gel, "0")):
        post(
            SNAPSHOTS,
            {
                "account_id": current,
                "asset_id": asset_id,
                "observed_on": "2026-09-30",
                "quantity": quantity,
                "purpose": "opening",
                "source": "Bank A statement for September",
            },
        )
    post(
        OPERATIONS,
        {
            "type": "fx",
            "debit": {
                "account_id": current,
                "asset_id": usd,
                "amount": "1000",
                "booked_on": "2026-10-01",
            },
            "credit": {
                "account_id": current,
                "asset_id": gel,
                "amount": "2700",
                "booked_on": "2026-10-01",
            },
        },
    )
    post(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": deposit,
            "asset_id": gel,
            "quantity": "2000",
            "sent_on": "2026-10-02",
            "received_on": "2026-10-02",
        },
    )
    interest = post(
        OPERATIONS,
        {
            "type": "interest",
            "account_id": deposit,
            "asset_id": gel,
            "net_amount": "20",
            "booked_on": AS_OF,
        },
    )
    return Portfolio(client, headers, current, deposit, usd, gel, interest)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Portfolio:
    return enter_a01(client, identity_provider.bearer("alice"))


def test_positions_on_31_october_show_0_usd_700_gel_and_2020_gel(
    alice: Portfolio,
) -> None:
    assert alice.held(AS_OF) == {
        (alice.current, alice.usd): Decimal(0),
        (alice.current, alice.gel): Decimal(700),
        (alice.deposit, alice.gel): Decimal(2020),
    }


@pytest.mark.parametrize(
    "currency", [{"currency": "GEL"}, {}], ids=["requested", "display-currency"]
)
def test_the_summary_on_31_october_has_a_known_total_of_2720_gel(
    alice: Portfolio, currency: dict[str, str]
) -> None:
    summary = alice.get(SUMMARY, as_of=AS_OF, **currency)

    assert (summary["currency"], summary["known_total"], summary["coverage"]) == (
        "GEL",
        "2720.00",
        "complete",
    )


def test_each_earlier_day_shows_the_balances_of_its_end(alice: Portfolio) -> None:
    current_usd, current_gel = (alice.current, alice.usd), (alice.current, alice.gel)
    deposit_gel = (alice.deposit, alice.gel)

    assert alice.held("2026-09-30") == {
        current_usd: Decimal(1000),
        current_gel: Decimal(0),
    }
    assert alice.held("2026-10-01") == {
        current_usd: Decimal(0),
        current_gel: Decimal(2700),
    }
    assert alice.held("2026-10-02") == {
        current_usd: Decimal(0),
        current_gel: Decimal(700),
        deposit_gel: Decimal(2000),
    }


def test_a_correction_restates_the_balances_and_keeps_the_original(
    alice: Portfolio,
) -> None:
    correction = {
        "expected_revision": 1,
        "reason": "The statement says 25",
        "replace": {
            "type": "interest",
            "account_id": alice.deposit,
            "asset_id": alice.gel,
            "net_amount": "25",
            "booked_on": AS_OF,
        },
    }
    created(
        alice.client.post(
            f"{OPERATIONS}/{alice.interest}/corrections",
            json=correction,
            headers=alice.headers,
        )
    )

    revisions = alice.get(f"{OPERATIONS}/{alice.interest}")["revisions"]
    assert [(revision["kind"], revision["reason"]) for revision in revisions] == [
        ("original", None),
        ("replace", "The statement says 25"),
    ]
    assert alice.held(AS_OF)[alice.deposit, alice.gel] == Decimal(2025)
    assert alice.get(SUMMARY, as_of=AS_OF)["known_total"] == "2725.00"


def test_the_closed_current_account_keeps_its_history_and_takes_none_after_it(
    alice: Portfolio,
) -> None:
    def cash_in(booked_on: str) -> httpx2.Response:
        body = {
            "type": "cash_in",
            "account_id": alice.current,
            "asset_id": alice.usd,
            "quantity": "10",
            "booked_on": booked_on,
        }
        return alice.client.post(OPERATIONS, json=body, headers=alice.headers)

    listed = alice.get(OPERATIONS, account_id=alice.current)["items"]
    on_the_closing_day = cash_in(CLOSED_ON)
    after_it = cash_in("2026-12-01")

    assert [operation["type"] for operation in listed] == ["fx", "transfer"]
    assert alice.get(f"{ACCOUNTS}/{alice.current}", as_of=AS_OF)["status"] == "open"
    assert on_the_closing_day.status_code == 201, on_the_closing_day.text
    assert after_it.status_code == 422
    assert after_it.json()["error"]["fields"] == [
        {"path": "booked_on", "reason": "account_closed"}
    ]


def test_another_person_sees_none_of_the_ledger(
    alice: Portfolio, identity_provider: IdentityProvider
) -> None:
    boris = identity_provider.bearer("boris")

    def get(path: str, **params: str) -> Any:
        return ok(alice.client.get(path, params=params, headers=boris))

    assert get(OPERATIONS)["items"] == []
    assert get(POSITIONS, as_of=AS_OF)["positions"] == []
    assert get(SUMMARY, as_of=AS_OF, currency="GEL")["known_total"] == "0.00"
    for path in (f"{ACCOUNTS}/{alice.current}", f"{OPERATIONS}/{alice.interest}"):
        assert alice.client.get(path, headers=boris).status_code == 404
