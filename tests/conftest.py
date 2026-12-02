"""Real PostgreSQL 18 under the runtime roles (docs/testing.md#database-fixtures).

The server is the one ``PORTLED_TEST_DATABASE__*`` names, or a ``postgres:18``
container that testcontainers starts. The superuser only sets up
and tears down: it runs the production bootstrap, then creates and drops this
xdist worker's databases. Tests get the runtime-role engines.

Tables are never truncated. Tests keep apart by creating fresh users.
"""

import os
import secrets
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import URL, Connection, Engine, create_engine, insert, make_url, text
from testcontainers.community.postgres import PostgresContainer

from src.api.app import create_app
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId, new_id
from src.config import ApiSettings, DatabaseSettings, ProcessSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

REPO_ROOT = Path(__file__).parents[1]
BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-roles.sql"
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
# The same image as the Compose db service (docs/operations.md#pinned-tool-versions).
SERVER_IMAGE = "postgres:18.7-trixie@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328"

type MakeUser = Callable[[str], OwnerId]


class SuperuserSettings(BaseModel):
    """A throwaway PostgreSQL server, reached as its superuser. The run creates the
    ``portled_*`` roles there and resets their passwords.

    The defaults are those of the ``postgres`` image. The host and the password
    have none, so a partial setup stops the run instead of reaching some server.
    """

    # A validation error would otherwise quote the values it was given,
    # the password among them.
    model_config = ConfigDict(hide_input_in_errors=True)

    host: str
    port: int = 5432
    name: str = "postgres"
    user: str = "postgres"
    password: SecretStr


class PytestSettings(ProcessSettings):
    """The variables of the test run (docs/testing.md#database-fixtures).

    ``PORTLED_TEST_DATABASE__HOST`` and the rest follow the ``PORTLED_DATABASE__*``
    pattern under their own prefix, so the app's own settings can never point
    this run at the app's database.
    """

    test_database: SuperuserSettings | None = None


@dataclass(frozen=True)
class Server:
    """A PostgreSQL server, reached as its superuser."""

    superuser_url: URL
    psql: tuple[str, ...]  # starts psql, signed in as the superuser


@dataclass(frozen=True)
class WorkerDatabase:
    """One of this xdist worker's databases, and the password every portled role has.

    It holds no superuser credentials, so no test can sign in as the superuser.
    """

    host: str
    port: int
    name: str
    role_password: str

    def settings_for(self, role: str) -> DatabaseSettings:
        """The settings a process of ``role`` is given for this database."""
        return DatabaseSettings(
            host=self.host,
            port=self.port,
            name=self.name,
            user=role,
            password=SecretStr(self.role_password),
        )

    def migrate(self) -> None:
        """``alembic upgrade head`` as ``portled_migrator``, in its own process as
        the Compose ``migrate`` service runs it. That also keeps Alembic's logging
        setup out of pytest."""
        subprocess.run(
            [
                sys.executable,
                "-m",
                "alembic",
                f"--config={ALEMBIC_INI}",
                "upgrade",
                "head",
            ],
            env={
                **os.environ,
                "PORTLED_DATABASE__HOST": self.host,
                "PORTLED_DATABASE__PORT": str(self.port),
                "PORTLED_DATABASE__NAME": self.name,
                "PORTLED_DATABASE__USER": "portled_migrator",
                "PORTLED_DATABASE__PASSWORD": self.role_password,
            },
            check=True,
        )


@dataclass(frozen=True)
class DatabaseServer:
    """Creates and drops this xdist worker's databases.

    It keeps the superuser engine to itself. Tests get the databases it creates,
    which they reach only as a portled role.
    """

    _superuser: Engine
    role_password: str

    @contextmanager
    def database(self, name: str) -> Generator[WorkerDatabase]:
        """``name``, created for the ``with`` block and dropped after it."""
        create_database(self._superuser, name)
        server = self._superuser.url
        # Every engine a test makes connects by these parts, so the server's
        # address has a host and a port, never only a socket path.
        assert server.host is not None and server.port is not None
        try:
            yield WorkerDatabase(server.host, server.port, name, self.role_password)
        finally:
            drop_database(self._superuser, name)


