"""Both database drivers, asyncpg and psycopg, behave alike."""

import socket
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date
from decimal import Decimal
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

import pytest
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import select, text

from src.api.health import PACKAGED_MIGRATIONS, schema_versions
from src.auth.service import IdentityTaken, ListingNotAllowed, link_identity, list_users
from src.auth.tables import users
from src.catalog import repository as catalog
from src.catalog import schemas, service
from src.common.errors import CLOSED_BEFORE_OPENED, InvalidFields, NotFound
from src.common.ids import new_id
from src.config import DatabaseDriver, DatabaseSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.portfolio import repository as portfolio

if TYPE_CHECKING:
    from conftest import MakeUser, WorkerDatabase

TODAY = date(2026, 12, 1)
OTHER_ISSUER = "https://identity.example/realms/other"
DRIVERS: list[DatabaseDriver] = ["asyncpg", "psycopg"]


def on(driver: DatabaseDriver, database: DatabaseSettings) -> DatabaseSettings:
    return database.model_copy(update={"driver": driver})


@pytest.fixture(params=DRIVERS)
def driver(request: pytest.FixtureRequest) -> DatabaseDriver:
    # pytest gives a parametrized fixture's request its param.
    return cast(DatabaseDriver, request.param)


@asynccontextmanager
async def unit_of_work(
    driver: DatabaseDriver, worker_database: WorkerDatabase
) -> AsyncGenerator[UnitOfWork]:
    engine = create_database_engine(
        on(driver, worker_database.settings_for("portled_api"))
    )
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def uow(
    driver: DatabaseDriver, worker_database: WorkerDatabase
) -> AsyncIterator[UnitOfWork]:
    async with unit_of_work(driver, worker_database) as transactions:
        yield transactions


async def test_each_transaction_sees_only_its_owners_rows(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    seen: list[list[UUID]] = []
    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(list(await session.scalars(select(users.c.id))))

    assert seen == [[alice], [boris], []]


async def test_a_transaction_reads_committed_whatever_the_server_default(
    driver: DatabaseDriver, worker_database: WorkerDatabase
) -> None:
    """A posting re-reads what the writer it waited for committed
    (docs/accounting.md#concurrency-and-locking), which needs READ COMMITTED."""
    engine = create_database_engine(
        on(driver, worker_database.settings_for("portled_api")), pool_size=1
    )
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("SET SESSION default_transaction_isolation = 'repeatable read'")
            )
            await connection.commit()

        async with UnitOfWork(engine).system_transaction() as session:
            isolation = await session.scalar(text("SHOW transaction_isolation"))
    finally:
        await engine.dispose()

    assert isolation == "read committed"


async def test_a_repeatable_read_leaves_its_pooled_connection_reading_committed(
    driver: DatabaseDriver, worker_database: WorkerDatabase, make_user: MakeUser
) -> None:
    """A read that takes several statements sees one state, and the next
    transaction on its connection is back to READ COMMITTED."""
    owner = await make_user("alice")
    engine = create_database_engine(
        on(driver, worker_database.settings_for("portled_api")), pool_size=1
    )
    uow = UnitOfWork(engine)
    show = text("SHOW transaction_isolation")
    try:
        async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
            repeatable = await session.scalar(show)
        async with uow.owner_transaction(owner) as session:
            committed = await session.scalar(show)
    finally:
        await engine.dispose()

    assert (repeatable, committed) == ("repeatable read", "read committed")


