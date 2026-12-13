"""Lot portions by holder, and the units no lot accounts for (docs/api.md#ledger-and-portfolio)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from src.common.ids import new_id
from src.db.uow import UnitOfWork
from src.ledger import repository

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
LOTS = "/api/v1/lots"
SNAPSHOTS = "/api/v1/balance-snapshots"
DAY = "2024-06-03"
LATER = "2024-06-30"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class Holdings:
    client: TestClient
    headers: dict[str, str]
    broker_b: str
    broker_c: str
    share: str

    def post(self, body: Json) -> Json:
        return created(self.client.post(OPERATIONS, json=body, headers=self.headers))

    def buy(self) -> str:
        """Buys 10 shares at Broker B, and returns the lot it opens."""
        bought = self.post(
            {
                "type": "buy",
                "custody_account_id": self.broker_b,
                "asset_id": self.share,
                "units": "10",
                "cash_account_id": self.broker_b,
                "trade_amount": "1000",
                "trade_currency": "RUB",
                "trade_on": DAY,
            }
        )
        lot_id: str = bought["movements"][0]["lots"][0]["lot_id"]
        return lot_id

    def receive(self, quantity: str) -> None:
        """Units with no lot: their acquisition isn't recorded."""
        self.post(
            {
                "type": "cash_in",
                "account_id": self.broker_b,
                "asset_id": self.share,
                "quantity": quantity,
                "booked_on": DAY,
            }
        )

    def record_opening(
        self, quantity: str, observed_on: str = "2024-06-02"
    ) -> httpx2.Response:
        """An opening of shares at Broker B, by default the day before the purchase."""
        body = {
            "account_id": self.broker_b,
            "asset_id": self.share,
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": "opening",
            "source": "Broker B statement",
        }
        return self.client.post(SNAPSHOTS, json=body, headers=self.headers)

    def open_with(self, quantity: str, observed_on: str = "2024-06-02") -> None:
        created(self.record_opening(quantity, observed_on))

    def send(self, quantity: str, received_on: str | None = DAY) -> Json:
        return self.post(
            {
                "type": "transfer",
                "from_account_id": self.broker_b,
                "to_account_id": self.broker_c,
                "asset_id": self.share,
                "quantity": quantity,
                "sent_on": DAY,
                "received_on": received_on,
            }
        )

    def lots(self, **query: str) -> httpx2.Response:
        return self.client.get(
            LOTS,
            params={"as_of": LATER, "asset_id": self.share, **query},
            headers=self.headers,
        )

    def portions(
        self, **query: str
    ) -> list[tuple[Json, str | None, Decimal, str | None]]:
        response = self.lots(**query)
        assert response.status_code == 200, response.text
        return [
            (
                item["holder"],
                None if item["lot"] is None else item["lot"]["id"],
                Decimal(item["quantity"]),
                item["reason"],
            )
            for item in response.json()["items"]
        ]


def open_holdings(client: TestClient, headers: dict[str, str]) -> Holdings:
    def post(path: str, body: Json) -> str:
        id_: str = created(client.post(path, json=body, headers=headers))["id"]
        return id_

    broker = post(INSTITUTIONS, {"name": "Broker B", "type": "broker", "country": "RU"})

    def account(label: str) -> str:
        body = {
            "kind": "brokerage",
            "label": label,
            "tracking_mode": "ledger",
            "institution_id": broker,
            "currencies": ["RUB"],
        }
        return post(ACCOUNTS, body)

    broker_b, broker_c = account("Broker B"), account("Broker C")
    post(
        OPERATIONS,
        {
            "type": "cash_in",
            "account_id": broker_b,
            "currency": "RUB",
            "quantity": "10000",
            "booked_on": "2024-06-01",
        },
    )
    share = post(ASSETS, {"class": "security", "name": "Share X"})
    return Holdings(client, headers, broker_b, broker_c, share)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Holdings:
    return open_holdings(client, identity_provider.bearer("alice"))


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Holdings:
    return open_holdings(client, identity_provider.bearer("boris"))


def at(account_id: str) -> Json:
    return {"kind": "account", "account_id": account_id}


