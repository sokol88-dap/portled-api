"""Openings, checkpoints and their corrections (docs/accounting.md#balances)."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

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
SNAPSHOTS = "/api/v1/balance-snapshots"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def refusal(response: httpx2.Response) -> Json:
    error: Json = response.json()["error"]
    return error


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@dataclass(frozen=True, slots=True)
class Holding:
    """One owner's coin at one wallet, and the requests that touch it."""

    client: TestClient
    headers: dict[str, str]
    account_id: str
    asset_id: str

    def record(
        self, observed_on: str, quantity: str, purpose: str = "opening", **fields: Any
    ) -> httpx2.Response:
        body = {
            "account_id": self.account_id,
            "asset_id": self.asset_id,
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": purpose,
            "source": "Wallet export",
            **fields,
        }
        return self.client.post(SNAPSHOTS, json=body, headers=self.headers)

    def cash(self, quantity: str, booked_on: str) -> httpx2.Response:
        body = {
            "type": "cash_out" if quantity.startswith("-") else "cash_in",
            "account_id": self.account_id,
            "asset_id": self.asset_id,
            "quantity": quantity.lstrip("-"),
            "booked_on": booked_on,
        }
        return self.client.post(OPERATIONS, json=body, headers=self.headers)

    def snapshots(self, **filters: str) -> list[Json]:
        response = self.client.get(SNAPSHOTS, params=filters, headers=self.headers)
        assert response.status_code == 200, response.text
        listed: list[Json] = response.json()
        return listed

    def balance(self, as_of: str) -> Decimal:
        response = self.client.get(
            POSITIONS,
            params={"as_of": as_of, "account_id": self.account_id},
            headers=self.headers,
        )
        [position] = response.json()["positions"]
        return Decimal(position["quantity"])


def open_holding(
    client: TestClient, headers: dict[str, str], **account: object
) -> Holding:
    """A wallet in ledger mode, whose opening day is unknown unless sent, and a coin."""
    body = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger", **account}
    account_id = created(client.post(ACCOUNTS, json=body, headers=headers))["id"]
    coin = {"class": "crypto", "name": "Coin C"}
    asset_id = created(client.post(ASSETS, json=coin, headers=headers))["id"]
    return Holding(client, headers, account_id, asset_id)


@pytest.fixture
def wallet(client: TestClient, alice: dict[str, str]) -> Holding:
    return open_holding(client, alice)


def test_a_snapshot_is_recorded_and_listed_as_it_was_stated(
    wallet: Holding,
) -> None:
    recorded = created(
        wallet.record(
            "2026-11-02",
            "10",
            available="8",
            blocked="2",
            document_date="2026-11-05",
        )
    )

    assert recorded == {
        "id": recorded["id"],
        "account_id": wallet.account_id,
        "asset_id": wallet.asset_id,
        "observed_on": "2026-11-02",
        "quantity": "10.000000000000000000",
        "available": "8.000000000000000000",
        "blocked": "2.000000000000000000",
        "restricted": None,
        "in_transit": None,
        "purpose": "opening",
        "document_date": "2026-11-05",
        "source": "Wallet export",
        "supersedes_id": None,
        "reason": None,
        "active": True,
        "reconciliation": None,
        "evidence": [],
    }
    assert wallet.snapshots() == [recorded]


def cash_statement(account_id: str, **names: str) -> Json:
    return {
        "account_id": account_id,
        "observed_on": "2026-11-02",
        "quantity": "275",
        "purpose": "statement",
        "source": "Statement of Bank A",
        **names,
    }


def test_a_snapshot_by_currency_is_the_one_by_its_fiat_asset(
    client: TestClient, alice: dict[str, str], wallet: Holding
) -> None:
    def recorded(**names: str) -> Json:
        body = cash_statement(wallet.account_id, **names)
        return created(client.post(SNAPSHOTS, json=body, headers=alice))

    by_currency = recorded(currency="GEL")
    [gel] = client.get(ASSETS, params={"identifier": "GEL"}, headers=alice).json()
    by_asset = recorded(asset_id=gel["id"])

    assert by_currency["asset_id"] == gel["id"]
    assert {**by_asset, "id": None} == {**by_currency, "id": None}


