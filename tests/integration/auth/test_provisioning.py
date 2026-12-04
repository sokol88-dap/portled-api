"""The local user of an identity: made on its first request, once, and never
merged with another identity's (docs/security.md#local-users)."""

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation, UniqueViolation
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.auth.signing_keys import MIN_REFRESH_INTERVAL
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.clock import FixedClock
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider

ME = "/api/v1/auth/me"
ISSUER = "https://identity.example/realms/portled"
ROLES = frozenset({"portled-user"})
CLIENT = "portled-swagger"
# Races repeat, to make an ordering they would otherwise miss more likely
# (docs/testing.md#concurrency-tests).
RACES = 20
RACERS = 4


def me(client: TestClient, provider: IdentityProvider, subject: str) -> str:
    response = client.get(ME, headers=provider.bearer(subject))
    assert response.status_code == 200, response.text
    owner: str = response.json()["id"]
    return owner


def test_the_first_request_makes_a_user_with_the_default_settings(
    client: TestClient, identity_provider: IdentityProvider, api_uow: UnitOfWork
) -> None:
    owner = OwnerId(UUID(me(client, identity_provider, "alice-subject")))

    with api_uow.owner_transaction(owner) as session:
        user = session.execute(select(users)).one()
        settings = session.execute(
            select(
                owner_settings.c.display_currency,
                owner_settings.c.goal_currency,
                owner_settings.c.spending_currency,
                owner_settings.c.spending_country,
            )
        ).one()
    assert (user.id, user.identity_issuer, user.identity_subject, user.status) == (
        owner,
        identity_provider.issuer,
        "alice-subject",
        "active",
    )
    assert tuple(settings) == ("USD", "USD", None, None)


def test_later_requests_reach_the_same_user(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    first = me(client, identity_provider, "alice-subject")
    # A key the API hasn't seen is looked for at most once per interval.
    clock.advance(MIN_REFRESH_INTERVAL)
    identity_provider.rotate()

    assert me(client, identity_provider, "alice-subject") == first


def test_two_identities_get_two_users(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    alice = me(client, identity_provider, "alice-subject")
    boris = me(client, identity_provider, "boris-subject")

    assert alice != boris


def test_the_same_subject_at_another_issuer_is_another_identity(
    api_uow: UnitOfWork,
) -> None:
    here = AuthenticatedIdentity(ISSUER, f"shared-{new_id()}", ROLES, CLIENT)
    elsewhere = AuthenticatedIdentity(f"{ISSUER}-b", here.subject, ROLES, CLIENT)

    assert user_for(api_uow, here) != user_for(api_uow, elsewhere)


def test_an_email_address_never_links_two_identities(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    """Two identities with one address are two people as far as Portled knows.
    Linking is an administrator's decision (docs/operations.md#linking-an-identity)."""
    claims = {"email": "alice@example.test", "email_verified": True}
    owners = {
        client.get(
            ME,
            headers={
                "Authorization": "Bearer "
                + identity_provider.access_token(subject, claims=claims)
            },
        ).json()["id"]
        for subject in ("alice-subject", "alice-again-subject")
    }

    assert len(owners) == 2


def race(first_request: Callable[[], None]) -> None:
    """Run ``first_request`` in ``RACERS`` threads, which it releases together."""
    threads = [threading.Thread(target=first_request) for _ in range(RACERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def provision_at_once(
    uow: UnitOfWork, identity: AuthenticatedIdentity
) -> list[OwnerId]:
    """The users that ``RACERS`` first requests of ``identity`` get, all at once."""
    barrier = threading.Barrier(RACERS)
    owners: list[OwnerId] = []

    def first_request() -> None:
        barrier.wait()
        owners.append(user_for(uow, identity))

    race(first_request)
    return owners


def test_concurrent_first_requests_make_one_user(api_uow: UnitOfWork) -> None:
    for attempt in range(RACES):
        identity = AuthenticatedIdentity(ISSUER, f"racer-{new_id()}", ROLES, CLIENT)

        owners = provision_at_once(api_uow, identity)

        assert len(owners) == RACERS, f"race {attempt}"
        assert len(set(owners)) == 1, f"race {attempt}"


def test_concurrent_first_requests_over_http_get_one_user(
    live_server: str, identity_provider: IdentityProvider
) -> None:
    token = identity_provider.access_token(f"racer-{new_id()}")
    barrier = threading.Barrier(RACERS)
    owners: list[str] = []

    def first_request() -> None:
        barrier.wait()
        response = httpx2.get(
            f"{live_server}{ME}", headers={"Authorization": f"Bearer {token}"}
        )
        owners.append(response.json()["id"])

    race(first_request)

    assert len(owners) == RACERS
    assert len(set(owners)) == 1


def test_the_database_refuses_a_second_user_for_one_identity(
    api_uow: UnitOfWork,
) -> None:
    """The unique index sees every owner's rows, including those the row policy
    hides from the transaction that inserts."""
    identity = AuthenticatedIdentity(ISSUER, f"taken-{new_id()}", ROLES, CLIENT)
    user_for(api_uow, identity)
    second = OwnerId(new_id())

    with (
        pytest.raises(IntegrityError) as refused,
        api_uow.owner_transaction(second) as session,
    ):
        session.execute(
            insert(users).values(
                id=second, identity_issuer=ISSUER, identity_subject=identity.subject
            )
        )

    assert isinstance(refused.value.orig, UniqueViolation)


def test_the_database_refuses_half_an_identity(api_uow: UnitOfWork) -> None:
    user_id = OwnerId(new_id())

    with (
        pytest.raises(IntegrityError) as refused,
        api_uow.owner_transaction(user_id) as session,
    ):
        session.execute(insert(users).values(id=user_id, identity_issuer=ISSUER))

    assert isinstance(refused.value.orig, CheckViolation)
