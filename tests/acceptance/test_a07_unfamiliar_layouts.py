"""A07 (spec §8): statements of layouts nobody has seen, in every supported format.

Each statement is a synthetic file of its format, extracted by the controlled
extractor from its recorded results. Reading the files is tested in the extractor's
repository. Here every fact that was accepted is traced to its place in the file.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx2
import pytest
from fastapi.testclient import TestClient

from support.controlled_extractor import ControlledExtractor, statement
from support.drafts import (
    IMPORTS,
    committed,
    items_of,
    review,
    send_commit,
    upload_statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
INSTITUTIONS = "/api/v1/institutions"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
SNAPSHOTS = "/api/v1/balance-snapshots"

NO_BANK_HINT = "no_bank_hint"
TWO_ACCOUNTS = "two_accounts"
AMBIGUOUS_CURRENCY = "ambiguous_currency"
PASSWORD_PROTECTED = "password_protected"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

type Json = dict[str, Any]


class Fact(NamedTuple):
    """What a row of a statement says: an operation of ``kind``, with its amount
    signed as it moves the account, or the ``opening`` or ``closing`` balance."""

    kind: str
    on: str
    amount: str
    locator: str


@dataclass(frozen=True, slots=True)
class Layout:
    """A statement's format and currency, and all that it says, by the text of each
    row. ``place`` is where the last row stands, beside its locator."""

    content_type: str
    currency: str
    facts: dict[str, Fact]
    place: Json


LAYOUTS = {
    NO_BANK_HINT: Layout(
        "text/csv",
        "EUR",
        {
            "01/11/2026 | Opening balance |  |  | 350,00 | EUR": Fact(
                "opening", "2026-11-01", "350.00", "rows:4"
            ),
            "04/11/2026 | Invoice 118 paid |  | 1 250,00 | 1 600,00 | EUR": Fact(
                "cash_in", "2026-11-04", "1250.00", "rows:5"
            ),
            "12/11/2026 | Groceries | 84,30 |  | 1 515,70 | EUR": Fact(
                "cash_out", "2026-11-12", "-84.30", "rows:6"
            ),
            "30/11/2026 | Closing balance |  |  | 1 515,70 | EUR": Fact(
                "closing", "2026-11-30", "1515.70", "rows:7"
            ),
        },
        {"row_start": 7, "row_end": 7},
    ),
    "bank_b_current_usd": Layout(
        "application/vnd.ms-excel",
        "USD",
        {
            "2026-10-01 | Opening balance | 1,000.00 | USD": Fact(
                "opening", "2026-10-01", "1000.00", "Statement!A4:D4"
            ),
            "2026-10-07 | Payment received | 640.00 | USD | B-501": Fact(
                "cash_in", "2026-10-07", "640.00", "Statement!A5:E5"
            ),
            "2026-10-21 | Account fee | -6.50 | USD | B-502": Fact(
                "fee", "2026-10-21", "-6.50", "Statement!A6:E6"
            ),
            "2026-10-31 | Closing balance | 1,633.50 | USD": Fact(
                "closing", "2026-10-31", "1633.50", "Statement!A7:D7"
            ),
        },
        {"sheet": "Statement", "cell_range": "A7:D7", "row_start": 7, "row_end": 7},
    ),
    "bank_a_deposit_gel": Layout(
        XLSX,
        "GEL",
        {
            "01.10.2026 | Opening balance | 0.00 | GEL": Fact(
                "opening", "2026-10-01", "0.00", "Deposit GEL!A5:D5"
            ),
            "02.10.2026 | Cash paid in | 2,000.00 | GEL": Fact(
                "cash_in", "2026-10-02", "2000.00", "Deposit GEL!A6:D6"
            ),
            "31.10.2026 | Interest | 20.00 | GEL": Fact(
                "interest", "2026-10-31", "20.00", "Deposit GEL!A7:D7"
            ),
            "31.10.2026 | Closing balance | 2,020.00 | GEL": Fact(
                "closing", "2026-10-31", "2020.00", "Deposit GEL!A8:D8"
            ),
        },
        {"sheet": "Deposit GEL", "cell_range": "A8:D8", "row_start": 8, "row_end": 8},
    ),
    "bank_c_card_eur": Layout(
        "application/pdf",
        "EUR",
        {
            "01/11/2026 | Opening balance | 220.00 | EUR": Fact(
                "opening", "2026-11-01", "220.00", "p1-tbl1-r2"
            ),
            "06/11/2026 | Shop refund | 35.00 | EUR": Fact(
                "cash_in", "2026-11-06", "35.00", "p1-tbl1-r3"
            ),
            "14/11/2026 | Train ticket | (62.40) | EUR": Fact(
                "cash_out", "2026-11-14", "-62.40", "p1-tbl1-r4"
            ),
            "22/11/2026 | Card fee | (1.60) | EUR": Fact(
                "fee", "2026-11-22", "-1.60", "p2-tbl1-r2"
            ),
            "30/11/2026 | Closing balance | 191.00 | EUR": Fact(
                "closing", "2026-11-30", "191.00", "p2-tbl1-r3"
            ),
        },
        {
            "page": 2,
            "bbox": {"x0": "60.0", "y0": "737.9", "x1": "491.1", "y1": "747.9"},
        },
    ),
    "bank_d_scan_gbp": Layout(
        "application/pdf",
        "GBP",
        {
            "01.11.2026 | Opening balance | 80.00 | GBP": Fact(
                "opening", "2026-11-01", "80.00", "p1-tbl1-r2"
            ),
            "09.11.2026 | Cash paid in | 120.00 | GBP": Fact(
                "cash_in", "2026-11-09", "120.00", "p1-tbl1-r3"
            ),
            "18.11.2026 | Cash withdrawal | -50.00 | GBP": Fact(
                "cash_out", "2026-11-18", "-50.00", "p1-tbl1-r4"
            ),
            "30.11.2026 | Closing balance | 150.00 | GBP": Fact(
                "closing", "2026-11-30", "150.00", "p1-tbl1-r5"
            ),
        },
        {
            "page": 1,
            "bbox": {"x0": "59.5", "y0": "608.1", "x1": "491.3", "y1": "619.9"},
        },
    ),
}
each_layout = pytest.mark.parametrize("name", LAYOUTS)


@dataclass(frozen=True, slots=True)
class Owner:
    client: TestClient
    headers: dict[str, str]
    extractor: ControlledExtractor
    bank: str

    def get(self, path: str, **params: str) -> Any:
        response = self.client.get(path, params=params, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def account(self, label: str, *currencies: str) -> str:
        """One whose opening day is unknown, as before its first statement."""
        body = {
            "kind": "bank",
            "label": label,
            "tracking_mode": "ledger",
            "institution_id": self.bank,
            "currencies": currencies,
        }
        response = self.client.post(ACCOUNTS, json=body, headers=self.headers)
        assert response.status_code == 201, response.text
        account_id: str = response.json()["id"]
        return account_id

    def imported(self, name: str) -> str:
        """The import of the statement, once the extractor is done with it. The
        upload says nothing of its bank or its account."""
        import_id = upload_statement(self.client, self.headers, name)
        self.extractor.fixture = name
        response = self.extractor.run()
        assert response.status_code == 200, response.text
        assert self.extractor.job_id() == import_id
        return import_id

    def items(self, import_id: str) -> list[Json]:
        return items_of(self.client, self.headers, import_id)

    def review(self, import_id: str, item: Json, **change: object) -> Json:
        return review(self.client, self.headers, import_id, item, **change)

    def commit(self, import_id: str) -> Json:
        return committed(self.client, self.headers, import_id)

    def accepted(self, name: str, account_id: str) -> str:
        """The import of a statement of one account, mapped to ``account_id``, with
        its opening balance adopted, and committed."""
        import_id = self.imported(name)
        opening = self.items(import_id)[0]
        self.review(
            import_id,
            opening,
            account_id=account_id,
            decision="create",
            adopt_as_opening=True,
        )
        self.commit(import_id)
        return import_id

    def currency_of(self, asset_id: str) -> str:
        [code] = {
            code
            for code in ("CAD", "EUR", "GBP", "GEL", "USD")
            for asset in self.get(ASSETS, identifier=code)
            if asset["id"] == asset_id
        }
        return code

    def held(self, account_id: str, as_of: str) -> dict[str, Decimal]:
        """The account's balances by currency."""
        found = self.get(POSITIONS, as_of=as_of, account_id=account_id)
        return {
            self.currency_of(position["asset_id"]): Decimal(position["quantity"])
            for position in found["positions"]
        }

    def operations(self) -> list[Json]:
        """Each with its evidence, by the day it occurred on."""
        listed = self.get(OPERATIONS)["items"]
        return sorted(
            (self.get(f"{OPERATIONS}/{found['id']}") for found in listed),
            key=lambda operation: operation["occurred_on"],
        )

    def original(self, import_id: str) -> httpx2.Response:
        return self.client.get(f"{IMPORTS}/{import_id}/file", headers=self.headers)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    headers = identity_provider.bearer("alice")
    bank = {"name": "Bank A", "type": "bank", "country": "GE"}
    response = client.post(INSTITUTIONS, json=bank, headers=headers)
    assert response.status_code == 201, response.text
    extractor = ControlledExtractor(client, identity_provider.service_token())
    return Owner(client, headers, extractor, response.json()["id"])


