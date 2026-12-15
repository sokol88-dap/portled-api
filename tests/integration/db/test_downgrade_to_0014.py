"""Revision 0015 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
LINK_CONSTRAINTS = {
    "ck_operation_links_relation",
    "fk_operation_links_owner_id_revision_id_operation_id_op_ba59",
}


async def link_shape(database: WorkerDatabase) -> tuple[set[str], set[str]]:
    """The columns of ``operation_links``, and its constraints other than NOT NULL,
    which PostgreSQL 18 names too."""
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            columns = await connection.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = 'portled'"
                    " AND table_name = 'operation_links'"
                )
            )
            constraints = await connection.scalars(
                text(
                    "SELECT conname FROM pg_constraint"
                    " WHERE conrelid = 'portled.operation_links'::regclass"
                    " AND contype <> 'n'"
                )
            )
            return set(columns), set(constraints)
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0015")
    columns, constraints = await link_shape(unmigrated_database)

    unmigrated_database.downgrade("0014")
    downgraded = await link_shape(unmigrated_database)
    unmigrated_database.migrate("0015")

    assert "revision_id" in columns
    assert LINK_CONSTRAINTS <= constraints
    assert downgraded == (columns - {"revision_id"}, constraints - LINK_CONSTRAINTS)
    assert await link_shape(unmigrated_database) == (columns, constraints)


async def link_a_charge(
    database: WorkerDatabase, charge_id: UUID, revisions: tuple[UUID, UUID]
) -> OwnerId:
    """An owner's dividend, and a fee of revision 2 linked to it, as revision 0015
    stores them."""
    owner, dividend_id = OwnerId(new_id()), new_id()
    engine = create_database_engine(database.settings_for("portled_api"))
    try:
        async with UnitOfWork(engine).owner_transaction(owner) as session:
            await session.execute(
                text(
                    "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                    " VALUES (:owner, :issuer, :subject)"
                ),
                {"owner": owner, "issuer": ISSUER, "subject": f"alice-{new_id()}"},
            )
            for operation_id, kind, revision_ids in (
                (dividend_id, "dividend", (new_id(),)),
                (charge_id, "fee", revisions),
            ):
                await session.execute(
                    text(
                        "INSERT INTO portled.operations (owner_id, id, type,"
                        " current_revision, status, occurred_on)"
                        " VALUES (:owner, :id, :type, :current, 'active', '2026-11-02')"
                    ),
                    {
                        "owner": owner,
                        "id": operation_id,
                        "type": kind,
                        "current": len(revision_ids),
                    },
                )
                for number, revision_id in enumerate(revision_ids, 1):
                    await session.execute(
                        text(
                            "INSERT INTO portled.operation_revisions (owner_id, id,"
                            " operation_id, revision, kind, type, payload)"
                            " VALUES (:owner, :id, :operation, :revision, :kind,"
                            " :type, '{}')"
                        ),
                        {
                            "owner": owner,
                            "id": revision_id,
                            "operation": operation_id,
                            "revision": number,
                            "kind": "original" if number == 1 else "replace",
                            "type": kind,
                        },
                    )
            await session.execute(
                text(
                    "INSERT INTO portled.operation_links (owner_id, id, operation_id,"
                    " revision_id, related_operation_id, relation)"
                    " VALUES (:owner, :id, :charge, :revision, :dividend,"
                    " 'booked_separately')"
                ),
                {
                    "owner": owner,
                    "id": new_id(),
                    "charge": charge_id,
                    "revision": revisions[0],
                    "dividend": dividend_id,
                },
            )
    finally:
        await engine.dispose()
    return owner


async def link_revision(
    database: WorkerDatabase, owner: OwnerId, charge_id: UUID
) -> UUID | None:
    engine = create_database_engine(database.settings_for("portled_api"))
    try:
        async with UnitOfWork(engine).owner_transaction(owner) as session:
            revision: UUID | None = await session.scalar(
                text(
                    "SELECT revision_id FROM portled.operation_links"
                    " WHERE operation_id = :charge"
                ),
                {"charge": charge_id},
            )
            return revision
    finally:
        await engine.dispose()


async def test_a_link_kept_through_the_downgrade_upgrades_with_the_current_revision(
    unmigrated_database: WorkerDatabase,
) -> None:
    """The downgrade drops which revision wrote the link, so the upgrade can give it
    only its operation's current one."""
    unmigrated_database.migrate("0015")
    charge_id, revisions = new_id(), (new_id(), new_id())
    owner = await link_a_charge(unmigrated_database, charge_id, revisions)

    unmigrated_database.downgrade("0014")
    unmigrated_database.migrate("0015")

    assert await link_revision(unmigrated_database, owner, charge_id) == revisions[1]
