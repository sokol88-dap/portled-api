"""Alembic environment: runs the migrations as ``portled_migrator``."""

import asyncio

from alembic import context
from sqlalchemy import Connection

from src.config import MigrationSettings
from src.db.base import Base
from src.db.engine import create_database_engine
from src.logging import log_as_json


def run_migrations_on(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations() -> None:
    engine = create_database_engine(MigrationSettings().database)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations_on)
    finally:
        await engine.dispose()


log_as_json()
asyncio.run(run_migrations())
