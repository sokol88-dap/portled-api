"""Income that names its related asset, and charges booked apart from the operation
they relate to (docs/accounting.md#related-operations)."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger.tables import (
    operation_components,
    operation_links,
    operation_revisions,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
PAID_ON = "2026-11-02"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class Link:
    """An ``operation_links`` row, by the revision number that wrote it."""

    revision: int
    related_operation_id: UUID
    component_id: UUID | None
    relation: str


@dataclass(frozen=True, slots=True)
class Brokerage:
    """One owner's account at Broker B, paid dividends in dollars on Share S."""

    client: TestClient
    uow: UnitOfWork
    headers: dict[str, str]
    owner: OwnerId
    account: str
    usd: str
    share: str

    def post(self, body: Json) -> httpx2.Response:
        return self.client.post(OPERATIONS, json=body, headers=self.headers)

    def correct(self, operation_id: str, body: Json) -> httpx2.Response:
        return self.client.post(
            f"{OPERATIONS}/{operation_id}/corrections", json=body, headers=self.headers
        )

    def operation_ids(self) -> list[str]:
        listed = self.client.get(OPERATIONS, headers=self.headers).json()
        return [operation["id"] for operation in listed["items"]]

    def dividend(self, **changes: object) -> Json:
        """100 dollars credited, with 15 withheld that the broker books apart."""
        return {
            "type": "dividend",
            "account_id": self.account,
            "asset_id": self.usd,
            "net_amount": "100",
            "booked_on": PAID_ON,
            "components": {
                "gross": {"asset_id": self.usd, "amount": "100"},
                "withholding": [{"asset_id": self.usd, "amount": "15"}],
            },
            **changes,
        }

    def charge(
        self, related: str, kind: str = "tax_withheld", amount: str = "15"
    ) -> Json:
        return {
            "type": kind,
            "account_id": self.account,
            "asset_id": self.usd,
            "amount": amount,
            "booked_on": PAID_ON,
            "related_operation_id": related,
        }

    async def links(self, operation_id: str) -> list[Link]:
        async with self.uow.owner_transaction(self.owner) as session:
            rows = await session.execute(
                select(
                    operation_revisions.c.revision,
                    operation_links.c.related_operation_id,
                    operation_links.c.component_id,
                    operation_links.c.relation,
                )
                .join(
                    operation_revisions,
                    operation_revisions.c.id == operation_links.c.revision_id,
                )
                .where(operation_links.c.operation_id == UUID(operation_id))
                .order_by(operation_revisions.c.revision)
            )
            return [Link(*row) for row in rows]

    async def withholding(self, operation_id: str) -> UUID:
        """The ID of the operation's one disclosed withholding."""
        async with self.uow.owner_transaction(self.owner) as session:
            found = await session.scalars(
                select(operation_components.c.id)
                .join(
                    operation_revisions,
                    operation_revisions.c.id == operation_components.c.revision_id,
                )
                .where(
                    operation_revisions.c.operation_id == UUID(operation_id),
                    operation_components.c.component == "withholding",
                )
            )
            withholding: UUID = found.one()
            return withholding


def open_brokerage(
    client: TestClient, uow: UnitOfWork, headers: dict[str, str]
) -> Brokerage:
    def post(path: str, body: Json) -> str:
        id_: str = created(client.post(path, json=body, headers=headers))["id"]
        return id_

    owner = OwnerId(UUID(client.get("/api/v1/auth/me", headers=headers).json()["id"]))
    broker = post(INSTITUTIONS, {"name": "Broker B", "type": "broker", "country": "GE"})
    account = post(
        ACCOUNTS,
        {
            "kind": "brokerage",
            "label": "Brokerage",
            "tracking_mode": "ledger",
            "institution_id": broker,
            "currencies": ["USD"],
        },
    )
    usd = client.get(ASSETS, params={"identifier": "USD"}, headers=headers).json()
    share = post(ASSETS, {"class": "security", "name": "Share S"})
    return Brokerage(client, uow, headers, owner, account, usd[0]["id"], share)


@pytest.fixture
def alice(
    client: TestClient, api_uow: UnitOfWork, identity_provider: IdentityProvider
) -> Brokerage:
    return open_brokerage(client, api_uow, identity_provider.bearer("alice"))


@pytest.fixture
def boris(
    client: TestClient, api_uow: UnitOfWork, identity_provider: IdentityProvider
) -> Brokerage:
    return open_brokerage(client, api_uow, identity_provider.bearer("boris"))


