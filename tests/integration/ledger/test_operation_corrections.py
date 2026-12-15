"""Corrections replace or void an operation as a new revision
(docs/accounting.md#corrections)."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id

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
SENT_ON = "2024-06-05"
LATER = "2024-06-30"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def refused(response: httpx2.Response, status: int, reason: str) -> Json:
    assert response.status_code == status, response.text
    error: Json = response.json()["error"]
    assert error["reason"] == reason
    return error


@dataclass(frozen=True, slots=True)
class Books:
    """One owner's account at Bank A, holding lari, and their accounts at Broker B
    and Broker C, between which a share moves."""

    client: TestClient
    headers: dict[str, str]
    bank: str
    broker: str
    custody: str
    share: str
    gel: str

    def post(self, body: Json) -> httpx2.Response:
        return self.client.post(OPERATIONS, json=body, headers=self.headers)

    def correct(
        self, operation_id: str, body: Json, key: str | None = None
    ) -> httpx2.Response:
        keyed = {} if key is None else {"Idempotency-Key": key}
        return self.client.post(
            f"{OPERATIONS}/{operation_id}/corrections",
            json=body,
            headers={**self.headers, **keyed},
        )

    def operation(self, operation_id: str) -> Json:
        response = self.client.get(f"{OPERATIONS}/{operation_id}", headers=self.headers)
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def quantities(self, **query: str) -> dict[str, Decimal]:
        """Each holder's quantity at the end of June, by account ID, or by the
        transfer's ID in transit."""
        response = self.client.get(
            POSITIONS, params={"as_of": LATER, **query}, headers=self.headers
        )
        assert response.status_code == 200, response.text
        return {
            position["holder"].get("account_id")
            or position["holder"]["operation_id"]: Decimal(position["quantity"])
            for position in response.json()["positions"]
        }

    def lari(self, quantity: str, booked_on: str, kind: str = "cash_in") -> Json:
        return {
            "type": kind,
            "account_id": self.bank,
            "asset_id": self.gel,
            "quantity": quantity,
            "booked_on": booked_on,
        }

    def buy(self, units: str = "10", **changes: object) -> Json:
        return {
            "type": "buy",
            "custody_account_id": self.broker,
            "asset_id": self.share,
            "units": units,
            "cash_account_id": self.broker,
            "trade_amount": "1000",
            "trade_currency": "RUB",
            "trade_on": BOUGHT_ON,
            **changes,
        }

    def shares_in(self, units: str, booked_on: str) -> Json:
        """Shares that come into Broker B with no lot."""
        return {
            "type": "cash_in",
            "account_id": self.broker,
            "asset_id": self.share,
            "quantity": units,
            "booked_on": booked_on,
        }

    def transfer(self, quantity: str, **changes: object) -> Json:
        """Shares sent from Broker B to Broker C, received the same day."""
        return {
            "type": "transfer",
            "from_account_id": self.broker,
            "to_account_id": self.custody,
            "asset_id": self.share,
            "quantity": quantity,
            "sent_on": SENT_ON,
            "received_on": SENT_ON,
            **changes,
        }


def open_books(client: TestClient, headers: dict[str, str]) -> Books:
    """Bank A holds 1 lari from its opening day, and Broker B 10,000 roubles."""

    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=headers))

    def account(name: str, kind: str, institution: str) -> str:
        id_: str = post(
            ACCOUNTS,
            {
                "kind": kind,
                "label": name,
                "tracking_mode": "ledger",
                "institution_id": post(
                    INSTITUTIONS, {"name": name, "type": institution, "country": "GE"}
                )["id"],
                "opened_on": OPENED_ON,
            },
        )["id"]
        return id_

    bank = account("Bank A", "bank", "bank")
    broker = account("Broker B", "brokerage", "broker")
    custody = account("Broker C", "brokerage", "broker")
    share: str = post(ASSETS, {"class": "security", "name": "Share X"})["id"]

    def cash_in(account_id: str, currency: str, quantity: str) -> Json:
        body = {
            "type": "cash_in",
            "account_id": account_id,
            "currency": currency,
            "quantity": quantity,
            "booked_on": OPENED_ON,
        }
        return post(OPERATIONS, body)

    cash_in(broker, "RUB", "10000")
    gel: str = cash_in(bank, "GEL", "1")["movements"][0]["asset_id"]
    return Books(client, headers, bank, broker, custody, share, gel)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Books:
    return open_books(client, identity_provider.bearer("alice"))


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Books:
    return open_books(client, identity_provider.bearer("boris"))


