"""Native holdings by account and asset (docs/api.md#ledger-and-portfolio)."""

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.uow import UnitOfWork
from src.portfolio import schemas, service

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

POSITIONS = "/api/v1/positions"
OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
INSTITUTIONS = "/api/v1/institutions"
SNAPSHOTS = "/api/v1/balance-snapshots"

type Json = dict[str, Any]


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def wallet(
    client: TestClient, headers: dict[str, str], opened_on: str | None = None
) -> str:
    body = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
    if opened_on is not None:
        body["opened_on"] = opened_on
    return created_id(client.post(ACCOUNTS, json=body, headers=headers))


def coin(client: TestClient, headers: dict[str, str], name: str = "Coin C") -> str:
    body = {"class": "crypto", "name": name}
    return created_id(client.post(ASSETS, json=body, headers=headers))


def cash(
    client: TestClient,
    headers: dict[str, str],
    account_id: str,
    asset_id: str,
    quantity: str,
    booked_on: str,
) -> None:
    kind = "cash_out" if quantity.startswith("-") else "cash_in"
    body = {
        "type": kind,
        "account_id": account_id,
        "asset_id": asset_id,
        "quantity": quantity.lstrip("-"),
        "booked_on": booked_on,
    }
    created_id(client.post(OPERATIONS, json=body, headers=headers))


PARTS = (
    "available",
    "blocked",
    "contractually_restricted",
    "pension_restricted",
    "in_transit",
)


def breakdown(**parts: str) -> dict[str, Decimal]:
    """An availability breakdown, with the parts not named at zero."""
    return {part: Decimal(parts.get(part, "0")) for part in PARTS}


def position(
    account_id: str,
    asset_id: str,
    quantity: str,
    history_status: str = "anchored",
    availability: dict[str, Decimal] | None = None,
) -> Json:
    """A position at an account, by default with every unit available."""
    return {
        "holder": {"kind": "account", "account_id": account_id},
        "asset_id": asset_id,
        "quantity": f"{Decimal(quantity):.18f}",
        "availability": availability or breakdown(available=quantity),
        "history_status": history_status,
        "observation": None,
    }


def positions(client: TestClient, headers: dict[str, str], **query: str) -> Json:
    """The positions, with each part of their availability read as a decimal."""
    response = client.get(POSITIONS, params=query, headers=headers)
    assert response.status_code == 200, response.text
    body: Json = response.json()
    for entry in body["positions"]:
        if entry["availability"] is not None:
            entry["availability"] = breakdown(**entry["availability"])
    return body


def test_a_position_counts_the_legs_up_to_the_end_of_as_of(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")
    cash(client, alice, account, asset, "-3", "2026-11-03")

    assert positions(client, alice, as_of="2026-11-02") == {
        "as_of": "2026-11-02",
        "positions": [position(account, asset, "10")],
    }
    assert positions(client, alice, as_of="2026-11-03")["positions"] == [
        position(account, asset, "7")
    ]


def test_a_balance_larger_than_one_stored_value_is_reported(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice), coin(client, alice)
    largest = "99999999999999999999"
    for _ in range(2):
        cash(client, alice, account, asset, largest, "2026-11-02")

    [held] = positions(client, alice, as_of="2026-11-02")["positions"]

    assert Decimal(held["quantity"]) == 2 * Decimal(largest)


def test_without_an_opening_date_a_position_is_unanchored(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "10", "unanchored")
    ]


@pytest.mark.parametrize(
    ("opened_on", "history_status"),
    [("0001-01-01", "anchored"), (None, "unanchored")],
    ids=["opened-that-day", "no-opening-day"],
)
def test_legs_on_the_calendars_first_day_are_posted_and_counted(
    client: TestClient,
    alice: dict[str, str],
    opened_on: str | None,
    history_status: str,
) -> None:
    account, asset = wallet(client, alice, opened_on), coin(client, alice)
    cash(client, alice, account, asset, "10", "0001-01-01")
    cash(client, alice, account, asset, "-4", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "6", history_status)
    ]


