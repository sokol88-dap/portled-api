"""A05 (spec §8): backfill and adopting an earlier anchor.

The older history is entered by hand, or imported from Bank A's statement for
September. The history it is added to is entered by hand in both variants.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from support.controlled_extractor import ControlledExtractor
from support.drafts import committed, extract, items_of, review

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
SNAPSHOTS = "/api/v1/balance-snapshots"
OCTOBER_1 = "2026-10-01"
# What a demoted opening repeats of the one it supersedes.
REPEATED = (
    "account_id",
    "asset_id",
    "observed_on",
    "quantity",
    "available",
    "blocked",
    "restricted",
    "in_transit",
    "document_date",
    "source",
)

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def reconciled(snapshot: Json) -> tuple[Decimal, Decimal, Decimal, str]:
    """A checkpoint's calculated, stated and difference, and its history status."""
    reconciliation = snapshot["reconciliation"]
    return (
        Decimal(reconciliation["calculated"]),
        Decimal(reconciliation["stated"]),
        Decimal(reconciliation["difference"]),
        reconciliation["history_status"],
    )


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@dataclass(frozen=True, slots=True)
class Backfill:
    """Bank A's current account in GEL, whose opening day is unknown, so older
    history can still be added."""

    client: TestClient
    alice: dict[str, str]
    account_id: str
    gel: str

    def record(
        self, observed_on: str, quantity: str, purpose: str, **fields: object
    ) -> httpx2.Response:
        body = {
            "account_id": self.account_id,
            "asset_id": self.gel,
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": purpose,
            "source": f"Bank A statement to {observed_on}",
            **fields,
        }
        return self.client.post(SNAPSHOTS, json=body, headers=self.alice)

    def cash_in(self, quantity: str, booked_on: str) -> None:
        body = {
            "type": "cash_in",
            "account_id": self.account_id,
            "asset_id": self.gel,
            "quantity": quantity,
            "booked_on": booked_on,
        }
        created(self.client.post(OPERATIONS, json=body, headers=self.alice))

    def balance(self, as_of: str) -> Decimal:
        response = self.client.get(
            POSITIONS,
            params={"as_of": as_of, "account_id": self.account_id},
            headers=self.alice,
        )
        assert response.status_code == 200, response.text
        [position] = response.json()["positions"]
        assert position["history_status"] == "anchored"
        return Decimal(position["quantity"])

    def snapshots(self) -> list[Json]:
        response = self.client.get(
            SNAPSHOTS, params={"account_id": self.account_id}, headers=self.alice
        )
        assert response.status_code == 200, response.text
        listed: list[Json] = response.json()
        return listed

    def bring_in_the_older_history(self) -> Json:
        """The original September credit, then S2, the zero of 31 August, adopted."""
        self.cash_in("100", "2026-09-15")
        return created(self.record("2026-08-31", "0", "opening", adopt_as_opening=True))


@pytest.fixture
def backfill(client: TestClient, alice: dict[str, str]) -> Backfill:
    """S1, an opening of 100 GEL on 30 September, then +20 GEL on 1 October."""
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    bank_id = created(client.post(INSTITUTIONS, json=bank, headers=alice))["id"]
    account = {
        "kind": "bank",
        "label": "Current",
        "tracking_mode": "ledger",
        "institution_id": bank_id,
        "currencies": ["GEL"],
    }
    account_id = created(client.post(ACCOUNTS, json=account, headers=alice))["id"]
    found = client.get(ASSETS, params={"identifier": "GEL"}, headers=alice)
    scenario = Backfill(client, alice, account_id, found.json()[0]["id"])
    created(scenario.record("2026-09-30", "100", "opening", document_date="2026-10-03"))
    scenario.cash_in("20", OCTOBER_1)
    return scenario


def test_the_opening_and_the_october_credit_make_120(backfill: Backfill) -> None:
    assert backfill.balance(OCTOBER_1) == Decimal(120)


def test_the_backfilled_september_credit_is_already_in_the_opening(
    backfill: Backfill,
) -> None:
    backfill.cash_in("100", "2026-09-15")

    assert backfill.balance(OCTOBER_1) == Decimal(120)


def test_an_earlier_opening_that_is_not_adopted_is_refused(
    backfill: Backfill,
) -> None:
    before = backfill.snapshots()

    refused = backfill.record("2026-08-31", "0", "opening")

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == "opening_exists"
    assert backfill.snapshots() == before


def test_adopting_the_earlier_opening_keeps_the_october_balance_at_120(
    backfill: Backfill,
) -> None:
    backfill.bring_in_the_older_history()

    assert backfill.balance(OCTOBER_1) == Decimal(120)


def test_the_former_opening_becomes_a_checkpoint_that_repeats_it(
    backfill: Backfill,
) -> None:
    [s1] = backfill.snapshots()

    s2 = backfill.bring_in_the_older_history()

    listed = backfill.snapshots()
    assert [snapshot["id"] for snapshot in listed[:2]] == [s2["id"], s1["id"]]
    assert (s2["purpose"], s2["active"]) == ("opening", True)
    assert listed[1] == {**s1, "active": False}
    s1_prime = listed[2]
    assert {field: s1_prime[field] for field in REPEATED} == {
        field: s1[field] for field in REPEATED
    }
    assert s1_prime["purpose"] == "statement"
    assert s1_prime["supersedes_id"] == s1["id"]
    assert s1_prime["reason"] == "demoted_by_backfill"
    assert s1_prime["active"] is True