def test_a_portion_reports_its_lot_and_attributable_cost(alice: Holdings) -> None:
    lot = alice.buy()
    alice.send("4")

    found = alice.lots().json()["items"]

    assert [
        (item["holder"], item["lot"]["id"], item["quantity"], item["attributable_cost"])
        for item in found
    ] == [
        (at(alice.broker_b), lot, f"{Decimal(6):.18f}", "600.000000000000000000"),
        (at(alice.broker_c), lot, f"{Decimal(4):.18f}", "400.000000000000000000"),
    ]
    assert {item["reason"] for item in found} == {None}


def test_units_from_no_lot_are_listed_with_no_lot_as_their_reason(
    alice: Holdings,
) -> None:
    lot = alice.buy()
    alice.receive("5")

    found = alice.lots().json()["items"]

    assert [
        (item["lot"] and item["lot"]["id"], item["quantity"], item["reason"])
        for item in found
    ] == [
        (lot, f"{Decimal(10):.18f}", None),
        (None, f"{Decimal(5):.18f}", "no_lot"),
    ]
    assert found[1]["attributable_cost"] is None


def test_unresolved_units_are_listed_where_they_went_and_owed_where_they_left(
    alice: Holdings,
) -> None:
    first, second = alice.buy(), alice.buy()
    alice.send("4")

    assert alice.portions() == [
        (at(alice.broker_b), first, Decimal(10), None),
        (at(alice.broker_b), second, Decimal(10), None),
        (at(alice.broker_b), None, Decimal(-4), "unresolved_attribution"),
        (at(alice.broker_c), None, Decimal(4), "unresolved_attribution"),
    ]


def test_units_an_opening_holds_are_listed_with_no_lot(alice: Holdings) -> None:
    """The opening states what the account held, so its units add up with the
    lots to the account's position."""
    alice.open_with("10")
    lot = alice.buy()

    assert alice.portions() == [
        (at(alice.broker_b), lot, Decimal(10), None),
        (at(alice.broker_b), None, Decimal(10), "no_lot"),
    ]


def test_units_drawn_from_an_opened_holding_have_no_single_candidate(
    alice: Holdings,
) -> None:
    """They may be the opening's units, which no lot accounts for."""
    alice.open_with("10")
    lot = alice.buy()

    sent = alice.send("4")

    assert sent["movements"][0]["lots"] == []
    assert alice.portions() == [
        (at(alice.broker_b), lot, Decimal(10), None),
        (at(alice.broker_b), None, Decimal(10), "no_lot"),
        (at(alice.broker_b), None, Decimal(-4), "unresolved_attribution"),
        (at(alice.broker_c), None, Decimal(4), "unresolved_attribution"),
    ]


def test_a_lot_is_drawn_by_name_after_units_leave_an_opened_holding_unnamed(
    alice: Holdings,
) -> None:
    """10 opened and 10 bought, then 12 sent with no lot named: 8 remain, and the
    lot may still be any of them."""
    alice.open_with("10")
    lot = alice.buy()
    alice.send("12")

    named = alice.client.post(
        OPERATIONS,
        json={
            "type": "transfer",
            "from_account_id": alice.broker_b,
            "to_account_id": alice.broker_c,
            "asset_id": alice.share,
            "quantity": "1",
            "sent_on": "2024-06-04",
            "received_on": "2024-06-04",
            "lots": [{"lot_id": lot, "quantity": "1"}],
        },
        headers=alice.headers,
    )

    assert named.status_code == 201, named.text


def test_units_bought_before_an_opening_are_in_it_once(alice: Holdings) -> None:
    """The opening of 10 the day after the purchase is the same 10 shares."""
    lot = alice.buy()
    alice.open_with("10", "2024-06-04")

    assert alice.portions() == [(at(alice.broker_b), lot, Decimal(10), None)]


def test_a_draw_on_the_openings_day_has_no_single_candidate(alice: Holdings) -> None:
    """The opening holds 10 at the end of the day the 4 left, so 4 came in that
    day with no lot: the 4 that left may have been those."""
    alice.buy()
    alice.open_with("10", "2024-06-04")

    sent = alice.post(
        {
            "type": "transfer",
            "from_account_id": alice.broker_b,
            "to_account_id": alice.broker_c,
            "asset_id": alice.share,
            "quantity": "4",
            "sent_on": "2024-06-04",
            "received_on": "2024-06-04",
        }
    )

    assert sent["movements"][0]["lots"] == []
    assert sent["movements"][0]["lot_status"] == "unresolved"


