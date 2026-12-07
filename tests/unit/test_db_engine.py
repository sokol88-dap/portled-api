"""Engines: one per role, built from that role's database settings."""

import re
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import make_url
from sqlalchemy.pool import QueuePool

from src.config import DatabaseDriver, DatabaseSettings
from src.db.engine import LIBPQ_DEMANDS_ASYNCPG_IGNORES, create_database_engine

# The system's CA roots in the image. Creating an engine doesn't open the file.
CA_FILE = "/etc/ssl/certs/ca-certificates.crt"


@pytest.fixture(autouse=True)
def tls_variables_of_the_test_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each test sets only the libpq variables it checks, whatever the shell
    exports, and its home directory holds no root certificate for libpq."""
    for variable in (
        "PGSSLMODE",
        "PGSSLROOTCERT",
        "PGREQUIRESSL",
        *LIBPQ_DEMANDS_ASYNCPG_IGNORES,
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


def test_engine_hides_bound_parameters() -> None:
    # Bound values can be secrets or document text, which logs must never show
    # (docs/security.md#logging-and-secrets). Creating an engine opens no connection.
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    engine = create_database_engine(database)

    assert engine.sync_engine.hide_parameters is True


def test_password_may_hold_any_character() -> None:
    password = "not:a/real@secret?#%"
    database = DatabaseSettings(user="portled_api", password=SecretStr(password))

    url = create_database_engine(database).url

    parsed = make_url(url.render_as_string(hide_password=False))
    assert (parsed.username, parsed.password, parsed.host) == (
        "portled_api",
        password,
        "db",
    )


def test_the_engine_connects_with_asyncpg_by_default() -> None:
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"


@pytest.mark.parametrize("mode", [None, "disable", "verify-full"])
def test_asyncpg_refuses_libpqs_system_root_certificates(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    """libpq reads ``system`` as the system's trusted CA roots, verifies the
    server by default, and refuses any mode but ``verify-full``. asyncpg reads it
    as a file name: without ``PGSSLMODE`` it would connect without verifying the
    server at all, and with ``disable`` without TLS."""
    monkeypatch.setenv("PGSSLROOTCERT", "system")
    if mode is not None:
        monkeypatch.setenv("PGSSLMODE", mode)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    with pytest.raises(ValueError, match="PGSSLROOTCERT=system"):
        create_database_engine(database)


def test_psycopg_takes_libpqs_system_root_certificates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGSSLROOTCERT", "system")
    database = DatabaseSettings(
        driver="psycopg", user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+psycopg"


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_asyncpg_takes_a_root_certificate_file_it_checks_the_server_against(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("PGSSLROOTCERT", CA_FILE)
    monkeypatch.setenv("PGSSLMODE", mode)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"


@pytest.mark.parametrize("mode", [None, "allow", "prefer"])
def test_asyncpg_refuses_a_root_certificate_file_it_would_ignore(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    """Below ``require``, asyncpg never reads ``PGSSLROOTCERT`` and accepts any
    certificate, where libpq checks the server against the CA file it names."""
    monkeypatch.setenv("PGSSLROOTCERT", CA_FILE)
    if mode is not None:
        monkeypatch.setenv("PGSSLMODE", mode)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    with pytest.raises(ValueError, match="PGSSLMODE=require, verify-ca or verify-full"):
        create_database_engine(database)


def test_psycopg_takes_a_root_certificate_file_without_a_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libpq itself checks the server against the CA file.
    monkeypatch.setenv("PGSSLROOTCERT", CA_FILE)
    database = DatabaseSettings(
        driver="psycopg", user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+psycopg"


def default_root_certificate(home: Path) -> Path:
    """Put a root certificate where libpq looks when ``PGSSLROOTCERT`` names none.
    Creating an engine doesn't read it."""
    path = home / ".postgresql" / "root.crt"
    path.parent.mkdir()
    path.write_text("not a real certificate\n")
    return path


