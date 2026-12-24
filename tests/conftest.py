"""Shared fixtures: real PostgreSQL under the runtime roles, a real object store, and
a stand-in provider."""

import hashlib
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
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, BinaryIO, NamedTuple, Protocol, cast
from uuid import UUID, uuid4

import jwt
import pytest
import uvicorn
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import (
    URL,
    Connection,
    Engine,
    create_engine,
    insert,
    make_url,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

from src.api.app import create_app
from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.catalog.tables import accounts, assets
from src.common.clock import FixedClock
from src.common.errors import ERROR_REASONS, FIELD_REASONS, ObjectStoreUnavailable
from src.common.ids import OwnerId, new_id
from src.config import (
    ApiSettings,
    DatabaseDriver,
    DatabaseSettings,
    ExtractorAccessSettings,
    JobSettings,
    ObjectStoreSettings,
    OidcSettings,
    ProcessSettings,
)
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports import service as imports
from src.imports.object_store import (
    ListedObject,
    OpenedObject,
    OriginalStore,
    PresignedUrl,
    S3OriginalStore,
    StoredObject,
    originals_prefix,
    s3_client,
)
from src.imports.schemas import UploadForm
from src.imports.tables import import_jobs, stored_files
from src.imports.uploads import SpooledFile
from src.ledger.tables import (
    balance_snapshots,
    idempotency_keys,
    lot_allocations,
    lots,
    movements,
    operation_components,
    operation_links,
    operation_revisions,
    operation_sources,
    operations,
)
from src.portfolio.tables import quotes

if TYPE_CHECKING:
    from mypy_boto3_s3.literals import BucketLocationConstraintType

REPO_ROOT = Path(__file__).parents[1]
BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-roles.sql"
KEYCLOAK_BOOTSTRAP = REPO_ROOT / "deploy" / "postgres" / "bootstrap-keycloak.sql"
ROLE_PASSWORDS = ("migrator_password", "api_password")
# xdist workers sharing a server take turns at changing the roles under this lock.
# PostgreSQL keeps an advisory lock to one database, so every holder takes it through
# the superuser engine, in the superuser's database.
ROLES_LOCK = "hashtext('portled bootstrap')"
TAKE_THE_ROLES_LOCK = text(f"SELECT pg_advisory_xact_lock({ROLES_LOCK})")
SHARE_THE_ROLES_LOCK = text(f"SELECT pg_advisory_xact_lock_shared({ROLES_LOCK})")
# What the role bootstrap gave portled_worker until step 3.1.
BUNDLED_WORKER = rb"""\set ON_ERROR_STOP on
ALTER ROLE portled_worker LOGIN PASSWORD :'password';
GRANT CONNECT ON DATABASE portled TO portled_worker;
"""
# What it has done to the role since.
RETIRED_WORKER = rb"""\set ON_ERROR_STOP on
ALTER ROLE portled_worker NOLOGIN PASSWORD NULL;
REVOKE CONNECT ON DATABASE portled FROM portled_worker;
"""
READ_THE_WORKER_ROLE = text(
    "SELECT rolcanlogin, rolpassword IS NOT NULL,"
    " has_database_privilege(oid, 'portled', 'CONNECT')"
    " FROM pg_authid WHERE rolname = 'portled_worker'"
)
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
# Superusers bypass the row policies, so this reaches every owner's jobs.
PARK_THE_QUEUE = text(
    "UPDATE portled.import_jobs SET next_claim_at = '9999-12-31 00:00Z'"
    " WHERE stage IN ('queued', 'reading', 'extracting', 'checking')"
)
SERVER_IMAGE = "postgres:18.7-trixie@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328"
OBJECT_STORE_IMAGE = "dxflrs/garage:v2.6.0@sha256:4b5a318fc9fe2fbec5d3af590eeafe05d83492e6411266fa0b9e215c20264013"
# The store's configuration in Compose, so the tests run the store as it runs there.
OBJECT_STORE_CONFIG = REPO_ROOT / "deploy" / "objectstore" / "garage.toml"
OBJECT_STORE_REGION = "garage"

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
AUDIENCE = "portled-api"
USER_ROLE = "portled-user"
EXTRACTOR_CLIENT = "portled-doc-extractor"
EXTRACTOR_ROLE = "portled-extractor"
TEST_ISSUER = "https://identity.example/realms/portled"

type MakeUser = Callable[[str], Awaitable[OwnerId]]
type MakeLedger = Callable[[str], Awaitable[Ledger]]
type PrivilegesOf = Callable[[AsyncEngine, str], Awaitable[dict[str, str]]]

# Effective privileges, so a grant through PUBLIC or an inherited role counts too.
# A column is listed only for a privilege its table doesn't give as a whole.
EFFECTIVE_PRIVILEGES = text(
    """
    WITH relations AS (
        SELECT pg_class.oid, relkind, format('%I.%I', nspname, relname) AS name
          FROM pg_class JOIN pg_namespace ON pg_namespace.oid = relnamespace
         WHERE nspname IN ('portled', 'public')
           AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
    )
    SELECT name, string_agg(privilege, ', ' ORDER BY privilege)
      FROM (SELECT nspname::text, privilege
              FROM pg_namespace, unnest(ARRAY['USAGE', 'CREATE']) AS privilege
             WHERE nspname IN ('portled', 'public')
               AND has_schema_privilege(:role, oid, privilege)
            UNION ALL
            SELECT name, privilege
              FROM relations,
                   unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE',
                                'REFERENCES', 'TRIGGER', 'MAINTAIN']) AS privilege
             WHERE relkind <> 'S' AND has_table_privilege(:role, oid, privilege)
            UNION ALL
            SELECT name, privilege
              FROM relations, unnest(ARRAY['USAGE', 'SELECT', 'UPDATE']) AS privilege
             WHERE relkind = 'S' AND has_sequence_privilege(:role, oid, privilege)
            UNION ALL
            SELECT format('%s.%I', name, attname), privilege
              FROM relations
              JOIN pg_attribute
                ON attrelid = relations.oid AND attnum > 0 AND NOT attisdropped,
                   unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS privilege
             WHERE relkind <> 'S'
               AND has_column_privilege(:role, relations.oid, attnum, privilege)
               AND NOT has_table_privilege(:role, relations.oid, privilege)
            UNION ALL
            SELECT format('%I.%I(%s)', nspname, proname, oidvectortypes(proargtypes)),
                   'EXECUTE'
              FROM pg_proc JOIN pg_namespace ON pg_namespace.oid = pronamespace
             WHERE nspname IN ('portled', 'public')
               AND has_function_privilege(:role, pg_proc.oid, 'EXECUTE')
           ) AS effective (name, privilege)
     GROUP BY name
    """
)


class SuperuserSettings(BaseModel):
    """The host and password have no default, so a partial setup stops the run."""

    model_config = ConfigDict(hide_input_in_errors=True)

    host: str
    port: int = 5432
    name: str = "postgres"
    user: str = "postgres"
    password: SecretStr


class ObjectStoreServerSettings(BaseModel):
    """A store the tests may create buckets in. The endpoint, key and secret have no
    default, so a partial setup stops the run."""

    model_config = ConfigDict(hide_input_in_errors=True)

    endpoint_url: str
    access_key_id: str
    secret_access_key: SecretStr
    region: str = OBJECT_STORE_REGION


class PytestSettings(ProcessSettings):
    """Its own prefix, so the app's settings never point tests at the app's database
    or bucket."""

    test_database: SuperuserSettings | None = None
    test_object_store: ObjectStoreServerSettings | None = None


@dataclass(frozen=True)
class Server:
    superuser_url: URL
    psql: tuple[str, ...]
    psql_environment: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class WorkerDatabase:
    """Holds no superuser credentials, so no test can sign in as the superuser."""

    host: str
    port: int
    name: str
    role_password: str

    def settings_for(self, role: str) -> DatabaseSettings:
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
        """Run in its own process, as Compose's ``migrate`` service does."""
        self._alembic("upgrade", revision, driver)

    def downgrade(self, revision: str, driver: DatabaseDriver = "asyncpg") -> None:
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


class WorkerRole(NamedTuple):
    can_login: bool
    has_password: bool
    can_connect: bool


@dataclass(frozen=True)
class DatabaseServer:
    _server: Server
    _superuser: Engine
    role_password: str

    def rerun_the_role_bootstrap_over_the_bundled_worker(
        self,
    ) -> tuple[WorkerRole, WorkerRole]:
        """Give ``portled_worker`` what the bootstrap gave it until step 3.1, then run
        the bootstrap again. Returns the role before and after the rerun.

        The role is retired again even if the rerun fails, so no later test meets a
        role that can sign in.
        """
        with self._superuser.begin() as connection:
            connection.execute(TAKE_THE_ROLES_LOCK)
            try:
                run_psql(self._server, BUNDLED_WORKER, {"password": self.role_password})
                before = WorkerRole(*connection.execute(READ_THE_WORKER_ROLE).one())
                run_psql(
                    self._server,
                    BOOTSTRAP.read_bytes(),
                    dict.fromkeys(ROLE_PASSWORDS, self.role_password),
                )
                after = WorkerRole(*connection.execute(READ_THE_WORKER_ROLE).one())
            finally:
                run_psql(self._server, RETIRED_WORKER, {})
            return before, after

    @contextmanager
    def settled_worker_role(self) -> Generator[WorkerRole]:
        """Read ``portled_worker`` and keep the roles' lock, shared, until the block
        ends, so no other xdist worker reruns the bootstrap meanwhile."""
        with self._superuser.begin() as connection:
            connection.execute(SHARE_THE_ROLES_LOCK)
            yield WorkerRole(*connection.execute(READ_THE_WORKER_ROLE).one())

    def park_the_queue(self, database: WorkerDatabase) -> None:
        """Move every open job in ``database`` past any time a test claims at. A
        claim looks across owners, so it would take other tests' jobs."""
        url = self._superuser.url.set(database=database.name)
        engine = create_engine(url, hide_parameters=True)
        try:
            with engine.begin() as connection:
                connection.execute(PARK_THE_QUEUE)
        finally:
            engine.dispose()

    @contextmanager
    def database(self, name: str) -> Generator[WorkerDatabase]:
        create_database(self._superuser, name)
        server = self._superuser.url
        assert server.host is not None and server.port is not None
        try:
            yield WorkerDatabase(server.host, server.port, name, self.role_password)
        finally:
            drop_database(self._superuser, name)


@contextmanager
def postgres_server() -> Generator[Server]:
    if server := PytestSettings().test_database:
        password = server.password.get_secret_value()
        # psql gets the password in its environment, since errors show its arguments.
        libpq_url = URL.create(
            "postgresql",
            username=server.user,
            host=server.host,
            port=server.port,
            database=server.name,
        )
        yield Server(
            libpq_url.set(drivername="postgresql+psycopg", password=password),
            ("psql", f"--dbname={libpq_url.render_as_string()}"),
            {"PGPASSWORD": password},
        )
        return
    with PostgresContainer(SERVER_IMAGE, driver="psycopg") as container:
        container_id = container.get_wrapped_container().id
        assert container_id is not None
        psql = ("docker", "exec", "--interactive", container_id, "psql")
        yield Server(
            make_url(container.get_connection_url()),
            (*psql, f"--username={container.username}"),
            {},
        )


def autocommit(engine: Engine) -> Connection:
    """CREATE and DROP DATABASE refuse a transaction."""
    return engine.connect().execution_options(isolation_level="AUTOCOMMIT")


def run_psql(server: Server, script: bytes, variables: Mapping[str, str]) -> None:
    subprocess.run(
        [
            *server.psql,
            "--no-psqlrc",
            *(f"--set={name}={value}" for name, value in variables.items()),
            "--file=-",
        ],
        input=script,
        env={**os.environ, **server.psql_environment},
        check=True,
    )


def bootstrap_roles(server: Server, superuser: Engine, role_password: str) -> None:
    """Run the production bootstraps. Workers sharing a server take turns."""
    with superuser.begin() as connection:
        connection.execute(TAKE_THE_ROLES_LOCK)
        for bootstrap, passwords in (
            (BOOTSTRAP, ROLE_PASSWORDS),
            (KEYCLOAK_BOOTSTRAP, ("keycloak_password",)),
        ):
            run_psql(
                server, bootstrap.read_bytes(), dict.fromkeys(passwords, role_password)
            )


def create_database(superuser: Engine, name: str) -> None:
    with autocommit(superuser) as connection:
        database = connection.dialect.identifier_preparer.quote(name)
        connection.execute(text(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {database} OWNER portled_migrator"))
        connection.execute(text(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC"))
        connection.execute(text(f"GRANT CONNECT ON DATABASE {database} TO portled_api"))


def drop_database(superuser: Engine, name: str) -> None:
    with autocommit(superuser) as connection:
        database = connection.dialect.identifier_preparer.quote(name)
        connection.execute(text(f"DROP DATABASE {database} WITH (FORCE)"))


@pytest.fixture(scope="session")
def database_server(testrun_uid: str) -> Iterator[DatabaseServer]:
    with postgres_server() as server:
        superuser = create_engine(server.superuser_url, hide_parameters=True)
        # One password per run, so a rerun bootstrap leaves other workers' valid.
        bootstrap_roles(server, superuser, role_password=testrun_uid)

        yield DatabaseServer(server, superuser, role_password=testrun_uid)

        superuser.dispose()


@pytest.fixture(scope="session")
def worker_database(
    database_server: DatabaseServer, worker_id: str
) -> Iterator[WorkerDatabase]:
    with database_server.database(f"portled_test_{worker_id}") as database:
        database.migrate()
        yield database


@pytest.fixture
def empty_queue(
    database_server: DatabaseServer, worker_database: WorkerDatabase
) -> None:
    """No job of an earlier test is claimable: only this test's own jobs are."""
    database_server.park_the_queue(worker_database)


@pytest.fixture
def unmigrated_database(
    database_server: DatabaseServer, worker_id: str
) -> Iterator[WorkerDatabase]:
    """As the bootstrap leaves ``portled``: no schema and no ``alembic_version``."""
    with database_server.database(f"portled_test_{worker_id}_unmigrated") as database:
        yield database


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """One loop for the session, so session engines keep their pooled connections."""
    return "asyncio"


@pytest.fixture(scope="session")
async def api_engine(worker_database: WorkerDatabase) -> AsyncIterator[AsyncEngine]:
    engine = create_database_engine(worker_database.settings_for("portled_api"))
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
def privileges_of() -> PrivilegesOf:
    """``await privileges_of(engine, role)`` names each schema, table, column,
    sequence and function the role may use, and how.

    It reads the catalog by the role's name, so it needs no login as that role.
    """

    async def privileges(engine: AsyncEngine, role: str) -> dict[str, str]:
        async with engine.connect() as connection:
            return {
                name: granted
                for name, granted in await connection.execute(
                    EFFECTIVE_PRIVILEGES, {"role": role}
                )
            }

    return privileges


@pytest.fixture(scope="session")
def api_uow(api_engine: AsyncEngine) -> UnitOfWork:
    return UnitOfWork(api_engine)


@pytest.fixture(scope="session")
async def single_connection_engine(
    worker_database: WorkerDatabase,
) -> AsyncIterator[AsyncEngine]:
    """One pooled connection, so consecutive transactions share a server session."""
    engine = create_database_engine(
        worker_database.settings_for("portled_api"), pool_size=1
    )
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
async def migrator_uow(worker_database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    """As the storage commands run: ``portled_migrator``, under each owner's context."""
    engine = create_database_engine(worker_database.settings_for("portled_migrator"))
    yield UnitOfWork(engine)
    await engine.dispose()


@contextmanager
def object_store_running() -> Generator[ObjectStoreServerSettings]:
    """The store ``PORTLED_TEST_OBJECT_STORE__*`` names, or the pinned Garage in a
    container, whose key may create buckets."""
    if server := PytestSettings().test_object_store:
        yield server
        return
    key_id = f"GK{secrets.token_hex(12)}"
    secret = secrets.token_hex(32)
    container = (
        DockerContainer(OBJECT_STORE_IMAGE)
        .with_command(["/garage", "server", "--single-node", "--default-access-key"])
        .with_envs(
            GARAGE_RPC_SECRET=secrets.token_hex(32),
            GARAGE_DEFAULT_ACCESS_KEY=key_id,
            GARAGE_DEFAULT_SECRET_KEY=secret,
        )
        .with_copy_into_container(OBJECT_STORE_CONFIG, "/etc/garage.toml")
        .with_exposed_ports(3900, 3903)
        .waiting_for(HttpWaitStrategy(3903, "/health"))
    )
    with container:
        host = container.get_container_host_ip()
        yield ObjectStoreServerSettings(
            endpoint_url=f"http://{host}:{container.get_exposed_port(3900)}",
            access_key_id=key_id,
            secret_access_key=SecretStr(secret),
        )


def empty_bucket(settings: ObjectStoreSettings) -> None:
    client = s3_client(settings)
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=settings.bucket
    ):
        for listed in page.get("Contents", []):
            if (key := listed.get("Key")) is not None:
                client.delete_object(Bucket=settings.bucket, Key=key)


def create_bucket(settings: ObjectStoreSettings) -> None:
    """In the store's region. S3's default region takes no location constraint."""
    client = s3_client(settings)
    if settings.region == "us-east-1":
        client.create_bucket(Bucket=settings.bucket)
        return
    # The stubs name AWS's regions only, and another store has regions of its own.
    region = cast("BucketLocationConstraintType", settings.region)
    client.create_bucket(
        Bucket=settings.bucket,
        CreateBucketConfiguration={"LocationConstraint": region},
    )


@pytest.fixture(scope="session")
def object_store(worker_id: str) -> Iterator[ObjectStoreSettings]:
    """A bucket of this xdist worker's own, removed with what it holds at the end. A
    bucket left behind by a crashed run is emptied first."""
    with object_store_running() as server:
        settings = ObjectStoreSettings(
            endpoint_url=server.endpoint_url,
            region=server.region,
            bucket=f"portled-test-{worker_id}",
            access_key_id=server.access_key_id,
            secret_access_key=server.secret_access_key,
        )
        client = s3_client(settings)
        try:
            create_bucket(settings)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "BucketAlreadyOwnedByYou":
                raise
            empty_bucket(settings)

        yield settings

        empty_bucket(settings)
        client.delete_bucket(Bucket=settings.bucket)


@pytest.fixture(scope="session")
def original_store(object_store: ObjectStoreSettings) -> OriginalStore:
    """The store the app uses, for a test to look into or change behind its back."""
    return S3OriginalStore(object_store)


@dataclass(frozen=True)
class OwnerStorage:
    """What the database and the store hold of one owner's originals."""

    uow: UnitOfWork
    store: OriginalStore

    async def files(self, owner: OwnerId) -> dict[UUID, str]:
        """Each stored file's state, by its ID."""
        async with self.uow.owner_transaction(owner) as session:
            found = await session.execute(
                select(stored_files.c.id, stored_files.c.storage_state)
            )
            return {file_id: state for file_id, state in found}

    async def jobs(self, owner: OwnerId) -> list[tuple[UUID, UUID, str]]:
        """Each import's ID, file and stage, oldest first."""
        async with self.uow.owner_transaction(owner) as session:
            found = await session.execute(
                select(
                    import_jobs.c.id, import_jobs.c.file_id, import_jobs.c.stage
                ).order_by(import_jobs.c.id)
            )
            return [(job_id, file_id, stage) for job_id, file_id, stage in found]

    async def objects(self, owner: OwnerId) -> list[ListedObject]:
        return [listed async for listed in self.store.keys(originals_prefix(owner))]


@pytest.fixture(scope="session")
def owner_storage(api_uow: UnitOfWork, original_store: OriginalStore) -> OwnerStorage:
    return OwnerStorage(api_uow, original_store)


@dataclass(frozen=True)
class PutFailingLate:
    """The real store, except that a put raises after its bytes are in the store, as
    when the connection drops before the store's answer arrives."""

    store: OriginalStore

    async def put(self, key: str, file: BinaryIO, size: int, sha256: bytes) -> None:
        await self.store.put(key, file, size, sha256)
        raise ObjectStoreUnavailable()

    async def open(self, key: str) -> OpenedObject | None:
        return await self.store.open(key)

    async def head(self, key: str) -> StoredObject | None:
        return await self.store.head(key)

    async def delete(self, key: str) -> None:
        await self.store.delete(key)

    def keys(self, prefix: str) -> AsyncIterator[ListedObject]:
        return self.store.keys(prefix)

    def presign_get(self, key: str, expires_in: timedelta) -> PresignedUrl:
        return self.store.presign_get(key, expires_in)


@pytest.fixture(scope="session")
def put_failing_late(original_store: OriginalStore) -> OriginalStore:
    return PutFailingLate(original_store)


class UploadDirectly(Protocol):
    async def __call__(
        self, owner: OwnerId, content: bytes, store: OriginalStore | None = None
    ) -> UUID: ...


@pytest.fixture
def upload_directly(
    api_uow: UnitOfWork, original_store: OriginalStore, clock: FixedClock
) -> UploadDirectly:
    """``await upload_directly(owner, content)`` uploads as ``POST /imports`` does, on
    the test's own loop, so a test can place another change in its middle. A
    ``store`` of the test's own can place it."""

    async def upload(
        owner: OwnerId, content: bytes, store: OriginalStore | None = None
    ) -> UUID:
        with TemporaryFile() as file:
            file.write(content)
            file.seek(0)
            spooled = SpooledFile(
                file,
                len(content),
                hashlib.sha256(content).digest(),
                "statement.csv",
                "text/csv",
            )
            reply = await imports.upload(
                api_uow, store or original_store, clock, owner, UploadForm(), spooled
            )
        return UUID(str(reply.body["import_id"]))

    return upload


@pytest.fixture
def make_user(api_uow: UnitOfWork) -> MakeUser:
    """``await make_user("alice")`` provisions ``alice-<random>`` as the API would."""

    async def make(name: str) -> OwnerId:
        identity = AuthenticatedIdentity(
            TEST_ISSUER,
            f"{name}-{secrets.token_hex(4)}",
            frozenset({USER_ROLE}),
            client_id="portled-swagger",
        )
        return await user_for(api_uow, identity)

    return make


BOUGHT_ON = date(2024, 6, 3)
SENT_ON = date(2024, 6, 11)


@dataclass(frozen=True, slots=True)
class Ledger:
    """The IDs of one owner's ledger rows, chosen before they are written.

    A lot is bought, then moved by a same-day transfer whose fee is booked
    separately and linked to the transfer's fee component.
    """

    owner: OwnerId
    sender: UUID = field(default_factory=new_id)
    receiver: UUID = field(default_factory=new_id)
    asset: UUID = field(default_factory=new_id)
    buy: UUID = field(default_factory=new_id)
    transfer: UUID = field(default_factory=new_id)
    fee: UUID = field(default_factory=new_id)
    revision: UUID = field(default_factory=new_id)
    fee_revision: UUID = field(default_factory=new_id)
    sent: UUID = field(default_factory=new_id)
    received: UUID = field(default_factory=new_id)
    component: UUID = field(default_factory=new_id)
    lot: UUID = field(default_factory=new_id)
    snapshot: UUID = field(default_factory=new_id)

    def transfer_legs(
        self, sender: UUID, receiver: UUID, leg_ids: tuple[UUID, UUID]
    ) -> list[dict[str, object]]:
        """Both legs of a same-day transfer of 4 units, in this ledger's transfer."""
        leg = {
            "owner_id": self.owner,
            "operation_id": self.transfer,
            "revision_id": self.revision,
            "holder_kind": "account",
            "asset_id": self.asset,
            "bucket": "available",
            "effective_on": SENT_ON,
            "is_current": True,
        }
        sending, receiving = leg_ids
        return [
            {
                **leg,
                "id": sending,
                "leg_no": 1,
                "account_id": sender,
                "quantity": Decimal(-4),
                "role": "transfer_out",
            },
            {
                **leg,
                "id": receiving,
                "leg_no": 2,
                "account_id": receiver,
                "quantity": Decimal(4),
                "role": "transfer_in",
            },
        ]

    def lot_allocation(
        self, movement: UUID, lot: UUID, quantity: Decimal
    ) -> dict[str, object]:
        return {
            "owner_id": self.owner,
            "id": new_id(),
            "movement_id": movement,
            "lot_id": lot,
            "asset_id": self.asset,
            "quantity": quantity,
            "basis": "explicit",
        }

    async def write(self, uow: UnitOfWork) -> None:
        """Rows in every ledger table, written as the API role."""
        owner = {"owner_id": self.owner}
        async with uow.owner_transaction(self.owner) as session:
            await session.execute(
                insert(accounts),
                [
                    {
                        **owner,
                        "id": account,
                        "kind": "wallet",
                        "label": label,
                        "tracking_mode": "ledger",
                    }
                    for account, label in (
                        (self.sender, "Wallet A"),
                        (self.receiver, "Wallet B"),
                    )
                ],
            )
            await session.execute(
                insert(assets).values(
                    **owner, id=self.asset, asset_class="crypto", name="Coin C"
                )
            )
            kinds = ((self.buy, "buy"), (self.transfer, "transfer"), (self.fee, "fee"))
            revisions = {
                self.buy: new_id(),
                self.transfer: self.revision,
                self.fee: self.fee_revision,
            }
            await session.execute(
                insert(operations),
                [
                    {
                        **owner,
                        "id": operation,
                        "type": kind,
                        "current_revision": 1,
                        "status": "active",
                        "occurred_on": BOUGHT_ON if kind == "buy" else SENT_ON,
                    }
                    for operation, kind in kinds
                ],
            )
            await session.execute(
                insert(operation_revisions),
                [
                    {
                        **owner,
                        "id": revisions[operation],
                        "operation_id": operation,
                        "revision": 1,
                        "kind": "original",
                        "type": kind,
                        "payload": {},
                    }
                    for operation, kind in kinds
                ],
            )
            await session.execute(
                insert(movements),
                self.transfer_legs(
                    self.sender, self.receiver, (self.sent, self.received)
                ),
            )
            await session.execute(
                insert(operation_components).values(
                    **owner,
                    id=self.component,
                    revision_id=self.revision,
                    component="fee",
                    amount=Decimal("0.1"),
                    asset_id=self.asset,
                )
            )
            await session.execute(
                insert(operation_links).values(
                    **owner,
                    id=new_id(),
                    operation_id=self.fee,
                    revision_id=self.fee_revision,
                    related_operation_id=self.transfer,
                    component_id=self.component,
                    relation="booked_separately",
                )
            )
            await session.execute(
                insert(operation_sources).values(
                    **owner,
                    id=new_id(),
                    operation_id=self.transfer,
                    account_id=self.sender,
                    source_system="statement",
                    external_id="TX-1",
                )
            )
            await session.execute(
                insert(lots).values(
                    **owner,
                    id=self.lot,
                    asset_id=self.asset,
                    origin_operation_id=self.buy,
                    acquired_on=BOUGHT_ON,
                    original_quantity=Decimal(10),
                    cost_status="unknown",
                )
            )
            await session.execute(
                insert(lot_allocations),
                [
                    self.lot_allocation(self.sent, self.lot, Decimal(-4)),
                    self.lot_allocation(self.received, self.lot, Decimal(4)),
                ],
            )
            await session.execute(
                insert(balance_snapshots).values(
                    **owner,
                    id=self.snapshot,
                    account_id=self.receiver,
                    asset_id=self.asset,
                    observed_on=SENT_ON,
                    quantity=Decimal(4),
                    purpose="statement",
                    source="Statement 1",
                )
            )
            await session.execute(
                insert(quotes).values(
                    **owner,
                    id=new_id(),
                    asset_id=self.asset,
                    quote_currency="USD",
                    quoted_on=SENT_ON,
                    price=Decimal("101.5"),
                    source="manual",
                )
            )
            await session.execute(
                insert(idempotency_keys).values(
                    **owner,
                    id=new_id(),
                    method="POST",
                    resource="POST /operations",
                    key="transfer-1",
                    fingerprint=bytes(32),
                )
            )


@pytest.fixture
def make_ledger(api_uow: UnitOfWork, make_user: MakeUser) -> MakeLedger:
    """``await make_ledger("alice")`` provisions alice and writes her ledger."""

    async def make(name: str) -> Ledger:
        ledger = Ledger(await make_user(name))
        await ledger.write(api_uow)
        return ledger

    return make


@cache
def rsa_private_key(index: int) -> rsa.RSAPrivateKey:
    """Cached per process: making an RSA key takes a while."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass(frozen=True, slots=True)
class SigningKey:
    key_id: str
    private_key: rsa.RSAPrivateKey

    def public_jwk(self) -> dict[str, object]:
        jwk: dict[str, object] = json.loads(
            RSAAlgorithm.to_jwk(self.private_key.public_key())
        )
        return {**jwk, "kid": self.key_id, "use": "sig", "alg": "RS256"}


def new_signing_key(index: int = 0) -> SigningKey:
    return SigningKey(secrets.token_hex(8), rsa_private_key(index))


UNPUBLISHED_KEY_INDEX = -1


@dataclass
class IdentityProvider:
    """A stand-in OpenID Connect provider serving discovery and JWKS over real HTTP."""

    issuer: str
    signing_key: SigningKey = field(default_factory=new_signing_key)
    published: list[SigningKey] = field(default_factory=list[SigningKey])
    available: bool = True
    delay: float = 0
    # Seconds between body bytes, so no single read times out.
    drip: float = 0
    discovery_changes: dict[str, object] = field(default_factory=dict[str, object])
    # Raw responses by path. A Content-Length header can cut the body short.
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
        self.signing_key = new_signing_key(index=len(self.published))
        self.published.append(self.signing_key)
        return self.signing_key

    def bearer(
        self, subject: str | None = None, *, roles: Collection[str] = (USER_ROLE,)
    ) -> dict[str, str]:
        return authorization(self.access_token(subject, roles=roles))

    def service_token(
        self,
        client_id: str = EXTRACTOR_CLIENT,
        *,
        roles: Collection[str] = (EXTRACTOR_ROLE,),
    ) -> str:
        """As Keycloak issues one to a client's service account, with client
        credentials: the subject is the account's, and the client is named twice."""
        return self.access_token(
            roles=roles, claims={"azp": client_id, "client_id": client_id}
        )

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
        """An RS256 ``at+jwt`` token for ``portled-api``, valid for five minutes."""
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
    return new_signing_key(index=UNPUBLISHED_KEY_INDEX)


@pytest.fixture
def offline_identity_provider() -> IdentityProvider:
    return IdentityProvider(issuer=TEST_ISSUER)


@pytest.fixture
def identity_provider(oidc_server: OidcServer) -> Iterator[IdentityProvider]:
    realm = f"realm-{secrets.token_hex(4)}"
    provider = IdentityProvider(issuer=f"{oidc_server.base_url}/{realm}")
    oidc_server.providers[realm] = provider
    yield provider
    del oidc_server.providers[realm]


@pytest.fixture
def api_settings(
    worker_database: WorkerDatabase,
    identity_provider: IdentityProvider,
    object_store: ObjectStoreSettings,
) -> ApiSettings:
    """Give every setting the app reads, so the shell's ``PORTLED_*`` can't leak in."""
    return ApiSettings(
        database=worker_database.settings_for("portled_api"),
        oidc=OidcSettings(issuer=identity_provider.issuer),
        object_store=object_store,
        extractor=ExtractorAccessSettings(),
        jobs=JobSettings(),
        public_url="https://ledger.example",
        local_host_aliases=[],
    )


@pytest.fixture
def store_down_settings(api_settings: ApiSettings) -> ApiSettings:
    """The app's settings with the store at a port where nothing listens."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    unreachable = api_settings.object_store.model_copy(
        update={"endpoint_url": f"http://127.0.0.1:{port}"}
    )
    return api_settings.model_copy(update={"object_store": unreachable})


@pytest.fixture
def local_api_settings(api_settings: ApiSettings) -> ApiSettings:
    return api_settings.model_copy(update={"public_url": "http://127.0.0.1:8000"})


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(START)


def unlisted_reasons(body: bytes) -> list[str]:
    """The codes in an error body that no list of the public contract has. The 503
    of ``/health/ready`` has no error."""
    error = json.loads(body).get("error")
    if error is None:
        return []
    fields = [field["reason"] for field in error["fields"]]
    return [
        *({error["reason"]} - {*ERROR_REASONS}),
        *(reason for reason in fields if reason not in FIELD_REASONS),
    ]


@contextmanager
def reasons_checked(app: ASGIApp) -> Generator[ASGIApp]:
    """The app, whose block fails at its end if an error body had a reason code that
    the public contract doesn't list. ``/internal/v1`` has a contract of its own.

    It watches what the app sends, so it works for every client and server, and only
    copies the body of an error: a download still streams.
    """
    unlisted: list[str] = []

    async def checked(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        # A server may leave the path prefix it serves the app under in the path.
        path: str = scope["path"].removeprefix(scope.get("root_path", ""))
        status = 0
        body = b""

        async def send_checked(message: Message) -> None:
            nonlocal status, body
            if message["type"] == "http.response.start":
                status = message["status"]
            elif status >= HTTPStatus.BAD_REQUEST:
                body += message.get("body", b"")
                if not message.get("more_body", False):
                    unlisted.extend(
                        f"{scope['method']} {path}: {status} {reason}"
                        for reason in unlisted_reasons(body)
                    )
            await send(message)

        is_internal = path.startswith("/internal/v1/")
        await app(scope, receive, send if is_internal else send_checked)

    yield checked
    assert unlisted == [], (
        "The API answered with a reason code outside ERROR_REASONS and FIELD_REASONS"
        " (src/common/errors.py), which the public contract lists."
    )


type CheckReasons = Callable[[ASGIApp], AbstractContextManager[ASGIApp]]


@pytest.fixture(scope="session")
def check_reasons() -> CheckReasons:
    """``with check_reasons(app) as checked``, for a test that opens a client of its
    own on the real ``/api/v1`` routes. Every client and server here has it."""
    return reasons_checked


class OpenClient(Protocol):
    def __call__(
        self,
        settings: ApiSettings | None = None,
        original_store: OriginalStore | None = None,
    ) -> TestClient: ...


@pytest.fixture
def open_client(api_settings: ApiSettings, clock: FixedClock) -> Iterator[OpenClient]:
    with ExitStack() as clients:

        def open_(
            settings: ApiSettings | None = None,
            original_store: OriginalStore | None = None,
        ) -> TestClient:
            settings = settings or api_settings
            app = create_app(settings, clock, original_store)
            client = TestClient(
                clients.enter_context(reasons_checked(app)),
                base_url=settings.public_url,
                follow_redirects=False,
            )
            return clients.enter_context(client)

        yield open_


@pytest.fixture
def client(open_client: OpenClient) -> TestClient:
    return open_client()


@contextmanager
def serving(app: FastAPI) -> Generator[str]:
    """Uvicorn in a thread, for the parallel connections TestClient can't make, and
    for a request body that TestClient would send whole before the app runs.

    The socket listens before the thread starts, so nothing polls for startup.
    """
    with (
        reasons_checked(app) as checked,
        socket.create_server(("127.0.0.1", 0)) as listener,
    ):
        host, port = listener.getsockname()
        config = uvicorn.Config(checked, log_config=None)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            yield f"http://{host}:{port}"
        finally:
            server.should_exit = True
            thread.join()


type Serve = Callable[[FastAPI], AbstractContextManager[str]]


@pytest.fixture(scope="session")
def serve() -> Serve:
    """``with serve(app) as base_url``: the app over real HTTP."""
    return serving


@pytest.fixture
def live_server(api_settings: ApiSettings) -> Iterator[str]:
    with serving(create_app(api_settings)) as base_url:
        yield base_url
