"""A13 (spec §8): the access lifecycle, with access tokens from the identity provider.

Each person queries positions with their access token. The token checks are also
run against ``GET /auth/me``, which provisions the user. The extraction service's
token reaches only the internal API, and a person's never does.
"""

from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.auth import repository
from src.auth.service import disable_user
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider, SigningKey

ME = "/api/v1/auth/me"
ACCOUNTS = "/api/v1/accounts"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions?as_of=2026-12-01"
PROTECTED = pytest.mark.parametrize(
    "resource", [ME, POSITIONS], ids=["me", "positions"]
)


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def with_token(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def owner_of(client: TestClient, token: str) -> OwnerId:
    response = client.get(ME, headers=with_token(token))
    assert response.status_code == 200, response.text
    return OwnerId(UUID(response.json()["id"]))


async def is_provisioned(uow: UnitOfWork, issuer: str, subject: str) -> bool:
    async with uow.system_transaction() as session:
        return await repository.find_user(session, issuer, subject) is not None


def deposit_cash(client: TestClient, token: str) -> str:
    """A wallet of the token's owner, holding 100 dollars. Returns its ID."""
    wallet = client.post(
        ACCOUNTS,
        json={"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"},
        headers=with_token(token),
    )
    assert wallet.status_code == 201, wallet.text
    cash = {
        "type": "cash_in",
        "account_id": wallet.json()["id"],
        "currency": "USD",
        "quantity": "100",
        "booked_on": "2026-11-02",
    }
    posted = client.post(OPERATIONS, json=cash, headers=with_token(token))
    assert posted.status_code == 201, posted.text
    account_id: str = wallet.json()["id"]
    return account_id


def positions(client: TestClient, token: str) -> list[tuple[str, str]]:
    """Each account and quantity the token's owner holds today."""
    response = client.get(POSITIONS, headers=with_token(token))
    assert response.status_code == 200, response.text
    return [
        (position["holder"]["account_id"], position["quantity"])
        for position in response.json()["positions"]
    ]


@pytest.fixture
def alices_token(identity_provider: IdentityProvider) -> str:
    return identity_provider.access_token("alice-subject")


@pytest.fixture
def boris_token(identity_provider: IdentityProvider) -> str:
    return identity_provider.access_token("boris-subject")


async def test_each_token_reaches_only_its_owners_user_and_rows(
    client: TestClient, api_uow: UnitOfWork, alices_token: str, boris_token: str
) -> None:
    alice, boris = owner_of(client, alices_token), owner_of(client, boris_token)

    seen: dict[OwnerId, tuple[list[UUID], list[UUID]]] = {}
    for owner in (alice, boris):
        async with api_uow.owner_transaction(owner) as session:
            seen[owner] = (
                list(await session.scalars(select(users.c.id))),
                list(await session.scalars(select(owner_settings.c.owner_id))),
            )

    assert alice != boris
    assert seen == {alice: ([alice], [alice]), boris: ([boris], [boris])}


def test_each_token_queries_only_its_owners_positions(
    client: TestClient,
    identity_provider: IdentityProvider,
    alices_token: str,
    boris_token: str,
) -> None:
    alices_wallet = deposit_cash(client, alices_token)
    boriss_wallet = deposit_cash(client, boris_token)
    later_token = identity_provider.access_token("alice-subject")

    held = "100.000000000000000000"
    assert positions(client, alices_token) == [(alices_wallet, held)]
    assert positions(client, later_token) == [(alices_wallet, held)]
    assert positions(client, boris_token) == [(boriss_wallet, held)]


def test_a_second_token_of_the_same_identity_reaches_the_same_user(
    client: TestClient, identity_provider: IdentityProvider, alices_token: str
) -> None:
    later_token = identity_provider.access_token("alice-subject")

    assert owner_of(client, later_token) == owner_of(client, alices_token)


@PROTECTED
def test_a_request_without_credentials_gets_401(
    client: TestClient, resource: str
) -> None:
    assert reason(client.get(resource)) == (401, "not_authenticated")


@PROTECTED
async def test_a_tampered_token_gets_401_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    alices_token: str,
    resource: str,
) -> None:
    header, payload, signature = alices_token.split(".")
    tampered = ".".join([header, payload, signature[:-4] + "AAAA"])

    response = client.get(resource, headers=with_token(tampered))

    assert reason(response) == (401, "invalid_token")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "alice-subject")


@pytest.mark.parametrize(
    ("headers", "claims"),
    [
        (None, {"exp": 1_700_000_000, "iat": 1_699_999_700}),
        (None, {"aud": "another-api"}),
        ({"typ": "JWT"}, {"typ": "ID", "aud": "portled-swagger"}),
    ],
    ids=["expired", "another-audience", "id-token"],
)
@PROTECTED
async def test_a_token_not_valid_for_portled_gets_401_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    headers: dict[str, object] | None,
    claims: dict[str, object],
    resource: str,
) -> None:
    token = identity_provider.access_token(
        "alice-subject", headers=headers, claims=claims
    )

    response = client.get(resource, headers=with_token(token))

    assert reason(response) == (401, "invalid_token")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "alice-subject")


@PROTECTED
async def test_an_identity_without_the_portled_role_gets_403_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    resource: str,
) -> None:
    headers = identity_provider.bearer("carol-subject", roles=["admin"])

    response = client.get(resource, headers=headers)

    assert reason(response) == (403, "access_denied")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "carol-subject")


async def test_disabling_alice_ends_her_access_and_leaves_boris_his(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    alices_token: str,
    boris_token: str,
) -> None:
    deposit_cash(client, alices_token)
    boriss_wallet = deposit_cash(client, boris_token)
    boris = owner_of(client, boris_token)

    await disable_user(api_uow, identity_provider.issuer, "alice-subject")

    for resource in (ME, POSITIONS):
        assert reason(client.get(resource, headers=with_token(alices_token))) == (
            403,
            "account_disabled",
        )
    assert owner_of(client, boris_token) == boris
    assert positions(client, boris_token) == [(boriss_wallet, "100.000000000000000000")]


@PROTECTED
async def test_the_extractors_service_token_gets_403_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    resource: str,
) -> None:
    """Even with the user role: the client decides (ADR-0022)."""
    token = identity_provider.access_token(
        "service-account-subject",
        roles=["portled-extractor", "portled-user"],
        claims={"azp": "portled-doc-extractor", "client_id": "portled-doc-extractor"},
    )

    response = client.get(resource, headers=with_token(token))

    assert reason(response) == (403, "access_denied")
    assert not await is_provisioned(
        api_uow, identity_provider.issuer, "service-account-subject"
    )


async def test_alices_token_gets_403_at_an_internal_endpoint(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    alices_token: str,
) -> None:
    response = ControlledExtractor(client, alices_token).claim()

    assert reason(response) == (403, "access_denied")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "alice-subject")


async def test_invalid_service_credentials_get_401(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    unpublished_key: SigningKey,
) -> None:
    forged = identity_provider.access_token(
        "service-account-subject",
        claims={"azp": "portled-doc-extractor", "roles": ["portled-extractor"]},
        key=unpublished_key,
    )

    response = ControlledExtractor(client, forged).claim()

    assert reason(response) == (401, "invalid_token")
    assert not await is_provisioned(
        api_uow, identity_provider.issuer, "service-account-subject"
    )