@pytest.mark.parametrize("kind", ["dividend", "interest"])
async def test_income_keeps_the_related_asset_it_names(
    alice: Brokerage, kind: str
) -> None:
    posted = created(
        alice.post(alice.dividend(type=kind, related_asset_id=alice.share))
    )

    found = alice.client.get(f"{OPERATIONS}/{posted['id']}", headers=alice.headers)

    [original] = found.json()["revisions"]
    assert original["payload"]["related_asset_id"] == alice.share


@pytest.mark.parametrize("whose", ["boris", "nobody"])
async def test_a_related_asset_the_owner_does_not_have_gets_404_and_posts_nothing(
    alice: Brokerage, boris: Brokerage, whose: str
) -> None:
    asset = boris.share if whose == "boris" else str(new_id())

    response = alice.post(alice.dividend(related_asset_id=asset))

    assert response.status_code == 404, response.text
    assert response.json()["error"]["reason"] == "not_found"
    assert alice.operation_ids() == []


async def test_a_charge_links_the_component_of_its_kind_asset_and_amount(
    alice: Brokerage,
) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]

    withheld = created(alice.post(alice.charge(dividend)))["id"]

    assert await alice.links(withheld) == [
        Link(1, UUID(dividend), await alice.withholding(dividend), "booked_separately")
    ]


@pytest.mark.parametrize(
    ("kind", "amount"),
    [("fee", "15"), ("tax_withheld", "14")],
    ids=["another-kind", "another-amount"],
)
async def test_a_charge_that_matches_no_component_is_linked_without_one(
    alice: Brokerage, kind: str, amount: str
) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]

    charged = created(alice.post(alice.charge(dividend, kind, amount)))["id"]

    assert await alice.links(charged) == [
        Link(1, UUID(dividend), None, "booked_separately")
    ]


async def test_a_component_is_booked_by_one_charge_only(alice: Brokerage) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]

    first = created(alice.post(alice.charge(dividend)))["id"]
    second = created(alice.post(alice.charge(dividend)))["id"]

    assert [link.component_id for link in await alice.links(first)] == [
        await alice.withholding(dividend)
    ]
    assert [link.component_id for link in await alice.links(second)] == [None]


@pytest.mark.parametrize("whose", ["boris", "nobody"])
async def test_a_related_operation_the_owner_does_not_have_gets_404_and_posts_nothing(
    alice: Brokerage, boris: Brokerage, whose: str
) -> None:
    related = (
        created(boris.post(boris.dividend()))["id"]
        if whose == "boris"
        else (str(new_id()))
    )

    response = alice.post(alice.charge(related))

    assert response.status_code == 404, response.text
    assert response.json()["error"]["reason"] == "not_found"
    assert alice.operation_ids() == []


async def test_a_replaced_charge_links_its_new_revision_and_keeps_the_old_link(
    alice: Brokerage,
) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]
    withheld = created(alice.post(alice.charge(dividend)))["id"]
    component = await alice.withholding(dividend)

    created(
        alice.correct(
            withheld,
            {
                "expected_revision": 1,
                "reason": "Booked a day later",
                "replace": {**alice.charge(dividend), "booked_on": "2026-11-03"},
            },
        )
    )

    assert await alice.links(withheld) == [
        Link(1, UUID(dividend), component, "booked_separately"),
        Link(2, UUID(dividend), component, "booked_separately"),
    ]


async def test_voiding_a_charge_frees_its_component_for_another(
    alice: Brokerage,
) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]
    mistaken = created(alice.post(alice.charge(dividend)))["id"]
    void = {"expected_revision": 1, "reason": "Entered twice", "void": True}
    created(alice.correct(mistaken, void))

    withheld = created(alice.post(alice.charge(dividend)))["id"]

    assert [link.component_id for link in await alice.links(withheld)] == [
        await alice.withholding(dividend)
    ]


async def test_a_replacement_naming_another_owners_operation_gets_404_and_changes_nothing(
    alice: Brokerage, boris: Brokerage
) -> None:
    dividend = created(alice.post(alice.dividend()))["id"]
    withheld = created(alice.post(alice.charge(dividend)))["id"]
    boriss = created(boris.post(boris.dividend()))["id"]
    before = alice.client.get(f"{OPERATIONS}/{withheld}", headers=alice.headers).json()

    response = alice.correct(
        withheld,
        {"expected_revision": 1, "reason": "Mine", "replace": alice.charge(boriss)},
    )

    assert response.status_code == 404, response.text
    after = alice.client.get(f"{OPERATIONS}/{withheld}", headers=alice.headers)
    assert after.json() == before
