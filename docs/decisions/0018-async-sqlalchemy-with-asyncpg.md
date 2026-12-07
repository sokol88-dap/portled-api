# ADR-0018: Async SQLAlchemy, with asyncpg by default or psycopg, one driver per image

- **Status:** Accepted, 2026-12-07
- **Spec:** [§2 Architecture](../../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime), which names FastAPI, SQLAlchemy and PostgreSQL
- **Supersedes:** [ADR-0002](0002-sync-sqlalchemy.md)

## Context

The product owner chose asyncpg as the default database driver, and asked that psycopg 3 stay available. An image should hold only the driver it uses, to keep it small.

asyncpg is an asyncio driver. SQLAlchemy reaches it only through its asyncio extension. SQLAlchemy 2.1 no longer offers a synchronous fallback for an async driver. So asyncpg can't sit under the synchronous engines, sessions and endpoints of [ADR-0002](0002-sync-sqlalchemy.md). psycopg 3 has an asyncio mode of its own, which the same extension uses.

## Decision

- **One async code path for both drivers.** Every engine is an `AsyncEngine`, built by `db/engine.py::create_database_engine` with `create_async_engine`. The unit of work opens an `AsyncSession` in `async with uow.owner_transaction(owner_id)` or `async with uow.system_transaction()`. Repositories, services, routes and the `current_user` dependency are `async def`.
- **The driver is a setting.** `PORTLED_DATABASE__DRIVER` is `asyncpg`, the default, or `psycopg`. Every process reads it from its own `DatabaseSettings`, and the URL's driver name follows it: `postgresql+asyncpg` or `postgresql+psycopg`.
- **Packaging: one driver per install.**
  - `sqlalchemy[asyncio]`, which brings `greenlet`, is a runtime dependency. Neither driver is.
  - Each driver is an extra: `asyncpg` and `psycopg` (`psycopg[binary]`). A runtime install names one. The `dev` group installs both, so the tests can check each one.
  - The Dockerfile's build argument `DATABASE_DRIVER`, `asyncpg` by default, names the extra it installs, and the image sets `PORTLED_DATABASE__DRIVER` to it. Compose builds the image with `.env`'s `PORTLED_DATABASE__DRIVER`. So one variable picks the driver an image holds and uses.
- **No driver outside `src/db`.**
  - The services read what PostgreSQL refused through `db/errors.py`. It gives the SQLSTATE and the violated constraint's name of a `DBAPIError` from either driver, using `DBAPIError.driver_exception`.
  - No other module imports `asyncpg` or `psycopg`, because an install holds only one of them.
- **Blocking work stays off the event loop.** Validating an access token can wait for the provider's keys over the network, so `current_user` runs it with `run_in_threadpool`. The CLI runs each command with `asyncio.run`. Alembic's `env.py` runs the synchronous migrations on an async connection with `run_sync`.

## Consequences

- This reverses ADR-0002, and its rewrite touched every repository and service signature, as ADR-0002 predicted. The data layer is the same Core SQL as before, and nothing uses the ORM's lazy loading, so there are no `MissingGreenlet` traps to guard against.
- A pooled connection belongs to the event loop that opened it. So an engine is used only on one loop.
  - In the tests, every async test and fixture runs on one asyncio loop for the whole session ([testing.md](../testing.md#async-tests)).
  - An app under `TestClient` runs on the client's own loop. It uses the engine that `create_app` builds, never a test's engine.
- The two drivers report some failures differently. A server that refuses the connection is an `OSError` on asyncpg and a `DBAPIError` on psycopg, so `GET /health/ready` catches both. `tests/integration/db/test_drivers.py` runs the owner context, the refusals as the services read them, the readiness check and the migrations on each driver.
- The whole suite runs on asyncpg. Only the driver-specific tests run on psycopg. CI builds an image with each driver, and checks that each holds and uses only its own ([operations.md](../operations.md#ci-workflow)).
- A process given a driver its image lacks stops at start with `ModuleNotFoundError`. A build given a name that isn't an extra stops at its first `uv sync`.
- Both drivers read libpq's `PGSSLMODE` and `PGSSLROOTCERT`, but asyncpg protects the connection less than libpq would in some cases ([operations.md](../operations.md#tls-to-the-database)). So `db/engine.py` refuses each of them on asyncpg at start:
  - `PGSSLROOTCERT=system`, in any mode. libpq takes it as the system's CA roots, verifies the server, and refuses any mode but `verify-full`; asyncpg reads it as a file name, and without `PGSSLMODE` it would not verify at all.
  - A CA file, in `PGSSLROOTCERT` or at libpq's default `~/.postgresql/root.crt`, without `PGSSLMODE` set to `require`, `verify-ca` or `verify-full`. libpq checks the server against the file; below `require`, asyncpg ignores the file and accepts any certificate.
  - With `PGSSLMODE=disable` neither driver uses TLS, so the CA file doesn't matter.
  - A libpq variable that asyncpg never reads, set to make libpq enforce something: `PGREQUIRESSL=1` without `PGSSLMODE`, `PGCHANNELBINDING=require`, `PGGSSENCMODE=require`, any `PGREQUIREAUTH`, any `PGSSLCRLDIR`, or any `PGSERVICE`, since asyncpg reads a service file only from a connection string, which SQLAlchemy never gives it.
- asyncpg's own codec writes `date.min` and `date.max`, 0001-01-01 and 9999-12-31, as PostgreSQL's `-infinity` and `infinity`. Both are business dates the API takes, and psycopg can't read infinity. So `db/engine.py` gives each asyncpg connection a date codec that sends and reads the day itself, and `test_drivers.py` reads each driver's dates on the other.
- asyncpg reads only some of libpq's other variables. It ignores `PGOPTIONS`, `PGCONNECT_TIMEOUT` and `PGAPPNAME`, which only psycopg obeys ([operations.md](../operations.md#environment-variables)).
- CI builds the app in each image on that image's driver, and scans both images with Trivy.
- The concurrency tests race asyncio tasks, each on a connection of its own, instead of threads. The races over HTTP against `live_server` still use threads.
- The worker of step 3.2 will be an asyncio loop. It will run the CPU-bound Docling, OCR and model calls in worker threads, so they don't block its database work.

## Alternatives considered

- **Keep sync SQLAlchemy, with psycopg only (ADR-0002).** It is the simplest code, but it doesn't meet the product owner's choice of asyncpg.
- **asyncpg in every image, and psycopg added with a build argument.** It was simpler to package, but a psycopg image then carried asyncpg's 15 MB unused, and two variables had to agree: one for the build and one for the driver.
- **Async services, with repositories kept synchronous through `AsyncSession.run_sync`.** That diff is smaller, but it mixes two styles in every feature, and every service still becomes async.
- **The whole suite on both drivers in CI.** That gives the most coverage, but it doubles the test time. The driver-specific tests cover what differs between the drivers.
