"""Buys, sales and the lots their units move in (docs/accounting.md#lots-and-cost-lineage)."""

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
LOTS = "/api/v1/lots"
TRADED_ON = "2024-06-03"
SETTLED_ON = "2024-06-05"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class Brokerage:
    """One owner's two brokerage accounts at Broker B, and a share."""

    client: TestClient
    headers: dict[str, str]
    custody: str
    other: str
    share: str

    def post(self, body: Json) -> httpx2.Response:
        return self.client.post(OPERATIONS, json=body, headers=self.headers)

    def fiat(self, code: str) -> str:
        found = self.client.get(
            ASSETS, params={"identifier": code}, headers=self.headers
        )
        id_: str = found.json()[0]["id"]
        return id_

    def buy(self, units: str = "10", **changes: object) -> Json:
        """Posts a buy at the custody account, paid from it, and returns it."""
        body = {
            "type": "buy",
            "custody_account_id": self.custody,
            "asset_id": self.share,
            "units": units,
            "cash_account_id": self.custody,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": TRADED_ON,
            **changes,
        }
        return created(self.post(body))

    def transfer(self, quantity: str, **changes: object) -> httpx2.Response:
        """A same-day transfer of the share from custody to the other account."""
        return self.post(
            {
                "type": "transfer",
                "from_account_id": self.custody,
                "to_account_id": self.other,
                "asset_id": self.share,
                "quantity": quantity,
                "sent_on": SETTLED_ON,
                "received_on": SETTLED_ON,
                **changes,
            }
        )

    def lots(self, **query: str) -> list[Json]:
        response = self.client.get(
            LOTS,
            params={"as_of": SETTLED_ON, "asset_id": self.share, **query},
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        items: list[Json] = response.json()["items"]
        return items

    def operations(self) -> list[Json]:
        items: list[Json] = self.client.get(OPERATIONS, headers=self.headers).json()[
            "items"
        ]
        return items


def open_brokerage(client: TestClient, headers: dict[str, str]) -> Brokerage:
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

    custody, other = account("Custody"), account("Other")
    share = post(ASSETS, {"class": "security", "name": "Share X"})
    for account_id in (custody, other):
        post(
            OPERATIONS,
            {
                "type": "cash_in",
                "account_id": account_id,
                "currency": "RUB",
                "quantity": "10000",
                "booked_on": "2024-06-01",
            },
        )
    return Brokerage(client, headers, custody, other, share)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Brokerage:
    return open_brokerage(client, identity_provider.bearer("alice"))


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Brokerage:
    return open_brokerage(client, identity_provider.bearer("boris"))


def stored(quantity: str | int) -> str:
    return f"{Decimal(quantity):.18f}"


def lot_of(posted: Json) -> str:
    lot_id: str = posted["movements"][0]["lots"][0]["lot_id"]
    return lot_id


def roles_and_lots(posted: Json) -> list[tuple[str, list[Json], str | None]]:
    return [
        (leg["role"], leg["lots"], leg["lot_status"]) for leg in posted["movements"]
    ]


def test_a_buy_opens_a_lot_and_pays_on_settlement_with_its_fees_apart(
    alice: Brokerage,
) -> None:
    rub = alice.fiat("RUB")
    fees = [
        {"account_id": alice.custody, "asset_id": rub, "quantity": "3"},
        {"account_id": alice.custody, "asset_id": rub, "quantity": "2"},
    ]

    posted = alice.buy(settle_on=SETTLED_ON, fees=fees)

    lot = lot_of(posted)
    assert [
        (leg["role"], leg["asset_id"], leg["quantity"], leg["effective_on"])
        for leg in posted["movements"]
    ] == [
        ("purchase", alice.share, stored(10), TRADED_ON),
        ("payment", rub, stored(-1000), SETTLED_ON),
        ("fee", rub, stored(-3), SETTLED_ON),
        ("fee", rub, stored(-2), SETTLED_ON),
    ]
    assert roles_and_lots(posted)[0] == (
        "purchase",
        [{"lot_id": lot, "quantity": stored(10), "basis": "explicit"}],
        None,
    )
    [held] = alice.lots()
    assert held["lot"] == {
        "id": lot,
        "origin_operation_id": posted["id"],
        "acquired_on": TRADED_ON,
        "original_quantity": stored(10),
        "cost_amount": stored(1000),
        "cost_currency": "RUB",
        "fee_amount": stored(5),
        "cost_status": "known",
    }


def test_a_fee_in_another_asset_leaves_the_lots_fee_amount_unknown(
    alice: Brokerage,
) -> None:
    dollar = {
        "type": "cash_in",
        "account_id": alice.custody,
        "currency": "USD",
        "quantity": "1",
        "booked_on": TRADED_ON,
    }
    created(alice.post(dollar))
    fee = {"account_id": alice.custody, "asset_id": alice.fiat("USD"), "quantity": "1"}

    alice.buy(fees=[fee])

    [held] = alice.lots()
    assert held["lot"]["fee_amount"] is None


@pytest.mark.parametrize(
    ("kind", "field"),
    [("buy", "trade_currency"), ("sell", "currency")],
    ids=["buy", "sell"],
)
def test_a_trade_in_an_unknown_currency_is_refused(
    alice: Brokerage, kind: str, field: str
) -> None:
    body = {
        "type": kind,
        "custody_account_id": alice.custody,
        "asset_id": alice.share,
        "units": "1",
        "cash_account_id": alice.custody,
        "trade_on": TRADED_ON,
        field: "XXZ",
        **({"trade_amount": "1"} if kind == "buy" else {"proceeds": "1"}),
    }

    refused = alice.post(body)

    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["fields"] == [
        {"path": field, "reason": "unknown_currency"}
    ]


def test_a_sale_draws_on_the_lot_named_and_credits_the_proceeds(
    alice: Brokerage,
) -> None:
    lot = lot_of(alice.buy())
    sale = {
        "type": "sell",
        "custody_account_id": alice.custody,
        "asset_id": alice.share,
        "units": "4",
        "cash_account_id": alice.custody,
        "proceeds": "520",
        "currency": "RUB",
        "trade_on": SETTLED_ON,
        "lots": [{"lot_id": lot, "quantity": "4"}],
    }

    posted = created(alice.post(sale))

    assert roles_and_lots(posted) == [
        ("sale", [{"lot_id": lot, "quantity": stored(-4), "basis": "explicit"}], None),
        ("proceeds", [], None),
    ]
    assert posted["movements"][1]["asset_id"] == alice.fiat("RUB")
    assert [Decimal(held["quantity"]) for held in alice.lots()] == [Decimal(6)]


def test_units_drawn_from_the_only_lot_take_it_as_the_single_candidate(
    alice: Brokerage,
) -> None:
    lot = lot_of(alice.buy())

    posted = created(alice.transfer("4"))

    assert roles_and_lots(posted) == [
        (
            "transfer_out",
            [{"lot_id": lot, "quantity": stored(-4), "basis": "single_candidate"}],
            None,
        ),
        (
            "transfer_in",
            [{"lot_id": lot, "quantity": stored(4), "basis": "single_candidate"}],
            None,
        ),
    ]


def test_units_drawn_from_two_lots_are_posted_unresolved(alice: Brokerage) -> None:
    alice.buy()
    alice.buy()

    posted = created(alice.transfer("4"))

    assert roles_and_lots(posted) == [
        ("transfer_out", [], "unresolved"),
        ("transfer_in", [], "unresolved"),
    ]


def test_cash_moves_without_lots(alice: Brokerage) -> None:
    posted = created(alice.transfer("100", asset_id=alice.fiat("RUB")))

    assert roles_and_lots(posted) == [
        ("transfer_out", [], None),
        ("transfer_in", [], None),
    ]


def test_a_lot_drawn_beyond_its_portion_at_the_source_is_refused(
    alice: Brokerage,
) -> None:
    """The source holds 15 units, but only 10 of them are in the lot named."""
    lot = lot_of(alice.buy())
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.custody,
                "asset_id": alice.share,
                "quantity": "5",
                "booked_on": TRADED_ON,
            }
        )
    )
    before = alice.operations()

    refused = alice.transfer("12", lots=[{"lot_id": lot, "quantity": "12"}])

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_not_available"
    assert alice.operations() == before


