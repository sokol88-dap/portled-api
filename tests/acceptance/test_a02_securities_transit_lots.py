"""A02 (spec §8): Broker B → Broker C → Broker D, with transit, lot lineage and a
restriction (docs/accounting.md#a02--broker-b--broker-c--broker-d).

Broker B gets its roubles from a ``cash_in`` on its opening day, because openings
are recorded from step 2.8 on.
"""

from dataclasses import dataclass
from datetime import date, timedelta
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
LOTS = "/api/v1/lots"
OPENED_ON = "2024-06-01"
BOUGHT_ON = "2024-06-03"
RESTRICTED_ON = "2024-06-14"
PARTS = (
    "available",
    "blocked",
    "contractually_restricted",
    "pension_restricted",
    "in_transit",
)

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@dataclass(frozen=True, slots=True)
class Brokers:
    broker_b: str
    broker_c: str
    broker_d: str
    share: str
    buy: Json
    t1: Json
    t2: Json
    restriction: Json

    @property
    def lot(self) -> str:
        """L1, the lot the buy opened."""
        lot_id: str = self.buy["movements"][0]["lots"][0]["lot_id"]
        return lot_id


@pytest.fixture
def brokers(client: TestClient, alice: dict[str, str]) -> Brokers:
    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=alice))

    def brokerage(name: str) -> str:
        broker = {"name": name, "type": "broker", "country": "RU"}
        account = {
            "kind": "brokerage",
            "label": name,
            "tracking_mode": "ledger",
            "institution_id": post(INSTITUTIONS, broker)["id"],
            "opened_on": OPENED_ON,
        }
        id_: str = post(ACCOUNTS, account)["id"]
        return id_

    broker_b, broker_c, broker_d = (
        brokerage("Broker B"),
        brokerage("Broker C"),
        brokerage("Broker D"),
    )
    share: str = post(ASSETS, {"class": "security", "name": "Share X"})["id"]
    roubles = {
        "type": "cash_in",
        "account_id": broker_b,
        "currency": "RUB",
        "quantity": "1000",
        "booked_on": OPENED_ON,
    }
    post(OPERATIONS, roubles)
    buy = post(
        OPERATIONS,
        {
            "type": "buy",
            "custody_account_id": broker_b,
            "asset_id": share,
            "units": "10",
            "cash_account_id": broker_b,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": BOUGHT_ON,
        },
    )
    t1 = post(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": broker_b,
            "to_account_id": broker_c,
            "asset_id": share,
            "quantity": "10",
            "sent_on": "2024-06-05",
            "received_on": "2024-06-10",
        },
    )
    lot_1 = buy["movements"][0]["lots"][0]["lot_id"]
    t2 = post(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": broker_c,
            "to_account_id": broker_d,
            "asset_id": share,
            "quantity": "4",
            "sent_on": "2024-06-11",
            "received_on": "2024-06-13",
            "lots": [{"lot_id": lot_1, "quantity": "4"}],
        },
    )
    restriction = post(
        OPERATIONS,
        {
            "type": "restrict",
            "account_id": broker_c,
            "asset_id": share,
            "quantity": "2",
            "on": RESTRICTED_ON,
            "evidence": "Broker C statement of 14 June: 2 shares pledged",
        },
    )
    return Brokers(broker_b, broker_c, broker_d, share, buy, t1, t2, restriction)


def get(client: TestClient, alice: dict[str, str], path: str, **query: str) -> Json:
    response = client.get(path, params=query, headers=alice)
    assert response.status_code == 200, response.text
    body: Json = response.json()
    return body


def portions(
    client: TestClient, alice: dict[str, str], brokers: Brokers, as_of: str
) -> list[Json]:
    found: list[Json] = get(client, alice, LOTS, as_of=as_of, asset_id=brokers.share)[
        "items"
    ]
    return found


def positions(
    client: TestClient, alice: dict[str, str], brokers: Brokers, as_of: str
) -> list[Json]:
    found: list[Json] = get(
        client, alice, POSITIONS, as_of=as_of, asset_id=brokers.share
    )["positions"]
    return found


def at_accounts(found: list[Json]) -> dict[str, Decimal]:
    return {
        position["holder"]["account_id"]: Decimal(position["quantity"])
        for position in found
        if position["holder"]["kind"] == "account"
    }


def breakdown(position: Json) -> dict[str, Decimal]:
    """The position's availability, with the parts not named at zero."""
    availability: dict[str, str] = position["availability"]
    return {part: Decimal(availability[part]) for part in PARTS}


def parts(**named: int) -> dict[str, Decimal]:
    return {part: Decimal(named.get(part, 0)) for part in PARTS}


