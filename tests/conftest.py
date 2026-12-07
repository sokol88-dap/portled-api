"""Real PostgreSQL 18 under the runtime roles (docs/testing.md#database-fixtures).

The server is the one ``PORTLED_TEST_DATABASE__*`` names, or a ``postgres:18``
container that testcontainers starts. The superuser only sets up
and tears down: it runs the production bootstrap, then creates and drops this
xdist worker's databases. Tests get the runtime-role engines.

Tables are never truncated. Tests keep apart by creating fresh users.
"""

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Generator,
    Iterator,
    Mapping,
)
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import URL, Connection, Engine, create_engine, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.community.postgres import PostgresContainer

from src.api.app import create_app
from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.config import (
    ApiSettings,
    DatabaseDriver,
    DatabaseSettings,
    OidcSettings,
    ProcessSettings,
)
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

REPO_ROOT = Path(__file__).parents[1]
BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-roles.sql"
KEYCLOAK_BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-keycloak.sql"
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
# The same image as the Compose db service (docs/operations.md#pinned-tool-versions).
SERVER_IMAGE = "postgres:18.7-trixie@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328"

# Where the FixedClock of every test starts. Any moment would do: the signing
# keys' cache is measured only against the clock.
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
# The API's defaults (docs/operations.md#environment-variables).
AUDIENCE = "portled-api"
USER_ROLE = "portled-user"
# The issuer of the users that make_user creates without a provider to sign in at.
TEST_ISSUER = "https://identity.example/realms/portled"