async def test_an_institution_the_owner_lacks_is_not_found(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    new = schemas.NewAccount.model_validate(
        {
            "kind": "brokerage",
            "label": "Brokerage 7",
            "tracking_mode": "ledger",
            "institution_id": str(uuid4()),
        }
    )

    with pytest.raises(NotFound):
        await service.create_account(uow, await make_user("alice"), new, TODAY)


async def test_closing_before_opening_is_refused(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")
    new = schemas.NewAccount.model_validate(
        {
            "kind": "wallet",
            "label": "Wallet 3",
            "tracking_mode": "ledger",
            "opened_on": "2026-10-02",
        }
    )
    account = await service.create_account(uow, owner, new, TODAY)
    closing = schemas.AccountChanges.model_validate({"closed_on": "2026-10-01"})

    with pytest.raises(InvalidFields) as refused:
        await service.change_account(uow, owner, account.id, closing, TODAY)

    assert refused.value.fields == (("closed_on", CLOSED_BEFORE_OPENED),)


async def test_an_identity_of_another_user_is_refused(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")
    shared = f"shared-{uuid4()}"
    await link_identity(uow, alice, OTHER_ISSUER, shared)

    with pytest.raises(IdentityTaken):
        await link_identity(uow, boris, OTHER_ISSUER, shared)


@pytest.mark.parametrize("day", [date.min, date.max], ids=["first-day", "last-day"])
@pytest.mark.parametrize(
    ("writer", "reader"), [("asyncpg", "psycopg"), ("psycopg", "asyncpg")]
)
async def test_a_date_reads_the_same_whichever_driver_wrote_it(
    writer: DatabaseDriver,
    reader: DatabaseDriver,
    day: date,
    worker_database: WorkerDatabase,
    make_user: MakeUser,
) -> None:
    owner = await make_user("alice")
    new = schemas.NewAccount.model_validate(
        {
            "kind": "wallet",
            "label": "Wallet 9",
            "tracking_mode": "ledger",
            "opened_on": day.isoformat(),
        }
    )
    async with unit_of_work(writer, worker_database) as writing:
        account = await service.create_account(writing, owner, new, TODAY)

    async with unit_of_work(reader, worker_database) as reading:
        read = await service.get_account(reading, owner, account.id, TODAY)

    assert read.opened_on == day


async def test_a_quote_is_recorded_in_utc_whatever_the_sessions_time_zone(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    """psycopg reads a timestamp in the session's zone, where two times of the
    autumn fold compare by their wall clocks: a quote's ranks by UTC."""
    owner = await make_user("alice")
    share = catalog.Asset(new_id(), "security", "Share S", None, ())
    async with uow.owner_transaction(owner) as session:
        await session.execute(text("SET LOCAL TimeZone = 'America/New_York'"))
        await catalog.insert_asset(session, owner, share)
        new = portfolio.NewQuote(share.id, "USD", TODAY, Decimal(20), "manual")
        recorded = await portfolio.insert_quote(session, owner, new)
        [listed] = await portfolio.list_quotes(
            session,
            asset_id=share.id,
            quote_currency=None,
            from_date=None,
            to_date=None,
        )
        [latest] = await portfolio.latest_quotes(session, TODAY)

    assert [quote.recorded_at.tzinfo for quote in (recorded, listed, latest)] == [
        UTC,
        UTC,
        UTC,
    ]


async def test_listing_users_as_the_api_is_refused(uow: UnitOfWork) -> None:
    with pytest.raises(ListingNotAllowed):
        await list_users(uow)


async def test_a_server_that_refuses_the_connection_has_no_schema_yet(
    driver: DatabaseDriver,
) -> None:
    with socket.socket() as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        host, port = closed_port.getsockname()
        engine = create_database_engine(
            DatabaseSettings(
                driver=driver,
                host=host,
                port=port,
                user="portled_api",
                password=SecretStr("unused"),
            )
        )
        try:
            versions = await schema_versions(engine)
        finally:
            await engine.dispose()

    assert versions == []


async def test_the_migrations_run_up_and_down_on_psycopg(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate(driver="psycopg")
    engine = create_database_engine(
        on("psycopg", unmigrated_database.settings_for("portled_api"))
    )
    try:
        migrated = await schema_versions(engine)
        unmigrated_database.downgrade("base", driver="psycopg")
        downgraded = await schema_versions(engine)
    finally:
        await engine.dispose()

    head = ScriptDirectory(str(PACKAGED_MIGRATIONS)).get_current_head()
    assert (migrated, downgraded) == ([head], [])