@pytest.mark.parametrize(
    ("names", "field"),
    [
        ({}, {"path": "asset_id", "reason": "missing"}),
        ({"currency": "XXZ"}, {"path": "currency", "reason": "unknown_currency"}),
    ],
    ids=["neither", "unknown-currency"],
)
def test_a_snapshot_without_a_known_asset_is_refused(
    client: TestClient,
    alice: dict[str, str],
    wallet: Holding,
    names: dict[str, str],
    field: Json,
) -> None:
    body = cash_statement(wallet.account_id, **names)

    response = client.post(SNAPSHOTS, json=body, headers=alice)

    assert response.status_code == 422, response.text
    assert refusal(response)["fields"] == [field]


def test_a_snapshot_naming_both_an_asset_and_a_currency_is_refused(
    wallet: Holding,
) -> None:
    response = wallet.record("2026-11-02", "10", currency="GEL")

    assert response.status_code == 422, response.text
    assert refusal(response)["fields"] == [
        {"path": "asset_id", "reason": "ambiguous_asset"}
    ]


def test_a_snapshot_before_the_start_of_the_opening_day_is_refused(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The balance at the start of the opening day is dated the day before."""
    opened = open_holding(client, alice, opened_on="2026-11-02")

    refused = opened.record("2026-10-31", "0", "statement")
    at_the_start = opened.record("2026-11-01", "0", "statement")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "observed_on", "reason": "account_not_opened"}
    ]
    assert at_the_start.status_code == 201, at_the_start.text


def test_a_snapshot_after_the_closing_day_is_refused(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The account holds nothing after the day it closed."""
    closed = open_holding(client, alice)
    closing = client.patch(
        f"{ACCOUNTS}/{closed.account_id}",
        json={"closed_on": "2026-11-02"},
        headers=alice,
    )
    assert closing.status_code == 200, closing.text

    refused = closed.record("2026-11-03", "0", "statement")
    on_the_day = closed.record("2026-11-02", "0", "statement")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "observed_on", "reason": "account_closed"}
    ]
    assert on_the_day.status_code == 201, on_the_day.text


def test_the_opening_day_moves_up_to_the_day_after_the_first_active_snapshot(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A snapshot may be the balance at the start of the opening day, dated the day
    before. A superseded snapshot is no longer a fact of the account."""
    opened = open_holding(client, alice, opened_on="2026-11-02")
    mistaken = created(opened.record("2026-11-04", "10", "statement"))
    created(
        opened.record(
            "2026-11-06",
            "10",
            "statement",
            supersedes_id=mistaken["id"],
            reason="Wrong day",
        )
    )
    path = f"{ACCOUNTS}/{opened.account_id}"

    past_it = client.patch(path, json={"opened_on": "2026-11-08"}, headers=alice)
    after_it = client.patch(path, json={"opened_on": "2026-11-07"}, headers=alice)

    assert past_it.status_code == 422
    assert refusal(past_it)["fields"] == [
        {"path": "opened_on", "reason": "snapshots_before_opening"}
    ]
    assert after_it.status_code == 200, after_it.text


def test_the_closing_day_moves_back_only_to_the_last_active_snapshot(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A superseded snapshot is no longer a fact of the account."""
    held = open_holding(client, alice, opened_on="2026-11-02")
    mistaken = created(held.record("2026-11-06", "10", "statement"))
    created(
        held.record(
            "2026-11-04",
            "10",
            "statement",
            supersedes_id=mistaken["id"],
            reason="Wrong day",
        )
    )
    path = f"{ACCOUNTS}/{held.account_id}"

    before_it = client.patch(path, json={"closed_on": "2026-11-03"}, headers=alice)
    on_it = client.patch(path, json={"closed_on": "2026-11-04"}, headers=alice)

    assert before_it.status_code == 422
    assert refusal(before_it)["fields"] == [
        {"path": "closed_on", "reason": "snapshots_after_closing"}
    ]
    assert on_it.status_code == 200, on_it.text


def test_a_part_held_apart_below_zero_is_refused(wallet: Holding) -> None:
    refused = wallet.record("2026-11-02", "10", "statement", blocked="-1")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [{"path": "blocked", "reason": "below_zero"}]


def test_parts_that_add_up_to_more_than_the_holding_are_refused(
    wallet: Holding,
) -> None:
    refused = wallet.record("2026-11-02", "10", "statement", available="9", blocked="2")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [{"path": "", "reason": "breakdown_mismatch"}]


def test_a_reason_belongs_to_a_correction(wallet: Holding) -> None:
    """Without the snapshot it corrects, a reason explains nothing."""
    refused = wallet.record("2026-11-02", "10", "statement", reason="Misread")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "supersedes_id", "reason": "missing"}
    ]