type MakeUser = Callable[[str], Awaitable[OwnerId]]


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

    def migrate(
        self, revision: str = "head", driver: DatabaseDriver = "asyncpg"
    ) -> None:
        """``alembic upgrade <revision>`` as ``portled_migrator``, through
        ``driver``, in its own process as the Compose ``migrate`` service runs it.
        That also keeps Alembic's logging setup out of pytest."""
        self._alembic("upgrade", revision, driver)

    def downgrade(self, revision: str, driver: DatabaseDriver = "asyncpg") -> None:
        """``alembic downgrade <revision>``, as ``migrate`` runs it."""
        self._alembic("downgrade", revision, driver)

    def _alembic(self, command: str, revision: str, driver: DatabaseDriver) -> None:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "alembic",
                f"--config={ALEMBIC_INI}",
                command,
                revision,
            ],
            env={
                **os.environ,
                "PORTLED_DATABASE__DRIVER": driver,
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
    """Run deploy/postgres/bootstrap-roles.sql and bootstrap-keycloak.sql, as
    Compose's db service does on a new volume.

    xdist workers that share a server take turns: two runs at once could both
    find a role missing and both try to create it.
    """
    with superuser.begin() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('portled bootstrap'))")
        )
        for bootstrap, passwords in (
            (BOOTSTRAP, ("migrator_password", "api_password", "worker_password")),
            (KEYCLOAK_BOOTSTRAP, ("keycloak_password",)),
        ):
            subprocess.run(
                [
                    *server.psql,
                    "--no-psqlrc",
                    *(f"--set={password}={role_password}" for password in passwords),
                    "--file=-",
                ],
                input=bootstrap.read_bytes(),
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
def anyio_backend() -> str:
    """Every async test and fixture runs on one asyncio event loop for the whole
    session, so a session's engine can keep its pooled connections, which belong
    to the loop that opened them (docs/testing.md#async-tests)."""
    return "asyncio"


@pytest.fixture(scope="session")
async def api_engine(worker_database: WorkerDatabase) -> AsyncIterator[AsyncEngine]:
    """Signs in as ``portled_api``, as the API and the CLI do, through the default
    driver."""
    engine = create_database_engine(worker_database.settings_for("portled_api"))
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
async def worker_engine(
    worker_database: WorkerDatabase,
) -> AsyncIterator[AsyncEngine]:
    """Signs in as ``portled_worker``, as the import worker does."""
    engine = create_database_engine(worker_database.settings_for("portled_worker"))
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
def api_uow(api_engine: AsyncEngine) -> UnitOfWork:
    """Transactions as ``portled_api``, opened as the API and the CLI open them."""
    return UnitOfWork(api_engine)


@pytest.fixture(scope="session")
async def single_connection_engine(
    worker_database: WorkerDatabase,
) -> AsyncIterator[AsyncEngine]:
    """Signs in as ``portled_api`` with a pool of one connection, so consecutive
    transactions run on the same server session. It is built as every engine
    is, so it reads and writes as the API's does."""
    engine = create_database_engine(
        worker_database.settings_for("portled_api"), pool_size=1
    )
    yield engine
    await engine.dispose()


@pytest.fixture
def make_user(api_uow: UnitOfWork) -> MakeUser:
    """Create a user for a new identity of ``TEST_ISSUER``: ``make_user("alice")``
    provisions the identity ``alice-<random>`` and returns its user's ID. Await it.

    It goes through ``user_for``, which provisions a user on an identity's first
    request, so every test user is made as the API makes one.
    """

    async def make(name: str) -> OwnerId:
        identity = AuthenticatedIdentity(
            TEST_ISSUER,
            f"{name}-{secrets.token_hex(4)}",
            frozenset({USER_ROLE}),
            client_id="portled-swagger",
        )
        return await user_for(api_uow, identity)

    return make


@cache
def rsa_private_key(index: int) -> rsa.RSAPrivateKey:
    """The ``index``-th of a few RSA keys, each made once per test process: making
    one takes a while."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass(frozen=True, slots=True)
class SigningKey:
    """A key the stand-in provider signs with, and the JWK it publishes for it."""

    key_id: str
    private_key: rsa.RSAPrivateKey

    def public_jwk(self) -> dict[str, object]:
        jwk: dict[str, object] = json.loads(
            RSAAlgorithm.to_jwk(self.private_key.public_key())
        )
        return {**jwk, "kid": self.key_id, "use": "sig", "alg": "RS256"}


def new_signing_key(index: int = 0) -> SigningKey:
    """A key with a new ID. Keys made with the same ``index`` share their RSA key."""
    return SigningKey(secrets.token_hex(8), rsa_private_key(index))


# The RSA key of unpublished_key. A provider numbers its own keys from 0 up.
UNPUBLISHED_KEY_INDEX = -1


@dataclass
class IdentityProvider:
    """A stand-in OpenID Connect provider (docs/testing.md#identity-provider).

    It signs access tokens as the realm's clients get them from Keycloak, and
    publishes its discovery document and JWKS over real HTTP. A test can rotate
    its keys, take it offline and count the requests it serves.
    """

    issuer: str
    signing_key: SigningKey = field(default_factory=new_signing_key)
    published: list[SigningKey] = field(default_factory=list[SigningKey])
    available: bool = True
    # Seconds each response waits, to outlast the API's timeout.
    delay: float = 0
    # Seconds between the bytes of a raw response's body, which then arrives so
    # slowly that no single read times out.
    drip: float = 0
    # Fields that replace those of the discovery document, as a misconfigured
    # provider would publish them.
    discovery_changes: dict[str, object] = field(default_factory=dict[str, object])
    # Responses served as they are, by path below the issuer: the status, the
    # headers and the body. A Content-Length among the headers replaces the
    # body's own, to cut a response short.
    raw_responses: dict[str, tuple[int, dict[str, str], bytes]] = field(
        default_factory=dict[str, tuple[int, dict[str, str], bytes]]
    )
    requests: list[str] = field(default_factory=list[str])

    def __post_init__(self) -> None:
        self.published.append(self.signing_key)

    @property
    def jwks_uri(self) -> str:
        return f"{self.issuer}/protocol/openid-connect/certs"

    def discovery(self) -> dict[str, object]:
        return {
            "issuer": self.issuer,
            "jwks_uri": self.jwks_uri,
            "authorization_endpoint": f"{self.issuer}/protocol/openid-connect/auth",
            "token_endpoint": f"{self.issuer}/protocol/openid-connect/token",
            "id_token_signing_alg_values_supported": ["RS256"],
            **self.discovery_changes,
        }

    def jwks(self) -> dict[str, object]:
        return {"keys": [key.public_jwk() for key in self.published]}

    def rotate(self) -> SigningKey:
        """Sign with a new key, of new RSA material, from now on, and publish it
        beside the old ones."""
        self.signing_key = new_signing_key(index=len(self.published))
        self.published.append(self.signing_key)
        return self.signing_key

    def bearer(
        self, subject: str | None = None, *, roles: Collection[str] = (USER_ROLE,)
    ) -> dict[str, str]:
        """The ``Authorization`` header of a new access token for ``subject``."""
        return authorization(self.access_token(subject, roles=roles))

    def access_token(
        self,
        subject: str | None = None,
        *,
        roles: Collection[str] = (USER_ROLE,),
        key: SigningKey | None = None,
        headers: Mapping[str, object] | None = None,
        claims: Mapping[str, object] | None = None,
        omit: Collection[str] = (),
    ) -> str:
        """An access token as the realm issues one: RS256, ``typ`` ``at+jwt``, for
        the ``portled-api`` audience, valid for five minutes from now.

        ``headers`` and ``claims`` add to or replace its fields, and ``omit``
        leaves claims out. ``key`` signs it instead of the current key, under
        that key's ID.
        """
        key = key or self.signing_key
        now = int(time.time())
        payload: dict[str, object] = {
            "iss": self.issuer,
            "sub": subject or str(uuid4()),
            "aud": AUDIENCE,
            "azp": "portled-swagger",
            "exp": now + 300,
            "iat": now,
            "jti": str(uuid4()),
            "scope": "openid profile email",
            "roles": list(roles),
            **(claims or {}),
        }
        for claim in omit:
            del payload[claim]
        return jwt.encode(
            payload,
            key.private_key,
            algorithm="RS256",
            headers={"typ": "at+jwt", "kid": key.key_id, **(headers or {})},
        )


def authorization(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class OidcServer:
    """Serves each registered provider at ``http://127.0.0.1:<port>/<realm>``."""

    def __init__(self) -> None:
        self.providers: dict[str, IdentityProvider] = {}
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                realm, _, rest = self.path.lstrip("/").partition("/")
                provider = server.providers.get(realm)
                if provider is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                provider.requests.append(f"/{rest}")
                time.sleep(provider.delay)
                if not provider.available:
                    self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                if rest in provider.raw_responses:
                    status, headers, raw = provider.raw_responses[rest]
                    self.send_response(status)
                    for name, value in {
                        "Content-Length": str(len(raw)),
                        **headers,
                    }.items():
                        self.send_header(name, value)
                    self.end_headers()
                    pieces = (
                        [raw[i : i + 1] for i in range(len(raw))]
                        if provider.drip
                        else [raw]
                    )
                    try:
                        for piece in pieces:
                            time.sleep(provider.drip)
                            self.wfile.write(piece)
                            self.wfile.flush()
                    # The API hung up first, as its deadline makes it.
                    except OSError:
                        pass
                    return
                documents = {
                    ".well-known/openid-configuration": provider.discovery,
                    "protocol/openid-connect/certs": provider.jwks,
                }
                document = documents.get(rest)
                if document is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                body = json.dumps(document()).encode()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                """Quiet: pytest shows a failing test's own output."""

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._http.server_address[1]}"
        self._thread = threading.Thread(target=self._http.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture(scope="session")
def oidc_server() -> Iterator[OidcServer]:
    server = OidcServer()
    yield server
    server.stop()


@pytest.fixture
def unpublished_key() -> SigningKey:
    """A key that no provider publishes, as an attacker would sign with."""
    return new_signing_key(index=UNPUBLISHED_KEY_INDEX)


@pytest.fixture
def offline_identity_provider() -> IdentityProvider:
    """A provider that signs tokens but serves nothing, for unit tests, which
    hand its documents to the code under test themselves."""
    return IdentityProvider(issuer=TEST_ISSUER)


@pytest.fixture
def identity_provider(oidc_server: OidcServer) -> Iterator[IdentityProvider]:
    """A provider of the test's own, at an issuer no other test uses."""
    realm = f"realm-{secrets.token_hex(4)}"
    provider = IdentityProvider(issuer=f"{oidc_server.base_url}/{realm}")
    oidc_server.providers[realm] = provider
    yield provider
    del oidc_server.providers[realm]


@pytest.fixture
def api_settings(
    worker_database: WorkerDatabase, identity_provider: IdentityProvider
) -> ApiSettings:
    """The API's settings: it signs in as ``portled_api`` to this worker's database,
    trusts the test's identity provider, and is served over HTTPS at a name that
    isn't loopback.

    Every setting the app reads is given here, at its default where the tests
    expect one. A ``PORTLED_*`` variable in the developer's shell would otherwise
    change what the tests check.
    """
    return ApiSettings(
        database=worker_database.settings_for("portled_api"),
        oidc=OidcSettings(issuer=identity_provider.issuer),
        public_url="https://ledger.example",
    )


@pytest.fixture
def local_api_settings(api_settings: ApiSettings) -> ApiSettings:
    """The same API in local HTTP mode (docs/security.md#local-http-mode)."""
    return api_settings.model_copy(update={"public_url": "http://127.0.0.1:8000"})


@pytest.fixture
def clock() -> FixedClock:
    """The time the app is given. A test moves it with ``advance``, never sleeps."""
    return FixedClock(START)


class OpenClient(Protocol):
    def __call__(self, settings: ApiSettings | None = None) -> TestClient:
        """A new client of the app with ``settings``, by default ``api_settings``."""
        ...


@pytest.fixture
def open_client(api_settings: ApiSettings, clock: FixedClock) -> Iterator[OpenClient]:
    """Opens clients of the app, which runs on ``clock``. Each one calls the app at
    its public URL, and doesn't follow redirects. Each app has a key cache of its
    own."""
    with ExitStack() as clients:

        def open_(settings: ApiSettings | None = None) -> TestClient:
            settings = settings or api_settings
            client = TestClient(
                create_app(settings, clock),
                base_url=settings.public_url,
                follow_redirects=False,
            )
            return clients.enter_context(client)

        yield open_


@pytest.fixture
def client(open_client: OpenClient) -> TestClient:
    """A client of the app served over HTTPS."""
    return open_client()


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
