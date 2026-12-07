"""``GET /health/ready``: 200 once the schema is the head of the packaged
migrations, 503 before that (docs/api.md#reason-codes)."""

import socket
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from src.api.app import create_app
from src.config import ApiSettings, DatabaseSettings
from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

READY = (200, {"status": "ready"})
STARTING = (503, {"status": "starting"})


def api_client(settings: ApiSettings, database: DatabaseSettings) -> TestClient:
    """The app with ``settings``, on ``database`` instead."""
    return TestClient(create_app(settings.model_copy(update={"database": database})))


def readiness(client: TestClient) -> tuple[int, object]:
    response = client.get("/health/ready")
    return response.status_code, response.json()


def test_ready_is_503_before_migrations_and_200_after(
    api_settings: ApiSettings, unmigrated_database: WorkerDatabase
) -> None:
    database = unmigrated_database.settings_for("portled_api")
    with api_client(api_settings, database) as client:
        before = readiness(client)
        unmigrated_database.migrate()
        after = readiness(client)

    assert before == STARTING
    assert after == READY


async def test_ready_is_503_when_the_schema_is_newer_than_the_package(
    api_settings: ApiSettings, unmigrated_database: WorkerDatabase
) -> None:
    # As when an older image serves a database that a newer image migrated.
    unmigrated_database.migrate()
    migrator = create_database_engine(
        unmigrated_database.settings_for("portled_migrator")
    )
    async with migrator.begin() as connection:
        await connection.execute(
            text("UPDATE alembic_version SET version_num = '9999'")
        )
    await migrator.dispose()

    database = unmigrated_database.settings_for("portled_api")
    with api_client(api_settings, database) as client:
        status = readiness(client)

    assert status == STARTING


def test_ready_is_503_when_the_database_cannot_be_reached(
    api_settings: ApiSettings,
) -> None:
    # A socket that is bound but not listening refuses every connection.
    with socket.socket() as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        host, port = closed_port.getsockname()
        database = DatabaseSettings(
            host=host,
            port=port,
            user="portled_api",
            password=SecretStr("unused"),
        )

        with api_client(api_settings, database) as client:
            status = readiness(client)

    assert status == STARTING