def test_a_lot_held_at_another_account_is_not_available_here(
    alice: Brokerage,
) -> None:
    lot = lot_of(alice.buy())
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.other,
                "asset_id": alice.share,
                "quantity": "4",
                "booked_on": TRADED_ON,
            }
        )
    )

    refused = alice.transfer(
        "4",
        from_account_id=alice.other,
        to_account_id=alice.custody,
        lots=[{"lot_id": lot, "quantity": "4"}],
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_not_available"


def test_lots_naming_another_owners_lot_get_404_and_post_nothing(
    alice: Brokerage, boris: Brokerage
) -> None:
    alice.buy()
    borises = lot_of(boris.buy())
    before = alice.operations()

    refused = alice.transfer("4", lots=[{"lot_id": borises, "quantity": "4"}])

    assert refused.status_code == 404, refused.text
    assert alice.operations() == before


def test_lots_naming_a_lot_of_another_asset_get_404(alice: Brokerage) -> None:
    lot = lot_of(alice.buy())
    other_share = created(
        alice.client.post(
            ASSETS, json={"class": "security", "name": "Share Y"}, headers=alice.headers
        )
    )["id"]
    alice.buy(asset_id=other_share)

    refused = alice.transfer(
        "4", asset_id=other_share, lots=[{"lot_id": lot, "quantity": "4"}]
    )

    assert refused.status_code == 404, refused.text


def test_a_buy_of_another_owners_asset_gets_404_and_posts_nothing(
    alice: Brokerage, boris: Brokerage
) -> None:
    before = alice.operations()

    refused = alice.post(
        {
            "type": "buy",
            "custody_account_id": alice.custody,
            "asset_id": boris.share,
            "units": "10",
            "cash_account_id": alice.custody,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": TRADED_ON,
        }
    )

    assert refused.status_code == 404, refused.text
    assert alice.operations() == before


def test_a_buy_of_cash_is_refused_and_posts_nothing(alice: Brokerage) -> None:
    before = alice.operations()

    refused = alice.post(
        {
            "type": "buy",
            "custody_account_id": alice.custody,
            "asset_id": alice.fiat("RUB"),
            "units": "10",
            "cash_account_id": alice.custody,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": TRADED_ON,
        }
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["fields"] == [
        {"path": "asset_id", "reason": "fiat_asset"}
    ]
    assert alice.operations() == before


def test_a_fee_in_the_shares_draws_on_their_lot_too(alice: Brokerage) -> None:
    lot = lot_of(alice.buy())
    fee = {"account_id": alice.custody, "asset_id": alice.share, "quantity": "1"}

    posted = created(alice.transfer("9", fees=[fee]))

    assert roles_and_lots(posted)[-1] == (
        "fee",
        [{"lot_id": lot, "quantity": stored(-1), "basis": "single_candidate"}],
        None,
    )
    assert [
        (held["holder"]["account_id"], Decimal(held["quantity"]))
        for held in alice.lots()
    ] == [(alice.other, Decimal(9))]


def test_after_units_left_unresolved_the_only_lot_is_no_longer_a_candidate(
    alice: Brokerage,
) -> None:
    """The 5 units that left may have been the lot's, so the lot may now hold
    the 5 that came with no lot."""
    alice.buy()
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.custody,
                "asset_id": alice.share,
                "quantity": "5",
                "booked_on": TRADED_ON,
            }
        )
    )
    created(alice.transfer("5"))

    posted = created(alice.transfer("1"))

    assert roles_and_lots(posted) == [
        ("transfer_out", [], "unresolved"),
        ("transfer_in", [], "unresolved"),
    ]


