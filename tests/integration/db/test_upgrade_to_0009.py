"""Upgrading a database whose accounts hold currencies to revision 0009, which
adds assets (docs/operations.md#upgrading-to-assets).

Before 0009 an account held its currencies without any fiat asset. The upgrade
gives each owner the fiat asset of every currency its accounts hold, as opening
such an account now does.
"""

from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from src.catalog import schemas, service
from src.catalog.repository import ensure_fiat_assets
from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    """A database for one test, at revision 0008."""
    unmigrated_database.migrate("0008")
    return unmigrated_database


@pytest.fixture
async def uow(database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    """Transactions as ``portled_api`` on that database."""
    engine = create_database_engine(database.settings_for("portled_api"))
    yield UnitOfWork(engine)
    await engine.dispose()


async def add_owner(uow: UnitOfWork, name: str) -> OwnerId:
    """Write a user and its settings, as revision 0008 had them. Provisioning
    writes the settings of the latest revision, which 0008 doesn't have."""
    owner = OwnerId(new_id())
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                " VALUES (:owner, :issuer, :subject)"
            ),
            {"owner": owner, "issuer": ISSUER, "subject": f"{name}-{new_id()}"},
        )
        await session.execute(
            text(
                "INSERT INTO portled.owner_settings"
                " (owner_id, display_currency, goal_currency)"
                " VALUES (:owner, 'USD', 'USD')"
            ),
            {"owner": owner},
        )
    return owner


async def add_wallet_before_0009(
    uow: UnitOfWork, owner: OwnerId, currencies: Sequence[str]
) -> None:
    """Write a wallet that holds ``currencies``, as revision 0008 had it."""
    account_id = new_id()
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.accounts (owner_id, id, kind, label, tracking_mode)"
                " VALUES (:owner, :id, 'wallet', 'Wallet', 'ledger')"
            ),
            {"owner": owner, "id": account_id},
        )
        for code in currencies:
            await session.execute(
                text(
                    "INSERT INTO portled.account_currencies"
                    " (owner_id, account_id, currency_code)"
                    " VALUES (:owner, :account, :code)"
                ),
                {"owner": owner, "account": account_id, "code": code},
            )


async def fiat_assets(uow: UnitOfWork, owner: OwnerId) -> list[tuple[str, str | None]]:
    """The name and the currency of each of ``owner``'s assets."""
    every_asset = schemas.AssetFilters()
    return sorted(
        (asset.name, asset.fiat_code)
        for asset in await service.list_assets(uow, owner, every_asset)
    )


async def test_each_owner_gets_a_fiat_asset_per_currency_its_accounts_hold(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    alice = await add_owner(uow, "alice")
    await add_wallet_before_0009(uow, alice, ["GEL", "USD"])
    await add_wallet_before_0009(uow, alice, ["USD"])
    boris = await add_owner(uow, "boris")
    await add_wallet_before_0009(uow, boris, ["USD"])
    carol = await add_owner(uow, "carol")
    await add_wallet_before_0009(uow, carol, [])

    database.migrate("0009")

    assert await fiat_assets(uow, alice) == [("Lari", "GEL"), ("US Dollar", "USD")]
    assert await fiat_assets(uow, boris) == [("US Dollar", "USD")]
    assert await fiat_assets(uow, carol) == []
    async with uow.owner_transaction(alice) as session:
        lari = (await ensure_fiat_assets(session, alice, ["GEL"]))["GEL"]
    lari_found = await service.list_assets(
        uow, alice, schemas.AssetFilters.model_validate({"identifier": "GEL"})
    )
    assert [asset.id for asset in lari_found] == [lari]


async def test_the_upgrade_leaves_row_level_security_forced(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    await add_wallet_before_0009(uow, await add_owner(uow, "alice"), ["GEL"])

    database.migrate("0009")

    async with uow.system_transaction() as session:
        forced = (
            await session.execute(
                text(
                    "SELECT relname, relforcerowsecurity FROM pg_class"
                    " WHERE oid IN ('portled.account_currencies'::regclass,"
                    " 'portled.assets'::regclass)"
                )
            )
        ).all()
    assert sorted(tuple(row) for row in forced) == [
        ("account_currencies", True),
        ("assets", True),
    ]