def replace(revision: int, body: Json, reason: str = "The statement says so") -> Json:
    return {"expected_revision": revision, "reason": reason, "replace": body}


def void(revision: int, reason: str = "Entered twice") -> Json:
    return {"expected_revision": revision, "reason": reason, "void": True}


def kinds(operation: Json) -> list[str]:
    return [revision["kind"] for revision in operation["revisions"]]


def test_a_new_operation_has_its_original_revision(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))

    [original] = alice.operation(posted["id"])["revisions"]

    assert original["revision"] == 1
    assert original["kind"] == "original"
    assert original["type"] == "cash_in"
    assert original["reason"] is None
    assert original["payload"]["quantity"] == "100"
    assert original["recorded_at"]


def test_a_replacement_adds_a_revision_and_keeps_the_original(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))

    corrected = created(
        alice.correct(posted["id"], replace(1, alice.lari("120", "2024-06-02"), "Typo"))
    )

    operation = corrected["operation"]
    assert operation == alice.operation(posted["id"])
    assert (operation["revision"], operation["status"]) == (2, "active")
    assert kinds(operation) == ["original", "replace"]
    original, replacement = operation["revisions"]
    assert (original["payload"]["quantity"], original["reason"]) == ("100", None)
    assert (replacement["payload"]["quantity"], replacement["reason"]) == (
        "120",
        "Typo",
    )
    assert [Decimal(leg["quantity"]) for leg in operation["movements"]] == [120]


def test_a_correction_restates_the_balances_it_changes(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))

    corrected = created(
        alice.correct(posted["id"], replace(1, alice.lari("120", "2024-06-02")))
    )

    [change] = corrected["balances"]
    assert (change["account_id"], change["asset_id"]) == (alice.bank, alice.gel)
    assert Decimal(change["before"]["quantity"]) == 101
    assert Decimal(change["after"]["quantity"]) == 121
    assert change["after"]["history_status"] == "anchored"
    assert alice.quantities(account_id=alice.bank) == {alice.bank: Decimal(121)}


def test_a_correction_may_move_a_leg_to_another_account(alice: Books) -> None:
    posted = created(alice.post(alice.lari("5", "2024-06-02")))
    moved = {**alice.lari("5", "2024-06-02"), "account_id": alice.custody}

    corrected = created(alice.correct(posted["id"], replace(1, moved)))

    changes = {
        change["account_id"]: (
            Decimal(change["before"]["quantity"]),
            Decimal(change["after"]["quantity"]),
        )
        for change in corrected["balances"]
    }
    assert changes == {
        alice.bank: (Decimal(6), Decimal(1)),
        alice.custody: (Decimal(0), Decimal(5)),
    }


def test_a_void_leaves_no_legs_and_keeps_the_type_and_date(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))

    corrected = created(alice.correct(posted["id"], void(1, "Never happened")))

    operation = corrected["operation"]
    assert (operation["status"], operation["revision"]) == ("voided", 2)
    assert (operation["type"], operation["occurred_on"]) == ("cash_in", "2024-06-02")
    assert operation["movements"] == []
    assert kinds(operation) == ["original", "void"]
    assert operation["revisions"][1]["reason"] == "Never happened"
    assert alice.quantities(account_id=alice.bank) == {alice.bank: Decimal(1)}


