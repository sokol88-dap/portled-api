"""Engines. Each process builds one for its own role."""

import os
from datetime import date
from typing import cast

from sqlalchemy import URL, event
from sqlalchemy.engine.interfaces import AdaptedConnection, DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from src.config import DatabaseSettings

# libpq reads this value of PGSSLROOTCERT as the system's trusted CA roots. It
# then verifies the server's certificate and name, and refuses any weaker mode.
LIBPQ_SYSTEM_ROOTS = "system"

# The root certificate that libpq checks the server against when PGSSLROOTCERT
# names none, if the file exists.
LIBPQ_DEFAULT_ROOT_CERTIFICATE = "~/.postgresql/root.crt"

# The PGSSLMODE values at which asyncpg checks the server's certificate against a
# root certificate. Below them it reads none, where libpq checks the CA whenever
# it has one.
ASYNCPG_VERIFYING_MODES = frozenset({"require", "verify-ca", "verify-full"})

# The PGSSLMODE value at which neither driver uses TLS.
NO_TLS = "disable"

# libpq variables that asyncpg never applies, with the values at which libpq
# enforces something on the connection: channel binding, GSSAPI encryption, the
# ways the server may ask for the password, the revoked certificates, or the
# settings of a service file, TLS among them. asyncpg reads a service file only
# from a connection string, which SQLAlchemy never gives it. None means any
# value.
LIBPQ_DEMANDS_ASYNCPG_IGNORES: dict[str, frozenset[str] | None] = {
    "PGCHANNELBINDING": frozenset({"require"}),
    "PGGSSENCMODE": frozenset({"require"}),
    "PGREQUIREAUTH": None,
    "PGSERVICE": None,
    "PGSSLCRLDIR": None,
}

# PostgreSQL counts a date in days from this one.
POSTGRES_EPOCH = date(2000, 1, 1).toordinal()


def create_database_engine(
    database: DatabaseSettings, *, pool_size: int | None = None
) -> AsyncEngine:
    """Build the engine for the role that ``database`` signs in as, through the
    driver it names (docs/decisions/0018-async-sqlalchemy-with-asyncpg.md).

    ``URL.create`` quotes every part, so a password may hold any character.
    Bound parameters are hidden from SQLAlchemy's error messages, because they
    can hold secrets or document text (docs/security.md#logging-and-secrets).
    ``pool_size``, if given, holds the pool to exactly that many connections;
    otherwise it is SQLAlchemy's default.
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
    engine = create_async_engine(url, hide_parameters=True, **pool)
    if database.driver == "asyncpg":
        event.listen(engine.sync_engine, "connect", _store_dates_as_days)
    return engine


def _refuse_what_asyncpg_would_weaken() -> None:
    """Stop where asyncpg would protect the connection less than libpq does with
    the same variables (docs/operations.md#tls-to-the-database).

    Both drivers read libpq's ``PGSSLMODE`` and ``PGSSLROOTCERT``, but asyncpg
    differs. It reads ``PGSSLROOTCERT=system`` as a file name. Without
    ``PGSSLMODE``, or below ``require``, it reads no root certificate and accepts
    any certificate, where libpq checks the server against ``PGSSLROOTCERT`` or
    its default file. And it never reads some of libpq's other variables.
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
    """Stop where libpq would enforce something that asyncpg never reads."""
    # libpq takes a PGREQUIRESSL that starts with 1 as sslmode=require, unless
    # PGSSLMODE is set.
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
    """libpq's default root certificate, if the file exists."""
    path = os.path.expanduser(LIBPQ_DEFAULT_ROOT_CERTIFICATE)
    return path if os.path.isfile(path) else None


def _store_dates_as_days(
    dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry
) -> None:
    """Make asyncpg send and read every date as the day it is.

    Its own codec turns the first and last days Python has, 0001-01-01 and
    9999-12-31, into PostgreSQL's -infinity and infinity: psycopg can't read
    those, and SQL compares and computes with them unlike dates.
    """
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