def unnamed_transfer(alice: Holdings, sent_on: str) -> httpx2.Response:
    """4 shares sent from Broker B with no lot named."""
    body = {
        "type": "transfer",
        "from_account_id": alice.broker_b,
        "to_account_id": alice.broker_c,
        "asset_id": alice.share,
        "quantity": "4",
        "sent_on": sent_on,
        "received_on": sent_on,
    }
    return alice.client.post(OPERATIONS, json=body, headers=alice.headers)


def test_a_draw_backfilled_before_an_unexplained_opening_has_no_single_candidate(
    alice: Holdings,
) -> None:
    """Once the transfer is posted, the opening of 10 on 10 June holds 4 units its
    legs don't say, which may have been there on 4 June."""
    alice.buy()
    alice.open_with("10", "2024-06-10")

    sent = created(unnamed_transfer(alice, "2024-06-04"))

    assert sent["movements"][0]["lots"] == []
    assert sent["movements"][0]["lot_status"] == "unresolved"


def test_an_unexplained_opening_after_a_single_candidate_is_refused(
    alice: Holdings,
) -> None:
    """The opening of 10 on 10 June holds 4 units its legs don't say. They may
    have been there on 4 June, so the lot the transfer was given is no longer the
    only one it could be."""
    alice.buy()
    sent = created(unnamed_transfer(alice, "2024-06-04"))

    refused = alice.record_opening("10", "2024-06-10")

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == "lot_allocation_conflict"
    assert refused.json()["error"]["operation_ids"] == [sent["id"]]


def test_an_opening_that_unsettles_a_single_candidate_is_refused(
    alice: Holdings,
) -> None:
    """The lot was the only one the 4 units could be. An opening before it would
    hold units of no lot that they could be instead."""
    alice.buy()
    sent = alice.send("4")

    refused = alice.record_opening("15")

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == "lot_allocation_conflict"
    assert refused.json()["error"]["operation_ids"] == [sent["id"]]


def test_a_pending_transfer_holds_its_units_in_transit(alice: Holdings) -> None:
    lot = alice.buy()

    pending = alice.send("4", received_on=None)

    assert alice.portions() == [
        (at(alice.broker_b), lot, Decimal(6), None),
        ({"kind": "transit", "operation_id": pending["id"]}, lot, Decimal(4), None),
    ]


def test_an_account_lists_only_its_own_portions(alice: Holdings) -> None:
    lot = alice.buy()
    alice.send("4", received_on=None)

    assert alice.portions(account_id=alice.broker_b) == [
        (at(alice.broker_b), lot, Decimal(6), None)
    ]


def test_nothing_is_held_before_the_purchase(alice: Holdings) -> None:
    alice.buy()

    assert alice.portions(as_of="2024-06-02") == []


