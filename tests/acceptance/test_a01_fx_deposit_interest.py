"""A01 (spec §8): Bank A, an FX conversion, a term deposit and its interest."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
SUMMARY = "/api/v1/portfolio/summary"
SNAPSHOTS = "/api/v1/balance-snapshots"
AS_OF = "2026-10-31"


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@dataclass(frozen=True, slots=True)
class BankA:
    current: str
    deposit: str
    usd: str
    gel: str


@pytest.fixture
def bank_a(client: TestClient, alice: dict[str, str]) -> BankA:
    def post(path: str, body: dict[str, object]) -> str:
        return created_id(client.post(path, json=body, headers=alice))

    def fiat(code: str) -> str:
        found = client.get(ASSETS, params={"identifier": code}, headers=alice)
        id_: str = found.json()[0]["id"]
        return id_

    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    current = post(
        ACCOUNTS,
        {
            "kind": "bank",
            "label": "Current",
            "tracking_mode": "ledger",
            "institution_id": bank,
            "currencies": ["USD", "GEL"],
            "opened_on": "2026-09-30",
        },
    )
    deposit = post(
        ACCOUNTS,
        {
            "kind": "term_deposit",
            "label": "Deposit 41",
            "tracking_mode": "ledger",
            "institution_id": bank,
            "currencies": ["GEL"],
            "opened_on": "2026-10-02",
        },
    )
    terms = {
        "effective_on": "2026-10-02",
        "rate": "4.00",
        "rate_unit": "percent_per_year",
        "expected_payments": [
            {
                "due_on": "2027-10-02",
                "amount": "80",
                "currency": "GEL",
                "kind": "interest",
            }
        ],
    }
    changed = client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=alice
    )
    assert changed.status_code == 200, changed.text
    usd, gel = fiat("USD"), fiat("GEL")
    for asset_id, quantity in ((usd, "1000"), (gel, "0")):
        opening: dict[str, object] = {
            "account_id": current,
            "asset_id": asset_id,
            "observed_on": "2026-09-30",
            "quantity": quantity,
            "purpose": "opening",
            "source": "Bank A statement for September",
        }
        post(SNAPSHOTS, opening)
    operations: list[dict[str, object]] = [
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
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": deposit,
            "asset_id": gel,
            "quantity": "2000",
            "sent_on": "2026-10-02",
            "received_on": "2026-10-02",
        },
        {
            "type": "interest",
            "account_id": deposit,
            "asset_id": gel,
            "net_amount": "20",
            "booked_on": "2026-10-31",
        },
    ]
    for operation in operations:
        post(OPERATIONS, operation)
    return BankA(current, deposit, usd, gel)


def test_0_usd_and_700_gel_stay_current_and_2020_gel_are_on_deposit(
    client: TestClient, alice: dict[str, str], bank_a: BankA
) -> None:
    response = client.get(POSITIONS, params={"as_of": AS_OF}, headers=alice)

    held = {
        (position["holder"]["account_id"], position["asset_id"]): (
            Decimal(position["quantity"]),
            position["history_status"],
        )
        for position in response.json()["positions"]
    }
    assert held == {
        (bank_a.current, bank_a.usd): (Decimal(0), "anchored"),
        (bank_a.current, bank_a.gel): (Decimal(700), "anchored"),
        (bank_a.deposit, bank_a.gel): (Decimal(2020), "anchored"),
    }


def test_the_ledger_holds_one_conversion_one_transfer_and_20_gel_of_income(
    client: TestClient, alice: dict[str, str], bank_a: BankA
) -> None:
    listed = client.get(OPERATIONS, headers=alice).json()

    operations = listed["items"]
    assert [operation["type"] for operation in operations] == [
        "fx",
        "transfer",
        "interest",
    ]
    income = operations[-1]["movements"]
    assert [(leg["asset_id"], Decimal(leg["quantity"])) for leg in income] == [
        (bank_a.gel, Decimal(20))
    ]


def test_the_80_gel_expected_is_kept_only_with_the_deposit_terms(
    client: TestClient, alice: dict[str, str], bank_a: BankA
) -> None:
    deposit = client.get(
        f"{ACCOUNTS}/{bank_a.deposit}", params={"as_of": AS_OF}, headers=alice
    ).json()
    operations = client.get(OPERATIONS, headers=alice).json()["items"]

    assert [
        Decimal(payment["amount"]) for payment in deposit["terms"]["expected_payments"]
    ] == [Decimal(80)]
    assert Decimal(80) not in {
        abs(Decimal(leg["quantity"]))
        for operation in operations
        for leg in operation["movements"]
    }


def test_the_known_total_is_2720_gel_with_no_quote_needed(
    client: TestClient, alice: dict[str, str], bank_a: BankA
) -> None:
    response = client.get(
        SUMMARY, params={"as_of": AS_OF, "currency": "GEL"}, headers=alice
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "as_of": AS_OF,
        "currency": "GEL",
        "known_total": "2720.00",
        "available_known_total": "2720.00",
        "coverage": "complete",
        "unvalued": [],
        "quotes_used": [],
    }