def test_a_buys_fee_in_the_shares_bought_draws_on_the_lot_it_opens(
    alice: Brokerage,
) -> None:
    fee = {"account_id": alice.custody, "asset_id": alice.share, "quantity": "1"}

    posted = alice.buy(fees=[fee])

    lot = lot_of(posted)
    assert roles_and_lots(posted)[-1] == (
        "fee",
        [{"lot_id": lot, "quantity": stored(-1), "basis": "single_candidate"}],
        None,
    )
    assert [
        (held["lot"]["id"], Decimal(held["quantity"]), held["reason"])
        for held in alice.lots()
    ] == [(lot, Decimal(9), None)]


def test_a_sell_of_cash_is_refused_and_posts_nothing(alice: Brokerage) -> None:
    before = alice.operations()

    refused = alice.post(
        {
            "type": "sell",
            "custody_account_id": alice.custody,
            "asset_id": alice.fiat("RUB"),
            "units": "100",
            "cash_account_id": alice.custody,
            "proceeds": "1",
            "currency": "USD",
            "trade_on": TRADED_ON,
        }
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["fields"] == [
        {"path": "asset_id", "reason": "fiat_asset"}
    ]
    assert alice.operations() == before


def test_after_unresolved_units_passed_through_no_lot_is_a_candidate(
    alice: Brokerage,
) -> None:
    """As many came in unresolved as went out, but those that left may have been
    the lot's."""
    alice.buy()
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.other,
                "asset_id": alice.share,
                "quantity": "5",
                "booked_on": TRADED_ON,
            }
        )
    )
    created(
        alice.transfer("5", from_account_id=alice.other, to_account_id=alice.custody)
    )
    created(alice.transfer("5"))

    posted = created(alice.transfer("1"))

    assert roles_and_lots(posted) == [
        ("transfer_out", [], "unresolved"),
        ("transfer_in", [], "unresolved"),
    ]


