"""What PostgreSQL refused, read the same way whichever driver reported it
(docs/decisions/0018-async-sqlalchemy-with-asyncpg.md).

Code outside this module never imports a driver: psycopg may not be installed.
"""

from sqlalchemy.exc import DBAPIError

# SQLSTATE codes, from PostgreSQL's "Errors and Messages" appendix.
UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
CHECK_VIOLATION = "23514"
INSUFFICIENT_PRIVILEGE = "42501"


def sqlstate(error: DBAPIError) -> str | None:
    """The SQLSTATE of the error the server sent, which both drivers report as
    ``sqlstate``."""
    return _text(getattr(error.driver_exception, "sqlstate", None))


def violated_constraint(error: DBAPIError) -> str | None:
    """The name of the constraint that ``error`` reports broken, if any.

    asyncpg puts the server's fields on the exception itself, and psycopg puts
    them on its ``diag``.
    """
    driver_error = error.driver_exception
    fields: object = getattr(driver_error, "diag", driver_error)
    return _text(getattr(fields, "constraint_name", None))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None