def test_a_voided_operation_can_be_voided_again(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    created(alice.correct(posted["id"], void(1)))

    corrected = created(alice.correct(posted["id"], void(2)))

    assert kinds(corrected["operation"]) == ["original", "void", "void"]
    assert corrected["balances"] == []


def test_a_voided_operation_can_be_replaced_and_is_active_again(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    created(alice.correct(posted["id"], void(1)))

    corrected = created(
        alice.correct(posted["id"], replace(2, alice.lari("40", "2024-06-03")))
    )

    operation = corrected["operation"]
    assert (operation["status"], operation["occurred_on"]) == ("active", "2024-06-03")
    assert alice.quantities(account_id=alice.bank) == {alice.bank: Decimal(41)}


def test_a_replacement_may_change_the_type(alice: Books) -> None:
    posted = created(alice.post(alice.lari("20", "2024-06-02")))
    interest = {
        "type": "interest",
        "account_id": alice.bank,
        "asset_id": alice.gel,
        "net_amount": "20",
        "booked_on": "2024-06-02",
    }

    corrected = created(alice.correct(posted["id"], replace(1, interest)))

    operation = corrected["operation"]
    assert operation["type"] == "interest"
    assert [revision["type"] for revision in operation["revisions"]] == [
        "cash_in",
        "interest",
    ]
    assert [leg["role"] for leg in operation["movements"]] == ["interest"]


@pytest.mark.parametrize("expected", [1, 3], ids=["behind", "ahead"])
def test_a_stale_revision_gets_409_and_changes_nothing(
    alice: Books, expected: int
) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    created(alice.correct(posted["id"], replace(1, alice.lari("120", "2024-06-02"))))
    before = alice.operation(posted["id"])

    error = refused(alice.correct(posted["id"], void(expected)), 409, "stale_revision")

    assert error["current_revision"] == 2
    assert alice.operation(posted["id"]) == before


def test_another_owners_operation_gets_404(alice: Books, boris: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))

    refused(boris.correct(posted["id"], void(1)), 404, "not_found")
    refused(alice.correct(str(new_id()), void(1)), 404, "not_found")

    assert kinds(alice.operation(posted["id"])) == ["original"]


def close_bank(books: Books, closed_on: str) -> None:
    closed = books.client.patch(
        f"{ACCOUNTS}/{books.bank}", json={"closed_on": closed_on}, headers=books.headers
    )
    assert closed.status_code == 200, closed.text


def test_a_replacement_dated_after_its_account_closed_gets_422_and_changes_nothing(
    alice: Books,
) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    close_bank(alice, "2024-06-10")
    before = alice.operation(posted["id"])

    error = refused(
        alice.correct(posted["id"], replace(1, alice.lari("100", "2024-06-11"))),
        422,
        "validation_error",
    )

    assert error["fields"] == [{"path": "booked_on", "reason": "account_closed"}]
    assert alice.operation(posted["id"]) == before


def test_a_closed_accounts_history_is_corrected_up_to_its_closing_day(
    alice: Books,
) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    close_bank(alice, "2024-06-10")

    created(alice.correct(posted["id"], replace(1, alice.lari("120", "2024-06-10"))))
    created(alice.correct(posted["id"], void(2)))

    assert kinds(alice.operation(posted["id"])) == ["original", "replace", "void"]


@pytest.mark.parametrize("reference", ["account_id", "asset_id"])
def test_a_replacement_naming_another_owners_record_gets_404_and_changes_nothing(
    alice: Books, boris: Books, reference: str
) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    before = alice.operation(posted["id"])
    boriss = {"account_id": boris.bank, "asset_id": boris.gel}[reference]

    refused(
        alice.correct(
            posted["id"],
            replace(1, {**alice.lari("100", "2024-06-02"), reference: boriss}),
        ),
        404,
        "not_found",
    )

    assert alice.operation(posted["id"]) == before


def test_voiding_a_credit_a_later_debit_needs_gets_409_and_changes_nothing(
    alice: Books,
) -> None:
    credit = created(alice.post(alice.lari("100", "2024-06-02")))
    created(alice.post(alice.lari("80", "2024-06-05", kind="cash_out")))
    before = alice.operation(credit["id"])

    error = refused(alice.correct(credit["id"], void(1)), 409, "insufficient_quantity")

    shortfall = error["shortfall"]
    assert shortfall["holder"] == {"kind": "account", "account_id": alice.bank}
    assert (shortfall["bucket"], shortfall["on"]) == ("available", "2024-06-05")
    assert Decimal(shortfall["quantity"]) == 79
    assert alice.operation(credit["id"]) == before


@pytest.mark.parametrize("corrected", ["voided", "cost-corrected"])
def test_a_buy_whose_lot_a_later_transfer_draws_cannot_be_corrected(
    alice: Books, corrected: str
) -> None:
    """A replaced buy opens a new lot, so the transfer's lot would be left short.
    The shares that came in with no lot keep every holding above zero."""
    created(alice.post(alice.shares_in("10", OPENED_ON)))
    bought = created(alice.post(alice.buy()))
    lot = bought["movements"][0]["lots"][0]["lot_id"]
    transferred = created(
        alice.post(alice.transfer("4", lots=[{"lot_id": lot, "quantity": "4"}]))
    )
    correction = (
        void(1) if corrected == "voided" else replace(1, alice.buy(trade_amount="1100"))
    )

    error = refused(
        alice.correct(bought["id"], correction), 409, "lot_allocation_conflict"
    )

    assert error["operation_ids"] == [transferred["id"]]
    assert kinds(alice.operation(bought["id"])) == ["original"]


def test_a_correction_that_unsettles_a_single_candidate_draw_gets_409(
    alice: Books,
) -> None:
    """Shares of no lot moved before the transfer mean its lot was not the only
    one its units could be."""
    created(alice.post(alice.buy()))
    transferred = created(alice.post(alice.transfer("4")))
    assert transferred["movements"][0]["lots"][0]["basis"] == "single_candidate"
    later = created(alice.post(alice.shares_in("5", "2024-06-10")))

    error = refused(
        alice.correct(later["id"], replace(1, alice.shares_in("5", "2024-06-04"))),
        409,
        "lot_allocation_conflict",
    )

    assert error["operation_ids"] == [transferred["id"]]


def test_a_replacement_naming_more_of_a_lot_than_its_source_holds_gets_409(
    alice: Books,
) -> None:
    small = created(alice.post(alice.buy("2")))
    large = created(alice.post(alice.buy("8")))
    small_lot, large_lot = (
        posted["movements"][0]["lots"][0]["lot_id"] for posted in (small, large)
    )
    transferred = created(
        alice.post(alice.transfer("3", lots=[{"lot_id": large_lot, "quantity": "3"}]))
    )

    refused(
        alice.correct(
            transferred["id"],
            replace(
                1,
                alice.transfer("3", lots=[{"lot_id": small_lot, "quantity": "3"}]),
            ),
        ),
        409,
        "lot_not_available",
    )


def test_a_pending_transfer_is_completed_by_adding_its_receipt(alice: Books) -> None:
    created(alice.post(alice.buy()))
    pending = created(alice.post(alice.transfer("4", received_on=None)))
    assert alice.quantities(asset_id=alice.share) == {
        alice.broker: Decimal(6),
        pending["id"]: Decimal(4),
    }

    corrected = created(
        alice.correct(
            pending["id"], replace(1, alice.transfer("4", received_on="2024-06-07"))
        )
    )

    assert [leg["role"] for leg in corrected["operation"]["movements"]] == [
        "transfer_out",
        "transit_in",
        "transit_out",
        "transfer_in",
    ]
    assert alice.quantities(asset_id=alice.share) == {
        alice.broker: Decimal(6),
        alice.custody: Decimal(4),
    }
    response = alice.client.get(
        LOTS,
        params={"as_of": LATER, "asset_id": alice.share, "account_id": alice.custody},
        headers=alice.headers,
    )
    [received] = response.json()["items"]
    assert Decimal(received["quantity"]) == 4
    assert received["lot"]["origin_operation_id"] is not None


def test_a_retried_correction_replays_its_first_reply(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    correction = replace(1, alice.lari("120", "2024-06-02"))
    first = alice.correct(posted["id"], correction, key="fix-1")

    again = alice.correct(posted["id"], correction, key="fix-1")

    assert again.status_code == 201, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert kinds(alice.operation(posted["id"])) == ["original", "replace"]


def test_a_key_reused_with_another_correction_gets_409(alice: Books) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    created(
        alice.correct(
            posted["id"], replace(1, alice.lari("120", "2024-06-02")), key="fix-1"
        )
    )

    refused(
        alice.correct(posted["id"], void(2), key="fix-1"),
        409,
        "idempotency_key_reused",
    )


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (
            {"expected_revision": 1, "reason": "Wrong"},
            {"path": "replace", "reason": "missing"},
        ),
        (
            {"expected_revision": 1, "reason": "Wrong", "void": True, "replace": {}},
            {"path": "void", "reason": "extra_forbidden"},
        ),
    ],
    ids=["neither", "both"],
)
def test_a_correction_replaces_or_voids(alice: Books, body: Json, field: Json) -> None:
    posted = created(alice.post(alice.lari("100", "2024-06-02")))
    if "replace" in body:
        body = {**body, "replace": alice.lari("100", "2024-06-02")}

    error = refused(alice.correct(posted["id"], body), 422, "validation_error")

    assert error["fields"] == [field]


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"quantity": 4}, {"path": "quantity", "reason": "invalid_decimal"}),
        ({"type": "gift"}, {"path": "type", "reason": "invalid_variant"}),
        (
            {"received_on": "2024-06-04"},
            {"path": "received_on", "reason": "received_before_sent"},
        ),
    ],
    ids=["pydantic", "variant", "core"],
)
def test_a_replacements_fields_are_named_in_the_operation(
    alice: Books, changes: Json, field: Json
) -> None:
    created(alice.post(alice.buy()))
    posted = created(alice.post(alice.transfer("4")))

    error = refused(
        alice.correct(posted["id"], replace(1, {**alice.transfer("4"), **changes})),
        422,
        "validation_error",
    )

    assert error["fields"] == [field]
