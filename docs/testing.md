# Testing

This document explains how the checks in [spec §7](../portfolio-ledger-spec-en.md#environment-and-checks) and the acceptance criteria in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) are automated.

## Test layers

| Layer | Directory | Runs against | Purpose |
|---|---|---|---|
| Unit | `tests/unit/` | No database and no network | Accounting rules on `Decimal` values, access-token validation and the signing keys' cache, readers on fixture files, checks, matching, rediff, logging redaction, architecture rules |
| Integration | `tests/integration/` | Real PostgreSQL, under the runtime roles | Routes, RLS, grants, definer functions, leases, idempotency, concurrent transactions |
| Acceptance | `tests/acceptance/` | The HTTP API (TestClient or `live_server`) plus an in-process worker | One file per scenario A01–A14, plus the stage demos |
| Smoke | `tests/smoke/` | A running Compose stack built from the real image, with Keycloak | A15, sign-in through Keycloak end to end, and the PDF/OCR readers inside the image |

Fast tests cover the accounting rules. Routes, RLS and concurrency always use real PostgreSQL. **They never use SQLite or mocks.** Tokens come from a stand-in OpenID Connect provider that serves real HTTP ([Identity provider](#identity-provider)), and the smoke tests sign in at the real Keycloak.

## Markers

| Marker | Meaning | Default |
|---|---|---|
| `ocr` | Needs Tesseract and the Docling models | Skipped locally when Tesseract is missing. In CI, `PORTLED_REQUIRE_OCR_TESTS=1` turns a skip into a failure. |
| `smoke` | Needs `PORTLED_SMOKE_BASE_URL` pointing at a running stack, and for the Keycloak tests `PORTLED_SMOKE_KEYCLOAK_URL` and `PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD` | Excluded by `addopts = "-m 'not smoke'"`. The CI `image` job runs these. |

## Database fixtures

`tests/conftest.py` sets up the database ([ADR-0004](decisions/0004-rls-roles-and-definer-functions.md)):

1. **Server.**
   - It uses the server that `PORTLED_TEST_DATABASE__*` names, and signs in as its superuser. CI sets them for its `postgres:18` service. In this mode the bootstrap runs `psql` from `PATH`, so the host needs the PostgreSQL client.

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
   - Workers that share a server take turns, under a PostgreSQL advisory lock. Two runs at once can both find a role missing and both try to create it.
   - Every role gets the run's ID (`testrun_uid`) as its password. All xdist workers share that ID, so a worker that reruns the bootstrap leaves the other workers' passwords unchanged.
3. **Database per xdist worker.** It creates `portled_test_<worker>`, or `portled_test_master` without `-n`. The database gets the same owner and `CONNECT` grants that the bootstrap gives `portled`. Then the fixture runs `alembic upgrade head` on it as `portled_migrator`, in a subprocess, as the Compose `migrate` service does. The database is dropped when the session ends. A database left behind by a crashed run is dropped before the new one is created.
   - `unmigrated_database` gives one test a database of its own, as the bootstrap leaves `portled` before the first migration: no schema and no `alembic_version`. The test can migrate it with `migrate()`. The readiness test uses it to see `503` before migrations and `200` after.
   - `database_server` creates and drops these databases. It keeps the superuser engine to itself.
4. **Engines per role.** It provides `api_engine` and `worker_engine`, each an `AsyncEngine` on the default driver, asyncpg. Application code under test always uses these runtime-role engines. The superuser URL is used only for setup and teardown, and no fixture exposes it.
   - `api_uow` is a `UnitOfWork` on `api_engine`.
   - `single_connection_engine` signs in as `portled_api` with a pool of one connection, so consecutive transactions share one server session. The pool-reuse tests use it. It comes from `create_database_engine(..., pool_size=1)`, so it reads and writes as every other engine does.
5. **Isolation by owner, not by truncation.** Every test creates fresh users for fresh identities. `await make_user("alice")` provisions the identity `alice-<random>` of `TEST_ISSUER` and returns its user's `OwnerId`. It calls `user_for` in `auth/service.py`, which provisions a user on an identity's first request, so test users are made as the API makes them. Row policies keep the users' data apart. xdist workers never collide, and tables are not truncated between tests.
6. **The app.** `api_settings` points the API at this worker's database as `portled_api`, trusts the test's own [identity provider](#identity-provider), and is served over HTTPS at `https://ledger.example`. `local_api_settings` is the same API in local HTTP mode at `http://127.0.0.1:8000`. A route test builds the app with `create_app(api_settings)` and calls it through `TestClient`.
   - **`clock`.** A `FixedClock` that starts at 2026-12-01 09:00 UTC. A test that needs time to pass calls `clock.advance(...)`, never `sleep`. It moves the signing keys' cache. Token lifetimes are checked by PyJWT against real time, so a test makes an expired token by giving it a past `exp`.
   - **`client` and `open_client`.** A `TestClient` on `create_app(settings, clock)` at the settings' public URL, which doesn't follow redirects. Each app has a key cache of its own. `open_client(local_api_settings)` opens one in local HTTP mode.
   - **`live_server`.** Concurrency tests need real parallel connections, so this fixture starts uvicorn in a background thread on a free port, and returns the base URL.
   - The socket listens before the thread starts. A request sent at once waits in the backlog until uvicorn accepts it, so nothing polls for startup.
7. **Worker in process.** `run_worker_until(stage, job_id)` runs the worker loop in a thread with the controlled model, until the job reaches the given stage.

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
  - `rotate()` signs with a new key, of new RSA material, and publishes it beside the old ones. A test removes a key from `published` to retire it.
  - `available = False` answers `503`, `delay` slows every response, and `discovery_changes` changes fields of the discovery document. `raw_responses` serves a response as it is, by path, so a test can send a redirect, a body that isn't JSON, or a `Content-Length` longer than the body, which cuts it short. `drip` sends a raw body one byte at a time. `requests` lists the paths the API fetched, so a test can count fetches.
- **`offline_identity_provider`.** The same provider without a server, for unit tests, which hand its documents to `SigningKeys` through its `fetch` parameter.
- **`unpublished_key`.** A key, of RSA material no provider uses, that no provider publishes, as an attacker would sign with.

The RSA keys are made once per test process, because making one takes a while.

## End-to-end tests with Keycloak

`tests/smoke/test_oidc_end_to_end.py` runs against the Compose stack, Keycloak included. Nothing in it is mocked.

- People sign in at Keycloak's own login page with the authorization code flow and PKCE, as `/docs` does: the test opens the authorization endpoint, posts the login form, takes the code from the redirect and exchanges it with the verifier. Keycloak's cookies are `Secure`; a browser sends them to `http://localhost`, a secure context, so the test sends them itself.
- It covers: one user per person across sign-ins; two people, two users; a wrong password; no token, a tampered token, an ID token and a token of another realm (`401`); a person without the role, and a service account with client credentials, with or without `portled-user` (`403`, no user); refresh-token rotation and reuse; disabling a person in Keycloak; and the CORS that lets `/docs` sign in.
- It makes its own people and clients through Keycloak's admin REST API as the bootstrap administrator, and deletes them at the end.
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
    PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD="$(sed -n 's/^KEYCLOAK_ADMIN_PASSWORD=//p' .env)" \
    uv run --locked pytest -m smoke tests/smoke
docker compose -p portled-smoke down -v   # removes this project's volumes only
docker compose start
```

The administrator's password works only until a permanent administrator replaces the temporary one ([operations.md](operations.md#first-administrator)). Never run these tests against production.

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

The smoke tests run against a throwaway Compose project, with the commands in [End-to-end tests with Keycloak](#end-to-end-tests-with-keycloak).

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

The steps that deliver each scenario are listed in [development-plan.md](development-plan.md#acceptance-matrix).

| ID | Test | What it checks |
|---|---|---|
| A01 | `tests/acceptance/test_a01_fx_deposit_interest.py` | Final balances of 0 USD, 700 GEL and 2,020 GEL. Known total 2,720 GEL. One FX conversion, one transfer and 20 GEL of income. The 80 GEL is stored only with the terms. |
| A02 | `tests/acceptance/test_a02_securities_transit_lots.py` | 12 June: 6 / 4 / 0. 14 June: 4 available + 2 blocked at Broker C, 4 at Broker D. Total 10. The transferred lot links to the purchase, with a cost of 400 RUB. |
| A03 | `tests/acceptance/test_a03_pension_snapshots.py` | Unknown with partial coverage before the first statement, then 75,000, then 78,000, each with its source and date. No income is created. |
| A04 | `tests/acceptance/test_a04_crypto_transfer_fee.py` | A = 0.595, B = 0.400, total 0.995. The fee can be traced. B keeps its ID after the rename. |
| A05 | `tests/acceptance/test_a05_backfill_adoption.py` | 120 on 1 October. The old opening becomes a checkpoint. A 125 statement shows +5. Manual and import variants. |
| A06 | `tests/acceptance/test_a06_display_currency.py` | 200.00 USD, then 540.00 GEL, then 200.00 USD with the override, then GEL by default again. Partial coverage. The later quote is excluded. Other preferences are unchanged. |
| A07 | `tests/acceptance/test_a07_unfamiliar_layouts.py` (+ `tests/smoke/test_pdf_ocr_in_image.py`) | All five formats. No bank hint. Two accounts. Repeated headers. An ambiguous currency that can be reviewed. The opening balance persists. Unreadable files get a specific reason. |
| A08 | `tests/acceptance/test_a08_duplicates.py` | A reupload, an overlapping statement and the receiving leg each give one transfer with two pieces of evidence. A repeated commit is a no-op. Two genuine same-day entries stay separate. |
| A09 | `tests/acceptance/test_a09_concurrency_rollback.py` | Same key and payload sent concurrently give one record. A changed payload gets `409`. Concurrent over-debits leave the units correct. A failure injected into a commit leads to a clean retry. |
| A10 | `tests/acceptance/test_a10_corrections_recovery.py` | A correction or void keeps the original and its reason. A stale revision gets `409`. A worker killed after a chunk resumes without duplicates. |
| A11 | `tests/acceptance/test_a11_closed_account_access.py` | The history of a closed account, on an earlier date and today. An older statement and backfilled history can be attached, and nothing dated after the closing day (`422 account_closed`). A request without credentials gets `401`. Another owner gets `404`. |
| A12 | `tests/acceptance/test_a12_api_worker_isolation.py` | Identical bytes and identical keys from two owners are independent. Foreign IDs and references return `404`. An owner override returns `422`. Lists, candidates and summaries contain only the caller's records. |
| A13 | `tests/acceptance/test_a13_access_lifecycle.py` (+ `tests/smoke/test_oidc_end_to_end.py`) | Alice and Boris reach only their own users and rows, every token of one identity reaches one user. No token, a tampered, expired or foreign-audience token and an ID token get `401`. A token without the role and a disabled user get `403`, and no refused request creates a user. Boris keeps his access when the administrator disables Alice. |
| A14 | `tests/acceptance/test_a14_postgres_isolation.py` | A `SELECT` without `WHERE` returns only the owner's rows. A foreign reference is rejected. With no owner, there are zero rows and writes fail. A pooled connection is reused safely. The worker processes consecutive jobs for two owners. |
| A15 | `tests/smoke/test_a15_compose_smoke.py` + `.github/workflows/ci.yml` | Every check passes. Migrations run before the API and the worker. Readiness, sign-in through Keycloak, a request with an access token, a statement reaching review, and persistence across a restart. |

### Concurrency tests

A09 and A14 race real transactions, each on a connection of its own. They are not simulated. The races in `tests/integration` work the same way: first requests of one identity (`auth/test_provisioning.py`), one fiat asset needed at once (`catalog/test_fiat_assets.py`), one identifier registered at once (`catalog/test_assets.py`), two changes that swap identifiers (`catalog/test_asset_concurrency.py`), two transfers in opposite directions between the same accounts, and two charges that book one disclosed component (`ledger/test_posting_concurrency.py`), two openings of one account and asset (`ledger/test_snapshot_concurrency.py`), and two corrections of one revision, or a void and a debit that needs what it voids (`ledger/test_correction_concurrency.py`). The same file places a corrected opening and a credit between the statements of `GET /positions`, `GET /lots` and `GET /balance-snapshots`, as `after_the_first_asset_query` below does, and checks that each read sees both or neither.
- **On the role engines**, each racer is an asyncio task, run with `asyncio.gather`. An `asyncio.Barrier` releases them at the same moment.
- **Over HTTP**, against `live_server`, each racer is a thread, and a `threading.Barrier` releases them.
- Each test repeats the race 20 times, to make an ordering it would otherwise miss more likely.
- The assertions are about end state, such as how many rows exist and the final balance. They do not depend on timing.

A change committed in the middle of a read is placed exactly, not raced. `after_the_first_asset_query` in `catalog/test_asset_concurrency.py` listens for `after_cursor_execute` on the role engine's `sync_engine`, and commits the change in a transaction of its own right after the read's first statement on `assets`. The handler is synchronous, so it runs the change with SQLAlchemy's `await_`, which holds the read where it is until the change is done. A read that takes a second statement would then see half the change. A change that waits for another's lock is placed the same way: in `catalog/test_account_concurrency.py`, the first change stops right after it writes its terms, starts the second one, and goes on to commit only once `pg_stat_activity` shows a transaction of the test's database waiting for a lock. It asks again at once, without sleeping, within a time limit.

### Failure injection

- **Commit (A09).** A fixture monkeypatches `posting_handler.post_operation` so that it raises on the N-th call. The test checks that no movements, evidence links or idempotency rows exist afterwards, that the import is still in `review`, and that the next commit succeeds.
- **Worker (A10).** A hook in the pipeline after chunk *k* is saved raises `SystemExit` in the worker thread. The test lets the lease expire using a `FixedClock`, starts a second worker, and checks:
  - the chunk rows
  - evidence counts equal to an uninterrupted run
  - no duplicate draft items

## Fixtures

- **Synthetic statements** live in `tests/fixtures/statements/`. They are **synthetic or anonymised only**, and are generated by `tests/fixtures/statements/generate.py`:
  - the CSV and XLSX files are generated directly
  - the text PDF is made with fpdf2
  - the scanned PDF is a rasterised page made with Pillow and saved as a PDF
  - the `.xls` file is committed once, with a note on how it was produced
- **Institutions** in statements, fixtures and tests have fictional names made of a role and a letter: `Bank A` in A01, and `Broker B`, `Broker C` and `Broker D` in A02. A real bank, broker, exchange or pension fund is never named.
- **Controlled model responses** live in `tests/fixtures/model_responses/<sha256>/<chunk>.json`. They are checked against `DocumentDraft` in a unit test, so a schema change cannot leave stale fixtures behind.
- **Private real documents** are never committed. `tests/fixtures/private/` is git-ignored and excluded from Docker builds.

## Extraction quality evaluation

The controlled model only proves that the pieces are wired together. Extraction quality is measured separately against a real model, as [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) requires.

**Dataset.**
- A held-out set of anonymised statements, with labelled facts and their source locations (`eval/dataset/<doc>/{file, labels.json}`).
- Layouts in this set are never used as examples in the model's instructions.
- Each label records kind, type, account ref, dates, amount, currency and the evidence locator.

**Procedure.** `scripts/evaluate_extraction.py`:
1. Run the real pipeline (reading, extraction, checks) with the configured model, without committing.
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