def test_the_former_opening_reconciles_with_no_difference(
    backfill: Backfill,
) -> None:
    backfill.bring_in_the_older_history()

    s1_prime = backfill.snapshots()[2]

    assert reconciled(s1_prime) == (Decimal(100), Decimal(100), Decimal(0), "anchored")


def test_a_statement_of_125_shows_a_difference_of_plus_5(backfill: Backfill) -> None:
    backfill.bring_in_the_older_history()

    stated = created(backfill.record(OCTOBER_1, "125", "statement"))

    assert reconciled(stated) == (Decimal(120), Decimal(125), Decimal(5), "anchored")


# The import variant.


@dataclass(frozen=True, slots=True)
class Imports:
    """The same account's statements, imported and mapped to it."""

    backfill: Backfill
    extractor: ControlledExtractor

    def extract(self, statement: str) -> str:
        """The import, in review."""
        return extract(
            self.backfill.client,
            self.extractor,
            self.backfill.alice,
            statement,
            {"acc-5150": self.backfill.account_id},
        )

    def commit(self, import_id: str) -> Json:
        return committed(self.backfill.client, self.backfill.alice, import_id)

    def bring_in_september(self) -> Json:
        """The statement for September: its opening balance, the zero of 31 August,
        adopted, its credit, and its closing balance, which is S1's."""
        client, alice = self.backfill.client, self.backfill.alice
        [s1] = self.backfill.snapshots()
        import_id = self.extract("a05_september")
        opening, _, closing = items_of(client, alice, import_id)
        review(
            client,
            alice,
            import_id,
            opening,
            decision="create",
            adopt_as_opening=True,
        )
        review(client, alice, import_id, closing, decision="link", target_id=s1["id"])
        return self.commit(import_id)


@pytest.fixture
def imports(
    client: TestClient,
    backfill: Backfill,
    identity_provider: IdentityProvider,
    empty_queue: None,
) -> Imports:
    return Imports(
        backfill, ControlledExtractor(client, identity_provider.service_token())
    )


def test_the_recorded_opening_stands_until_the_import_is_committed(
    backfill: Backfill, imports: Imports
) -> None:
    before = backfill.snapshots()

    imports.extract("a05_september")

    assert backfill.snapshots() == before
    assert backfill.balance(OCTOBER_1) == Decimal(120)


def test_the_statements_closing_balance_is_offered_the_recorded_opening(
    backfill: Backfill, imports: Imports
) -> None:
    """It could be the balance recorded already, so the owner decides."""
    [s1] = backfill.snapshots()

    import_id = imports.extract("a05_september")

    closing = items_of(backfill.client, backfill.alice, import_id)[2]
    assert [found["target_id"] for found in closing["candidates"]] == [s1["id"]]
    assert closing["proposal"] is None


def test_adopting_the_imported_opening_keeps_the_october_balance_at_120(
    backfill: Backfill, imports: Imports
) -> None:
    result = imports.bring_in_september()

    assert (result["created"], result["linked"], result["skipped"]) == (2, 1, 0)
    assert backfill.balance("2026-08-31") == Decimal(0)
    assert backfill.balance("2026-09-30") == Decimal(100)
    assert backfill.balance(OCTOBER_1) == Decimal(120)


def test_the_import_demotes_the_former_opening_to_a_checkpoint(
    backfill: Backfill, imports: Imports
) -> None:
    [s1] = backfill.snapshots()

    result = imports.bring_in_september()

    s2, former, s1_prime = backfill.snapshots()
    assert [s2["id"]] == result["snapshot_ids"]
    assert (s2["purpose"], s2["observed_on"], s2["active"]) == (
        "opening",
        "2026-08-31",
        True,
    )
    assert (former["id"], former["active"]) == (s1["id"], False)
    assert {field: s1_prime[field] for field in REPEATED} == {
        field: s1[field] for field in REPEATED
    }
    assert (s1_prime["purpose"], s1_prime["active"]) == ("statement", True)
    assert s1_prime["supersedes_id"] == s1["id"]
    assert s1_prime["reason"] == "demoted_by_backfill"
    assert reconciled(s1_prime) == (Decimal(100), Decimal(100), Decimal(0), "anchored")


def test_an_imported_statement_of_125_shows_a_difference_of_plus_5(
    backfill: Backfill, imports: Imports
) -> None:
    imports.bring_in_september()

    result = imports.commit(imports.extract("a05_october"))

    [stated] = [
        snapshot
        for snapshot in backfill.snapshots()
        if snapshot["id"] in result["snapshot_ids"]
    ]
    assert stated["observed_on"] == OCTOBER_1
    assert reconciled(stated) == (Decimal(120), Decimal(125), Decimal(5), "anchored")
    assert backfill.balance(OCTOBER_1) == Decimal(120)