def evidence_of(record: Json, field: str) -> Json:
    """The one fragment that supports the field of the record or the item."""
    [found] = [each for each in record["evidence"] if field in each["fields"]]
    evidence: Json = found
    return evidence


def row_of(record: Json, kind: str) -> Json:
    """The one row that supports the record's ``kind``, its date, its amount and its
    currency."""
    row = evidence_of(record, kind)
    assert {"booked_on", "amount", "currency"} <= set(row["fields"])
    return row


@each_layout
def test_every_accepted_fact_is_traced_to_its_row_in_the_statement(
    alice: Owner, name: str
) -> None:
    """Its type, date, amount and currency all cite the row that states them."""
    layout = LAYOUTS[name]
    account_id = alice.account("Current", layout.currency)

    import_id = alice.accepted(name, account_id)

    accepted: dict[str, Fact] = {}
    for operation in alice.operations():
        [leg] = operation["movements"]
        row = row_of(operation, "type")
        accepted[row["excerpt"]] = Fact(
            operation["type"],
            operation["occurred_on"],
            f"{Decimal(leg['quantity']):.2f}",
            row["locator"],
        )
        assert alice.currency_of(leg["asset_id"]) == layout.currency
        assert row["import_id"] == import_id
    opening, closing = alice.get(SNAPSHOTS, account_id=account_id)
    # It is of the end of the day before the one that the statement opens on.
    opens_on = str(date.fromisoformat(opening["observed_on"]) + timedelta(days=1))
    for kind, on, snapshot in (
        ("opening", opens_on, opening),
        ("closing", closing["observed_on"], closing),
    ):
        row = row_of(snapshot, "balance_role")
        accepted[row["excerpt"]] = Fact(
            kind, on, f"{Decimal(snapshot['quantity']):.2f}", row["locator"]
        )
        assert alice.currency_of(snapshot["asset_id"]) == layout.currency
        assert row["import_id"] == import_id
    assert accepted == layout.facts


