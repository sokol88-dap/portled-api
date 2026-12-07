"""A13, the access lifecycle (spec §8), with access tokens from the identity
provider.

Alice and Boris sign in at the provider, which the stand-in replaces here, and
call the API with their access tokens. tests/smoke/test_oidc_end_to_end.py runs
the same lifecycle against Keycloak. ``GET /api/v1/auth/me`` is the protected
resource until step 2.11 adds ``GET /positions``.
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

if TYPE_CHECKING:
    from conftest import IdentityProvider

ME = "/api/v1/auth/me"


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


def test_a_second_token_of_the_same_identity_reaches_the_same_user(
    client: TestClient, identity_provider: IdentityProvider, alices_token: str
) -> None:
    later_token = identity_provider.access_token("alice-subject")

    assert owner_of(client, later_token) == owner_of(client, alices_token)


def test_a_request_without_credentials_gets_401(client: TestClient) -> None:
    assert reason(client.get(ME)) == (401, "not_authenticated")


async def test_a_tampered_token_gets_401_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    alices_token: str,
) -> None:
    header, payload, signature = alices_token.split(".")
    tampered = ".".join([header, payload, signature[:-4] + "AAAA"])

    response = client.get(ME, headers=with_token(tampered))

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
async def test_a_token_not_valid_for_portled_gets_401_and_creates_no_user(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    headers: dict[str, object] | None,
    claims: dict[str, object],
) -> None:
    token = identity_provider.access_token(
        "alice-subject", headers=headers, claims=claims
    )

    response = client.get(ME, headers=with_token(token))

    assert reason(response) == (401, "invalid_token")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "alice-subject")


async def test_an_identity_without_the_portled_role_gets_403_and_creates_no_user(
    client: TestClient, api_uow: UnitOfWork, identity_provider: IdentityProvider
) -> None:
    headers = identity_provider.bearer("carol-subject", roles=["admin"])

    response = client.get(ME, headers=headers)

    assert reason(response) == (403, "access_denied")
    assert not await is_provisioned(api_uow, identity_provider.issuer, "carol-subject")


async def test_disabling_alice_ends_her_access_and_leaves_boris_his(
    client: TestClient,
    api_uow: UnitOfWork,
    identity_provider: IdentityProvider,
    alices_token: str,
    boris_token: str,
) -> None:
    # Their first requests make both users.
    owner_of(client, alices_token)
    boris = owner_of(client, boris_token)

    # The service function behind the administrator's users disable command.
    await disable_user(api_uow, identity_provider.issuer, "alice-subject")

    assert reason(client.get(ME, headers=with_token(alices_token))) == (
        403,
        "account_disabled",
    )
    assert owner_of(client, boris_token) == boris
