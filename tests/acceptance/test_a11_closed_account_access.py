"""A11 (spec §8): a closed account's history, the original of its statement, and who
can reach them. Today is 1 December 2026.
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
OPERATIONS = f"{API}/operations"
SNAPSHOTS = f"{API}/balance-snapshots"
POSITIONS = f"{API}/positions"
LOTS = f"{API}/lots"
QUOTES = f"{API}/quotes"
SUMMARY = f"{API}/portfolio/summary"
IMPORTS = f"{API}/imports"
STATEMENT = b"date,description,amount,currency\n2026-09-30,Withdrawal,-1050.00,CAD\n"
CLOSED_ON = "2026-09-30"
EARLIER = "2026-08-31"
TODAY = "2026-12-01"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def ok(response: httpx2.Response) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


@dataclass(frozen=True, slots=True)
class ClosedAccount:
    """Alice's account at Broker B in Canada, closed on 30 September, and what it
    held: Canadian dollars and a share bought in July and sold in September."""

    client: TestClient
    headers: dict[str, str]
    account: Json
    cad: str
    share: str
    operations: list[str]
    statement_import: str

    def get(self, path: str, **params: str) -> Any:
        return ok(self.client.get(path, params=params, headers=self.headers))

    def post(self, path: str, body: Json) -> httpx2.Response:
        return self.client.post(path, json=body, headers=self.headers)

    def held(self, as_of: str) -> dict[str, Decimal]:
        """Each asset's quantity at the account at the end of ``as_of``."""
        found = self.get(POSITIONS, as_of=as_of, account_id=self.account["id"])
        return {
            position["asset_id"]: Decimal(position["quantity"])
            for position in found["positions"]
        }

    def cad_snapshot(self, observed_on: str, quantity: str, **fields: object) -> Json:
        return {
            "account_id": self.account["id"],
            "asset_id": self.cad,
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": "statement",
            "source": "Broker B statement",
            **fields,
        }

    def cad_cash(self, kind: str, quantity: str, booked_on: str) -> Json:
        return {
            "type": kind,
            "account_id": self.account["id"],
            "asset_id": self.cad,
            "quantity": quantity,
            "booked_on": booked_on,
        }


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def closed(client: TestClient, alice: dict[str, str]) -> ClosedAccount:
    """The account is closed before its last statement is entered: the closing
    withdrawal is booked on the closing day itself."""

    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=alice))

    broker = post(INSTITUTIONS, {"name": "Broker B", "type": "broker", "country": "CA"})
    account = post(
        ACCOUNTS,
        {
            "kind": "brokerage",
            "label": "Brokerage 7",
            "tracking_mode": "ledger",
            "institution_id": broker["id"],
            "currencies": ["CAD"],
        },
    )
    [cad] = ok(client.get(ASSETS, params={"identifier": "CAD"}, headers=alice))
    share = post(ASSETS, {"class": "security", "name": "Share S"})
    post(
        SNAPSHOTS,
        {
            "account_id": account["id"],
            "asset_id": cad["id"],
            "observed_on": "2026-06-30",
            "quantity": "1000",
            "purpose": "opening",
            "source": "Broker B statement for June",
        },
    )
    trade = {
        "custody_account_id": account["id"],
        "asset_id": share["id"],
        "units": "10",
        "cash_account_id": account["id"],
    }
    bought = post(
        OPERATIONS,
        {
            **trade,
            "type": "buy",
            "trade_amount": "500",
            "trade_currency": "CAD",
            "trade_on": "2026-07-15",
        },
    )
    sold = post(
        OPERATIONS,
        {
            **trade,
            "type": "sell",
            "proceeds": "550",
            "currency": "CAD",
            "trade_on": "2026-09-15",
        },
    )
    account = ok(
        client.patch(
            f"{ACCOUNTS}/{account['id']}", json={"closed_on": CLOSED_ON}, headers=alice
        )
    )
    withdrawn = post(
        OPERATIONS,
        {
            "type": "cash_out",
            "account_id": account["id"],
            "asset_id": cad["id"],
            "quantity": "1050",
            "booked_on": CLOSED_ON,
        },
    )
    post(
        QUOTES,
        {
            "asset_id": share["id"],
            "quote_currency": "CAD",
            "quoted_on": EARLIER,
            "price": "52",
            "source": "Exchange close",
        },
    )
    uploaded = client.post(
        IMPORTS,
        files={"file": ("broker-b-september.csv", STATEMENT, "text/csv")},
        data={"account_id": account["id"]},
        headers=alice,
    )
    assert uploaded.status_code == 202, uploaded.text
    return ClosedAccount(
        client,
        alice,
        account,
        cad["id"],
        share["id"],
        [bought["id"], sold["id"], withdrawn["id"]],
        uploaded.json()["import_id"],
    )


