"""Upgrading a database that already has users to revision 0006, where Keycloak's
identities replace logins, passwords, sessions and personal tokens
(docs/operations.md#upgrading-to-keycloak).

Before 0006 a user had a login and a password hash, and could hold sessions and
tokens. Every user keeps its ID, status and data, and an administrator links
each one to an identity.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.auth.identity import AuthenticatedIdentity
from src.auth.service import link_identity, list_users, user_for
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
ROLES = frozenset({"portled-user"})
CLIENT = "portled-swagger"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
CREDENTIAL_TABLES = ("sessions", "api_tokens", "login_throttle")


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    """A database for one test, at revision 0005."""
    unmigrated_database.migrate("0005")
    return unmigrated_database


async def engine_for(database: WorkerDatabase, role: str) -> AsyncIterator[AsyncEngine]:
    engine = create_database_engine(database.settings_for(role))
    yield engine
    await engine.dispose()


@pytest.fixture
async def uow(database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    """Transactions as ``portled_api`` on that database."""
    async for engine in engine_for(database, "portled_api"):
        yield UnitOfWork(engine)


@pytest.fixture
async def migrator_uow(database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    async for engine in engine_for(database, "portled_migrator"):
        yield UnitOfWork(engine)


async def add_user_before_0006(uow: UnitOfWork, login: str, status: str) -> OwnerId:
    """Write a user as revision 0005 had one, with its settings, a session and a
    personal token."""
    owner = OwnerId(new_id())
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.users"
                " (id, login, login_normalized, password_hash, status)"
                " VALUES (:id, :login, :login, '$argon2id$v=19$not-a-real-hash', :status)"
            ),
            {"id": owner, "login": login, "status": status},
        )
        await session.execute(
            text(
                "INSERT INTO portled.owner_settings"
                " (owner_id, display_currency, goal_currency, spending_currency)"
                " VALUES (:id, 'GEL', 'USD', 'RUB')"
            ),
            {"id": owner},
        )
        times = {"now": NOW, "later": NOW + timedelta(days=1)}
        await session.execute(
            text(
                "INSERT INTO portled.sessions"
                " (owner_id, secret_digest, created_at, expires_at, last_seen_at)"
                " VALUES (:id, :digest, :now, :later, :now)"
            ),
            {"id": owner, "digest": new_id().bytes, **times},
        )
        await session.execute(
            text(
                "INSERT INTO portled.api_tokens"
                " (owner_id, name, secret_digest, created_at, expires_at)"
                " VALUES (:id, 'laptop', :digest, :now, :later)"
            ),
            {"id": owner, "digest": new_id().bytes, **times},
        )
    return owner


async def tables_in(uow: UnitOfWork) -> set[str]:
    async with uow.system_transaction() as session:
        return set(
            await session.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'portled'")
            )
        )


async def test_users_keep_their_id_status_and_settings_and_wait_to_be_linked(
    database: WorkerDatabase, uow: UnitOfWork, migrator_uow: UnitOfWork
) -> None:
    alice = await add_user_before_0006(uow, "alice", "active")
    boris = await add_user_before_0006(uow, "boris", "disabled")

    database.migrate()

    summaries = {user.user_id: user for user in await list_users(migrator_uow)}
    assert [
        (summaries[owner].legacy_login, summaries[owner].status)
        for owner in (alice, boris)
    ] == [("alice", "active"), ("boris", "disabled")]
    assert summaries[alice].identity_issuer is None
    assert summaries[alice].identity_subject is None
    async with uow.owner_transaction(alice) as session:
        settings = (
            await session.execute(
                select(
                    owner_settings.c.display_currency,
                    owner_settings.c.goal_currency,
                    owner_settings.c.spending_currency,
                )
            )
        ).one()
    assert tuple(settings) == ("GEL", "USD", "RUB")


async def test_passwords_sessions_and_tokens_are_gone(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    await add_user_before_0006(uow, "alice", "active")

    database.migrate()

    assert (await tables_in(uow)).isdisjoint(CREDENTIAL_TABLES)
    async with uow.system_transaction() as session:
        columns = set(
            await session.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = 'portled' AND table_name = 'users'"
                )
            )
        )
    assert columns.isdisjoint({"login", "login_normalized", "password_hash"})


async def test_a_linked_user_signs_in_with_its_identity_and_keeps_its_data(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    alice = await add_user_before_0006(uow, "alice", "active")
    database.migrate()
    identity = AuthenticatedIdentity(ISSUER, f"alice-{new_id()}", ROLES, CLIENT)

    await link_identity(uow, alice, ISSUER, identity.subject)

    assert await user_for(uow, identity) == alice


async def test_the_downgrade_returns_to_0005_and_keeps_every_user(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    alice = await add_user_before_0006(uow, "alice", "active")
    database.migrate()
    newcomer = await user_for(
        uow, AuthenticatedIdentity(ISSUER, f"n-{new_id()}", ROLES, CLIENT)
    )

    database.downgrade("0005")

    assert (await tables_in(uow)).issuperset(CREDENTIAL_TABLES)
    logins: dict[OwnerId, tuple[object, ...]] = {}
    for owner in (alice, newcomer):
        async with uow.owner_transaction(owner) as session:
            row = (
                await session.execute(
                    text("SELECT login_normalized, password_hash FROM portled.users")
                )
            ).one()
        logins[owner] = (row.login_normalized, row.password_hash[:10])
    # A hash revision 0005 reads as a wrong password, not as a broken one.
    assert logins == {
        alice: ("alice", "$argon2id$"),
        newcomer: (f"user-{newcomer.hex}", "$argon2id$"),
    }

    database.migrate()

    async with uow.owner_transaction(alice) as session:
        assert await session.scalar(select(users.c.id)) == alice