@each_layout
def test_a_fact_names_its_place_in_the_terms_of_its_format(
    alice: Owner, name: str
) -> None:
    """Rows of a CSV, cells of a sheet, or a box on a page."""
    layout = LAYOUTS[name]
    import_id = alice.imported(name)

    closing = evidence_of(alice.items(import_id)[-1], "amount")

    nowhere = dict.fromkeys(
        ("page", "bbox", "sheet", "cell_range", "row_start", "row_end")
    )
    assert closing["locator"] == [*layout.facts.values()][-1].locator
    assert {field: closing[field] for field in nowhere} == {**nowhere, **layout.place}


@each_layout
def test_a_download_has_the_content_type_that_was_detected(
    alice: Owner, name: str
) -> None:
    """Whatever the upload called its file."""
    response = alice.client.post(
        IMPORTS,
        files={"file": ("statement.bin", statement(name), "text/plain")},
        headers=alice.headers,
    )
    import_id = response.json()["import_id"]
    undetected = alice.original(import_id)
    alice.extractor.fixture = name

    alice.extractor.run()

    original = alice.original(import_id)
    assert undetected.headers["Content-Type"] == "application/octet-stream"
    assert original.headers["Content-Type"] == LAYOUTS[name].content_type
    assert original.content == statement(name)