def test_at_the_end_of_12_june_broker_c_holds_6_and_broker_d_none(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    held = at_accounts(positions(client, alice, brokers, "2024-06-12"))

    assert held == {brokers.broker_b: Decimal(0), brokers.broker_c: Decimal(6)}
    assert brokers.broker_d not in held


def test_at_the_end_of_12_june_t2_holds_4_in_transit_from_broker_c_to_broker_d(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    [transit] = [
        position
        for position in positions(client, alice, brokers, "2024-06-12")
        if position["holder"]["kind"] == "transit"
    ]

    assert transit["holder"] == {
        "kind": "transit",
        "operation_id": brokers.t2["id"],
        "from_account_id": brokers.broker_c,
        "to_account_id": brokers.broker_d,
        "sent_on": "2024-06-11",
    }
    assert Decimal(transit["quantity"]) == Decimal(4)
    assert breakdown(transit) == parts(in_transit=4)


def test_the_total_is_10_on_every_date(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    """Units in transit are counted once, under their transfer's transit holder."""
    first, last = date.fromisoformat(BOUGHT_ON), date.fromisoformat(RESTRICTED_ON)
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]

    totals = {
        day: sum(
            (
                Decimal(position["quantity"])
                for position in positions(client, alice, brokers, day.isoformat())
            ),
            Decimal(0),
        )
        for day in days
    }

    assert totals == dict.fromkeys(days, Decimal(10))


def test_on_14_june_2_of_the_6_shares_at_broker_c_are_blocked(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    found = positions(client, alice, brokers, RESTRICTED_ON)

    assert {
        position["holder"]["account_id"]: (
            Decimal(position["quantity"]),
            breakdown(position),
            position["history_status"],
        )
        for position in found
    } == {
        brokers.broker_b: (Decimal(0), parts(), "anchored"),
        brokers.broker_c: (Decimal(6), parts(available=4, blocked=2), "anchored"),
        brokers.broker_d: (Decimal(4), parts(available=4), "anchored"),
    }


def test_the_restriction_keeps_the_units_and_their_lot_at_broker_c(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    restricted = get(client, alice, f"{OPERATIONS}/{brokers.restriction['id']}")
    before = portions(client, alice, brokers, "2024-06-13")

    assert [
        (leg["role"], leg["bucket"], Decimal(leg["quantity"]), leg["lots"])
        for leg in restricted["movements"]
    ] == [
        ("restrict", "available", Decimal(-2), []),
        ("restrict", "blocked", Decimal(2), []),
    ]
    assert portions(client, alice, brokers, RESTRICTED_ON) == before


def test_at_the_end_of_12_june_4_units_are_in_transit_and_counted_once(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    found = portions(client, alice, brokers, "2024-06-12")

    held = [
        (entry["holder"], entry["lot"]["id"], Decimal(entry["quantity"]))
        for entry in found
    ]
    assert held == [
        ({"kind": "account", "account_id": brokers.broker_c}, brokers.lot, Decimal(6)),
        (
            {"kind": "transit", "operation_id": brokers.t2["id"]},
            brokers.lot,
            Decimal(4),
        ),
    ]
    assert sum(quantity for _, _, quantity in held) == Decimal(10)


def test_the_4_shares_at_broker_d_carry_400_rub_of_the_original_purchase(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    found = portions(client, alice, brokers, "2024-06-14")

    held = {
        entry["holder"]["account_id"]: (
            Decimal(entry["quantity"]),
            Decimal(entry["attributable_cost"]),
            entry["lot"]["cost_currency"],
        )
        for entry in found
    }
    assert held == {
        brokers.broker_c: (Decimal(6), Decimal(600), "RUB"),
        brokers.broker_d: (Decimal(4), Decimal(400), "RUB"),
    }
    assert {
        (lot["id"], lot["origin_operation_id"], lot["acquired_on"])
        for lot in (entry["lot"] for entry in found)
    } == {(brokers.lot, brokers.buy["id"], BOUGHT_ON)}


def test_the_lot_costs_the_trade_amount_with_no_fee(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    [lot, *_] = (
        entry["lot"] for entry in portions(client, alice, brokers, "2024-06-14")
    )

    assert (
        Decimal(lot["original_quantity"]),
        Decimal(lot["cost_amount"]),
        Decimal(lot["fee_amount"]),
        lot["cost_status"],
    ) == (Decimal(10), Decimal(1000), Decimal(0), "known")


def test_l1_moves_to_broker_c_as_the_only_candidate(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    moved = get(client, alice, f"{OPERATIONS}/{brokers.t1['id']}")

    def single_candidate(quantity: int) -> list[Json]:
        stored = f"{Decimal(quantity):.18f}"
        return [
            {"lot_id": brokers.lot, "quantity": stored, "basis": "single_candidate"}
        ]

    assert [
        (leg["role"], leg["lots"], leg["lot_status"]) for leg in moved["movements"]
    ] == [
        ("transfer_out", single_candidate(-10), None),
        ("transit_in", single_candidate(10), None),
        ("transit_out", single_candidate(-10), None),
        ("transfer_in", single_candidate(10), None),
    ]


def test_l1_lists_its_purchase_and_both_transfers(
    client: TestClient, alice: dict[str, str], brokers: Brokers
) -> None:
    listed = get(client, alice, OPERATIONS, lot_id=brokers.lot)

    assert [operation["id"] for operation in listed["items"]] == [
        brokers.buy["id"],
        brokers.t1["id"],
        brokers.t2["id"],
    ]