def test_pages_follow_the_cursor_to_the_end(alice: Holdings) -> None:
    alice.buy()
    alice.buy()
    alice.send("4")
    every = alice.portions()

    pages: list[list[Json]] = []
    cursor: str | None = None
    while True:
        query = {"limit": "1"} | ({} if cursor is None else {"cursor": cursor})
        page = alice.lots(**query).json()
        pages.append(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert [len(items) for items in pages] == [1] * len(every)
    assert [
        (item["holder"], item["lot"] and item["lot"]["id"])
        for items in pages
        for item in items
    ] == [(holder, lot) for holder, lot, _, _ in every]


def test_cash_has_no_lots(alice: Holdings) -> None:
    rub = alice.client.get(
        ASSETS, params={"identifier": "RUB"}, headers=alice.headers
    ).json()[0]["id"]

    assert alice.portions(asset_id=rub) == []


@pytest.mark.parametrize("missing", ["as_of", "asset_id"])
def test_as_of_and_an_asset_are_required(alice: Holdings, missing: str) -> None:
    query = {"as_of": LATER, "asset_id": alice.share}
    del query[missing]

    refused = alice.client.get(LOTS, params=query, headers=alice.headers)

    assert refused.status_code == 422
    assert refused.json()["error"]["fields"] == [{"path": missing, "reason": "missing"}]


def test_another_owners_lots_are_never_shown(alice: Holdings, boris: Holdings) -> None:
    alice.buy()

    assert boris.portions(asset_id=alice.share) == []
    assert alice.portions(account_id=boris.broker_b) == []


def snapshot_account(holdings: Holdings) -> str:
    """A brokerage account whose balance comes from its observations."""
    institution = created(
        holdings.client.post(
            INSTITUTIONS,
            json={"name": "Broker C", "type": "broker", "country": "RU"},
            headers=holdings.headers,
        )
    )["id"]
    observed: str = created(
        holdings.client.post(
            ACCOUNTS,
            json={
                "kind": "brokerage",
                "label": "Observed",
                "tracking_mode": "snapshot",
                "institution_id": institution,
                "currencies": ["RUB"],
            },
            headers=holdings.headers,
        )
    )["id"]
    return observed


def test_a_snapshot_mode_account_infers_no_units_without_a_lot(
    alice: Holdings,
) -> None:
    """Its balance comes from its observations, never from its legs."""
    observed = snapshot_account(alice)

    alice.post(
        {
            "type": "cash_in",
            "account_id": observed,
            "asset_id": alice.share,
            "quantity": "3",
            "booked_on": DAY,
        }
    )

    assert alice.portions() == []


def bought_at(holdings: Holdings, account_id: str) -> str:
    bought = holdings.post(
        {
            "type": "buy",
            "custody_account_id": account_id,
            "asset_id": holdings.share,
            "units": "10",
            "cash_account_id": account_id,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": DAY,
        }
    )
    lot_id: str = bought["movements"][0]["lots"][0]["lot_id"]
    return lot_id


def sent_from(
    holdings: Holdings, account_id: str, **changes: object
) -> httpx2.Response:
    return holdings.client.post(
        OPERATIONS,
        json={
            "type": "transfer",
            "from_account_id": account_id,
            "to_account_id": holdings.broker_c,
            "asset_id": holdings.share,
            "quantity": "4",
            "sent_on": DAY,
            "received_on": DAY,
            **changes,
        },
        headers=holdings.headers,
    )


def test_a_snapshot_mode_accounts_lots_are_listed_and_drawn_only_by_name(
    alice: Holdings,
) -> None:
    """Its legs never say what it holds, so no lot there is the only candidate."""
    observed = snapshot_account(alice)
    lot = bought_at(alice, observed)

    unnamed = created(sent_from(alice, observed))
    named = created(sent_from(alice, observed, lots=[{"lot_id": lot, "quantity": "4"}]))

    assert {leg["lot_status"] for leg in unnamed["movements"]} == {"unresolved"}
    assert {leg["lot_status"] for leg in named["movements"]} == {None}
    assert alice.portions() == [
        (at(alice.broker_c), lot, Decimal(4), None),
        (at(alice.broker_c), None, Decimal(4), "unresolved_attribution"),
        (at(observed), lot, Decimal(6), None),
        # Owed, or the lot would count the 4 units the receiver lists a second time.
        (at(observed), None, Decimal(-4), "unresolved_attribution"),
    ]


def test_a_snapshot_mode_accounts_lot_cannot_be_overdrawn(alice: Holdings) -> None:
    observed = snapshot_account(alice)
    lot = bought_at(alice, observed)

    refused = sent_from(
        alice, observed, quantity="20", lots=[{"lot_id": lot, "quantity": "20"}]
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_not_available"


async def test_lot_holdings_are_read_in_one_statement(
    api_engine: AsyncEngine, make_user: MakeUser
) -> None:
    """One statement sees one snapshot, so a posting committed in between can't
    pair old totals with new allocations."""
    owner = await make_user("alice")
    statements: list[str] = []

    def count(*args: object) -> None:
        statements.append("statement")

    async with UnitOfWork(api_engine).owner_transaction(owner) as session:
        event.listen(api_engine.sync_engine, "before_cursor_execute", count)
        try:
            await repository.lot_holdings(session, new_id(), through=date(2024, 6, 30))
        finally:
            event.remove(api_engine.sync_engine, "before_cursor_execute", count)

    assert statements == ["statement"]
