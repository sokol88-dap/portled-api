"""Engines. Each process builds one from the URL of its own role."""

from pydantic import SecretStr
from sqlalchemy import Engine, create_engine


def create_database_engine(url: SecretStr) -> Engine:
    """Build the engine for the role that ``url`` signs in as.

    Bound parameters are hidden from SQLAlchemy's error messages, because they
    can hold secrets or document text (docs/security.md#logging-and-secrets).
    """
    return create_engine(url.get_secret_value(), hide_parameters=True)
