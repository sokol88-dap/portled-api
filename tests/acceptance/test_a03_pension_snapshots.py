"""A03 (spec §8): pension savings in snapshot mode."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
SNAPSHOTS = "/api/v1/balance-snapshots"
SUMMARY = "/api/v1/portfolio/summary"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@dataclass(frozen=True, slots=True)
class NewPension:
    """A pension account in RUB, its provider and balance unknown."""

    account_id: str
    rub: str


@dataclass(frozen=True, slots=True)
class Pension(NewPension):
    """``statements`` are those of 31 March and 30 September, in that order."""

    statements: tuple[Json, Json]


@pytest.fixture
def new_pension(client: TestClient, alice: dict[str, str]) -> NewPension:
    """A pension account whose provider and balance are unknown when it is created."""
    account = {
        "kind": "pension",
        "label": "Pension",
        "tracking_mode": "snapshot",
        "currencies": ["RUB"],
    }
    account_id = created(client.post(ACCOUNTS, json=account, headers=alice))["id"]
    found = client.get(ASSETS, params={"identifier": "RUB"}, headers=alice)
    return NewPension(account_id, found.json()[0]["id"])


@pytest.fixture
def pension(
    client: TestClient, alice: dict[str, str], new_pension: NewPension
) -> Pension:
    """The new pension account, then two statements."""
    account_id, rub = new_pension.account_id, new_pension.rub

    def statement(observed_on: str, quantity: str, document_date: str) -> Json:
        body = {
            "account_id": account_id,
            "asset_id": rub,
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": "statement",
            "document_date": document_date,
            "source": f"Pension fund statement of {document_date}",
        }
        return created(client.post(SNAPSHOTS, json=body, headers=alice))

    march = statement("2026-03-31", "75000", "2026-04-10")
    september = statement("2026-09-30", "78000", "2026-10-12")
    return Pension(account_id, rub, (march, september))


def pension_position(
    client: TestClient, alice: dict[str, str], pension: NewPension, as_of: str
) -> Json:
    response = client.get(
        POSITIONS,
        params={"as_of": as_of, "account_id": pension.account_id},
        headers=alice,
    )
    assert response.status_code == 200, response.text
    [position] = response.json()["positions"]
    held: Json = position
    return held


def test_before_any_statement_is_entered_the_quantity_is_unknown(
    client: TestClient, alice: dict[str, str], new_pension: NewPension
) -> None:
    position = pension_position(client, alice, new_pension, "2026-10-31")

    assert position == {
        "holder": {"kind": "account", "account_id": new_pension.account_id},
        "asset_id": new_pension.rub,
        "quantity": None,
        "availability": None,
        "history_status": "before_first_anchor",
        "observation": None,
    }


def test_before_the_first_statement_the_quantity_is_unknown(
    client: TestClient, alice: dict[str, str], pension: Pension
) -> None:
    position = pension_position(client, alice, pension, "2026-02-28")

    assert position == {
        "holder": {"kind": "account", "account_id": pension.account_id},
        "asset_id": pension.rub,
        "quantity": None,
        "availability": None,
        "history_status": "before_first_anchor",
        "observation": None,
    }


@pytest.mark.parametrize(
    ("as_of", "statement", "quantity"),
    [("2026-06-30", 0, "75000"), ("2026-10-31", 1, "78000")],
    ids=["between-the-statements", "after-the-second"],
)
def test_the_latest_statement_on_or_before_the_date_is_reported_with_its_source(
    client: TestClient,
    alice: dict[str, str],
    pension: Pension,
    as_of: str,
    statement: int,
    quantity: str,
) -> None:
    observed = pension.statements[statement]

    position = pension_position(client, alice, pension, as_of)

    assert Decimal(position["quantity"]) == Decimal(quantity)
    assert position["history_status"] == "anchored"
    assert Decimal(position["availability"]["pension_restricted"]) == Decimal(quantity)
    assert position["observation"] == {
        "id": observed["id"],
        "observed_on": observed["observed_on"],
        "document_date": observed["document_date"],
        "source": observed["source"],
    }


def test_the_difference_between_the_statements_creates_no_income(
    client: TestClient, alice: dict[str, str], pension: Pension
) -> None:
    listed = client.get(
        OPERATIONS, params={"account_id": pension.account_id}, headers=alice
    )

    assert listed.status_code == 200
    assert listed.json() == {"items": [], "next_cursor": None}


def summary(client: TestClient, alice: dict[str, str], as_of: str) -> Json:
    response = client.get(
        SUMMARY, params={"as_of": as_of, "currency": "RUB"}, headers=alice
    )
    assert response.status_code == 200, response.text
    found: Json = response.json()
    return found


def test_before_the_first_statement_the_summary_coverage_is_partial(
    client: TestClient, alice: dict[str, str], pension: Pension
) -> None:
    found = summary(client, alice, "2026-02-28")

    assert found["coverage"] == "partial"
    assert found["known_total"] == "0.00"
    assert found["unvalued"] == [
        {
            "account_id": pension.account_id,
            "operation_id": None,
            "asset_id": pension.rub,
            "reason": "unknown_quantity",
        }
    ]


def test_once_a_statement_is_in_the_pension_is_valued_but_none_of_it_is_available(
    client: TestClient, alice: dict[str, str], pension: Pension
) -> None:
    found = summary(client, alice, "2026-06-30")

    assert found["coverage"] == "complete"
    assert found["unvalued"] == []
    assert found["known_total"] == "75000.00"
    assert found["available_known_total"] == "0.00"
