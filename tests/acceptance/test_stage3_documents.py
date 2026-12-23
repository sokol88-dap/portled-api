"""Stage 3's outcome, and the automated twin of its demo. Today is 1 December 2026.

Alice uploads Bank A's deposit statement, an XLSX, while no extractor runs. The
controlled extractor then drains the queue once, she maps the statement's account and
commits it, and each operation leads back to the file.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from support.controlled_extractor import ControlledExtractor, statement
from support.drafts import (
    IMPORTS,
    committed,
    items_of,
    review,
    upload_statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

API = "/api/v1"
INSTITUTIONS = f"{API}/institutions"
ACCOUNTS = f"{API}/accounts"
SETTINGS = f"{API}/settings"
OPERATIONS = f"{API}/operations"
POSITIONS = f"{API}/positions"
SNAPSHOTS = f"{API}/balance-snapshots"
STATEMENT = "bank_a_deposit_gel"

type Json = dict[str, Any]


def ok(response: httpx2.Response) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


@dataclass(frozen=True, slots=True)
class Demo:
    """Alice's deposit at Bank A, opened on 1 October, and its statement, uploaded
    with cloud processing allowed. The extractor's model is outside this PC."""

    client: TestClient
    headers: dict[str, str]
    extractor: ControlledExtractor
    deposit: str
    import_id: str

    def get(self, path: str, **params: str) -> Any:
        return ok(self.client.get(path, params=params, headers=self.headers))

    def imported(self) -> Json:
        found: Json = self.get(f"{IMPORTS}/{self.import_id}")
        return found

    def original(self) -> httpx2.Response:
        return self.client.get(f"{IMPORTS}/{self.import_id}/file", headers=self.headers)

    def items(self) -> list[Json]:
        return items_of(self.client, self.headers, self.import_id)

    def drain(self) -> int:
        """Run the extractor once, until the queue is empty. Returns how many jobs it
        did."""
        jobs = 0
        while self.extractor.claim().status_code == 200:
            ok(self.extractor.run())
            jobs += 1
        return jobs

    def commit(self) -> Json:
        """Map the statement's account, then commit."""
        review(
            self.client,
            self.headers,
            self.import_id,
            self.items()[0],
            account_id=self.deposit,
        )
        return committed(self.client, self.headers, self.import_id)


@pytest.fixture
def demo(client: TestClient, identity_provider: IdentityProvider) -> Demo:
    headers = identity_provider.bearer("alice")

    def post(path: str, body: Json) -> str:
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 201, response.text
        id_: str = response.json()["id"]
        return id_

    ok(client.patch(SETTINGS, json={"allow_cloud_processing": True}, headers=headers))
    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    deposit = post(
        ACCOUNTS,
        {
            "kind": "term_deposit",
            "label": "Term deposit 57",
            "tracking_mode": "ledger",
            "institution_id": bank,
            "currencies": ["GEL"],
            "opened_on": "2026-10-01",
        },
    )
    extractor = ControlledExtractor(
        client,
        identity_provider.service_token(),
        inference_location="external",
        fixture=STATEMENT,
    )
    import_id = upload_statement(client, headers, STATEMENT)
    return Demo(client, headers, extractor, deposit, import_id)


def test_with_the_extractor_stopped_the_upload_waits_and_downloads(
    demo: Demo,
) -> None:
    assert demo.imported()["stage"] == "queued"
    assert demo.original().content == statement(STATEMENT)
    assert demo.client.get("/health/ready").status_code == 200


def test_one_drain_takes_the_statement_to_review(demo: Demo) -> None:
    done = demo.drain()

    assert done == 1
    assert demo.imported()["stage"] == "review"
    assert [
        (
            item["fields"]["type"] or item["fields"]["balance_role"],
            item["fields"]["booked_on"],
            item["fields"]["amount"],
            item["fields"]["currency"],
            [issue["code"] for issue in item["issues"]],
        )
        for item in demo.items()
    ] == [
        ("opening", "2026-10-01", "0.00", "GEL", ["account_unmapped"]),
        ("cash_in", "2026-10-02", "2000.00", "GEL", ["account_unmapped"]),
        ("interest", "2026-10-31", "20.00", "GEL", ["account_unmapped"]),
        ("closing", "2026-10-31", "2020.00", "GEL", ["account_unmapped"]),
    ]


def test_the_mapped_statement_commits_and_its_balance_adds_up(demo: Demo) -> None:
    demo.drain()

    result = demo.commit()

    assert (result["created"], result["linked"], result["skipped"]) == (4, 0, 0)
    assert demo.imported()["stage"] == "committed"
    [position] = demo.get(POSITIONS, as_of="2026-10-31")["positions"]
    assert position["holder"] == {"kind": "account", "account_id": demo.deposit}
    assert Decimal(position["quantity"]) == Decimal(2020)
    closing = demo.get(SNAPSHOTS, account_id=demo.deposit)[-1]
    assert Decimal(closing["reconciliation"]["stated"]) == Decimal(2020)
    assert Decimal(closing["reconciliation"]["difference"]) == Decimal(0)


def test_an_operation_leads_back_to_its_cells_and_the_original(demo: Demo) -> None:
    demo.drain()
    result = demo.commit()

    operations = [demo.get(f"{OPERATIONS}/{id_}") for id_ in result["operation_ids"]]

    [interest] = [found for found in operations if found["type"] == "interest"]
    [row] = [found for found in interest["evidence"] if "amount" in found["fields"]]
    assert (row["sheet"], row["cell_range"], row["excerpt"]) == (
        "Deposit GEL",
        "A7:D7",
        "31.10.2026 | Interest | 20.00 | GEL",
    )
    original = demo.client.get(row["file_url"], headers=demo.headers)
    assert (original.status_code, original.content) == (200, statement(STATEMENT))
    assert original.headers["Content-Type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
