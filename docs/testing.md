# Testing

This document explains how the checks in [spec §7](../portfolio-ledger-spec-en.md#environment-and-checks) and the acceptance criteria in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) are automated.

## Test layers

| Layer | Directory | Runs against | Purpose |
|---|---|---|---|
| Unit | `tests/unit/` | No database and no network | Accounting rules on `Decimal` values, access-token validation and the signing keys' cache, stages, checkpoint keys, checks, matching, rediff, logging redaction, architecture rules |
| Integration | `tests/integration/` | Real PostgreSQL under the runtime roles, and from step 3.2 a real S3-compatible store | Routes, RLS, grants, definer functions, uploads and downloads, the internal job API, leases, idempotency, concurrent transactions |
| Contract | `tests/contract/` | The two contract files and the app, its routes and models, no network | That the internal API and [its contract](contracts/document-extraction-v1.yaml) agree, and that the [public contract](contracts/portled-api-v1.json) is the one of the code ([Contract tests](#contract-tests)) |
| Acceptance | `tests/acceptance/` | The HTTP API (TestClient or `live_server`) plus the [controlled extractor](#controlled-extractor) | One file per scenario A01–A14 and A16, plus the stage demos |
| Smoke | `tests/smoke/` | A running Compose stack built from the real image, with Keycloak and the object store. The extractor's image isn't published yet ([End-to-end tests with the extractor](#end-to-end-tests-with-the-extractor)). | A15 without the extractor, sign-in through Keycloak end to end, and what survives a restart |

Fast tests cover the accounting rules. Routes, RLS and concurrency always use real PostgreSQL, and originals a real S3-compatible store. **They never use SQLite or mocks.** Tokens come from a stand-in OpenID Connect provider that serves real HTTP ([Identity provider](#identity-provider)), and the smoke tests sign in at the real Keycloak. Extraction results come from the controlled extractor, which drives the real internal API. Nothing in this repository calls a model.

## Markers

| Marker | Meaning | Default |
|---|---|---|
| `smoke` | Needs `PORTLED_SMOKE_BASE_URL` pointing at a running throwaway stack, `PORTLED_SMOKE_KEYCLOAK_URL` and `PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD` for the tests that sign in, and `PORTLED_SMOKE_COMPOSE_PROJECT`, the name of the Compose project that the restart test may take down. The test of the extractor's client runs a container on the stack's shared network, `PORTLED_SMOKE_LINK_NETWORK` (default `portled-link`), and the image's checks look inside the container that publishes the port of `PORTLED_SMOKE_BASE_URL`, so these and the restart test need `docker` | Excluded by `addopts = "-m 'not smoke'"`. The CI `image` job runs these. |

Until step 3.1 `pyproject.toml` also declared `ocr`, which no test used. The OCR tests belong to the extractor's repository.

## Database fixtures

`tests/conftest.py` sets up the database ([ADR-0004](decisions/0004-rls-roles-and-definer-functions.md)):

1. **Server.**
   - It uses the server that `PORTLED_TEST_DATABASE__*` names, and signs in as its superuser. CI sets them for its `postgres:18` service. In this mode the bootstrap runs `psql` from `PATH`, so the host needs the PostgreSQL client. The superuser's password reaches `psql` through `PGPASSWORD`, never its arguments, which a failure report shows.

     | Variable | Default |
     |---|---|
     | `PORTLED_TEST_DATABASE__HOST` | none |
     | `PORTLED_TEST_DATABASE__PASSWORD` | none |
     | `PORTLED_TEST_DATABASE__PORT` / `__NAME` / `__USER` | `5432` / `postgres` / `postgres`, as in the `postgres` image |

   - They follow the app's `PORTLED_DATABASE__*` pattern under their own prefix. The app's variables name a runtime role, never a superuser, and a shell that holds them must never aim this run at the app's database.
   - Setting any of them selects this mode. The host and the password are then required, so a partial setup stops the run instead of reaching some other server.
   - If none is set, each pytest process starts its own `postgres:18` container through **testcontainers** and runs `psql` inside it. So `uv run pytest` works on any machine with Docker running. Under xdist, each worker gets its own container.
   - Point them only at a throwaway server. The run creates the `portled_*` roles there and resets their passwords.
2. **Roles.** It runs `deploy/postgres/bootstrap-roles.sql` and `deploy/postgres/bootstrap-keycloak.sql` through `psql` once per session, which means once per xdist worker. These are the same scripts that production uses.
   - Workers that share a server take turns, under a PostgreSQL advisory lock. Two runs at once can both find a role missing and both try to create it. PostgreSQL keeps an advisory lock to one database, so every holder takes it through the superuser engine, in the superuser's database.
   - Each login role gets the run's ID (`testrun_uid`) as its password. All xdist workers share that ID, so a worker that reruns the bootstrap leaves the other workers' passwords unchanged.
3. **Database per xdist worker.** It creates `portled_test_<worker>`, or `portled_test_master` without `-n`. The database gets the same owner and `CONNECT` grants that the bootstrap gives `portled`. Then the fixture runs `alembic upgrade head` on it as `portled_migrator`, in a subprocess, as the Compose `migrate` service does. The database is dropped when the session ends. A database left behind by a crashed run is dropped before the new one is created.
   - `unmigrated_database` gives one test a database of its own, as the bootstrap leaves `portled` before the first migration: no schema and no `alembic_version`. The test can migrate it with `migrate()`. The readiness test uses it to see `503` before migrations and `200` after.
   - `database_server` creates and drops these databases. It keeps the superuser engine to itself, and uses it for the tests of `portled_worker`'s login in two methods:
     - `rerun_the_role_bootstrap_over_the_bundled_worker()` gives `portled_worker` what the bootstrap gave it until step 3.1, runs the bootstrap again, and returns the role before and after, all under the lock the bootstraps take turns with. It retires the role again even if the rerun fails.
     - `settled_worker_role()` reads the role and holds that lock shared until its block ends, so the sign-in test never meets a rerun half done.
4. **Engines per role.** It provides `api_engine`, an `AsyncEngine` on the default driver, asyncpg. Until step 3.1 it also provided `worker_engine`, which signed in as the retired `portled_worker`. From then on, the role tests read that role from the catalog by its name, since it can't sign in. Application code under test always uses these runtime-role engines. The superuser URL is used only for setup, teardown and those two methods, and no fixture exposes it.
   - `api_uow` is a `UnitOfWork` on `api_engine`.
   - `single_connection_engine` signs in as `portled_api` with a pool of one connection, so consecutive transactions share one server session. The pool-reuse tests use it. It comes from `create_database_engine(..., pool_size=1)`, so it reads and writes as every other engine does.
   - `await privileges_of(engine, role)` lists a role's effective privileges on schemas, tables, columns, sequences and functions, a grant through `PUBLIC` included. It asks the catalog by the role's name, so any engine can read any role. The role tests compare it with the [grant matrix](data-model.md#roles-bootstrap-and-grants), and the tests of revision 0016 with the grants before and after it.
5. **Isolation by owner, not by truncation.** Every test creates fresh users for fresh identities. `await make_user("alice")` provisions the identity `alice-<random>` of `TEST_ISSUER` and returns its user's `OwnerId`. It calls `user_for` in `auth/service.py`, which provisions a user on an identity's first request, so test users are made as the API makes them. Row policies keep the users' data apart. xdist workers never collide, and tables are not truncated between tests.
   - **The job queue is the exception.** A claim looks across owners, so it would take the jobs other tests queued. A test that claims uses `empty_queue`: `DatabaseServer.park_the_queue` sets, as superuser, the `next_claim_at` of every open job in the worker's database far in the future, so only the test's own jobs are claimable. Tests of one xdist worker run one after another, so no running test loses a job.
6. **The app.** `api_settings` points the API at this worker's database as `portled_api`, trusts the test's own [identity provider](#identity-provider), and is served over HTTPS at `https://ledger.example`. `local_api_settings` is the same API in local HTTP mode at `http://127.0.0.1:8000`. A route test builds the app with `create_app(api_settings)` and calls it through `TestClient`.
   - **`clock`.** A `FixedClock` that starts at 2026-12-01 09:00 UTC. A test that needs time to pass calls `clock.advance(...)`, never `sleep`. It moves the signing keys' cache. Token lifetimes are checked by PyJWT against real time, so a test makes an expired token by giving it a past `exp`.
   - **`client` and `open_client`.** A `TestClient` on `create_app(settings, clock)` at the settings' public URL, which doesn't follow redirects. Each app has a key cache of its own. The test fails if an error body has a reason code that the public contract doesn't list ([The public contract](#the-public-contract)). A test that builds its own client uses `check_reasons` for that. `open_client(local_api_settings)` opens one in local HTTP mode.
   - **`live_server`.** Concurrency tests need real parallel connections, so this fixture starts uvicorn in a background thread on a free port, and returns the base URL.
   - The socket listens before the thread starts. A request sent at once waits in the backlog until uvicorn accepts it, so nothing polls for startup.
7. **Extraction.** From step 3.3, the [controlled extractor](#controlled-extractor) stands in for the extraction service, and later `run_extractor_until(stage, job_id)` too. The [object store](#object-store) fixtures hold the originals.

**`worker_id` and `worker_database` are pytest-xdist's.** They name the xdist process a test runs in, and have nothing to do with the retired document worker. Step 3.1 keeps them.

## Async tests

The application's database code is async ([ADR-0018](decisions/0018-async-sqlalchemy-with-asyncpg.md)), so a test that uses it is an `async def` test.

- **Runner.** anyio's pytest plugin runs every async test and async fixture, with `anyio_mode = "auto"` in `pyproject.toml`, so no test needs a marker.
- **One event loop.** The `anyio_backend` fixture in `tests/conftest.py` is session-scoped and returns `"asyncio"`. Every async test and fixture of a session runs on that one loop. A pooled connection belongs to the loop that opened it, so the session's engines work in every test.
- **The app runs on a loop of its own.** `TestClient` runs the app on a loop in another thread, so a route test stays a plain `def` test unless it also awaits. The app uses the engine that `create_app` builds, never a test's engine. A fixture that gives the app an engine of its own disposes it on the client's loop, with `client.portal.call(engine.dispose)`.
- **The CLI starts its own loop.** A test runs a command with `asyncio.to_thread`, because `asyncio.run` refuses to start inside a running loop.
- **Events.** An async engine's events are those of `engine.sync_engine`, and a handler still gets a sync `Connection`.
- **Both drivers.** The suite runs on asyncpg. `tests/integration/db/test_drivers.py` runs what depends on the driver on each one: the owner context, the READ COMMITTED isolation that each transaction sets whatever the server's default, the REPEATABLE READ a read of several statements asks for, which its pooled connection doesn't keep, the database's refusals as the services read them, the first and last dates written on one driver and read on the other, the readiness check of a server that refuses connections, and the migrations up and down.
- **libpq variables in your shell.** The engines read `PGSSLMODE`, `PGSSLROOTCERT` and the other libpq variables, and `~/.postgresql/root.crt`, from the environment the tests run in. Where those make asyncpg refuse to start ([TLS to the database](operations.md#tls-to-the-database)), run the suite with them unset and `PGSSLMODE=disable`: the test container has no TLS. The unit tests of the engine and the CLI set their own.

## Identity provider

A stand-in OpenID Connect provider replaces Keycloak in the unit, integration and acceptance tests (`tests/conftest.py`). It is not a mock of the API's code: it signs real RS256 tokens and serves real HTTP.

- **`identity_provider`.** A provider of the test's own, at `http://127.0.0.1:<port>/realm-<random>`, served by a session-wide `ThreadingHTTPServer`. It publishes its discovery document and JWKS at Keycloak's paths.
  - `access_token(subject, roles=..., key=..., headers=..., claims=..., omit=...)` makes an access token as the realm's clients get one: `typ` `at+jwt`, audience `portled-api`, five minutes, role `portled-user`. A test changes headers or claims, or leaves claims out, to make each kind of invalid token.
  - `bearer(subject, roles=...)` is the `Authorization` header of a new token.
  - `service_token(client_id="portled-doc-extractor", roles=("portled-extractor",))` is a token as Keycloak issues one to a client's service account, with the client in `azp` and `client_id`.
  - `rotate()` signs with a new key, of new RSA material, and publishes it beside the old ones. A test removes a key from `published` to retire it.
  - `available = False` answers `503`, `delay` slows every response, and `discovery_changes` changes fields of the discovery document. `raw_responses` serves a response as it is, by path, so a test can send a redirect, a body that isn't JSON, or a `Content-Length` longer than the body, which cuts it short. `drip` sends a raw body one byte at a time. `requests` lists the paths the API fetched, so a test can count fetches.
- **`offline_identity_provider`.** The same provider without a server, for unit tests, which hand its documents to `SigningKeys` through its `fetch` parameter.
- **`unpublished_key`.** A key, of RSA material no provider uses, that no provider publishes, as an attacker would sign with.

The RSA keys are made once per test process, because making one takes a while.

## Smoke tests of the Compose stack

`tests/smoke/test_a15_compose_smoke.py` uses the stack as its operator would, through HTTP and `docker compose`, in this order:

1. The API is ready. Its container runs as uid 10001, can write only to `/tmp`, and passes its healthcheck. It started only after the `migrate` container had finished with status 0.
2. Alice signs in at Keycloak, reaches her own user with the access token, makes an account and uploads two synthetic statements for it, a CSV and a PDF. No extractor runs, so both imports stay `queued`, and both originals download unchanged.
3. `docker compose down`, without `-v`, removes every container of the project. `docker compose up --detach --wait --no-build` starts it again on the same image. Alice signs in with the same password, and gets the same user, account, imports and originals. They come from the volumes of PostgreSQL, which holds Keycloak's data too, and of the object store.

The steps with the extractor's image are missing ([End-to-end tests with the extractor](#end-to-end-tests-with-the-extractor)).

**The restart test can't take down another project.**
- `PORTLED_SMOKE_COMPOSE_PROJECT` must name the project. Without it the test fails, and nothing stops.
- The API's container, the one that publishes the port of `PORTLED_SMOKE_BASE_URL`, must carry that project's label.
- It refuses `portled`, the name `compose.yaml` gives the usual stack. So CI names its project `portled-smoke`.
- Every command names the project, and the Compose files and env file that the container's labels record. Compose records no env file when it found `.env` by itself, so the test then passes the repository's `.env`.

`tests/support/keycloak.py` holds what the three smoke files use: the stack's addresses, the people made through Keycloak's admin API, and the sign-in as `/docs` or as another client. Run the files with the commands in the next section.

## End-to-end tests with Keycloak

`tests/smoke/test_oidc_end_to_end.py` runs against the Compose stack, Keycloak included. Nothing in it is mocked.

- People sign in at Keycloak's own login page with the authorization code flow and PKCE, as `/docs` does: the test opens the authorization endpoint, posts the login form, takes the code from the redirect and exchanges it with the verifier. Keycloak's cookies are `Secure`; a browser sends them to `http://localhost`, a secure context, so the test sends them itself.
- It covers: one user per person across sign-ins; two people, two users; a wrong password; no token, a tampered token, an ID token and a token of another realm (`401`); a person without the role, and a service account with client credentials, with or without `portled-user` (`403`, no user); refresh-token rotation and reuse; disabling a person in Keycloak; and the CORS that lets `/docs` sign in.
- From step 4.1 it also uploads a file and downloads it again, each spooled on the container's `tmpfs`.
- From step 3.3 it also covers the extractor: the realm's `portled-doc-extractor` client and its service account with only `portled-extractor`; no token for a wrong secret; and, from a container on the shared network as the extractor runs, a client-credentials token from `portled-keycloak`, a claim at `http://portled-api:8000` after an upload, the original from `portled-objectstore`, and `403` at `/api/v1/auth/me`. The container gets the secret on its standard input and prints only statuses and claims.
- `tests/smoke/test_web_client_sign_in.py` does what portled-ui does with its confidential client, `portled-ui` ([operations.md](operations.md#the-web-interfaces-client)). Nothing listens at `PORTLED_UI_PUBLIC_URL`, so it reads where Keycloak sends the browser and doesn't follow. The stack must use the default, `http://127.0.0.1:3000`. It covers:
  - The code flow with PKCE and the secret, the name in the ID token, the same user as through `/docs`, and refresh-token rotation and reuse.
  - Signing out: the refresh token is revoked, then the browser opens the end-session endpoint. Alone in Keycloak's session, it comes back at once, and the next sign-in asks for the password. With `/docs` in the same session, Keycloak asks first, and the tests confirm it once and leave it unanswered once. The browser of these tests keeps Keycloak's cookies.
  - Revoking a refresh token twice, and one that has expired. For that one it gives the client sessions of a few seconds through the admin API, waits once, and takes the limits away again.
  - What is refused: another redirect address, another address after signing out, a sign-in without PKCE, a code without the secret, and client credentials.
  - The client's settings in the realm.
- Each file makes its own people and clients through Keycloak's admin REST API as the bootstrap administrator, and deletes them at the end.
- CI keeps its log, and a failing `assert` prints the arguments of every call inside it. So a call that takes a token or a code runs before the `assert`, which compares only the plain result.

Run them on a throwaway Compose project, never on the stack whose data you keep. They provision Portled users that the run can't remove: it deletes the Keycloak identities, but the users and their settings stay in database `portled`. The project's own volumes go with it. Its ports are the same as the usual stack's, so stop that one first.

Each step runs only if the one before it succeeded. If the project can't start, for example because something else holds its ports, the tests never run against whatever answers on those ports. The two `curl` calls wait, as CI does, until the API is ready and Keycloak serves the realm:

```bash
docker compose stop                      # your usual stack keeps its volumes
docker compose -p portled-smoke up --build -d --wait \
  && curl -fsS -o /dev/null --retry 30 --retry-delay 2 --retry-all-errors \
    http://127.0.0.1:8000/health/ready \
  && curl -fsS -o /dev/null --retry 60 --retry-delay 2 --retry-all-errors \
    http://localhost:8080/realms/portled/.well-known/openid-configuration \
  && PORTLED_SMOKE_BASE_URL=http://127.0.0.1:8000 \
    PORTLED_SMOKE_KEYCLOAK_URL=http://localhost:8080 \
    PORTLED_SMOKE_COMPOSE_PROJECT=portled-smoke \
    PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD="$(sed -n 's/^KEYCLOAK_ADMIN_PASSWORD=//p' .env)" \
    uv run --locked pytest -m smoke tests/smoke
docker compose -p portled-smoke down -v   # removes this project's volumes only
docker compose start
```

The administrator's password works only until a permanent administrator replaces the temporary one ([operations.md](operations.md#first-administrator)). Never run these tests against production.

**Beside a running stack.** To leave your usual stack running, give the throwaway project ports, a shared network and an image tag of its own, with an override file and an env file kept outside the repository:

```yaml
# smoke.override.yaml
services:
  keycloak: {ports: !override ["127.0.0.1:18080:8080"]}
  objectstore: {ports: !override ["127.0.0.1:13900:3900"]}
  migrate: {image: "portfolio-ledger:smoke"}
  api: {image: "portfolio-ledger:smoke", ports: !override ["127.0.0.1:18000:8000"]}
networks:
  portled-link: {name: portled-smoke-link}
```

The env file is a copy of `.env.example` with fresh secrets, `KEYCLOAK_PUBLIC_URL=http://localhost:18080` and `PORTLED_PUBLIC_URL=http://127.0.0.1:18000`. Then pass `-p portled-smoke --env-file smoke.env -f deploy/docker/compose.yaml -f smoke.override.yaml` to every `docker compose` call, the ports above to the two `curl` calls and the two URLs, and `PORTLED_SMOKE_COMPOSE_PROJECT=portled-smoke` and `PORTLED_SMOKE_LINK_NETWORK=portled-smoke-link` to pytest. Without the override, the project would join the usual stack's `portled-link` and retag its `portfolio-ledger:local` image.

## Object store

From step 3.2, originals go to a real S3-compatible store in every integration and acceptance test, never to a mock or a temporary directory.

- **The server.** The session uses the store that `PORTLED_TEST_OBJECT_STORE__*` names, or starts the pinned Garage image (`OBJECT_STORE_IMAGE`) through testcontainers, as the database fixture does. Setting any of the variables selects the first mode, and the endpoint, key and secret are then required: `PORTLED_TEST_OBJECT_STORE__ENDPOINT_URL`, `__ACCESS_KEY_ID`, `__SECRET_ACCESS_KEY`, and `__REGION`, which defaults to `garage`. The key must be allowed to create buckets.
  - The container runs `deploy/objectstore/garage.toml`, the configuration Compose runs, with `garage server --single-node --default-access-key`, so its key may create buckets.
- **`object_store`** (session) gives each xdist worker a bucket of its own, `portled-test-<worker>`, in the store's region, and returns its `ObjectStoreSettings`. The bucket is emptied and removed at the end of the session. A bucket left behind by a crashed run is emptied first. Like the test databases, the names assume one run at a time on a store.
- **`api_settings`** points `PORTLED_OBJECT_STORE__ENDPOINT_URL` at the store's address as the test process sees it, so a test can fetch what the app stored. `__PRESIGN_ENDPOINT_URL` is left empty, so presigned URLs name the same address and the test can fetch them too. `test_claim.py` sets it to another name of the store to check that a URL names it.
- **`original_store`** is an `S3OriginalStore` on that bucket, for a test to look into the store or change it behind the app's back, such as deleting an object. **`owner_storage`** reads one owner's files and imports from the database, and objects from the store.
- **Failures.**
  - `store_down_settings` are the app's settings with the store at a port where nothing listens: every call to it fails as in an outage.
  - `put_failing_late` is the real store, except that a put raises after its bytes are in the store. `open_client(original_store=...)` gives an app that store, through `create_app(settings, clock, original_store)`.
  - A failure in the database after the put comes from a test that monkeypatches `imports.repository.insert_job` to raise.
- **`migrator_uow`** (session) is a unit of work as `portled_migrator`, which the storage commands run as.
- **`upload_directly(owner, content)`** uploads as `POST /imports` does, through the service, on the test's own event loop. A test that places a download or a `verify` in the middle of an upload uses it, with the call it interrupts monkeypatched on the service's repository or on a store of its own.
- **Expiry.** The test of a presigned URL's expiry signs it an hour in the past, through botocore's clock, so the store refuses it with no wait.
- **Presigned URLs stay out of logs.** httpx2 logs each request's URL at `INFO`, and botocore.auth logs the signature it computes at `DEBUG`, which the API's `log_as_json` quiets (`test_logging_redaction.py` checks it in a process of its own). So a test that fetches or signs one sets both loggers to `WARNING`, and the controlled extractor quiets httpx2 for its download. A test that captures every logger at `DEBUG` asserts that the signature's value and the URL appear in no record. `caplog.set_level` also sets the capturing handler's level, so it sets the two loggers first and `DEBUG` last, and asserts that `DEBUG` records were captured.
- **A failing store.** `tests/integration/imports/test_object_store_failures.py` points the S3 client at a local HTTP server that answers every request with a bare `404`.
- **`serve(app)`** serves an app over real HTTP, as `live_server` does. The `413` test uses it to stop sending a body halfway, which `TestClient` can't: it reads the whole body before the app runs.

## Controlled extractor

The API's tests never run the real extractor ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)). From step 3.3, `tests/support/controlled_extractor.py` drives the real internal API instead, over `TestClient` or `live_server`. It knows only the contract, never the API's code or its database.

- It signs in with `identity_provider.service_token(...)`, a token of the client `portled-doc-extractor` with the role `portled-extractor`, made as Keycloak makes them. Other arguments give a token without the role, or a token of another client, and `access_token()` a person's, for the refusal tests.
- `claim()` sends the contract's claim, with `Portled-Contract-Version`, and keeps the body of a `200` in `claimed`. Step 3.3 builds `claim()` and `download()`. Step 3.4 adds `heartbeat(phase)`, `renew_url()`, which `download()` then uses, `context()`, `fail(reason)` and `release()`, each with the lease token in `Lease-Token`. Step 3.5 adds `put_chunk(n)`, `put_chunk_as_text(n, text)` for a body as written, key order and whitespace included, and `complete()`.
- `download()` fetches the presigned URL from the real store, with no `Authorization` header, and checks the size and SHA-256. A refusal raises `OriginalRefused` with the store's status only, never the URL.
- It sends recorded results from `tests/fixtures/extraction_results/<fixture>/` (by default `csv_bank_a`), or results a test builds, each with its own claimed `attempt_id` in place of the recording's placeholder. `recorded(fixture, name)` and `recorded_chunks(fixture)` load them, `statement(name)` the bytes of the synthetic statement they were written from, and `statement_file(name)` its path, whatever its format.
- It can stop after any request, forget its token, repeat a request, drop a response, or wait for its lease to expire on the `FixedClock`. That is how every recovery case is injected.

`tests/support/drafts.py` imports a recorded statement (`extract`) or items a test builds (`import_items`), reads and reviews its items (`items_of`, `review`), and commits it over HTTP (`send_commit`, `committed`). `commit_by_hand` writes only the evidence links and external IDs a commit records, so matching can be tested against records a test chose.

`run()` is the extractor's whole loop: it claims unless it holds a job, reads the original, saves each chunk the claim's checkpoint lacks, and completes. For a fixture whose recording is a `fail`, it reports that reason once it has read the original. It is the acceptance tests' replacement for the worker loop of the earlier plan. Until step 3.6 a run ends at `checking`.

## Contract tests

`tests/contract/` checks the API against its two contract files. The internal one is written by hand, and the public one is generated.

### The internal contract

`test_document_extraction_contract.py` checks that the API and [`contracts/document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml) agree. It arrives with step 3.3 and grows with each step that adds an endpoint.

- **Routes.** Every path and method in the YAML file is routed under `/internal/v1`, and no other route is. The internal router's own routes are compared with the YAML's operations, less `NOT_YET_ROUTED`, the operations of later steps, which each step shrinks until it is empty. Through the app, without a token, each routed operation gets `401` and each later one `404`.
- **Requests.** Every example in the YAML file, and every recorded result (chunk, completion or `fail`), validates against both the YAML schemas (with `jsonschema`) and the API's request models. A model that accepts something the contract forbids, or the reverse, fails.
- **Responses.** The integration tests of the internal API validate each response body against the YAML schema of its status, with `response_violations` in `tests/support/contract.py`. It also checks each declared header: present, and valid against its schema. `Idempotent-Replayed` is required only on a replayed response, as the contract describes it. A violation names a location and a JSON Schema keyword, never a value, which can be a token or a URL.
- **Formats.** `uuid`, `uri` and `date-time` are checked, not only declared. jsonschema checks the last two only with extras this project doesn't install, so `tests/support/contract.py` registers checkers of its own for them.
- **Version.** `info.version` in the YAML file matches the version the API sends in `Portled-Contract-Version`.

A contract change is additive within v1 ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)), so a change that breaks an existing example fails these tests.

### The public contract

`test_public_contract.py` checks [`contracts/portled-api-v1.json`](contracts/portled-api-v1.json), which `tests/support/public_contract.py` writes ([api.md](api.md#the-public-contract)).

- **File and code.** The file equals the contract of an app, byte for byte. The failure names the command that writes it.
- **No deployment in it.** Two apps with different issuers, public URLs, clients and upload limits have the same contract. The file has no `servers` and no `openIdConnectUrl`, and the running document keeps both.
- **Routes and security.** The file has no path outside `/api/v1` but `/health/ready`. Every `/api/v1` operation requires `bearerToken`, and no operation names a scheme that the file doesn't define.
- **Version.** `info.version` is `PUBLIC_CONTRACT_VERSION`, in the file and at `/openapi.json`.
- **Schema names.** No name is one that FastAPI or Pydantic generated. The failure says which model is used both ways, or which two share a name.

`test_reason_lists.py` holds the file's [lists of reason codes](api.md#the-public-contract) equal to what the code can give. `tests/unit/test_reason_codes.py` holds them equal to the table in [api.md](api.md#reason-codes).

- **Nothing is missing.** Every constant in `common/errors.py` is in a public list or the internal one. Every error body that a test gets from the public API is checked: `reasons_checked` in `tests/conftest.py` watches what the app sends, and fails the test at its end if a reason, or a field's reason, is in no list. `client`, `open_client`, `live_server` and `serve` have it. A test that opens a client of its own on the real `/api/v1` routes wraps the app with `check_reasons`. `/internal/v1` and apps with probe routes stay out.
- **Nothing is too much.** The test follows the names in the source from the public routes, their dependencies and the middleware, and finds each public code on the way, in what raises it or in the exception that carries it. The internal codes aren't on the way. The `409`s are those that the public routes declare through `conflict_responses`.
- **Pydantic's types.** The test walks the core schema of every public body, form, path, query and header. The table `KINDS` says which error types each kind of node gives, alone and with each constraint, and `FUNCTIONS` what each validator function gives. Both a JSON body and text are covered, because text can't give every type. A kind, a constraint or a function that the tables don't know fails the test. Every node that refuses a value itself is also given real values, so the table says what the installed pydantic-core does.
- **Imports and issues.** `ImportFailureReason` is the permanent reasons of `classify` and the three that the API sets. `IssueCode` is the codes that the checks raise and the extractor's three. Each value of a `detail` list is one that the checks give.
- **The lists are open.** An error body, an import and an item with a code that no list has are valid against the file.

## End-to-end tests with the extractor

**Not built yet.** On 2026-12-23 portled-doc-extractor has no published image, so step 4.2 isn't done ([development-plan.md](development-plan.md#42-integration-smoke-tests-and-restart-persistence)). Neither file named here exists. Until they do, the [controlled extractor](#controlled-extractor) is the only client that takes a job to `review` in this repository's tests.

Once there is an image, `tests/smoke/test_extractor_end_to_end.py` runs against the Compose stack with `deploy/docker/compose.extractor.yaml`, which adds that image, pinned by digest, with its own controlled model.

- It uploads synthetic statements while the extractor is stopped, checks readiness, the stage `queued` and the downloads, then runs the extractor in drain mode and waits for `review`.
- It restarts the API during an extraction, and checks that the job still reaches `review`.
- It checks that the extractor exits with status 0 once the queue is empty.
- It stops the extractor and starts it again on its own, while the API serves.

It will be this repository's proof that the two services work together. Run it on a throwaway Compose project, as the Keycloak tests are run.

## Running the tests

```bash
uv sync --locked --group dev

uv run --locked pytest tests/unit                       # fast, no Docker needed
uv run --locked pytest                                  # everything except smoke (needs Docker or PORTLED_TEST_DATABASE__*)
uv run --locked pytest -n auto                          # in parallel
PORTLED_TEST_DATABASE__HOST=localhost PORTLED_TEST_DATABASE__PASSWORD=… \
  uv run --locked pytest                                # on an existing throwaway server (needs psql)
uv run --locked pytest tests/acceptance/test_a01_fx_deposit_interest.py -v

```

The smoke tests run against a throwaway Compose project, which they take down and up again, with the commands in [End-to-end tests with Keycloak](#end-to-end-tests-with-keycloak).

CI runs the same commands ([operations.md](operations.md#ci-workflow)).

### Coverage

CI measures which lines and branches of `src` the tests run, with `coverage` through `pytest-cov`. The total, such as `Test coverage: 97.1%`, heads the job summary of the `checks` job, on the workflow run's page in GitHub. A table of the modules not fully covered follows it, folded.

- **What counts.** Only `src`, never the tests. Branches count as well as lines. Child Python processes are measured too (`patch = ["subprocess"]`), so the migrations count: the test database is migrated by `alembic upgrade` in a child process.
- **The settings** are in `[tool.coverage.run]` and `[tool.coverage.report]` in `pyproject.toml`.
- **No minimum.** A lower total doesn't fail CI. It shows what the tests leave unrun.
- **Locally**, coverage adds time, so a plain `pytest` doesn't measure it. Ask for it with `--cov`:

  ```bash
  uv run --locked pytest -n auto --cov --cov-report=term-missing:skip-covered
  ```

## Acceptance matrix

The steps that deliver each scenario are listed in [development-plan.md](development-plan.md#acceptance-matrix). [Acceptance evidence](#acceptance-evidence) names the test that proves each assertion.

| ID | Test | What it checks |
|---|---|---|
| A01 | `tests/acceptance/test_a01_fx_deposit_interest.py` | Final balances of 0 USD, 700 GEL and 2,020 GEL. Known total 2,720 GEL. One FX conversion, one transfer and 20 GEL of income. The 80 GEL is stored only with the terms. |
| A02 | `tests/acceptance/test_a02_securities_transit_lots.py` | 12 June: 6 / 4 / 0. 14 June: 4 available + 2 blocked at Broker C, 4 at Broker D. Total 10. The transferred lot links to the purchase, with a cost of 400 RUB. |
| A03 | `tests/acceptance/test_a03_pension_snapshots.py` | Unknown with partial coverage before the first statement, then 75,000, then 78,000, each with its source and date. No income is created. |
| A04 | `tests/acceptance/test_a04_crypto_transfer_fee.py` | A = 0.595, B = 0.400, total 0.995. The fee can be traced. B keeps its ID after the rename. |
| A05 | `tests/acceptance/test_a05_backfill_adoption.py` | 120 on 1 October. The old opening becomes a checkpoint. A 125 statement shows +5. Manual and import variants. |
| A06 | `tests/acceptance/test_a06_display_currency.py` | 200.00 USD, then 540.00 GEL, then 200.00 USD with the override, then GEL by default again. Partial coverage. The later quote is excluded. Other preferences are unchanged. |
| A07 | `tests/acceptance/test_a07_unfamiliar_layouts.py` (+ `tests/smoke/test_extractor_end_to_end.py`, [not built yet](#end-to-end-tests-with-the-extractor)) | All five formats, through their recorded results. No bank hint. Two accounts. Repeated headers. An ambiguous currency that can be reviewed. The opening balance persists. Unreadable files get a specific reason. The downloads carry the detected content type. The reading itself is tested in the extractor's repository. |
| A08 | `tests/acceptance/test_a08_duplicates.py` | A reupload, an overlapping statement and the receiving leg each give one transfer with two pieces of evidence. A repeated commit is a no-op. Two genuine same-day entries stay separate. |
| A09 | `tests/acceptance/test_a09_concurrency_rollback.py` | Same key and payload sent concurrently give one record. A changed payload gets `409`. Concurrent over-debits leave the units correct. A failure injected into a commit leads to a clean retry. |
| A10 | `tests/acceptance/test_a10_corrections_recovery.py` | A correction or void keeps the original and its reason. A stale revision gets `409`. An extractor stopped after a chunk is taken over after its lease expires, and the job resumes from that chunk without duplicate chunks, evidence or items. |
| A11 | `tests/acceptance/test_a11_closed_account_access.py` | The history of a closed account, on an earlier date and today. An older statement and backfilled history can be attached, and nothing dated after the closing day (`422 account_closed`). A request without credentials gets `401`. Another owner gets `404`. |
| A12 | `tests/acceptance/test_a12_api_worker_isolation.py` | Identical bytes and identical keys from two owners are independent. Foreign IDs and references return `404`. An owner override returns `422`, at `/internal/v1` too. Lists, candidates, extraction results and summaries contain only the caller's records. A job's context holds only its owner's catalog. |
| A13 | `tests/acceptance/test_a13_access_lifecycle.py` (+ `tests/smoke/test_oidc_end_to_end.py`, `tests/smoke/test_web_client_sign_in.py`) | Alice and Boris reach only their own users and rows, every token of one identity reaches one user. No token, a tampered, expired or foreign-audience token and an ID token get `401`. A token without the role and a disabled user get `403`, and no refused request creates a user. Boris keeps his access when the administrator disables Alice. The extractor's token gets `403` at `/api/v1`, Alice's token `403` at `/internal/v1`, and invalid service credentials `401`. |
| A14 | `tests/acceptance/test_a14_postgres_isolation.py` | A `SELECT` without `WHERE` returns only the owner's rows. A foreign reference is rejected. With no owner, there are zero rows and writes fail. A pooled connection is reused safely. Consecutive jobs of two owners are claimed and completed on one pooled connection under `portled_api`, without leaking context. The retired worker role can't sign in and holds no privilege. |
| A15 | `tests/smoke/test_a15_compose_smoke.py` + `.github/workflows/ci.yml` | Every check passes. Migrations run before the API. Readiness, sign-in through Keycloak, a request with an access token, uploads that stay `queued` and download while no extractor runs, and persistence of the database and the object store across `docker compose down` and `up`. Still missing: a statement reaching `review` with the extractor's pinned image ([End-to-end tests with the extractor](#end-to-end-tests-with-the-extractor)). |
| A16 | `tests/acceptance/test_a16_extractor_offline.py` (+ `tests/smoke/test_extractor_end_to_end.py`, [not built yet](#end-to-end-tests-with-the-extractor)) | With no extractor for 180 days on the `FixedClock`: readiness `200`, accounting requests work, uploads get `202` and stay `queued` with no technical failure, originals download. Then two controlled extractors: every job reaches `review`, one lease per job at a time, a takeover after a stop, a stale instance refused, repeated chunks and completions without effect, no duplicate evidence or items. |

### Acceptance evidence

Each separate assertion of the matrix, and of the expected results in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria), with the test that fails if it breaks. A test named alone is in its scenario's file in `tests/acceptance/`, or for A15 in `tests/smoke/test_a15_compose_smoke.py`. Any other gives its path under `tests/`.

**Every check here uses controlled responses.** The [controlled extractor](#controlled-extractor) sends recorded or test-built results, and no check in this repository, in CI or by hand, calls a real model. So this table shows that the parts work together, not how well a model extracts. Only the extractor's [real-model evaluation](#extraction-quality-evaluation) measures that, and its report hasn't been supplied yet.

| ID | Assertion | Proved by |
|---|---|---|
| A01 | 0 USD and 700 GEL at the current account, 2,020 GEL on deposit | `test_0_usd_and_700_gel_stay_current_and_2020_gel_are_on_deposit` |
|  | Known total 2,720 GEL | `test_the_known_total_is_2720_gel_with_no_quote_needed` |
|  | One FX conversion, one transfer, 20 GEL of income | `test_the_ledger_holds_one_conversion_one_transfer_and_20_gel_of_income` |
|  | The 80 GEL is stored only with the terms | `test_the_80_gel_expected_is_kept_only_with_the_deposit_terms` |
| A02 | 12 June: 6 at Broker C, 4 in transit, 0 at Broker D | `test_at_the_end_of_12_june_broker_c_holds_6_and_broker_d_none`<br>`test_at_the_end_of_12_june_t2_holds_4_in_transit_from_broker_c_to_broker_d` |
|  | 14 June: 4 available and 2 blocked at Broker C, 4 available at Broker D | `test_on_14_june_2_of_the_6_shares_at_broker_c_are_blocked` |
|  | Total 10 | `test_the_total_is_10_on_every_date` |
|  | The transferred lot links to the purchase, with a cost of 400 RUB | `test_the_4_shares_at_broker_d_carry_400_rub_of_the_original_purchase` |
| A03 | Before the first statement, the quantity is unknown and coverage partial | `test_before_the_first_statement_the_quantity_is_unknown`<br>`test_before_the_first_statement_the_summary_coverage_is_partial` |
|  | Then 75,000, then 78,000, each with its source and date | `test_the_latest_statement_on_or_before_the_date_is_reported_with_its_source` |
|  | No income is created | `test_the_difference_between_the_statements_creates_no_income` |
| A04 | A = 0.595, B = 0.400, total 0.995 | `test_a_keeps_0_595_eth_and_b_receives_0_400_of_a_0_995_total` |
|  | The transfer and its fee can be traced | `test_the_transfer_and_its_fee_are_traced_from_wallet_b` |
|  | B keeps its ID and history after the rename | `test_wallet_b_keeps_its_id_and_history_after_the_rename` |
| A05 | 120 on 1 October, by hand and imported | `test_adopting_the_earlier_opening_keeps_the_october_balance_at_120`<br>`test_adopting_the_imported_opening_keeps_the_october_balance_at_120` |
|  | The old opening becomes a checkpoint, by hand and imported | `test_the_former_opening_becomes_a_checkpoint_that_repeats_it`<br>`test_the_import_demotes_the_former_opening_to_a_checkpoint` |
|  | A 125 statement shows a calculated 120 and +5, by hand and imported | `test_a_statement_of_125_shows_a_difference_of_plus_5`<br>`test_an_imported_statement_of_125_shows_a_difference_of_plus_5` |
| A06 | 200.00 USD before the change, with partial coverage and without the later quote | `test_before_the_change_the_default_report_is_200_usd` |
|  | 540.00 GEL by default after it, with partial coverage and without the later quote | `test_after_saving_gel_and_signing_in_again_the_default_is_540_gel` |
|  | 200.00 USD with the override, then GEL by default again | `test_the_one_off_override_is_200_usd_and_the_default_stays_gel` |
|  | Native balances, other preferences and Boris's CAD are unchanged | `test_the_balances_the_other_preferences_and_boris_are_unchanged` |
| A07 | In all five formats, each accepted amount, date, currency and type is traced to its source | `test_every_accepted_fact_is_traced_to_its_row_in_the_statement`<br>`test_a_fact_names_its_place_in_the_terms_of_its_format` |
|  | No bank hint | `test_a_statement_without_a_bank_waits_only_for_its_account` |
|  | Two accounts | `test_a_statement_of_two_accounts_posts_to_each_and_one_transfer_between_them` |
|  | Repeated headers | `test_a_repeated_header_is_no_item_and_parts_no_account` |
|  | An ambiguous currency can be reviewed | `test_an_ambiguous_currency_is_shown_and_blocks_the_commit`<br>`test_the_owner_names_the_ambiguous_currency_and_the_statement_reconciles` |
|  | The opening balance persists until it is confirmed | `test_an_opening_balance_waits_for_the_owner_to_confirm_it` |
|  | An unreadable file gets a specific reason | `test_an_unreadable_statement_fails_with_what_its_owner_can_do`<br>`integration/imports/test_failures.py::test_a_permanent_failure_fails_the_job_with_its_reason` |
|  | A download carries the detected content type | `test_a_download_has_the_content_type_that_was_detected` |
|  | The same through the extractor's image | **Waiting** for the extractor's image ([step 4.2](development-plan.md#42-integration-smoke-tests-and-restart-persistence)) |
| A08 | A reupload gives one transfer with both pieces of evidence | `test_a_file_uploaded_again_after_its_commit_posts_nothing_more` |
|  | So does an overlapping statement | `test_an_overlapping_statement_posts_only_what_is_new` |
|  | So does the receiving leg | `test_the_receiving_statement_completes_the_transfer_the_other_bank_sent` |
|  | A repeated commit adds nothing | `test_a_repeated_commit_adds_no_movement_whatever_its_key` |
|  | Two genuine same-day entries stay separate | `test_two_genuine_entries_of_one_day_stay_two_operations` |
| A09 | The same key and payload at once give one record | `test_the_same_key_and_payload_sent_at_once_post_one_operation` |
|  | A changed payload gets `409` | `test_the_same_key_with_another_payload_is_refused` |
|  | Concurrent over-debits leave the units correct | `test_two_debits_that_together_exceed_the_balance_leave_it_correct` |
|  | A failure in a commit posts nothing, and the retry succeeds | `test_a_failure_at_the_nth_posting_leaves_nothing_and_the_next_commit_succeeds` |
| A10 | A correction keeps the original and its reason, and restates the balance | `test_a_corrected_debit_keeps_its_original_and_restates_the_balance` |
|  | So does a void | `test_a_voided_fee_keeps_its_original_and_restates_the_balance` |
|  | A stale revision gets `409` | `test_a_retry_on_the_stale_revision_gets_409_and_changes_nothing` |
|  | A stopped extractor is taken over after its lease expires, and the job resumes from the saved chunk without duplicate chunks, evidence or items | `test_an_extractor_stopped_after_a_chunk_is_taken_over_and_resumed` |
| A11 | The closed account's history, on an earlier date and today | `test_the_account_is_closed_today_and_was_open_on_an_earlier_date`<br>`test_the_owner_queries_the_closed_accounts_holdings_on_an_earlier_date`<br>`test_the_owner_lists_and_opens_the_closed_accounts_operations` |
|  | An older statement and its original can be attached | `test_an_older_statement_is_attached_and_reconciled`<br>`test_the_owner_downloads_the_original_of_the_closed_accounts_statement` |
|  | So can backfilled history | `test_backfilled_history_adopts_an_earlier_opening_at_the_closed_account` |
|  | Nothing dated after the closing day (`422 account_closed`) | `test_nothing_dated_after_the_closing_day_is_added` |
|  | No credentials: `401` | `test_a_request_without_credentials_gets_401` |
|  | Another owner: `404`, and nothing in the lists | `test_another_owner_gets_404_for_the_closed_account_its_operations_and_original`<br>`test_another_owner_finds_nothing_of_the_closed_accounts_contents` |
| A12 | Identical bytes and identical keys are independent | `test_identical_bytes_and_keys_from_alice_and_boris_make_independent_imports`<br>`test_the_same_command_key_from_alice_and_boris_posts_two_operations`<br>`test_identical_bytes_and_command_keys_commit_independently` |
|  | A foreign account, operation, original or import: `404` | `test_boris_gets_for_alices_record_the_404_of_a_record_that_does_not_exist`<br>`test_boris_gets_for_alices_operation_the_404_of_one_that_does_not_exist`<br>`test_boris_gets_for_alices_import_and_original_the_404_of_a_missing_one`<br>`test_boris_gets_for_alices_commit_the_404_of_a_missing_import` |
|  | A foreign draft: `404` | `integration/imports/test_review.py::test_boris_gets_404_for_alices_import_and_items` |
|  | A foreign reference in a command or a review: `404`, and both ledgers stay as they were | `test_a_command_of_boris_naming_alices_record_gets_404_and_changes_neither_ledger`<br>`test_boris_cannot_link_his_item_to_alices_operation` |
|  | An owner override: `422` | `test_boris_cannot_list_alices_records_by_naming_her`<br>`test_boris_cannot_query_alices_ledger_by_naming_her`<br>`test_boris_cannot_post_to_alices_ledger_by_naming_her`<br>`test_boris_cannot_upload_into_alices_files_by_naming_her` |
|  | At `/internal/v1` too | `integration/imports/test_claim.py::test_an_owner_id_or_an_unknown_field_gets_422` |
|  | Lists and summaries hold only the caller's records | `test_each_list_holds_only_its_callers_records`<br>`test_each_ledger_query_holds_only_its_callers_records` |
|  | So do candidates | `test_boriss_import_is_never_offered_alices_records` |
|  | So do extraction results | `test_the_results_of_identical_bytes_hold_only_their_owners_items_and_accounts` |
|  | A job's context holds only its owner's catalog | `integration/imports/test_job_context.py::test_a_jobs_context_holds_its_owners_catalog_and_nothing_of_anothers` |
| A13 | Each token reaches only its own user and rows | `test_each_token_reaches_only_its_owners_user_and_rows`<br>`test_each_token_queries_only_its_owners_positions` |
|  | Every token of one identity reaches one user | `test_a_second_token_of_the_same_identity_reaches_the_same_user`<br>`smoke/test_oidc_end_to_end.py::test_every_sign_in_of_one_person_reaches_the_same_user`<br>`smoke/test_web_client_sign_in.py::test_a_person_signs_in_with_pkce_and_the_secret_and_is_the_same_user` |
|  | No token: `401` | `test_a_request_without_credentials_gets_401` |
|  | A tampered, expired or foreign-audience token and an ID token: `401`, and no user | `test_a_tampered_token_gets_401_and_creates_no_user`<br>`test_a_token_not_valid_for_portled_gets_401_and_creates_no_user` |
|  | A token without the role: `403`, and no user | `test_an_identity_without_the_portled_role_gets_403_and_creates_no_user` |
|  | Alice, disabled, gets `403`, and Boris keeps his access | `test_disabling_alice_ends_her_access_and_leaves_boris_his` |
|  | The extractor's token at `/api/v1`: `403`, and no user | `test_the_extractors_service_token_gets_403_and_creates_no_user` |
|  | Alice's token at `/internal/v1`: `403`, and no user | `test_alices_token_gets_403_at_an_internal_endpoint` |
|  | Invalid service credentials: `401`, and no user | `test_invalid_service_credentials_get_401` |
| A14 | A `SELECT` without `WHERE` returns only the owner's rows | `test_a_select_without_where_returns_only_the_owners_rows`<br>`test_each_ledger_table_shows_only_the_owners_rows`<br>`integration/db/test_rls_coverage.py::test_every_table_with_an_owner_id_is_isolated` |
|  | A foreign row or reference is rejected | `test_a_transfer_leg_on_another_owners_account_is_rejected_by_the_composite_foreign_key`<br>`test_a_movement_written_for_another_owner_is_rejected_by_with_check` |
|  | With no owner, zero rows, and writes fail | `test_with_no_owner_a_select_returns_no_rows`<br>`test_with_no_owner_a_write_fails` |
|  | A pooled connection is reused safely | `test_a_pooled_connection_serves_alice_boris_and_no_owner_without_leaking` |
|  | Two owners' jobs are claimed on one pooled connection without leaking context | `test_claims_of_alices_and_boriss_jobs_share_a_pooled_connection_safely` |
|  | And completed | `test_jobs_of_alice_and_boris_completed_in_turn_on_a_pooled_connection_stay_apart` |
|  | The retired worker role can't sign in and holds no privilege | `integration/db/test_role_privileges.py::test_the_retired_worker_role_cannot_sign_in`<br>`integration/db/test_role_privileges.py::test_the_retired_worker_role_has_no_privileges` |
| A15 | Every check passes, on pull requests and pushes | `ci.yml`, job `checks`; the image scan is in job `image` |
|  | The stack runs the image that was built | `ci.yml`, job `image`: it builds the image, then `docker compose up --no-build` |
|  | Migrations finish before the API starts | `test_the_api_started_only_after_the_migrations_had_succeeded` |
|  | Readiness | `test_api_is_ready_once_migrations_have_run`<br>`integration/api/test_health.py::test_ready_is_503_before_migrations_and_200_after` |
|  | Sign-in through Keycloak, and a request with an access token | `smoke/test_oidc_end_to_end.py::test_a_person_signs_in_with_pkce_and_reaches_their_own_user` |
|  | While no extractor runs, uploads stay `queued` and download | `test_uploads_stay_queued_and_download_while_no_extractor_runs` |
|  | The database and the object store persist across `down` and `up` | `test_the_account_the_originals_and_the_imports_survive_down_and_up` |
|  | A statement reaches `review` with the extractor's pinned image | **Waiting** for the extractor's image ([step 4.2](development-plan.md#42-integration-smoke-tests-and-restart-persistence)) |
| A16 | 180 days without an extractor: readiness `200`, uploads stay `queued`, originals download | `test_without_an_extractor_uploads_stay_queued_and_originals_download` |
|  | Accounting requests work, and uploads get `202` | `test_without_an_extractor_accounting_requests_work_and_uploads_are_accepted` |
|  | No technical failure is counted | `test_after_180_days_without_an_extractor_every_job_is_claimed_unharmed` |
|  | Then every job reaches `review`, through a takeover after a stop. The stale instance is refused, repeated chunks and completions change nothing, and no evidence or item is duplicated. | `test_two_extractors_take_every_job_to_review_through_a_stop` |
|  | One lease per job at a time | `integration/imports/test_claim.py::test_a_second_claim_gets_204_while_the_lease_is_live`<br>`integration/imports/test_claim_concurrency.py::test_ten_claims_for_five_jobs_lease_each_job_exactly_once` |
|  | The same with the extractor's image | **Waiting** for the extractor's image ([step 4.2](development-plan.md#42-integration-smoke-tests-and-restart-persistence)) |

### Concurrency tests

A09 and A14 race real transactions, each on a connection of its own. They are not simulated. The races in `tests/integration` work the same way: first requests of one identity (`auth/test_provisioning.py`), one fiat asset needed at once by accounts, or by a quote, a snapshot and an exchange, and two exchanges that need the same two currencies the other way round (`catalog/test_fiat_assets.py`), one identifier registered at once (`catalog/test_assets.py`), two changes that swap identifiers (`catalog/test_asset_concurrency.py`), two transfers in opposite directions between the same accounts, and two charges that book one disclosed component (`ledger/test_posting_concurrency.py`), two openings of one account and asset (`ledger/test_snapshot_concurrency.py`), two corrections of one revision, or a void and a debit that needs what it voids (`ledger/test_correction_concurrency.py`), an import's commit against postings by hand at the same accounts, or against the commit of another import of the same file (`imports/test_commit_concurrency.py`), and an import's commit against its re-extraction (`imports/test_reextract.py`). `ledger/test_snapshot_concurrency.py` also places a corrected opening and a credit between the statements of `GET /positions`, `GET /lots` and `GET /balance-snapshots`, as `after_the_first_asset_query` below does, and checks that each read sees both or neither. `portfolio/test_summary.py` does the same with a quote and an operation between the statements of `GET /portfolio/summary`.
- **On the role engines**, each racer is an asyncio task, run with `asyncio.gather`. An `asyncio.Barrier` releases them at the same moment.
- **Over HTTP**, against `live_server`, each racer is a thread, and a `threading.Barrier` releases them.
- Each test repeats the race 20 times, to make an ordering it would otherwise miss more likely.
- The assertions are about end state, such as how many rows exist and the final balance. They do not depend on timing.

A change committed in the middle of a read is placed exactly, not raced. `after_the_first_asset_query` in `catalog/test_asset_concurrency.py` listens for `after_cursor_execute` on the role engine's `sync_engine`, and commits the change in a transaction of its own right after the read's first statement on `assets`. The handler is synchronous, so it runs the change with SQLAlchemy's `await_`, which holds the read where it is until the change is done. A read that takes a second statement would then see half the change. A change that waits for another's lock is placed the same way: in `catalog/test_account_concurrency.py`, the first change stops right after it writes its terms, starts the second one, and goes on to commit only once `pg_stat_activity` shows a transaction of the test's database waiting for a lock. It asks again at once, without sleeping, within a time limit. `imports/test_failures.py` and `imports/test_complete.py` place a failure report and a completion that way behind a marking of their original, which they must wait for rather than deadlock with.

`imports/test_matching_consistency.py` places a correction, a void, a superseded balance and a commit of the same file right after the first statement that matching reads a record with, and checks that no two revisions are mixed.

### Query plans

`imports/test_matching_plans.py` checks that [matching right after a bulk commit](import-pipeline.md#matching-after-a-bulk-commit) reads a few rows for each item. It commits a statement over HTTP, imports it again, and runs each statement that matching sends once more under `EXPLAIN (ANALYZE)`.
- It asserts on the rows the plan reads, which are the same on every run, never on time.
- It holds records of every kind that matching looks for, and fails if a query finds none: one with nothing to find passes whatever its plan.
- It runs with statistics from when each table held one record, and with none at all. Its tables are in `unmigrated_database`, with autovacuum off, so nothing analyzes them meanwhile.

`api/test_list_plans.py` checks the pages of `GET /operations` and `GET /imports` the same way, as the API role under the row policies. Its owner has 2,000 records of each kind, and so has another owner. It reads the first page and one from the middle, in each [order](api.md#pagination), and fails if a page isn't full.
- With current statistics, a page reads a few rows for each record it shows, not the owner's 2,000. The parts beside a record count too: an operation's legs with their components and lots, and an import's file, lease, attempt and chunks. The test fails if a page comes without them.
- With `account_id`, a statement reads each of the owner's operations and each of their legs once at most, with and without `include_voided`. 200 of the operations are voided. This holds with current statistics, with those from when each table held one record of each owner, and with none.

`tests/support/query_plans.py` holds what both files use: the statements a call sends, the plan each one ran with, and the rows it read.

### Failure injection

- **Commit (A09).** The test monkeypatches `posting_handler.post_operation` so that it raises on the N-th call. It checks that no movements, evidence links or idempotency rows exist afterwards, that the import is still in `review`, and that the next commit succeeds.
- **Extraction (A10, A16).** The controlled extractor stops after it saves chunk *k* and forgets its token. The test moves the `FixedClock` past the lease, lets a second controlled extractor claim, and checks:
  - the checkpoint the claim returns: `next_chunk_no = k + 1` and the last `carry_out`
  - `409 lease_lost` for any later request of the first extractor
  - the chunk rows, and evidence counts equal to an uninterrupted run
  - no duplicate draft items
- **Lost responses.** The controlled extractor drops the response of a chunk, of `complete` and of `fail`, then repeats the request. The test checks the replayed status, the `Idempotent-Replayed` header and the unchanged row counts.
- **Storage.** An outage, an `OriginalStore` double that raises after `put`, or a transaction that fails after the object is stored, leaves a `pending` row. `tests/integration/imports/test_intake_recovery.py` checks the retries, and `test_storage_maintenance.py` the sweep ([import-pipeline.md](import-pipeline.md#storage-recovery)).

## Fixtures

- **Synthetic statements** live in `tests/fixtures/statements/`. They are **synthetic or anonymised only**. The API never parses them. Each is a genuine file of its format, and none names a person or a computer in its metadata. Step 3.11 added [one for each layout of A07](#statements-in-every-format), written in this repository because the extractor has produced none yet.
- **Institutions** in statements, fixtures and tests have fictional names made of a role and a letter: `Bank A` in A01, and `Broker B`, `Broker C` and `Broker D` in A02. A real bank, broker, exchange or pension fund is never named.
- **Recorded extraction results** live in `tests/fixtures/extraction_results/<fixture>/`, named after their statement: `chunk-<n>.json` and `complete.json`, or `fail.json` for a file that can't be read. Each is a request body of the contract. Their `attempt_id` is a placeholder, which the controlled extractor replaces. Step 3.5 wrote `csv_bank_a/` by hand from `tests/fixtures/statements/csv_bank_a.csv` (open decision #19): two chunks, of three items and of four, with a fragment per row, an opening and a closing balance, and a section that spans both chunks. Step 3.6 added a pending card hold in `$`, an `unclassified` item without a currency, so the CSV reaches review with `account_unmapped` on every item, `currency_ambiguous` on the hold, and `reconciliation_insufficient_data` on the hold and both balances: the hold may have moved the balance, and nothing can tell. Without the hold, its section reconciles. The extractor's output on the same statement replaces them once it runs. A contract test validates every one of them, so a contract change can't leave stale recordings behind ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)).
- **Private real documents** are never committed. `tests/fixtures/private/` is git-ignored and excluded from Docker builds.

### Statements in every format

Step 3.11 wrote these statements and their recordings by hand (open decision #19). The items and conventions are stated by hand, and the fragments were read out of the files with throwaway tools outside this repository. No extractor and no model produced them, so there is no extractor commit to note. The extractor's own fixtures and its output on them replace them once it runs.

| Statement | What it covers |
|---|---|
| `no_bank_hint.csv` | No bank is named. Semicolons, decimal commas, and a debit, a credit and a balance column. |
| `bank_b_current_usd.xls` | A BIFF workbook, with dates and amounts stored as numbers |
| `bank_a_deposit_gel.xlsx` | One deposit on one sheet. The [Stage 3 demo](development-plan.md#stage-3-demo) uploads it. |
| `two_accounts.xlsx` | Two accounts on one sheet, a header above each and once more within the first. A transfer between them. Two chunks, the second starting at the repeated header. |
| `bank_c_card_eur.pdf` | A text layer on two pages, with the table's header on both, and negative amounts in parentheses |
| `bank_d_scan_gbp.pdf` | One page that is only an image |
| `ambiguous_currency.csv` | Every amount is in `$`, so every item has `currency: null` |
| `password_protected.pdf` | The unreadable file. Its recording is a `fail` with `password_protected`. The password is `synthetic`. |
| `a05_september.csv`, `a05_october.csv` | The import variant of A05: the older history, then the balance of 125 GEL |

- **The recordings match the files.** Each fragment holds the text, the cells or the box of one row as a reader finds it in the file. The scan's text, boxes and confidence are what Tesseract reads on it. A changed statement needs its recording changed with it: no test here opens an XLS or a PDF, because the API never does.
- **Every row that states a fact is one item**, and every statement reconciles but `a05_october.csv`, which states only a closing balance. Only an unmapped account, or the currency of `$`, holds an item back.

## Extraction quality evaluation

The evaluation moved to the extraction service, which runs the model ([extractor-requirements.md](extractor-requirements.md#evaluation)). This repository keeps the evidence: step 4.3 commits the extractor's report under `docs/reports/`, with the extractor's commit and image digest. On 2026-12-23 the report hasn't been supplied, so [step 4.3 isn't done](development-plan.md#43-full-acceptance-matrix-and-evaluation-evidence), and `docs/reports/` doesn't exist. All of this repository's checks use controlled responses, and none calls a real model. What follows is the method that report follows.

The controlled model only proves that the pieces are wired together. Extraction quality is measured separately against a real model, as [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) requires.

**Dataset.**
- A held-out set of anonymised statements, with labelled facts and their source locations (`eval/dataset/<doc>/{file, labels.json}`).
- Layouts in this set are never used as examples in the model's instructions.
- Each label records kind, type, account ref, dates, amount, currency and the evidence locator.

**Procedure.** In the extractor's repository:
1. Run reading, extraction and the source validation with the configured model, without the API.
2. Match the extracted items to the labels on (kind, account, date, amount, currency).
3. Compute the metrics below.

**Metrics in the report.**
- Dataset size: documents, pages or sheets, labelled facts.
- Model identifier and effort.
- Missed items (recall) and spurious items (precision).
- Accuracy per field: amount, date, currency and type.
- Evidence accuracy: the share of cited locators that contain the value.
- Manual edits a reviewer would need: the number of blocking issues plus field corrections.
- Duration per document, and tokens and cost per document where available.

**Report template** (`docs/reports/extraction-eval-<date>.md`):

```markdown
# Extraction evaluation — <date>
- Commit: <sha> · Model: <id> · Effort: <level> · Instructions: v<n> · Schema: v<n>
- Dataset: <n> documents (<formats>), <n> labelled facts; held-out layouts: <n>

| Metric | Value |
|---|---|
| Recall / precision | … / … |
| Amount / date / currency / type accuracy | … / … / … / … |
| Evidence accuracy | … |
| Manual edits per document (median) | … |
| Duration per document (median) | … s |
| Cost per document (median) | … |

## Observations
- …
## Checks that used a controlled response vs. a real model call
- …
```
