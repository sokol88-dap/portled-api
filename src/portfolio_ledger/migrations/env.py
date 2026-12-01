"""Alembic environment: runs the migrations as ``portled_migrator``."""

import logging
import sys

from alembic import context
from alembic.util import CommandError

from portfolio_ledger.config import Settings
from portfolio_ledger.db.base import Base
from portfolio_ledger.db.engine import create_database_engine
from portfolio_ledger.logging import JsonFormatter


def log_progress_as_json() -> None:
    """Send Alembic's progress lines to stdout in the service's log format."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def run_migrations() -> None:
    url = Settings().migration_database_url
    if url is None:
        raise CommandError("PORTLED_MIGRATION_DATABASE_URL is not set")
    engine = create_database_engine(url)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


log_progress_as_json()
run_migrations()
