"""Engines. Each process builds one for its own role."""

import os
from datetime import date
from typing import cast

from sqlalchemy import URL, event
from sqlalchemy.engine.interfaces import AdaptedConnection, DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from src.config import DatabaseSettings

LIBPQ_SYSTEM_ROOTS = "system"

LIBPQ_DEFAULT_ROOT_CERTIFICATE = "~/.postgresql/root.crt"

# Below these PGSSLMODEs asyncpg ignores root certificates; libpq doesn't.
ASYNCPG_VERIFYING_MODES = frozenset({"require", "verify-ca", "verify-full"})

NO_TLS = "disable"

# libpq settings asyncpg ignores, with the values libpq enforces (None: any value).
LIBPQ_DEMANDS_ASYNCPG_IGNORES: dict[str, frozenset[str] | None] = {
    "PGCHANNELBINDING": frozenset({"require"}),
    "PGGSSENCMODE": frozenset({"require"}),
    "PGREQUIREAUTH": None,
    "PGSERVICE": None,
    "PGSSLCRLDIR": None,
}

POSTGRES_EPOCH = date(2000, 1, 1).toordinal()


def create_database_engine(
    database: DatabaseSettings, *, pool_size: int | None = None
) -> AsyncEngine:
    """Build the engine for ``database``'s role and driver (ADR-0018).

    Bound parameters are hidden from errors: they can hold secrets or document text.
    """
    if database.driver == "asyncpg":
        _refuse_what_asyncpg_would_weaken()
    url = URL.create(
        f"postgresql+{database.driver}",
        username=database.user,
        password=database.password.get_secret_value(),
        host=database.host,
        port=database.port,
        database=database.name,
    )
    pool: dict[str, int] = (
        {} if pool_size is None else {"pool_size": pool_size, "max_overflow": 0}
    )
    engine = create_async_engine(
        url,
        hide_parameters=True,
        # Set here, not left to the server's default: a writer that waited for a
        # lock must read what the other one committed
        # (docs/accounting.md#concurrency-and-locking).
        isolation_level="READ COMMITTED",
        **pool,
    )
    if database.driver == "asyncpg":
        event.listen(engine.sync_engine, "connect", _store_dates_as_days)
    return engine


def _refuse_what_asyncpg_would_weaken() -> None:
    """Refuse settings asyncpg would honour less strictly than libpq does.

    asyncpg reads ``PGSSLROOTCERT=system`` as a file name, and below ``require``
    accepts any certificate where libpq checks against its root certificate.
    """
    _refuse_demands_asyncpg_ignores()
    mode = os.environ.get("PGSSLMODE")
    root_certificate = os.environ.get("PGSSLROOTCERT")
    if root_certificate == LIBPQ_SYSTEM_ROOTS:
        raise ValueError(
            "PGSSLROOTCERT=system means the system's CA roots to libpq, but asyncpg"
            " would not verify the database server with it. Set PGSSLROOTCERT to a"
            " CA file, such as /etc/ssl/certs/ca-certificates.crt, and"
            " PGSSLMODE=verify-full, or use the psycopg driver."
        )
    if mode == NO_TLS or mode in ASYNCPG_VERIFYING_MODES:
        return
    found = root_certificate or _default_root_certificate()
    if found:
        raise ValueError(
            f"libpq would check the database server against the CA file {found},"
            " but asyncpg checks it only with PGSSLMODE=require, verify-ca or"
            " verify-full. Set PGSSLMODE=verify-full, or use the psycopg driver."
        )


def _refuse_demands_asyncpg_ignores() -> None:
    # libpq reads PGREQUIRESSL=1 as sslmode=require unless PGSSLMODE is set.
    if not os.environ.get("PGSSLMODE") and os.environ.get(
        "PGREQUIRESSL", ""
    ).startswith("1"):
        raise ValueError(
            "PGREQUIRESSL=1 makes libpq require TLS, but asyncpg ignores it and"
            " could connect without TLS. Set PGSSLMODE=verify-full instead, or use"
            " the psycopg driver."
        )
    for name, demanding in LIBPQ_DEMANDS_ASYNCPG_IGNORES.items():
        value = os.environ.get(name)
        if value and (demanding is None or value in demanding):
            raise ValueError(
                f"libpq applies {name}={value}, but asyncpg ignores {name}."
                f" Use the psycopg driver, or remove {name}."
            )


def _default_root_certificate() -> str | None:
    path = os.path.expanduser(LIBPQ_DEFAULT_ROOT_CERTIFICATE)
    return path if os.path.isfile(path) else None


def _store_dates_as_days(
    dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry
) -> None:
    """Send dates as day counts: asyncpg's codec turns 0001-01-01 and 9999-12-31
    into -infinity and infinity, which psycopg can't read."""
    cast(AdaptedConnection, dbapi_connection).run_async(
        lambda connection: connection.set_type_codec(
            "date",
            schema="pg_catalog",
            encoder=_days_since_epoch,
            decoder=_date_of,
            format="tuple",
        )
    )


def _days_since_epoch(day: date) -> tuple[int]:
    return (day.toordinal() - POSTGRES_EPOCH,)


def _date_of(days: tuple[int]) -> date:
    return date.fromordinal(days[0] + POSTGRES_EPOCH)
