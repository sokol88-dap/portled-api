"""Read what PostgreSQL refused without importing a driver, which may be absent."""

from sqlalchemy.exc import DBAPIError

UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
CHECK_VIOLATION = "23514"
INSUFFICIENT_PRIVILEGE = "42501"


def sqlstate(error: DBAPIError) -> str | None:
    return _text(getattr(error.driver_exception, "sqlstate", None))


def violated_constraint(error: DBAPIError) -> str | None:
    """asyncpg puts the server's fields on the exception, psycopg on its ``diag``."""
    driver_error = error.driver_exception
    fields: object = getattr(driver_error, "diag", driver_error)
    return _text(getattr(fields, "constraint_name", None))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None