def test_the_account_is_closed_today_and_was_open_on_an_earlier_date(
    closed: ClosedAccount,
) -> None:
    path = f"{ACCOUNTS}/{closed.account['id']}"

    assert closed.account["status"] == "closed"
    assert closed.get(path) == closed.account
    assert closed.get(path, as_of=EARLIER)["status"] == "open"
    assert closed.get(ACCOUNTS, status="closed") == [closed.account]


def test_the_owner_queries_the_closed_accounts_holdings_on_an_earlier_date(
    closed: ClosedAccount,
) -> None:
    [lot] = closed.get(
        LOTS, as_of=EARLIER, asset_id=closed.share, account_id=closed.account["id"]
    )["items"]
    summary = closed.get(SUMMARY, as_of=EARLIER, currency="CAD")

    assert closed.held(EARLIER) == {closed.cad: Decimal(500), closed.share: Decimal(10)}
    assert closed.held(TODAY) == {closed.cad: Decimal(0), closed.share: Decimal(0)}
    assert (lot["lot"]["origin_operation_id"], Decimal(lot["quantity"])) == (
        closed.operations[0],
        Decimal(10),
    )
    assert Decimal(lot["attributable_cost"]) == Decimal(500)
    assert (summary["known_total"], summary["coverage"]) == ("1020.00", "complete")


def test_the_owner_lists_and_opens_the_closed_accounts_operations(
    closed: ClosedAccount,
) -> None:
    listed = closed.get(OPERATIONS, account_id=closed.account["id"])
    shares = closed.get(OPERATIONS, account_id=closed.account["id"], to_date=EARLIER)
    withdrawn = closed.get(f"{OPERATIONS}/{closed.operations[-1]}")

    assert [operation["id"] for operation in listed["items"]] == closed.operations
    assert [operation["type"] for operation in shares["items"]] == ["buy"]
    assert [revision["kind"] for revision in withdrawn["revisions"]] == ["original"]


def test_an_older_statement_is_attached_and_reconciled(closed: ClosedAccount) -> None:
    attached = created(
        closed.post(
            SNAPSHOTS, closed.cad_snapshot(EARLIER, "500", document_date=EARLIER)
        )
    )

    listed = closed.get(SNAPSHOTS, account_id=closed.account["id"], date=EARLIER)

    assert listed == [attached]
    assert {
        name: Decimal(value)
        for name, value in attached["reconciliation"].items()
        if name != "history_status"
    } == {"calculated": 500, "stated": 500, "difference": 0}


def test_backfilled_history_adopts_an_earlier_opening_at_the_closed_account(
    closed: ClosedAccount,
) -> None:
    """The June opening becomes a checkpoint that the backfilled history meets."""
    created(closed.post(OPERATIONS, closed.cad_cash("cash_in", "100", "2026-06-15")))
    adopted = closed.cad_snapshot(
        "2026-05-31", "900", purpose="opening", adopt_as_opening=True
    )
    created(closed.post(SNAPSHOTS, adopted))

    [june] = closed.get(
        SNAPSHOTS,
        account_id=closed.account["id"],
        date="2026-06-30",
        purpose="statement",
    )
    assert june["reason"] == "demoted_by_backfill"
    assert Decimal(june["reconciliation"]["difference"]) == 0
    assert closed.held("2026-06-15") == {closed.cad: Decimal(1000)}
    assert closed.held(TODAY) == {closed.cad: Decimal(0), closed.share: Decimal(0)}


