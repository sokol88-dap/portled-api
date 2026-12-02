"""Engines. Each process builds one for its own role."""

from sqlalchemy import URL, Engine, create_engine

from portfolio_ledger.config import DatabaseSettings


def create_database_engine(database: DatabaseSettings) -> Engine:
    """Build the engine for the role that ``database`` signs in as.

    ``URL.create`` quotes every part, so a password may hold any character.
    Bound parameters are hidden from SQLAlchemy's error messages, because they
    can hold secrets or document text (docs/security.md#logging-and-secrets).
    """
    url = URL.create(
        "postgresql+psycopg",
        username=database.user,
        password=database.password.get_secret_value(),
        host=database.host,
        port=database.port,
        database=database.name,
    )
    return create_engine(url, hide_parameters=True)