@each_layout
def test_a_statement_reconciles_once_its_account_is_mapped(
    alice: Owner, name: str
) -> None:
    """The mapping is all that the owner has to add. No item is in doubt."""
    import_id = alice.imported(name)
    items = alice.items(import_id)
    codes = [[issue["code"] for issue in item["issues"]] for item in items]

    alice.review(
        import_id,
        items[0],
        account_id=alice.account("Current", LAYOUTS[name].currency),
    )

    assert codes == [["account_unmapped"]] * len(LAYOUTS[name].facts)
    assert all(
        item["issues"] == [] and item["proposal"]["decision"] == "create"
        for item in alice.items(import_id)
    )


def test_a_statement_without_a_bank_waits_only_for_its_account(alice: Owner) -> None:
    import_id = alice.imported(NO_BANK_HINT)

    items = alice.items(import_id)

    assert [item["account"]["account_id"] for item in items] == [None] * 4
    assert {item["account"]["label"] for item in items} == {"Everyday account 2201"}
    refused = send_commit(alice.client, alice.headers, import_id)
    assert refused.status_code == 409
    assert refused.json()["error"]["item_ids"] == [item["id"] for item in items]


def test_an_opening_balance_waits_for_the_owner_to_confirm_it(alice: Owner) -> None:
    """It stays in the draft, through the mapping too, and only the commit records
    it."""
    account_id = alice.account("Current", "EUR")
    import_id = alice.imported(NO_BANK_HINT)
    extracted = alice.items(import_id)[0]

    alice.review(import_id, alice.items(import_id)[-1], account_id=account_id)

    waiting = alice.items(import_id)[0]
    assert (waiting["status"], waiting["fields"]) == ("pending", extracted["fields"])
    assert (waiting["fields"]["balance_role"], waiting["fields"]["amount"]) == (
        "opening",
        "350.00",
    )
    assert alice.get(SNAPSHOTS, account_id=account_id) == []
    assert alice.held(account_id, "2026-11-30") == {}

    alice.review(import_id, waiting, decision="create", adopt_as_opening=True)
    alice.commit(import_id)

    opening = alice.get(SNAPSHOTS, account_id=account_id)[0]
    assert (opening["purpose"], opening["observed_on"]) == ("opening", "2026-10-31")
    assert Decimal(opening["quantity"]) == Decimal(350)
    assert alice.held(account_id, "2026-11-30") == {"EUR": Decimal("1515.70")}


@pytest.fixture
def mapped(alice: Owner) -> tuple[str, str, str]:
    """The statement of two accounts in review, with both mapped: its import, the
    current account and the savings account."""
    import_id = alice.imported(TWO_ACCOUNTS)
    current, savings = alice.account("Current", "GEL"), alice.account("Savings", "GEL")
    items = alice.items(import_id)
    for label, account_id in (("Current", current), ("Savings", savings)):
        named = [item for item in items if item["account"]["label"].startswith(label)]
        alice.review(import_id, named[0], account_id=account_id)
    return import_id, current, savings