def test_nothing_dated_after_the_closing_day_is_added(closed: ClosedAccount) -> None:
    posting = closed.post(OPERATIONS, closed.cad_cash("cash_in", "5", "2026-10-01"))
    statement = closed.post(SNAPSHOTS, closed.cad_snapshot("2026-10-01", "0"))

    assert posting.status_code == 422
    assert posting.json()["error"]["fields"] == [
        {"path": "booked_on", "reason": "account_closed"}
    ]
    assert statement.status_code == 422
    assert statement.json()["error"]["fields"] == [
        {"path": "observed_on", "reason": "account_closed"}
    ]
    listed = closed.get(OPERATIONS, account_id=closed.account["id"])
    assert [operation["id"] for operation in listed["items"]] == closed.operations


def test_the_owner_downloads_the_original_of_the_closed_accounts_statement(
    closed: ClosedAccount,
) -> None:
    path = f"{IMPORTS}/{closed.statement_import}"

    statement = closed.get(path)
    original = closed.client.get(f"{path}/file", headers=closed.headers)

    assert statement["account_id"] == closed.account["id"]
    assert (original.status_code, original.content) == (200, STATEMENT)


def history_requests(closed: ClosedAccount) -> list[tuple[str, dict[str, str]]]:
    account_id = closed.account["id"]
    return [
        (f"{ACCOUNTS}/{account_id}", {}),
        (OPERATIONS, {"account_id": account_id}),
        (f"{OPERATIONS}/{closed.operations[0]}", {}),
        (POSITIONS, {"as_of": EARLIER, "account_id": account_id}),
        (SNAPSHOTS, {"account_id": account_id}),
        (f"{IMPORTS}/{closed.statement_import}", {}),
        (f"{IMPORTS}/{closed.statement_import}/file", {}),
    ]


def test_a_request_without_credentials_gets_401(
    client: TestClient, closed: ClosedAccount
) -> None:
    for path, params in history_requests(closed):
        response = client.get(path, params=params)

        assert response.status_code == 401, path
        assert response.json()["error"]["reason"] == "not_authenticated"


def test_another_owner_gets_404_for_the_closed_account_its_operations_and_original(
    client: TestClient, boris: dict[str, str], closed: ClosedAccount
) -> None:
    for path in (
        f"{ACCOUNTS}/{closed.account['id']}",
        *(f"{OPERATIONS}/{operation}" for operation in closed.operations),
        f"{IMPORTS}/{closed.statement_import}",
        f"{IMPORTS}/{closed.statement_import}/file",
    ):
        response = client.get(path, headers=boris)

        assert response.status_code == 404, path
        assert response.json()["error"]["reason"] == "not_found"
    attached = client.post(
        SNAPSHOTS, json=closed.cad_snapshot(EARLIER, "500"), headers=boris
    )
    assert attached.status_code == 404


def test_another_owner_finds_nothing_of_the_closed_accounts_contents(
    client: TestClient, boris: dict[str, str], closed: ClosedAccount
) -> None:
    def get(path: str, **params: str) -> Any:
        return ok(client.get(path, params=params, headers=boris))

    account_id = closed.account["id"]
    summary = get(SUMMARY, as_of=EARLIER, currency="CAD")

    assert get(OPERATIONS, account_id=account_id)["items"] == []
    assert get(POSITIONS, as_of=EARLIER, account_id=account_id)["positions"] == []
    assert get(SNAPSHOTS, account_id=account_id) == []
    assert get(LOTS, as_of=EARLIER, asset_id=closed.share)["items"] == []
    assert get(QUOTES, asset_id=closed.share) == []
    assert get(IMPORTS, account_id=account_id)["items"] == []
    assert (summary["known_total"], summary["quotes_used"]) == ("0.00", [])