def test_a_correction_needs_a_reason(wallet: Holding) -> None:
    original = created(wallet.record("2026-11-02", "10"))

    refused = wallet.record("2026-11-02", "12", supersedes_id=original["id"])

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [{"path": "reason", "reason": "missing"}]


def test_a_corrected_opening_anchors_the_balance_in_place_of_the_old_one(
    wallet: Holding,
) -> None:
    original = created(wallet.record("2026-11-02", "10"))

    corrected = created(
        wallet.record(
            "2026-11-03", "12", supersedes_id=original["id"], reason="Misread"
        )
    )

    assert wallet.balance("2026-11-03") == Decimal(12)
    assert [(entry["id"], entry["active"]) for entry in wallet.snapshots()] == [
        (original["id"], False),
        (corrected["id"], True),
    ]


def test_a_snapshot_is_superseded_only_once(wallet: Holding) -> None:
    original = created(wallet.record("2026-11-02", "10", "statement"))
    created(
        wallet.record(
            "2026-11-02",
            "11",
            "statement",
            supersedes_id=original["id"],
            reason="Misread",
        )
    )

    refused = wallet.record(
        "2026-11-02", "12", "statement", supersedes_id=original["id"], reason="Again"
    )

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "supersedes_id", "reason": "already_superseded"}
    ]


def test_only_a_snapshot_of_the_same_account_and_asset_is_superseded(
    client: TestClient, alice: dict[str, str], wallet: Holding
) -> None:
    elsewhere = open_holding(client, alice)
    other = created(elsewhere.record("2026-11-02", "10", "statement"))

    refused = wallet.record(
        "2026-11-02", "12", "statement", supersedes_id=other["id"], reason="Misread"
    )

    assert refused.status_code == 404
    assert wallet.snapshots(account_id=wallet.account_id) == []


@pytest.mark.parametrize("reference", ["account_id", "asset_id", "supersedes_id"])
def test_another_owners_records_are_not_found(
    client: TestClient,
    boris: dict[str, str],
    wallet: Holding,
    reference: str,
) -> None:
    alices = created(wallet.record("2026-11-02", "10", "statement"))
    boriss = open_holding(client, boris)
    named = {
        "account_id": wallet.account_id,
        "asset_id": wallet.asset_id,
        "supersedes_id": alices["id"],
    }[reference]
    fields = {"reason": "Misread"} if reference == "supersedes_id" else {}
    body = {
        "account_id": boriss.account_id,
        "asset_id": boriss.asset_id,
        "observed_on": "2026-11-02",
        "quantity": "1",
        "purpose": "statement",
        "source": "Wallet export",
        **fields,
        reference: named,
    }

    refused = client.post(SNAPSHOTS, json=body, headers=boris)

    assert refused.status_code == 404
    assert boriss.snapshots() == []


def test_boris_never_sees_alices_snapshots(
    client: TestClient, boris: dict[str, str], wallet: Holding
) -> None:
    created(wallet.record("2026-11-02", "10"))

    listed = client.get(
        SNAPSHOTS, params={"account_id": wallet.account_id}, headers=boris
    )

    assert listed.status_code == 200
    assert listed.json() == []


@pytest.mark.parametrize(
    "observed_on", ["2026-11-02", "2026-11-03"], ids=["same-day", "later"]
)
def test_only_an_earlier_opening_can_be_adopted(
    wallet: Holding, observed_on: str
) -> None:
    current = created(wallet.record("2026-11-02", "10"))

    refused = wallet.record(observed_on, "0", adopt_as_opening=True)

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "observed_on", "reason": "not_before_opening"}
    ]
    assert wallet.snapshots() == [current]


def test_adopting_on_a_statement_changes_nothing(wallet: Holding) -> None:
    """A statement is never an anchor, so it displaces no opening."""
    opening = created(wallet.record("2026-11-02", "10"))

    stated = created(
        wallet.record("2026-11-01", "9", "statement", adopt_as_opening=True)
    )

    assert wallet.snapshots() == [stated, opening]


def test_an_opening_below_zero_is_refused_with_its_shortfall(
    wallet: Holding,
) -> None:
    refused = wallet.record("2026-11-02", "-5")

    assert refused.status_code == 409
    assert refusal(refused)["shortfall"] == {
        "holder": {"kind": "account", "account_id": wallet.account_id},
        "asset_id": wallet.asset_id,
        "bucket": "available",
        "on": "2026-11-02",
        "quantity": "5.000000000000000000",
    }
    assert wallet.snapshots() == []