@contextmanager
def postgres_server() -> Generator[Server]:
    """The server ``PORTLED_TEST_DATABASE__*`` names, or a new container."""
    if server := PytestSettings().test_database:
        # URL.create quotes every part, so the password may hold any character.
        superuser_url = URL.create(
            "postgresql+psycopg",
            username=server.user,
            password=server.password.get_secret_value(),
            host=server.host,
            port=server.port,
            database=server.name,
        )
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


@pytest.fixture(scope="session")
def database_server(testrun_uid: str) -> Iterator[DatabaseServer]:
    """The test server, with the production bootstrap run on it."""
    with postgres_server() as server:
        superuser = create_engine(server.superuser_url, hide_parameters=True)
        # Workers on one server share the run's ID as the role password, so a
        # worker that reruns the bootstrap leaves the others' passwords valid.
        bootstrap_roles(server, superuser, role_password=testrun_uid)

        yield DatabaseServer(superuser, role_password=testrun_uid)

        superuser.dispose()


@pytest.fixture(scope="session")
def worker_database(
    database_server: DatabaseServer, worker_id: str
) -> Iterator[WorkerDatabase]:
    """``portled_test_<worker>``, migrated to head as ``portled_migrator``."""
    with database_server.database(f"portled_test_{worker_id}") as database:
        database.migrate()
        yield database


@pytest.fixture
def unmigrated_database(
    database_server: DatabaseServer, worker_id: str
) -> Iterator[WorkerDatabase]:
    """A database for one test, as the bootstrap leaves ``portled`` before the
    first ``alembic upgrade head``: no schema and no ``alembic_version``."""
    with database_server.database(f"portled_test_{worker_id}_unmigrated") as database:
        yield database


@pytest.fixture(scope="session")
def api_engine(worker_database: WorkerDatabase) -> Iterator[Engine]:
    """Signs in as ``portled_api``, as the API and the CLI do."""
    engine = create_database_engine(worker_database.settings_for("portled_api"))
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def worker_engine(worker_database: WorkerDatabase) -> Iterator[Engine]:
    """Signs in as ``portled_worker``, as the import worker does."""
    engine = create_database_engine(worker_database.settings_for("portled_worker"))
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def api_uow(api_engine: Engine) -> UnitOfWork:
    """Transactions as ``portled_api``, opened as the API and the CLI open them."""
    return UnitOfWork(api_engine)


@pytest.fixture(scope="session")
def single_connection_engine(api_engine: Engine) -> Iterator[Engine]:
    """Signs in as ``portled_api`` with a pool of one connection, so consecutive
    transactions run on the same server session."""
    engine = create_engine(
        api_engine.url, pool_size=1, max_overflow=0, hide_parameters=True
    )
    yield engine
    engine.dispose()


@pytest.fixture
def make_user(api_uow: UnitOfWork) -> MakeUser:
    """Create a user with a random login: ``make_user("alice")`` makes
    ``alice-<random>``, with its ``owner_settings`` row, and returns its ID.

    The rows are written in the new user's own owner context, because the
    ``users`` policy lets a transaction write only its owner's row.
    """

    def make(name: str) -> OwnerId:
        owner = OwnerId(new_id())
        login = f"{name}-{secrets.token_hex(4)}"
        with api_uow.owner_transaction(owner) as session:
            session.execute(insert(users).values(id=owner, login=login))
            session.execute(insert(owner_settings).values(owner_id=owner))
        return owner

    return make


@pytest.fixture(scope="session")
def api_settings(worker_database: WorkerDatabase) -> ApiSettings:
    """The API's settings: it signs in as ``portled_api`` to this worker's database."""
    return ApiSettings(database=worker_database.settings_for("portled_api"))


@pytest.fixture
def live_server(api_settings: ApiSettings) -> Iterator[str]:
    """The base URL of the app, served by uvicorn in a background thread.

    Concurrency tests need real parallel connections, which TestClient doesn't
    give. The socket listens on a free port before the thread starts, so a request
    sent at once waits in the backlog until uvicorn accepts it: nothing has to
    poll for startup.
    """
    with socket.create_server(("127.0.0.1", 0)) as listener:
        host, port = listener.getsockname()
        # log_config=None leaves pytest's logging setup alone.
        config = uvicorn.Config(create_app(api_settings), log_config=None)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()

        yield f"http://{host}:{port}"

        server.should_exit = True
        thread.join()
