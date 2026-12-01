"""Real PostgreSQL 18 under the runtime roles (docs/testing.md#database-fixtures).

The server is the one ``PORTLED_TEST_DATABASE_URL`` names, a superuser URL, or a
``postgres:18`` container that testcontainers starts. The superuser only sets up
and tears down: it runs the production bootstrap, then creates and drops this
xdist worker's database. Tests get the runtime-role engines.

Tables are never truncated. Tests keep apart by creating fresh users.
"""

import os
import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import URL, Connection, Engine, make_url, text
from testcontainers.community.postgres import PostgresContainer

from portfolio_ledger.db.engine import create_database_engine

REPO_ROOT = Path(__file__).parents[2]
BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-roles.sql"
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
SERVER_IMAGE = "postgres:18"


@dataclass(frozen=True)
class Server:
    """A PostgreSQL server, reached as its superuser."""

    superuser_url: URL
    psql: tuple[str, ...]  # starts psql, signed in as the superuser


@dataclass(frozen=True)
class WorkerDatabase:
    """This xdist worker's database, and the password every portled role has.

    It holds no superuser credentials, so no test can sign in as the superuser.
    """

    url: URL  # the server's address and this database, with no user
    role_password: str

    def url_for(self, role: str) -> SecretStr:
        signed_in = self.url.set(username=role, password=self.role_password)
        return SecretStr(signed_in.render_as_string(hide_password=False))


@contextmanager
def postgres_server() -> Generator[Server]:
    """The server ``PORTLED_TEST_DATABASE_URL`` names, or a new container."""
    if url := os.environ.get("PORTLED_TEST_DATABASE_URL"):
        superuser_url = make_url(url).set(drivername="postgresql+psycopg")
        libpq_url = superuser_url.set(drivername="postgresql")
        psql_target = f"--dbname={libpq_url.render_as_string(hide_password=False)}"
        yield Server(superuser_url, ("psql", psql_target))
        return
    with PostgresContainer(SERVER_IMAGE, driver="psycopg") as container:
        # psql runs inside the container, so the host needs nothing but Docker.
        container_id = container.get_wrapped_container().id
        # Docker gives a container its ID when it starts, so it is never None here.
        assert container_id is not None
        psql = ("docker", "exec", "--interactive", container_id, "psql")
        yield Server(
            make_url(container.get_connection_url()),
            (*psql, f"--username={container.username}"),
        )


def autocommit(engine: Engine) -> Connection:
    """A connection for CREATE and DROP DATABASE, which refuse a transaction."""
    return engine.connect().execution_options(isolation_level="AUTOCOMMIT")


def bootstrap_roles(server: Server, superuser: Engine, role_password: str) -> None:
    """Run deploy/postgres/bootstrap-roles.sql, as production does.

    xdist workers that share a server take turns: two runs at once could both
    find a role missing and both try to create it.
    """
    with superuser.begin() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('portled bootstrap'))")
        )
        subprocess.run(
            [
                *server.psql,
                "--no-psqlrc",
                f"--set=migrator_password={role_password}",
                f"--set=api_password={role_password}",
                f"--set=worker_password={role_password}",
                "--file=-",
            ],
            input=BOOTSTRAP.read_bytes(),
            check=True,
        )


def create_database(superuser: Engine, name: str) -> None:
    """Create ``name`` as the bootstrap creates ``portled``: owned by the
    migrator, and open only to the runtime roles."""
    with autocommit(superuser) as connection:
        database = connection.dialect.identifier_preparer.quote(name)
        # A run that crashed can leave it behind on a shared server.
        connection.execute(text(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {database} OWNER portled_migrator"))
        connection.execute(text(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC"))
        connection.execute(
            text(f"GRANT CONNECT ON DATABASE {database} TO portled_api, portled_worker")
        )


def drop_database(superuser: Engine, name: str) -> None:
    with autocommit(superuser) as connection:
        database = connection.dialect.identifier_preparer.quote(name)
        connection.execute(text(f"DROP DATABASE {database} WITH (FORCE)"))


def migrate(migrator_url: SecretStr) -> None:
    """``alembic upgrade head``, in its own process as the Compose ``migrate``
    service runs it. That also keeps Alembic's logging setup out of pytest."""
    subprocess.run(
        [sys.executable, "-m", "alembic", f"--config={ALEMBIC_INI}", "upgrade", "head"],
        env={
            **os.environ,
            "PORTLED_MIGRATION_DATABASE_URL": migrator_url.get_secret_value(),
        },
        check=True,
    )


@pytest.fixture(scope="session")
def worker_database(worker_id: str, testrun_uid: str) -> Iterator[WorkerDatabase]:
    """``portled_test_<worker>``, migrated to head as ``portled_migrator``."""
    with postgres_server() as server:
        superuser_url = SecretStr(
            server.superuser_url.render_as_string(hide_password=False)
        )
        superuser = create_database_engine(superuser_url)
        # Workers on one server share the run's ID as the role password, so a
        # worker that reruns the bootstrap leaves the others' passwords valid.
        bootstrap_roles(server, superuser, role_password=testrun_uid)
        name = f"portled_test_{worker_id}"
        create_database(superuser, name)
        address = server.superuser_url
        database = WorkerDatabase(
            URL.create(
                address.drivername,
                host=address.host,
                port=address.port,
                database=name,
                query=address.query,
            ),
            role_password=testrun_uid,
        )
        migrate(database.url_for("portled_migrator"))

        yield database

        drop_database(superuser, name)
        superuser.dispose()


@pytest.fixture(scope="session")
def api_engine(worker_database: WorkerDatabase) -> Iterator[Engine]:
    """Signs in as ``portled_api``, as the API and the CLI do."""
    engine = create_database_engine(worker_database.url_for("portled_api"))
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def worker_engine(worker_database: WorkerDatabase) -> Iterator[Engine]:
    """Signs in as ``portled_worker``, as the import worker does."""
    engine = create_database_engine(worker_database.url_for("portled_worker"))
    yield engine
    engine.dispose()