def test_asyncpg_refuses_libpqs_default_root_certificate_without_a_mode(
    tmp_path: Path,
) -> None:
    """libpq checks the server against ``~/.postgresql/root.crt`` whenever the file
    exists. Without ``PGSSLMODE``, asyncpg never reads it."""
    path = default_root_certificate(tmp_path)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    with pytest.raises(ValueError, match=re.escape(f"CA file {path}, but asyncpg")):
        create_database_engine(database)


def test_asyncpg_takes_libpqs_default_root_certificate_with_a_verifying_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    default_root_certificate(tmp_path)
    monkeypatch.setenv("PGSSLMODE", "verify-full")
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"


def test_asyncpg_takes_a_root_certificate_file_when_tls_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With PGSSLMODE=disable neither driver uses TLS, so they don't differ.
    monkeypatch.setenv("PGSSLMODE", "disable")
    monkeypatch.setenv("PGSSLROOTCERT", CA_FILE)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"


@pytest.mark.parametrize(("pool_size", "expected"), [(None, 5), (1, 1)])
def test_the_pool_holds_the_connections_asked_for(
    pool_size: int | None, expected: int
) -> None:
    # Without a size, SQLAlchemy's default pool of five.
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    pool = create_database_engine(database, pool_size=pool_size).sync_engine.pool

    assert isinstance(pool, QueuePool)
    assert pool.size() == expected


@pytest.mark.parametrize("driver", ["asyncpg", "psycopg"])
def test_the_engine_connects_with_the_configured_driver(driver: DatabaseDriver) -> None:
    database = DatabaseSettings(
        driver=driver, user="portled_api", password=SecretStr("not-a-real-secret")
    )

    engine = create_database_engine(database)

    assert (engine.url.drivername, engine.dialect.is_async) == (
        f"postgresql+{driver}",
        True,
    )


def test_asyncpg_refuses_pgrequiressl_without_a_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """libpq takes ``PGREQUIRESSL=1`` as ``sslmode=require``. asyncpg ignores it,
    and would fall back to a connection without TLS."""
    monkeypatch.setenv("PGREQUIRESSL", "1")
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    with pytest.raises(ValueError, match="PGREQUIRESSL=1 makes libpq require TLS"):
        create_database_engine(database)


@pytest.mark.parametrize(
    "variables",
    [{"PGREQUIRESSL": "0"}, {"PGREQUIRESSL": "1", "PGSSLMODE": "verify-full"}],
    ids=["off", "beside-a-mode"],
)
def test_asyncpg_takes_pgrequiressl_that_demands_nothing_more(
    monkeypatch: pytest.MonkeyPatch, variables: dict[str, str]
) -> None:
    # Given PGSSLMODE, libpq ignores PGREQUIRESSL, as asyncpg does.
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"


LIBPQ_DEMANDS = [
    ("PGCHANNELBINDING", "require"),
    ("PGGSSENCMODE", "require"),
    ("PGREQUIREAUTH", "scram-sha-256"),
    # A service file can hold sslmode and sslrootcert.
    ("PGSERVICE", "ledger"),
    ("PGSSLCRLDIR", "/etc/ssl/crl"),
]


@pytest.mark.parametrize(("name", "value"), LIBPQ_DEMANDS)
def test_asyncpg_refuses_a_libpq_demand_it_ignores(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    with pytest.raises(ValueError, match=f"asyncpg ignores {name}"):
        create_database_engine(database)


@pytest.mark.parametrize(("name", "value"), LIBPQ_DEMANDS)
def test_psycopg_takes_every_libpq_demand(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    # libpq enforces them itself.
    monkeypatch.setenv(name, value)
    database = DatabaseSettings(
        driver="psycopg", user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+psycopg"


@pytest.mark.parametrize(
    ("name", "value"), [("PGCHANNELBINDING", "prefer"), ("PGGSSENCMODE", "disable")]
)
def test_asyncpg_takes_a_libpq_setting_that_demands_nothing(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    assert create_database_engine(database).url.drivername == "postgresql+asyncpg"