def test_a_repeated_header_is_no_item_and_parts_no_account(
    alice: Owner, mapped: tuple[str, str, str]
) -> None:
    """The header stands above each account's rows and once more among the first
    one's, where a chunk ends too. Each account still reconciles whole."""
    import_id, current, savings = mapped

    items = alice.items(import_id)

    assert [
        (item["account"]["account_id"], evidence_of(item, "amount")["locator"])
        for item in items
    ] == [
        (current, "Statement!A5:D5"),
        (current, "Statement!A6:E6"),
        (current, "Statement!A7:E7"),
        (current, "Statement!A9:E9"),
        (current, "Statement!A10:D10"),
        (savings, "Statement!A14:D14"),
        (savings, "Statement!A15:E15"),
        (savings, "Statement!A16:E16"),
        (savings, "Statement!A17:D17"),
    ]
    assert [item["issues"] for item in items] == [[]] * 9


def test_a_statement_of_two_accounts_posts_to_each_and_one_transfer_between_them(
    alice: Owner, mapped: tuple[str, str, str]
) -> None:
    import_id, current, savings = mapped
    for item in alice.items(import_id):
        if item["fields"]["balance_role"] == "opening":
            alice.review(import_id, item, decision="create", adopt_as_opening=True)

    alice.commit(import_id)

    assert alice.held(current, "2026-11-30") == {"GEL": Decimal(1300)}
    assert alice.held(savings, "2026-11-30") == {"GEL": Decimal(5418)}
    operations = alice.operations()
    assert [operation["type"] for operation in operations] == [
        "cash_in",
        "cash_out",
        "transfer",
        "interest",
    ]
    assert {
        evidence["locator"]
        for evidence in operations[2]["evidence"]
        if "amount" in evidence["fields"]
    } == {"Statement!A9:E9", "Statement!A15:E15"}


def test_an_ambiguous_currency_is_shown_and_blocks_the_commit(alice: Owner) -> None:
    """Every amount is in "$", which names no currency."""
    import_id = alice.imported(AMBIGUOUS_CURRENCY)
    items = alice.items(import_id)
    alice.review(import_id, items[0], account_id=alice.account("Travel", "CAD"))

    items = alice.items(import_id)
    refused = send_commit(alice.client, alice.headers, import_id)

    for item in items:
        assert item["fields"]["currency"] is None
        assert evidence_of(item, "amount")["excerpt"].endswith(" | $")
        [ambiguous] = [
            issue for issue in item["issues"] if issue["severity"] == "blocking"
        ]
        assert (ambiguous["code"], ambiguous["fields"]) == (
            "currency_ambiguous",
            ["currency"],
        )
    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == "unresolved_items"
    assert refused.json()["error"]["item_ids"] == [item["id"] for item in items]


def test_the_owner_names_the_ambiguous_currency_and_the_statement_reconciles(
    alice: Owner,
) -> None:
    """The dollars are Canadian, which only the owner knows."""
    account_id = alice.account("Travel", "CAD")
    import_id = alice.imported(AMBIGUOUS_CURRENCY)
    opening, *others = alice.items(import_id)
    alice.review(
        import_id,
        opening,
        account_id=account_id,
        edits={"currency": "CAD"},
        decision="create",
        adopt_as_opening=True,
    )
    for item in others:
        alice.review(import_id, item, edits={"currency": "CAD"})

    reviewed = alice.items(import_id)
    alice.commit(import_id)

    assert [
        (item["fields"]["currency"], item["edits"], item["issues"]) for item in reviewed
    ] == [(None, {"currency": "CAD"}, [])] * 4
    assert alice.held(account_id, "2026-11-30") == {"CAD": Decimal(130)}


def test_an_unreadable_statement_fails_with_what_its_owner_can_do(
    alice: Owner,
) -> None:
    import_id = alice.imported(PASSWORD_PROTECTED)

    found = alice.get(f"{IMPORTS}/{import_id}")

    assert (found["stage"], found["failure_reason"], found["failure_detail"]) == (
        "failed",
        "password_protected",
        "The file is encrypted. Remove the password and upload it again.",
    )
    assert alice.items(import_id) == []
    original = alice.original(import_id)
    assert (original.status_code, original.content) == (
        200,
        statement(PASSWORD_PROTECTED),
    )
    # Nothing detected a format.
    assert original.headers["Content-Type"] == "application/octet-stream"