def test_an_overdraft_account_may_open_below_zero_in_fiat(
    client: TestClient, alice: dict[str, str]
) -> None:
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    account = {
        "kind": "bank",
        "label": "Overdraft",
        "tracking_mode": "ledger",
        "institution_id": created(client.post(INSTITUTIONS, json=bank, headers=alice))[
            "id"
        ],
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    account_id = created(client.post(ACCOUNTS, json=account, headers=alice))["id"]
    gel = client.get(ASSETS, params={"identifier": "GEL"}, headers=alice).json()[0]
    overdraft = Holding(client, alice, account_id, gel["id"])

    created(overdraft.record("2026-11-02", "-50"))

    assert overdraft.balance("2026-11-02") == Decimal(-50)


def test_an_opening_that_leaves_a_later_day_short_is_refused(
    wallet: Holding,
) -> None:
    """The credit of 3 November is in the opening, so the debit of 5 November
    lacks what it took."""
    created(wallet.cash("10", "2026-11-03"))
    created(wallet.cash("-8", "2026-11-05"))

    refused = wallet.record("2026-11-03", "0")

    assert refused.status_code == 409
    assert refusal(refused)["reason"] == "insufficient_quantity"
    assert refusal(refused)["shortfall"]["on"] == "2026-11-05"
    assert wallet.snapshots() == []


def test_a_restriction_from_before_the_opening_is_checked_against_later_debits(
    client: TestClient, wallet: Holding
) -> None:
    """The opening's 10 are all spent on 3 November. Blocking 5 of them from
    1 November would leave that debit 5 short."""
    created(wallet.record("2026-11-02", "10"))
    created(wallet.cash("-10", "2026-11-03"))
    restriction = {
        "type": "restrict",
        "account_id": wallet.account_id,
        "asset_id": wallet.asset_id,
        "quantity": "5",
        "on": "2026-11-01",
        "evidence": "Pledge letter",
    }

    refused = client.post(OPERATIONS, json=restriction, headers=wallet.headers)

    assert refused.status_code == 409
    assert refusal(refused)["shortfall"]["bucket"] == "available"
    assert refusal(refused)["shortfall"]["on"] == "2026-11-03"


def test_the_blocked_part_an_opening_states_is_blocked(
    client: TestClient, wallet: Holding
) -> None:
    """The ledger starts from the opening's split: 8 available and 2 blocked. No
    restriction is created, as the opening doesn't say when they were blocked."""
    created(wallet.record("2026-11-02", "10", available="8", blocked="2"))

    refused = wallet.cash("-10", "2026-11-03")
    spent = wallet.cash("-8", "2026-11-03")
    held = client.get(
        POSITIONS,
        params={"as_of": "2026-11-03", "account_id": wallet.account_id},
        headers=wallet.headers,
    )

    assert refused.status_code == 409
    assert refusal(refused)["shortfall"]["bucket"] == "available"
    assert refusal(refused)["shortfall"]["quantity"] == "2.000000000000000000"
    assert spent.status_code == 201
    [position] = held.json()["positions"]
    assert Decimal(position["availability"]["available"]) == 0
    assert Decimal(position["availability"]["blocked"]) == 2


def test_a_ledger_opening_that_states_units_in_transit_is_refused(
    wallet: Holding,
) -> None:
    refused = wallet.record("2026-11-02", "100", available="60", in_transit="40")

    assert refused.status_code == 422
    assert refusal(refused)["fields"] == [
        {"path": "in_transit", "reason": "in_transit_at_account"}
    ]


def test_the_one_part_an_opening_leaves_out_is_what_the_others_leave(
    wallet: Holding,
) -> None:
    """60 of 100 available, none restricted or in transit: the 40 left are
    blocked, though the opening doesn't say so."""
    created(
        wallet.record(
            "2026-11-02", "100", available="60", restricted="0", in_transit="0"
        )
    )

    refused = wallet.cash("-100", "2026-11-03")
    spent = wallet.cash("-60", "2026-11-03")

    assert refused.status_code == 409
    assert refusal(refused)["shortfall"]["quantity"] == "40.000000000000000000"
    assert spent.status_code == 201


def test_an_overdraft_opening_its_legs_say_keeps_what_they_blocked(
    client: TestClient, alice: dict[str, str]
) -> None:
    """40 in, then 70 blocked: 30 overdrawn. An opening of the same 40 says
    nothing new, so the 70 stay blocked and 50 of them can be released."""
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    account = {
        "kind": "bank",
        "label": "Overdraft",
        "tracking_mode": "ledger",
        "institution_id": created(client.post(INSTITUTIONS, json=bank, headers=alice))[
            "id"
        ],
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    account_id = created(client.post(ACCOUNTS, json=account, headers=alice))["id"]
    gel = client.get(ASSETS, params={"identifier": "GEL"}, headers=alice).json()[0]
    overdraft = Holding(client, alice, account_id, gel["id"])
    created(overdraft.cash("40", "2026-11-01"))

    def restriction(kind: str, quantity: str, on: str) -> httpx2.Response:
        body = {
            "type": kind,
            "account_id": account_id,
            "asset_id": gel["id"],
            "quantity": quantity,
            "on": on,
            "evidence": "Card hold",
        }
        return client.post(OPERATIONS, json=body, headers=alice)

    created(restriction("restrict", "70", "2026-11-02"))
    created(overdraft.record("2026-11-02", "40"))

    released = restriction("release", "50", "2026-11-03")

    assert released.status_code == 201, released.text


def test_a_debit_is_checked_against_the_opening(wallet: Holding) -> None:
    created(wallet.record("2026-11-02", "5"))

    refused = wallet.cash("-6", "2026-11-03")
    posted = wallet.cash("-5", "2026-11-03")

    assert refused.status_code == 409
    assert refusal(refused)["shortfall"]["quantity"] == "1.000000000000000000"
    assert posted.status_code == 201


def reconciled(snapshot: Json) -> tuple[Decimal | None, Decimal | None, str]:
    """A checkpoint's calculated balance and difference, and its history status."""
    reconciliation = snapshot["reconciliation"]
    calculated, difference = (
        None if reconciliation[part] is None else Decimal(reconciliation[part])
        for part in ("calculated", "difference")
    )
    return calculated, difference, reconciliation["history_status"]


def test_a_statement_without_an_anchor_is_reconciled_as_unanchored(
    wallet: Holding,
) -> None:
    created(wallet.cash("10", "2026-11-03"))

    stated = created(wallet.record("2026-11-04", "12", "statement"))

    assert reconciled(stated) == (Decimal(10), Decimal(2), "unanchored")


def test_a_statement_before_the_opening_has_nothing_to_reconcile_with(
    wallet: Holding,
) -> None:
    created(wallet.record("2026-11-10", "10"))

    stated = created(wallet.record("2026-11-04", "12", "statement"))

    assert reconciled(stated) == (None, None, "before_first_anchor")


def test_a_superseded_statement_is_not_reconciled(wallet: Holding) -> None:
    original = created(wallet.record("2026-11-04", "12", "statement"))
    created(
        wallet.record(
            "2026-11-04",
            "13",
            "statement",
            supersedes_id=original["id"],
            reason="Misread",
        )
    )

    [superseded, corrected] = wallet.snapshots()

    assert superseded["reconciliation"] is None
    assert reconciled(corrected) == (Decimal(0), Decimal(13), "unanchored")


def test_a_snapshot_mode_statement_is_not_reconciled(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Its balance is the statement itself (docs/accounting.md#snapshot-mode)."""
    paper = open_holding(client, alice, tracking_mode="snapshot")

    stated = created(paper.record("2026-11-04", "12", "statement"))

    assert stated["reconciliation"] is None


def test_adopting_an_earlier_opening_keeps_which_observation_counts(
    client: TestClient, alice: dict[str, str]
) -> None:
    """In snapshot mode the statement of 110, recorded after the opening of 100 for
    the same day, counts. The checkpoint that repeats the opening when an earlier
    one is adopted is no new observation, so it still does."""
    paper = open_holding(client, alice, tracking_mode="snapshot")
    created(paper.record("2026-11-05", "100"))
    created(paper.record("2026-11-05", "110", "statement"))

    created(paper.record("2026-11-01", "0", adopt_as_opening=True))

    assert paper.balance("2026-11-05") == Decimal(110)


def test_the_list_filters_by_account_asset_day_and_purpose(
    client: TestClient, alice: dict[str, str], wallet: Holding
) -> None:
    opening = created(wallet.record("2026-11-02", "10"))
    stated = created(wallet.record("2026-11-04", "10", "statement"))
    elsewhere = open_holding(client, alice)
    created(elsewhere.record("2026-11-02", "3"))

    assert wallet.snapshots(account_id=wallet.account_id) == [opening, stated]
    assert wallet.snapshots(asset_id=wallet.asset_id) == [opening, stated]
    assert wallet.snapshots(account_id=wallet.account_id, date="2026-11-04") == [stated]
    assert wallet.snapshots(account_id=wallet.account_id, purpose="opening") == [
        opening
    ]
