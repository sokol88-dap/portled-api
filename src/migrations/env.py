"""Alembic environment: runs the migrations as ``portled_migrator``."""

import logging
import sys

from alembic import context

from src.config import MigrationSettings
from src.db.base import Base
from src.db.engine import create_database_engine
from src.logging import JsonFormatter


def log_progress_as_json() -> None:
    """Send Alembic's progress lines to stdout in the service's log format."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def run_migrations() -> None:
    engine = create_database_engine(MigrationSettings().database)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


log_progress_as_json()
run_migrations()