def test_nothing_is_held_before_the_account_opens(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A leg can't be dated before its account opens, so no position is either."""
    account, asset = wallet(client, alice, "2026-11-05"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-05")

    assert positions(client, alice, as_of="2026-11-04")["positions"] == []
    assert positions(client, alice, as_of="2026-11-05")["positions"] == [
        position(account, asset, "10")
    ]


def test_a_snapshot_mode_account_is_not_valued_from_its_legs(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Its balance comes from its observations (docs/accounting.md#snapshot-mode)."""
    pension = {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}
    saved = created_id(client.post(ACCOUNTS, json=pension, headers=alice))
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    for holder in (saved, account):
        cash(client, alice, holder, asset, "10", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "10")
    ]


def snapshot(
    client: TestClient,
    headers: dict[str, str],
    account_id: str,
    asset_id: str,
    observed_on: str,
    quantity: str,
    purpose: str = "opening",
    **fields: str,
) -> Json:
    body = {
        "account_id": account_id,
        "asset_id": asset_id,
        "observed_on": observed_on,
        "quantity": quantity,
        "purpose": purpose,
        "source": "Statement 7",
        **fields,
    }
    response = client.post(SNAPSHOTS, json=body, headers=headers)
    assert response.status_code == 201, response.text
    recorded: Json = response.json()
    return recorded


def unknown(account_id: str, asset_id: str) -> Json:
    """A position before its account's history starts."""
    return {
        **position(account_id, asset_id, "0", "before_first_anchor"),
        "quantity": None,
        "availability": None,
    }


def test_a_position_is_anchored_on_its_active_opening(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The legs on or before the opening's day are in it already."""
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "3", "2026-11-01")
    snapshot(client, alice, account, asset, "2026-11-02", "10")
    cash(client, alice, account, asset, "5", "2026-11-03")

    assert positions(client, alice, as_of="2026-11-03")["positions"] == [
        position(account, asset, "15")
    ]
    assert positions(client, alice, as_of="2026-11-01")["positions"] == [
        unknown(account, asset)
    ]


def test_an_opening_with_no_legs_is_held_from_its_day(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice), coin(client, alice)
    snapshot(client, alice, account, asset, "2026-11-02", "7")

    assert positions(client, alice, as_of="2026-11-01")["positions"] == []
    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "7")
    ]


def test_a_statement_shows_the_holding_at_the_ledgers_balance(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A statement is a checkpoint against the ledger, never its anchor: it shows
    the holding exists, and the ledger says how much it holds."""
    account, asset = wallet(client, alice), coin(client, alice)
    snapshot(client, alice, account, asset, "2026-11-02", "7", "statement")

    assert positions(client, alice, as_of="2026-11-01")["positions"] == []
    # No leg is summed, so the zero has no stored precision.
    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        {**position(account, asset, "0", "unanchored"), "quantity": "0"}
    ]


def test_a_statement_before_the_opening_shows_the_history_is_unknown(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The September statement shows the holding then, but its balance comes from
    the October opening on."""
    account, asset = wallet(client, alice), coin(client, alice)
    snapshot(client, alice, account, asset, "2026-09-30", "7", "statement")
    snapshot(client, alice, account, asset, "2026-10-31", "10")

    assert positions(client, alice, as_of="2026-09-30")["positions"] == [
        unknown(account, asset)
    ]


def test_a_snapshot_mode_position_is_its_latest_observation(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Its legs never change it, and it is unknown before its first observation."""
    paper = {"kind": "wallet", "label": "Paper wallet", "tracking_mode": "snapshot"}
    account = created_id(client.post(ACCOUNTS, json=paper, headers=alice))
    asset = coin(client, alice)
    cash(client, alice, account, asset, "100", "2026-11-02")
    observed = snapshot(
        client,
        alice,
        account,
        asset,
        "2026-11-03",
        "40",
        "statement",
        document_date="2026-11-04",
    )

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        unknown(account, asset)
    ]
    assert positions(client, alice, as_of="2026-11-05")["positions"] == [
        {
            **position(account, asset, "40"),
            "observation": {
                "id": observed["id"],
                "observed_on": "2026-11-03",
                "document_date": "2026-11-04",
                "source": "Statement 7",
            },
        }
    ]


@pytest.mark.parametrize(
    ("kind", "availability"),
    [
        ("wallet", breakdown(available="50", blocked="40", in_transit="10")),
        ("pension", breakdown(pension_restricted="50", blocked="40", in_transit="10")),
    ],
    ids=["wallet", "pension"],
)
def test_a_snapshot_mode_position_reports_the_breakdown_its_observation_states(
    client: TestClient,
    alice: dict[str, str],
    kind: str,
    availability: dict[str, Decimal],
) -> None:
    """The units the statement reports blocked or in transit stay so. The rest is
    available, unless the account's kind restricts it."""
    account = created_id(
        client.post(
            ACCOUNTS,
            json={"kind": kind, "label": "Saved", "tracking_mode": "snapshot"},
            headers=alice,
        )
    )
    asset = coin(client, alice)
    snapshot(
        client,
        alice,
        account,
        asset,
        "2026-11-03",
        "100",
        "statement",
        blocked="40",
        in_transit="10",
    )

    [position] = positions(client, alice, as_of="2026-11-03")["positions"]

    assert position["availability"] == availability


def test_a_snapshot_mode_position_keeps_the_restricted_part_its_observation_states(
    client: TestClient, alice: dict[str, str]
) -> None:
    paper = {"kind": "wallet", "label": "Staked", "tracking_mode": "snapshot"}
    account = created_id(client.post(ACCOUNTS, json=paper, headers=alice))
    asset = coin(client, alice)
    snapshot(
        client,
        alice,
        account,
        asset,
        "2026-11-03",
        "100",
        "statement",
        available="60",
        restricted="40",
        blocked="0",
        in_transit="0",
    )

    [position] = positions(client, alice, as_of="2026-11-03")["positions"]

    assert position["availability"] == breakdown(
        available="60", contractually_restricted="40"
    )


def test_a_snapshot_mode_holding_is_not_listed_before_its_account_opens(
    client: TestClient, alice: dict[str, str]
) -> None:
    paper = {
        "kind": "wallet",
        "label": "Paper wallet",
        "tracking_mode": "snapshot",
        "opened_on": "2026-11-02",
    }
    account = created_id(client.post(ACCOUNTS, json=paper, headers=alice))
    asset = coin(client, alice)
    snapshot(client, alice, account, asset, "2026-11-03", "40", "statement")

    assert positions(client, alice, as_of="2026-11-01")["positions"] == []
    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        unknown(account, asset)
    ]


def test_a_balance_at_the_start_of_the_opening_day_is_shown_on_its_own_day(
    client: TestClient, alice: dict[str, str]
) -> None:
    """It is dated the day before the account opens, the end of which is its
    starting point."""
    paper = {
        "kind": "wallet",
        "label": "Paper wallet",
        "tracking_mode": "snapshot",
        "opened_on": "2026-11-02",
    }
    account = created_id(client.post(ACCOUNTS, json=paper, headers=alice))
    asset = coin(client, alice)
    observed = snapshot(client, alice, account, asset, "2026-11-01", "0", "statement")

    assert positions(client, alice, as_of="2026-10-31")["positions"] == []
    [position] = positions(client, alice, as_of="2026-11-01")["positions"]
    assert position["observation"]["id"] == observed["id"]


def test_positions_filter_by_account_and_asset(
    client: TestClient, alice: dict[str, str]
) -> None:
    first, second = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    coin_c, coin_d = coin(client, alice), coin(client, alice, "Coin D")
    for account in (first, second):
        for asset in (coin_c, coin_d):
            cash(client, alice, account, asset, "1", "2026-11-02")

    by_account = positions(client, alice, as_of="2026-11-02", account_id=second)
    by_asset = positions(client, alice, as_of="2026-11-02", asset_id=coin_d)

    assert by_account["positions"] == [
        position(second, coin_c, "1"),
        position(second, coin_d, "1"),
    ]
    assert by_asset["positions"] == [
        position(first, coin_d, "1"),
        position(second, coin_d, "1"),
    ]


def test_as_of_is_required(client: TestClient, alice: dict[str, str]) -> None:
    response = client.get(POSITIONS, headers=alice)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "as_of", "reason": "missing"}
    ]