def sale(alice: Brokerage, units: str, **changes: object) -> httpx2.Response:
    return alice.post(
        {
            "type": "sell",
            "custody_account_id": alice.custody,
            "asset_id": alice.share,
            "units": units,
            "cash_account_id": alice.custody,
            "proceeds": "100",
            "currency": "RUB",
            "trade_on": SETTLED_ON,
            **changes,
        }
    )


def test_a_lot_cannot_be_sold_beyond_what_an_unresolved_sale_left_of_it(
    alice: Brokerage,
) -> None:
    """After 9 of 11 units left unresolved, at most 2 of them can be L1's."""
    first = lot_of(alice.buy())
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.custody,
                "asset_id": alice.share,
                "quantity": "1",
                "booked_on": TRADED_ON,
            }
        )
    )
    created(sale(alice, "9", trade_on=TRADED_ON))
    alice.buy(trade_on="2024-06-04")
    before = alice.operations()

    refused = sale(alice, "10", lots=[{"lot_id": first, "quantity": "10"}])

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_not_available"
    assert alice.operations() == before


def test_a_posting_that_unsettles_an_inferred_lot_is_refused(
    alice: Brokerage,
) -> None:
    """A second lot bought by the transfer's day means L1 was not the only one."""
    alice.buy()
    transferred = created(alice.transfer("4"))
    before = alice.operations()

    refused = alice.post(
        {
            "type": "buy",
            "custody_account_id": alice.custody,
            "asset_id": alice.share,
            "units": "10",
            "cash_account_id": alice.custody,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": SETTLED_ON,
        }
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_allocation_conflict"
    assert refused.json()["error"]["operation_ids"] == [transferred["id"]]
    assert alice.operations() == before


def test_a_lot_bought_after_an_emptied_holding_is_the_only_candidate(
    alice: Brokerage,
) -> None:
    """The units of no lot all left before it was bought."""
    emptied_on = "2024-06-01"
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.custody,
                "asset_id": alice.share,
                "quantity": "5",
                "booked_on": emptied_on,
            }
        )
    )
    created(alice.transfer("5", sent_on=emptied_on, received_on=emptied_on))
    lot = lot_of(alice.buy())

    posted = created(alice.transfer("4"))

    assert roles_and_lots(posted)[0] == (
        "transfer_out",
        [{"lot_id": lot, "quantity": stored(-4), "basis": "single_candidate"}],
        None,
    )


def test_a_fee_in_the_shares_takes_the_lot_its_command_names(
    alice: Brokerage,
) -> None:
    first, second = lot_of(alice.buy()), lot_of(alice.buy())
    fee = {
        "account_id": alice.custody,
        "asset_id": alice.share,
        "quantity": "1",
        "lots": [{"lot_id": second, "quantity": "1"}],
    }

    posted = created(
        sale(alice, "4", lots=[{"lot_id": first, "quantity": "4"}], fees=[fee])
    )

    assert roles_and_lots(posted)[-1] == (
        "fee",
        [{"lot_id": second, "quantity": stored(-1), "basis": "explicit"}],
        None,
    )


def test_a_backdated_sale_that_leaves_a_later_named_sale_short_is_refused(
    alice: Brokerage,
) -> None:
    """After 9 of 11 units leave unresolved on 4 June, at most 2 can be L1's, so
    the sale of 10 from L1 on 5 June could not have happened."""
    first = lot_of(alice.buy())
    created(
        alice.post(
            {
                "type": "cash_in",
                "account_id": alice.custody,
                "asset_id": alice.share,
                "quantity": "1",
                "booked_on": TRADED_ON,
            }
        )
    )
    alice.buy(trade_on=SETTLED_ON)
    named = created(sale(alice, "10", lots=[{"lot_id": first, "quantity": "10"}]))
    before = alice.operations()

    refused = sale(alice, "9", trade_on="2024-06-04")

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["reason"] == "lot_allocation_conflict"
    assert refused.json()["error"]["operation_ids"] == [named["id"]]
    assert alice.operations() == before
