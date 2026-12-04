"""Alembic environment: runs the migrations as ``portled_migrator``."""

from alembic import context

from src.config import MigrationSettings
from src.db.base import Base
from src.db.engine import create_database_engine
from src.logging import log_as_json


def run_migrations() -> None:
    engine = create_database_engine(MigrationSettings().database)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


# Alembic's progress lines, in the service's log format.
log_as_json()
run_migrations()