def test_another_owners_positions_are_never_shown(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")

    assert positions(client, boris, as_of="2026-11-02")["positions"] == []
    assert positions(client, boris, as_of="2026-11-02", account_id=account) == {
        "as_of": "2026-11-02",
        "positions": [],
    }


def restriction(
    client: TestClient,
    headers: dict[str, str],
    kind: str,
    account_id: str,
    asset_id: str,
    quantity: str,
    on: str,
) -> None:
    body = {
        "type": kind,
        "account_id": account_id,
        "asset_id": asset_id,
        "quantity": quantity,
        "on": on,
        "evidence": "Statement: units pledged",
    }
    created_id(client.post(OPERATIONS, json=body, headers=headers))


def test_restricted_units_are_blocked_until_released(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")
    restriction(client, alice, "restrict", account, asset, "4", "2026-11-03")
    restriction(client, alice, "release", account, asset, "1", "2026-11-04")

    held = {
        as_of: positions(client, alice, as_of=as_of)["positions"]
        for as_of in ("2026-11-02", "2026-11-03", "2026-11-04")
    }

    assert held == {
        "2026-11-02": [position(account, asset, "10")],
        "2026-11-03": [
            position(
                account,
                asset,
                "10",
                availability=breakdown(available="6", blocked="4"),
            )
        ],
        "2026-11-04": [
            position(
                account,
                asset,
                "10",
                availability=breakdown(available="7", blocked="3"),
            )
        ],
    }


def test_every_unit_at_a_pension_account_is_pension_restricted(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Blocked units are counted once, as blocked."""
    body = {
        "kind": "pension",
        "label": "Pension",
        "tracking_mode": "ledger",
        "opened_on": "2026-11-01",
    }
    pension = created_id(client.post(ACCOUNTS, json=body, headers=alice))
    asset = coin(client, alice)
    cash(client, alice, pension, asset, "100", "2026-11-02")
    restriction(client, alice, "restrict", pension, asset, "10", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(
            pension,
            asset,
            "100",
            availability=breakdown(blocked="10", pension_restricted="90"),
        )
    ]


def term_deposit(
    client: TestClient, headers: dict[str, str], early_withdrawal: str
) -> str:
    """A deposit of GEL opened on 2 October 2026 that matures on 2 December 2026."""
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    institution = created_id(client.post(INSTITUTIONS, json=bank, headers=headers))
    body = {
        "kind": "term_deposit",
        "label": "Deposit 41",
        "tracking_mode": "ledger",
        "institution_id": institution,
        "currencies": ["GEL"],
        "opened_on": "2026-10-02",
    }
    deposit = created_id(client.post(ACCOUNTS, json=body, headers=headers))
    terms = {
        "effective_on": "2026-10-02",
        "maturity_on": "2026-12-02",
        "rate": "4",
        "rate_unit": "percent_per_year",
        "early_withdrawal": early_withdrawal,
    }
    changed = client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=headers
    )
    assert changed.status_code == 200, changed.text
    return deposit


def lari(client: TestClient, headers: dict[str, str]) -> str:
    found = client.get(ASSETS, params={"identifier": "GEL"}, headers=headers)
    id_: str = found.json()[0]["id"]
    return id_


@pytest.mark.parametrize(
    ("early_withdrawal", "before_maturity"),
    [
        ("not_allowed", breakdown(contractually_restricted="2000")),
        ("with_penalty", breakdown(available="2000")),
    ],
    ids=["not-allowed", "with-penalty"],
)
def test_a_deposit_that_cannot_be_withdrawn_early_is_restricted_until_it_matures(
    client: TestClient,
    alice: dict[str, str],
    early_withdrawal: str,
    before_maturity: dict[str, Decimal],
) -> None:
    deposit = term_deposit(client, alice, early_withdrawal)
    gel = lari(client, alice)
    cash(client, alice, deposit, gel, "2000", "2026-10-02")

    assert positions(client, alice, as_of="2026-12-01")["positions"] == [
        position(deposit, gel, "2000", availability=before_maturity)
    ]
    assert positions(client, alice, as_of="2026-12-02")["positions"] == [
        position(deposit, gel, "2000")
    ]


def test_terms_that_restrict_a_snapshot_mode_deposit_after_its_statement_apply(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The statement of 1 October says all 2000 are available. The terms in effect
    from 2 October rule out withdrawal until the deposit matures on 2 December."""
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    institution = created_id(client.post(INSTITUTIONS, json=bank, headers=alice))
    account = {
        "kind": "term_deposit",
        "label": "Deposit 42",
        "tracking_mode": "snapshot",
        "institution_id": institution,
        "currencies": ["GEL"],
    }
    deposit = created_id(client.post(ACCOUNTS, json=account, headers=alice))
    terms = {
        "effective_on": "2026-10-02",
        "maturity_on": "2026-12-02",
        "rate": "4",
        "rate_unit": "percent_per_year",
        "early_withdrawal": "not_allowed",
    }
    changed = client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=alice
    )
    assert changed.status_code == 200, changed.text
    gel = lari(client, alice)
    snapshot(
        client, alice, deposit, gel, "2026-10-01", "2000", "statement", available="2000"
    )

    [restricted] = positions(client, alice, as_of="2026-11-01")["positions"]
    [matured] = positions(client, alice, as_of="2026-12-02")["positions"]

    assert restricted["availability"] == breakdown(contractually_restricted="2000")
    assert matured["availability"] == breakdown(available="2000")


def send(
    client: TestClient,
    headers: dict[str, str],
    from_account_id: str,
    to_account_id: str,
    asset_id: str,
    sent_on: str,
    received_on: str | None = None,
) -> str:
    """4 units sent, and received on ``received_on`` if it is known."""
    body = {
        "type": "transfer",
        "from_account_id": from_account_id,
        "to_account_id": to_account_id,
        "asset_id": asset_id,
        "quantity": "4",
        "sent_on": sent_on,
    }
    if received_on is not None:
        body["received_on"] = received_on
    return created_id(client.post(OPERATIONS, json=body, headers=headers))


def in_transit(
    transfer_id: str,
    from_account_id: str,
    to_account_id: str,
    sent_on: str,
    asset_id: str,
) -> Json:
    return {
        "holder": {
            "kind": "transit",
            "operation_id": transfer_id,
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "sent_on": sent_on,
        },
        "asset_id": asset_id,
        "quantity": f"{Decimal(4):.18f}",
        "availability": breakdown(in_transit="4"),
        "history_status": "anchored",
        "observation": None,
    }


def test_units_in_transit_are_listed_under_their_transfer_until_received(
    client: TestClient, alice: dict[str, str]
) -> None:
    sender, receiver = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    asset = coin(client, alice)
    cash(client, alice, sender, asset, "10", "2026-11-02")
    transfer = send(client, alice, sender, receiver, asset, "2026-11-03", "2026-11-05")

    assert positions(client, alice, as_of="2026-11-04")["positions"] == [
        position(sender, asset, "6"),
        in_transit(transfer, sender, receiver, "2026-11-03", asset),
    ]
    assert positions(client, alice, as_of="2026-11-05")["positions"] == [
        position(sender, asset, "6"),
        position(receiver, asset, "4"),
    ]


def test_units_a_snapshot_mode_account_sends_are_counted_once(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Its statement counts the 4 in transit. Its transfer is a record of them,
    not a second holding."""
    paper = {"kind": "wallet", "label": "Paper wallet", "tracking_mode": "snapshot"}
    sender = created_id(client.post(ACCOUNTS, json=paper, headers=alice))
    receiver, asset = wallet(client, alice), coin(client, alice)
    snapshot(
        client, alice, sender, asset, "2026-11-03", "10", "statement", in_transit="4"
    )
    send(client, alice, sender, receiver, asset, "2026-11-03")

    [held] = positions(client, alice, as_of="2026-11-04")["positions"]

    assert held["holder"] == {"kind": "account", "account_id": sender}
    assert held["availability"] == breakdown(available="6", in_transit="4")


def paper_wallet(client: TestClient, headers: dict[str, str]) -> str:
    paper = {"kind": "wallet", "label": "Paper wallet", "tracking_mode": "snapshot"}
    return created_id(client.post(ACCOUNTS, json=paper, headers=headers))


def test_units_sent_after_a_snapshot_mode_observation_are_in_it(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The statement of 2 November was taken before the 4 left: its 10 count them."""
    sender = paper_wallet(client, alice)
    receiver, asset = wallet(client, alice), coin(client, alice)
    snapshot(client, alice, sender, asset, "2026-11-02", "10", "statement")
    send(client, alice, sender, receiver, asset, "2026-11-03")

    held = positions(client, alice, as_of="2026-11-04")["positions"]

    assert [entry["holder"]["kind"] for entry in held] == ["account"]


def test_units_in_transit_an_observation_leaves_out_stay_in_transit(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The statement of 4 November counts the 6 left and nothing in transit, so the
    4 sent the day before are counted under their transfer."""
    sender = paper_wallet(client, alice)
    receiver, asset = wallet(client, alice), coin(client, alice)
    transfer = send(client, alice, sender, receiver, asset, "2026-11-03")
    snapshot(
        client, alice, sender, asset, "2026-11-04", "6", "statement", in_transit="0"
    )

    held = positions(client, alice, as_of="2026-11-05")["positions"]

    assert [
        (entry["holder"].get("operation_id"), Decimal(entry["quantity"]))
        for entry in held
    ] == [(None, Decimal(6)), (transfer, Decimal(4))]


def test_a_transfer_with_no_receipt_stays_in_transit(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    sender, receiver = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    asset = coin(client, alice)
    cash(client, alice, sender, asset, "10", "2026-11-02")
    transfer = send(client, alice, sender, receiver, asset, "2026-11-03")

    assert positions(client, alice, as_of="2027-11-03")["positions"] == [
        position(sender, asset, "6"),
        in_transit(transfer, sender, receiver, "2026-11-03", asset),
    ]
    assert positions(client, boris, as_of="2027-11-03")["positions"] == []


def test_a_transit_holders_place_is_its_transfers_id(
    client: TestClient, alice: dict[str, str]
) -> None:
    """IDs grow with time, so an account opened after the transfer follows it."""
    sender, receiver = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    asset = coin(client, alice)
    cash(client, alice, sender, asset, "10", "2026-11-02")
    transfer = send(client, alice, sender, receiver, asset, "2026-11-03")
    later = wallet(client, alice, "2026-11-01")
    cash(client, alice, later, asset, "1", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-03")["positions"] == [
        position(sender, asset, "6"),
        in_transit(transfer, sender, receiver, "2026-11-03", asset),
        position(later, asset, "1"),
    ]


def test_an_account_filter_leaves_transit_holders_out_and_an_asset_keeps_them(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A transit holder is no account's (docs/api.md#ledger-and-portfolio)."""
    sender, receiver = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    coin_c, coin_d = coin(client, alice), coin(client, alice, "Coin D")
    for asset in (coin_c, coin_d):
        cash(client, alice, sender, asset, "10", "2026-11-02")
    transfer = send(client, alice, sender, receiver, coin_c, "2026-11-03")

    by_sender = positions(client, alice, as_of="2026-11-03", account_id=sender)
    by_receiver = positions(client, alice, as_of="2026-11-03", account_id=receiver)
    by_coin_c = positions(client, alice, as_of="2026-11-03", asset_id=coin_c)
    by_coin_d = positions(client, alice, as_of="2026-11-03", asset_id=coin_d)

    assert by_sender["positions"] == [
        position(sender, coin_c, "6"),
        position(sender, coin_d, "10"),
    ]
    assert by_receiver["positions"] == []
    assert by_coin_c["positions"] == [
        position(sender, coin_c, "6"),
        in_transit(transfer, sender, receiver, "2026-11-03", coin_c),
    ]
    assert by_coin_d["positions"] == [position(sender, coin_d, "10")]


async def test_the_legs_at_accounts_and_in_transit_are_read_in_one_statement(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """One statement sees one snapshot. A transfer committed between two reads would
    count its units twice: still at its sender, and already in transit."""
    owner = await make_user("alice")
    query = schemas.PositionQuery(as_of=date(2026, 11, 3))
    reads: list[str] = []

    def record(*args: object) -> None:
        statement = args[2]
        if isinstance(statement, str) and "movements" in statement:
            reads.append(statement)

    event.listen(api_engine.sync_engine, "before_cursor_execute", record)
    try:
        await service.positions(api_uow, owner, query)
    finally:
        event.remove(api_engine.sync_engine, "before_cursor_execute", record)

    assert len(reads) == 1
