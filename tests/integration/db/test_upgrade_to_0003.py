"""Upgrading a database that already has users to revision 0003
(docs/operations.md#upgrading-an-existing-database).

Before 0003 a user had only an ID and a login, and no password to sign in with.
"""

import subprocess
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text

from src.catalog.tables import owner_settings
from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    """A database for one test, at revision 0002."""
    unmigrated_database.migrate("0002")
    return unmigrated_database


@pytest.fixture
async def uow(database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    """Transactions as ``portled_api`` on that database."""
    engine = create_database_engine(database.settings_for("portled_api"))
    yield UnitOfWork(engine)
    await engine.dispose()


async def add_user_before_0003(uow: UnitOfWork, login: str) -> OwnerId:
    """Write a user as revision 0002 had it. It needed no settings row."""
    owner = OwnerId(new_id())
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text("INSERT INTO portled.users (id, login) VALUES (:id, :login)"),
            {"id": owner, "login": login},
        )
    return owner


async def add_settings_before_0003(uow: UnitOfWork, owner: OwnerId) -> None:
    """Write ``owner``'s settings row as revision 0002 had it."""
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text("INSERT INTO portled.owner_settings (owner_id) VALUES (:id)"),
            {"id": owner},
        )


async def test_users_from_before_0003_are_kept_disabled(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    alice = await add_user_before_0003(uow, "\tAlice\n")
    await add_user_before_0003(uow, "boris")

    database.migrate("0003")

    async with uow.owner_transaction(alice) as session:
        user = (
            await session.execute(
                text(
                    "SELECT id, login, login_normalized, status, disabled_at,"
                    " password_hash FROM portled.users"
                )
            )
        ).one()
    # The login loses its surrounding whitespace, as users create stores it,
    # so a tab or a line break can't split the lines of users list.
    assert (user.id, user.login, user.login_normalized, user.status) == (
        alice,
        "Alice",
        "alice",
        "disabled",
    )
    assert user.disabled_at is not None
    # The hash of a secret nobody kept, so no password signs in as the user.
    assert user.password_hash.startswith("$argon2id$")


async def test_every_owner_from_before_0003_has_usd_settings_with_or_without_a_row(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    with_row = await add_user_before_0003(uow, "alice")
    await add_settings_before_0003(uow, with_row)
    without_row = await add_user_before_0003(uow, "boris")

    database.migrate("0003")

    for owner in (with_row, without_row):
        async with uow.owner_transaction(owner) as session:
            settings = (
                await session.execute(
                    select(
                        owner_settings.c.display_currency,
                        owner_settings.c.goal_currency,
                        owner_settings.c.spending_currency,
                        owner_settings.c.spending_country,
                    )
                )
            ).all()
        assert [tuple(row) for row in settings] == [("USD", "USD", None, None)]


async def test_the_upgrade_leaves_row_level_security_forced_on_both_tables(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    await add_user_before_0003(uow, "alice")

    database.migrate("0003")

    async with uow.system_transaction() as session:
        forced = (
            await session.execute(
                text(
                    "SELECT relname, relforcerowsecurity FROM pg_class"
                    " WHERE oid IN ('portled.users'::regclass,"
                    " 'portled.owner_settings'::regclass)"
                )
            )
        ).all()
    assert dict(tuple(row) for row in forced) == {
        "users": True,
        "owner_settings": True,
    }


@pytest.mark.parametrize(
    "logins, problem",
    [
        (["alice", "Alice"], "'Alice' and 'alice' normalise to alice"),
        (["al"], "'al' is not a valid login"),
    ],
    ids=["colliding", "invalid"],
)
async def test_the_upgrade_stops_before_changing_anything_on_logins_it_cannot_keep(
    database: WorkerDatabase,
    uow: UnitOfWork,
    capfd: pytest.CaptureFixture[str],
    logins: list[str],
    problem: str,
) -> None:
    for login in logins:
        await add_user_before_0003(uow, login)

    with pytest.raises(subprocess.CalledProcessError):
        database.migrate("0003")

    assert problem in capfd.readouterr().err
    async with uow.system_transaction() as session:
        version = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert version == "0002"
