# Development plan

This is the ordered build plan for the Portfolio Ledger service. The behaviour it implements is defined in the [specification](../portfolio-ledger-spec-en.md). The design decisions behind each step are in the other documents in this folder.

- **Spec version:** 1.5, 22 December 2026
- **Plan status:** in progress. Stages 0 and 1 are done, with authentication rebuilt on Keycloak ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)). Steps 2.1–2.11 are done. Stages 3 and 4 were replanned on 2026-12-15 for the separate extraction service, portled-doc-extractor ([ADR-0019](decisions/0019-document-extraction-service.md)). Steps 3.1 to 3.11 and 4.1 are merged. Step 4.2 is not done: its API-only smoke tests are built, and the rest [waits for the extractor's published image](#42-integration-smoke-tests-and-restart-persistence). Step 4.3 is not done: every assertion of A01–A16 that needs no extractor image has a test, and the evaluation report [waits for the extractor](#43-full-acceptance-matrix-and-evaluation-evidence). Step 4.4 is not done: the README and the [handoff](handoff.md) are written, and this repository's dry run is recorded. The dry run with both repositories and the extractor's part of the handoff [wait for the extractor](#44-readme-quickstart-and-handoff). [Stage 5](#stage-5--what-the-web-interface-needs), what the web interface needs, was added on 2026-12-24 and is in progress: steps 5.1, 5.1.1 and 5.2 to 5.4 are built. Steps 5.5 to 5.7, with 5.5.1, 5.5.2 and 5.6.1, are planned.

## How to use this plan

- The work runs in **six stages**. Stage 0 adds the foundation that the spec takes for granted. Stages 1–4 match the [spec's delivery sequence](../portfolio-ledger-spec-en.md#7-delivery-sequence-and-artifacts). Stage 5 adds what the web interface, portled-ui, needs from this service.
- Every step of Stages 0 to 2 lists:
  - **Goal:** what the step achieves.
  - **Build:** the main pieces of work.
  - **Files:** the main modules or files touched.
  - **Done when:** a check you can run over HTTP, in the browser, or as a named test.
- A step of Stages 3 to 5 lists more, as [Stage 3](#stage-3--documents) explains, including what it needs from portled-doc-extractor.
- The extraction service has a plan of its own, in its own repository. This plan covers portled-api only, and hands the extraction requirements over in [extractor-requirements.md](extractor-requirements.md).
- Do not start a step until the previous step's *Done when* passes in CI. Stage 5 is the exception: it doesn't wait for the parts of steps 4.2 to 4.4 that wait for the extractor.
- One pull request per step is the default. Two small adjacent steps can share one.
- The CI workflow from step 0.7 must stay green from then on. A failing check is never merged.
- Acceptance tests (`tests/acceptance/test_aNN_*.py`) are written **at the step that first delivers the behaviour** and extended later. They are not left until Stage 4.
- Steps 0.1 to 2.11 below describe what was built. A sentence in them about the worker, the `originals` volume or a later Stage 3 step reflects the plan of the time; the [step migration](#step-migration-from-the-previous-plan) says where that work went.
- Update the status table in [docs/README.md](README.md) when a stage is finished.

```mermaid
flowchart LR
    S0["Stage 0<br/>Foundation"] --> S1["Stage 1<br/>Identity and catalog"]
    S1 --> S2["Stage 2<br/>Manual accounting"]
    S2 --> S3["Stage 3<br/>Documents"]
    S3 --> S4["Stage 4<br/>Build and acceptance"]
    S4 --> S5["Stage 5<br/>Web interface"]
```

| Stage | Outcome you can demonstrate | Steps |
|---|---|---|
| 0. Foundation | `docker compose up` brings up an empty but healthy stack. CI runs every check. | 0.1–0.7 |
| 1. Identity and catalog | Two people sign in separately. Each one creates and closes accounts, changes preferences and versions deposit terms in their own portfolio. Migrations create the schema and row policies on an empty database. | 1.1–1.8 |
| 2. Manual accounting | Operations, transfers, lots, restrictions, balance observations, corrections and as-of queries all go through the shared ledger. A01–A06 pass. | 2.1–2.11 |
| 3. Documents | Upload to private object storage, private download, the internal job API with leases and checkpoints, results from the extraction service, validation, review and atomic commit work end to end, also after the extractor was off for months. A07, A08, A10 and A16 pass. | 3.1–3.11 (3.12 deferred) |
| 4. Build and acceptance | CI builds the API image and smoke-tests it with Compose, PostgreSQL, Keycloak, the object store and the extractor's pinned image. A01–A16 pass. The handoff is written. | 4.1–4.4 |
| 5. What the web interface needs | **Open.** A web client signs a person in at Keycloak. It reads every holding with its value and its latest statement, the newest operations first, the accepted currencies and countries, an operation in the form a correction takes, and what each import still needs and became, from an API whose contract is a file with every reason code. It records cash in a currency that wasn't used before. One command brings synthetic statements on a throwaway stack to review. | 5.1–5.7, with 5.1.1, 5.5.1, 5.5.2 and 5.6.1 |

---

## Stage 0 — Foundation

### 0.1 Project skeleton and tooling
**Goal.** A Python project that installs from a committed lockfile and passes every static check.

**Build.**
- `pyproject.toml`:
  - project metadata, runtime dependencies, and a `dev` dependency group
  - console scripts `portfolio-ledger` and `document-import-worker`
  - Ruff config: default rules plus `I`, `B` and `UP`
  - mypy config: `strict = true` for `src`
  - pytest config: markers `ocr` and `smoke`, and `addopts = "-m 'not smoke'"`
- `.python-version` set to `3.14` ([ADR-0001](decisions/0001-python-3-14.md)). Add `[tool.uv] required-version` so everyone uses the same uv.
- The `src/` package, with only the modules this step uses. Each later step adds its modules where [architecture.md](architecture.md#source-layout) puts them.
- `portfolio-ledger --version`.
- `tests/unit/test_architecture.py`: the purity rule for `core/` packages (see [architecture.md](architecture.md#layering-and-the-purity-rule)).
- `uv.lock`.

**Files.** `pyproject.toml`, `uv.lock`, `.python-version`, `src/cli/main.py`, `tests/unit/test_architecture.py`

**Done when.** All of these succeed on a clean checkout:
- `uv lock --check`
- `uv sync --locked --group dev`
- `uv run --locked ruff check .`
- `uv run --locked ruff format --check .`
- `uv run --locked mypy src`
- `uv run --locked pytest`

### 0.2 Configuration and redacting logs
**Goal.** Typed settings, and JSON logs that cannot leak secrets.

**Build.**
- `Settings` with pydantic-settings and env prefix `PORTLED_`. It has a field only for a variable that this step's code or tests use by name. Each later step adds the fields it uses. Names and defaults come from [operations.md](operations.md#environment-variables).
- A JSON log formatter with a redaction filter. It removes `Authorization`, `Cookie` and `Set-Cookie`, `password`, `token`, `_csrf`, and any field marked as document content.
- A request-ID middleware placeholder.

**Files.** `config.py`, `logging.py`

**Done when.** `tests/unit/test_logging_redaction.py` shows that a log record carrying each of those values is written with the value replaced by `[redacted]`.

### 0.3 Database bootstrap and baseline migration
**Goal.** A non-superuser role model and a first Alembic revision that runs on an empty PostgreSQL 18 database.

**Build.**
- `deploy/postgres/bootstrap-roles.sql`. It is idempotent and creates:
  - `portled_migrator`
  - `portled_api` and `portled_worker`
  - two NOLOGIN function-owner roles
  - database grants

  See [data-model.md](data-model.md#roles-bootstrap-and-grants).
- `db/engine.py`, with one engine per role.
- `db/base.py`, with a naming convention and a `Quantity = Numeric(38, 18)` type.
- `migrations/env.py`.
- Baseline revision. It creates:
  - schema `portled`
  - `current_owner_id()`
  - the reference tables `ref_currencies` and `ref_countries`, seeded from ISO lists
  - an assertion that the runtime roles exist and have neither `rolsuper` nor `rolbypassrls`
  - `SELECT` on `alembic_version` for `portled_api`

**Files.** `deploy/postgres/bootstrap-roles.sql`, `src/db/*`, `src/migrations/*`

**Done when.** On a fresh `postgres:18` container, running the bootstrap as superuser and then `alembic upgrade head` as `portled_migrator` both succeed. `alembic downgrade base` also works.

### 0.4 Test database infrastructure
**Goal.** Integration tests that run against real PostgreSQL under the application's runtime roles.

**Build.** The database fixtures, in `tests/conftest.py`:
- Run the bootstrap as superuser.
- Create one database per xdist worker and migrate it as the migrator.
- Provide per-role engines: `api_engine` and `worker_engine`.
- Read `PORTLED_TEST_DATABASE__*`. If none is set, start `postgres:18` through testcontainers.

Two fixtures from [testing.md](testing.md#database-fixtures) need things that later steps build, so they are added there: `live_server` in step 0.5, once `create_app` exists, and the `make_user` factory in step 1.1, once the `users` table exists.

**Files.** `tests/conftest.py`

**Done when.** `tests/integration/db/test_role_privileges.py::test_runtime_roles_are_not_privileged` runs as `portled_api` and confirms `rolsuper = false` and `rolbypassrls = false`.

### 0.5 App factory, error envelope, readiness
**Goal.** A FastAPI app with the project's error format and a readiness check.

**Build.**
- `create_app()`.
- An error envelope: `{"error": {"reason", "message", "fields": [{"path", "reason"}]}}`. FastAPI's default 422 body is replaced with it ([api.md](api.md#errors)).
- `GET /health/ready`. It returns `200 {"status":"ready"}` when the database is reachable and `alembic_version` equals the migration head shipped in the package. Otherwise it returns `503 {"status":"starting"}`.
- The request-ID middleware. It sets `src.logging.REQUEST_ID`, the placeholder from step 0.2, for each request.
- The `live_server` test fixture, which runs uvicorn in a background thread on a free port, for concurrency tests.

**Files.** `api/app.py`, `api/errors.py`, `api/health.py`, `api/request_id.py`, `common/ids.py`, `tests/conftest.py`

**Done when.** `tests/integration/api/test_health.py` shows `503` before migrations and `200` after.

### 0.6 Dockerfile, Compose and `.env.example`
**Goal.** One image and a Compose stack that starts in the right order.

**Build.**
- A multi-stage `deploy/docker/Dockerfile`:
  - uv is pinned
  - dependencies install with `uv sync --locked --no-dev`
  - the runtime user is non-root (uid 10001)
- `deploy/docker/Dockerfile.dockerignore`. It excludes `.env`, `.venv`, caches, `tests/fixtures/private/` and any statements.
- `deploy/docker/compose.yaml` with these services:
  - `db`: a health check, plus an initdb script that runs the role bootstrap
  - `migrate`: `alembic upgrade head`
  - `api`
  - `worker`: a placeholder loop until step 3.2

  `api` and `worker` wait with `depends_on: migrate: condition: service_completed_successfully`. `migrate` waits for `db` with `service_healthy`. Volumes: `pgdata` and `originals`. Ports are published on `127.0.0.1:8000` only.
- `.env.example`, with placeholders for every secret.

**Files.** `deploy/docker/Dockerfile`, `deploy/docker/Dockerfile.dockerignore`, `deploy/docker/compose.yaml`, `.env.example`, `deploy/postgres/initdb/10-bootstrap-roles.sh`

**Done when.**
- `cp .env.example .env`, fill in the secrets, then `docker compose up --build -d`.
- `curl -fsS http://127.0.0.1:8000/health/ready` returns `{"status":"ready"}`.
- `hadolint deploy/docker/Dockerfile` is clean.

### 0.7 CI workflow skeleton
**Goal.** Every check in the [spec's check table](../portfolio-ledger-spec-en.md#environment-and-checks) runs on every push and pull request.

**Build.** `.github/workflows/ci.yml`, triggered on `pull_request` and `push`, with `permissions: contents: read`. External actions are pinned by commit SHA, with the version in a comment.
- Job `checks` runs against a `postgres:18` service:
  - uv: `uv lock --check`, then `uv sync --locked --group dev`
  - ruff and mypy
  - pytest with `PORTLED_TEST_DATABASE__*`
  - actionlint and hadolint, both at pinned versions
- Job `image`:
  - builds the image
  - brings up Compose with that image
  - waits for `/health/ready`
  - writes the commit SHA and image ID to `$GITHUB_STEP_SUMMARY`

See [operations.md](operations.md#ci-workflow).

**Files.** `.github/workflows/ci.yml`

**Done when.** The workflow is green on a pull request and on a push to `main`, and the job summary shows the SHA and image ID.

---

## Stage 1 — Identity and catalog

### 1.1 Owner context and row-level security foundation
**Goal.** Every private read and write runs under an owner context that PostgreSQL enforces.

**Build.**
- `db/uow.py`, with `owner_transaction(owner_id)` and `system_transaction()`. They run `set_config('app.owner_id', …, true)` at the start of each transaction. There is no other way to get a session.
- `migrations/helpers/rls.py::enable_owner_rls(table)` and `migrations/helpers/grants.py`.
- The tables `users` (its policy compares `id`) and `owner_settings`, with only the columns this step uses: `users (id, login)` and `owner_settings (owner_id)`. Later steps add the rest, and revision 0006 replaces `login` with the identity columns ([data-model.md](data-model.md#users)).
- The `make_user` test factory, which creates fresh users. Since step 1.2 it provisions each one for a new random identity through `user_for` ([testing.md](testing.md#database-fixtures)).

**Files.** `db/uow.py`, `migrations/helpers/*`, `auth/tables.py`, `catalog/tables.py`, `tests/conftest.py`

**Done when.** These tests pass:
- `tests/integration/db/test_rls_coverage.py`: every table with an `owner_id` column has RLS enabled and forced, plus an `owner_isolation` policy.
- `tests/integration/db/test_pool_context_reuse.py`: with `pool_size=1`, Alice's transaction, then Boris's, then one with no owner, each see only their own rows, or none.

This is the groundwork for A14.

Steps 1.2 to 1.4 first shipped a sign-in form, server-side sessions with CSRF tokens, a sign-in throttle and personal API tokens (revisions 0003 to 0005). [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md) replaced them with Keycloak and standard OpenID Connect. The steps below describe the design as it now is. Revision 0006 moves an existing database to it ([operations.md](operations.md#upgrading-to-keycloak)).

### 1.2 Identity provider and local users
**Goal.** People sign in at Keycloak, and each identity maps to exactly one local user.

**Build.**
- The `keycloak` Compose service: pinned image, production mode (`start`), its own database and role from `deploy/postgres/bootstrap-keycloak.sql`, a health check ([operations.md](operations.md#identity-provider)).
- The realm import, `deploy/keycloak/import/portled-realm.json`:
  - the role `portled-user`, which no one has by default
  - the public clients `portled-swagger` (authorization code flow with PKCE) and `portled-cli` (device authorization grant), each with the `portled-api` audience mapper, the `roles` mapper and `at+jwt` access tokens
  - closed registration, the password policy, brute-force protection, five-minute access tokens and refresh-token rotation
- Revision 0006: `users.identity_issuer` and `identity_subject`, unique together across all owners; the definer functions `auth_find_identity` and `auth_list_users`; the credential tables of revisions 0003 to 0005 dropped, every user kept.
- `auth/service.py::user_for`: the identity's local user, provisioned with default settings on its first request, once, even under concurrent requests.
- `portfolio-ledger users list`, `users disable <subject>` and `users link <user-id> <subject>`.
- The `make_user` fixture calls `user_for`.

**Files.** `deploy/keycloak/import/portled-realm.json`, `deploy/postgres/bootstrap-keycloak.sql`, `deploy/postgres/initdb/20-bootstrap-keycloak.sh`, `deploy/docker/compose.yaml`, `auth/service.py`, `auth/repository.py`, `auth/tables.py`, `cli/main.py`, revision 0006

**Done when.**
- `docker compose up --build -d` brings `keycloak` up healthy, with the realm imported.
- These pass: `tests/integration/auth/test_provisioning.py`, `tests/integration/auth/test_users_cli.py`, `tests/integration/db/test_upgrade_to_0006.py` and `tests/integration/db/test_definer_functions.py`.

### 1.3 Access-token validation
**Goal.** The API accepts exactly the access tokens its identity provider issued for it, and checks them locally.

**Build.**
- `OidcSettings`, read from `PORTLED_OIDC__*` ([operations.md](operations.md#environment-variables)).
- `auth/signing_keys.py::SigningKeys`: discovery, the JWKS, the cache, a refresh for an unknown key at most every 30 seconds, and bounded staleness during an outage ([security.md](security.md#signing-keys)).
- `auth/access_tokens.py::AccessTokenValidator`: the checks in [security.md](security.md#access-tokens).
- `auth/dependencies.py::current_user_dependency`: `401`, `403` and `503` in the order of [security.md](security.md#identity-and-access). Only tokens of the clients in `PORTLED_OIDC__USER_CLIENTS` reach a user, so a service never becomes one.
- `GET /api/v1/auth/me`.
- The log redaction of `access_token`, `refresh_token`, `id_token` and `client_secret`.

**Files.** `config.py`, `auth/signing_keys.py`, `auth/access_tokens.py`, `auth/dependencies.py`, `auth/identity.py`, `auth/routes.py`, `auth/schemas.py`, `logging.py`

**Done when.** These pass: `tests/unit/test_access_tokens.py`, `tests/unit/test_signing_keys.py`, `tests/integration/auth/test_jwks_over_http.py` and `tests/integration/auth/test_current_user.py`.

### 1.4 Sign-in from the API documentation, and the access lifecycle
**Goal.** A developer signs in from `/docs`, and the whole lifecycle is tested against the real Keycloak.

**Build.**
- OpenAPI security schemes `oidc` (`openIdConnect`) and `bearerToken`, on every `/api/v1` route.
- `/docs` signs in as `portled-swagger` with PKCE, and asks for the code in the URL's fragment. `/docs/oauth2-redirect` takes the code back. Both pages have content policies of their own ([security.md](security.md#http-security-headers)).
- `tests/acceptance/test_a13_access_lifecycle.py`, with `GET /auth/me` as the protected resource. The `GET /positions` part is added in step 2.11.
- `tests/smoke/test_oidc_end_to_end.py`, against the Compose stack.
- The CI `image` job runs the smoke tests, and both jobs scan for vulnerabilities ([operations.md](operations.md#vulnerability-scanning)).

**Files.** `api/openapi.py`, `api/documentation.py`, `tests/acceptance/test_a13_access_lifecycle.py`, `tests/smoke/test_oidc_end_to_end.py`, `.github/workflows/ci.yml`

**Done when.**
- `tests/acceptance/test_a13_access_lifecycle.py` passes.
- The CI `image` job passes `tests/smoke/test_oidc_end_to_end.py`.
- In a browser, `/docs` → **Authorize** → Keycloak's sign-in → **Try it out** on `GET /auth/me` returns `200`.

### 1.5 API conventions
**Goal.** Shared request and response rules that are in place before any financial endpoint exists.

**Build.**
- A base request model with `extra="forbid"`.
- The owner-override guard. An `owner_id` in a JSON body, query string or form field returns `422` with reason `owner_override_forbidden`.
- A `DecimalStr` type:
  - strings only
  - no exponent, NaN or Infinity
  - at most 38 digits and 18 decimal places
- A `Date` type.
- Opaque cursor pagination with an ID tie-breaker.
- The reason-code catalogue ([api.md](api.md#reason-codes)).

**Files.** `api/owner_guard.py`, `api/pagination.py`, `api/schemas.py`, `api/errors.py`, `api/app.py`, `common/decimals.py`, `common/errors.py`

**Done when.**
- Unit tests cover decimal parsing and cursor round-trips.
- `tests/integration/api/test_owner_override.py` gets `422 owner_override_forbidden` for both the body and the query-string case.

### 1.6 Institutions and accounts
**Goal.** Each owner keeps their own catalogue of institutions and financial accounts.

**Build.**
- Tables `institutions`, `accounts` and `account_currencies`, with composite foreign keys.
- `GET`, `POST` and `PATCH` endpoints for both resources, with filters: country and type for institutions; institution, kind and status for accounts.
- A pension account can be created without an institution or a balance.
- An account is closed by setting `closed_on` with `PATCH`.

**Files.** `catalog/tables.py`, `catalog/repository.py`, `catalog/service.py`, `catalog/schemas.py`, `catalog/routes.py`

**Done when.** `tests/integration/catalog/test_accounts.py` passes:
- Alice and Boris each create and close accounts over HTTP.
- Boris gets `404` when he fetches Alice's account ID.
- Each list contains only its owner's records.

### 1.7 Assets
**Goal.** One asset per real security, shared across all of an owner's brokers.

**Build.**
- Tables `assets` and `asset_identifiers`. Identifier schemes: ISIN, ticker plus exchange, network plus contract address.
- Fiat assets are created per owner automatically, through `ensure_fiat_assets`.
- `GET /assets` searches by class, name or identifier. `POST`, `GET` and `PATCH` are also provided.
- If an identifier is already registered, `POST` returns `409 asset_identifier_exists` with the existing ID.
- A shared display name alone never merges two assets.

**Files.** `catalog/*`

**Done when.** `tests/integration/catalog/test_assets.py` passes:
- Alice looks up the same ISIN in the context of two brokers and gets one asset ID.
- Boris can register the same ISIN on his own.
- Searching for it as Boris never returns Alice's asset.

### 1.8 Deposit terms, settings and the Stage 1 demo
**Goal.** Versioned contract terms and per-owner currency preferences.

**Build.**
- Tables `deposit_terms` and `deposit_expected_payments`.
- `PATCH /accounts/{id}` with `terms` and `effective_on` adds a new version of the terms.
- `GET /accounts/{id}?as_of=` returns the terms in effect on that date.
- `GET /accounts` gains a filter on deposit maturity range.
- `GET /settings` and `PATCH /settings`. An unknown currency code returns `422`. A migration adds `allow_cloud_processing` and `updated_at` to `owner_settings`.

**Files.** `catalog/core/deposit_terms.py`, `catalog/*`, a new migration

**Done when.** `tests/acceptance/test_stage1_identity_catalog.py` passes. It reproduces the spec's Stage 1 outcome: two people sign in separately, create and close accounts, change preferences and version deposit terms. The [Stage 1 demo](#stage-1-demo) also works by hand.

---

## Stage 2 — Manual accounting

### 2.1 Ledger schema
**Goal.** All ledger tables, with ownership enforced by the database.

**Build.**
- The tables `operations`, `operation_revisions`, `movements`, `operation_components`, `operation_links`, `operation_sources`, `lots`, `lot_allocations`, `balance_snapshots`, `quotes` and `idempotency_keys`.
- RLS on every one of them.
- Grants per role.
- Composite foreign keys, which apply to both sides of a transfer, to lot allocations and to evidence.

See [data-model.md](data-model.md#ledger).

**Files.** `ledger/tables.py`, `portfolio/tables.py`, a new migration

**Done when.** The database part of `tests/acceptance/test_a14_postgres_isolation.py` passes:
- As `portled_api`, a `SELECT` with no `WHERE` returns only the owner's rows.
- Inserting a movement that references a foreign account is rejected, both by the composite foreign key and by `WITH CHECK`.

### 2.2 Posting plans (pure)
**Goal.** Every operation type turns into a set of signed movements, with no database involved.

**Build.**
- `ledger/core/commands.py` defines frozen dataclasses for all 12 types: `cash_in`, `cash_out`, `transfer`, `fx`, `buy`, `sell`, `interest`, `dividend`, `fee`, `tax_withheld`, `restrict` and `release`.
- `ledger/core/posting.py` has functions `plan_<type>(command) -> PostingPlan`. A plan holds the movements in leg order. Each leg carries its lot allocations, a buy's new lot and an income credit's components ([accounting.md](accounting.md#operation-variants)).

See [accounting.md](accounting.md#operation-variants).

**Files.** `ledger/core/commands.py`, `ledger/core/movements.py`, `ledger/core/posting.py`

**Done when.**
- `tests/unit/ledger/test_plan_*.py` reproduce the leg tables for A01 and A04.
- Hypothesis properties hold:
  - Transfers and restrict/release conserve units per asset, not counting fees.
  - FX keeps both amounts.

### 2.3 Balances, lots and invariants (pure)
**Goal.** Balance arithmetic that can be tested with `Decimal` alone.

**Build.**
- `ledger/core/balances.py`:
  - `select_anchor`
  - `balance_as_of`
  - `reconcile_checkpoint`
  - `snapshot_mode_balance`
  - `adopt_earlier_opening`
- `ledger/core/lots.py`: `attribute_lots` and `attributable_cost`.
- `ledger/core/invariants.py`: `first_negative_end_of_day` and `lot_conflicts`. Step 2.6 replaced `lot_conflicts` with `lot_overdrafts` and `unsettled_inferences`.
- `ledger/core/corrections.py`: `earliest_changed_date`.

**Files.** `ledger/core/*`

**Done when.** Unit tests reproduce these numbers with no database:
- the A03 snapshot-mode results
- the A05 balances: 120, a calculated value of 120, and a difference of +5
- the A02 lot cost of 400 RUB

### 2.4 Posting service and operations API
**Goal.** Manual operations are posted through the single shared handler.

**Build.**
- `ledger/posting_handler.py::post_operation(session, owner, command)`. It does not manage the transaction. Manual entry and import commit both use it. Step 3.9 adds its `source`.
- `ledger/service.py` opens the owner transaction.
- `POST /operations` takes a discriminated union on `type`.
- `GET /operations`:
  - filters on `account_id`, `asset_id`, `lot_id`, `type`, `from_date` and `to_date`
  - uses a cursor
  - includes transfers sent or received by the selected account
- `GET /operations/{id}`.
- A reference to another owner's account, asset or lot returns `404`.
- A basic `GET /positions` returns native quantities per account and asset. Step 2.7 adds the availability breakdown.

**Files.** `ledger/posting_handler.py`, `ledger/service.py`, `ledger/repository.py`, `ledger/schemas.py`, `ledger/routes.py`, `portfolio/routes.py`

**Done when.** These pass over HTTP:
- `tests/acceptance/test_a04_crypto_transfer_fee.py`
- the balance assertions in `test_a01_fx_deposit_interest.py`

The A01 total is added in step 2.10.

### 2.5 Idempotency and concurrency
**Goal.** Retries are safe, and writes stay correct when they race each other.

**Build.**
- `ledger/idempotency.py`. The key row is inserted inside the write transaction, together with a body fingerprint and the stored response ([ADR-0013](decisions/0013-idempotency-in-write-transaction.md)).
- `ledger/locking.py`. Locks are always taken in the same global order.
- Invariants are checked after the writes, inside the same transaction.

See [accounting.md](accounting.md#concurrency-and-locking).

**Files.** `ledger/idempotency.py`, `ledger/locking.py`

**Done when.** The ledger parts of `tests/acceptance/test_a09_concurrency_rollback.py` pass against `live_server`:
- The same key and payload sent concurrently produce one record and identical responses.
- The same key with a changed payload gets `409 idempotency_key_reused`.
- Two concurrent debits that together exceed the available units: one succeeds, the other gets `409 insufficient_quantity`, and the final quantity is correct.

### 2.6 Transit, buy and sell, lots
**Goal.** Securities keep their acquisition lineage through transfers.

**Build.**
- A transfer whose `received_on` differs from `sent_on`, or is unknown, posts through the per-transfer transit holder. A transfer with no `received_on` stays pending in transit. Completing it needs corrections, so it is built in step 2.9.
- `buy` and `sell`, including itemised fees.
- Lot creation and lot allocations.
- `GET /lots`.

**Files.** `ledger/core/posting.py`, `ledger/core/lots.py`, `ledger/routes.py`, `portfolio/routes.py`

**Done when.** `test_a02_securities_transit_lots.py` passes its assertions for the end of 12 June (Broker C 6, in transit 4, Broker D 0) and for the 400 RUB lot cost.

### 2.7 Restrictions and the full positions view
**Goal.** Positions are reported per location with their availability breakdown.

**Build.**
- `restrict` and `release`.
- `GET /positions` reports these buckets: `available`, `blocked`, `contractually_restricted`, `pension_restricted` and `in_transit`. The contractual and pension figures are derived ([accounting.md](accounting.md#availability)).
- In-transit holdings are listed per transfer.

**Files.** `portfolio/core/availability.py`, `portfolio/service.py`, `portfolio/schemas.py`

**Done when.** All of `test_a02_securities_transit_lots.py` passes.

### 2.8 Balance snapshots and backfill
**Goal.** Opening anchors, statement checkpoints, snapshot-mode accounts, and adopting an earlier opening.

**Build.**
- `POST` and `GET /balance-snapshots`.
- A correction uses `supersedes_id` and `reason`.
- `adopt_as_opening` lets an earlier opening replace the current one ([ADR-0005](decisions/0005-derived-balances.md)).
- At most one active `opening` per (account, asset). A partial unique index can't enforce it, because a row's activeness depends on the rows that supersede it ([data-model.md](data-model.md#ledger)).
- A checkpoint reports `calculated`, `stated` and `difference`.
- Snapshot tracking mode.
- Every balance carries a `history_status`.
- `GET /positions` anchors on the active opening. `test_a01_fx_deposit_interest.py` and `test_a04_crypto_transfer_fee.py` start from openings, as their worked examples do. Until this step they post a `cash_in` on the opening day.

**Files.** `ledger/core/balances.py`, `ledger/posting_handler.py::record_snapshot`, `ledger/routes.py`

**Done when.** These pass:
- `test_a03_pension_snapshots.py`, the quantity and source assertions
- `test_a05_backfill_adoption.py`, the manual variant

### 2.9 Corrections
**Goal.** Historical operations can be replaced or voided without losing the original.

**Build.**
- `POST /operations/{id}/corrections` takes `expected_revision`, `reason`, and either `replace` with the full replacement or `void`. It supports `Idempotency-Key`.
- Each correction adds a revision row.
- Invariants are checked again from the earliest changed date.
- `409` is returned for a stale revision, or when the correction contradicts lots or balances.
- `GET /operations/{id}` shows the revisions.
- A pending transfer is completed by a correction that adds `received_on` ([accounting.md](accounting.md#transfers-and-transit)).
- A correction re-checks the later lot bounds and `single_candidate` draws it touches, as a posting does since step 2.6 (`lot_overdrafts`, `unsettled_inferences`, [accounting.md](accounting.md#invariants)).

**Files.** `ledger/core/corrections.py`, `ledger/posting_handler.py::correct_operation`

**Done when.** The correction part of `test_a10_corrections_recovery.py` passes:
- The original operation and the reason can be traced.
- Balances are restated.
- A stale revision gets `409 stale_revision`.

### 2.10 Quotes, valuation and portfolio summary
**Goal.** Holdings are valued in the requested currency or the saved display currency, with coverage reported honestly.

**Build.**
- `GET /quotes` and `POST /quotes`.
- `portfolio/core/valuation.py` finds the latest quote on or before the date and converts through a direct or inverse FX step.
- `GET /portfolio/summary` supports `currency` and `group_by` (account kind, institution, country or currency). It returns `known_total`, `available_known_total`, `coverage`, `unvalued` and `quotes_used`.

**Files.** `portfolio/core/valuation.py`, `portfolio/core/grouping.py`, `portfolio/*`

**Done when.** These pass:
- `test_a01_fx_deposit_interest.py` in full, with a known total of 2,720.00 GEL
- the coverage assertions in `test_a03_pension_snapshots.py`
- `test_a06_display_currency.py`

### 2.11 Closed accounts, cross-owner checks and the Stage 2 demo
**Goal.** Close the remaining ledger-level access rules.

**Build.**
- Posting rules around `closed_on`:
  - A posting dated after `closed_on` gets `422` with reason `account_closed`.
  - History up to and including `closed_on` can still be added.
- Every history query works on closed accounts.
- Cross-owner references inside commands return `404`.

**Files.** `ledger/service.py`, `catalog/service.py`

**Done when.** These pass:
- the ledger parts of `test_a11_closed_account_access.py` and `test_a12_api_worker_isolation.py`
- the positions part of `test_a13_access_lifecycle.py`
- `tests/acceptance/test_stage2_manual_accounting.py`

The [Stage 2 demo](#stage-2-demo) also works by hand.

---

## Stage 3 — Documents

Stage 3 was replanned on 2026-12-15, when document extraction became a separate service ([ADR-0019](decisions/0019-document-extraction-service.md) to [ADR-0023](decisions/0023-controlled-extractor-in-ci.md)). [Step migration from the previous plan](#step-migration-from-the-previous-plan) maps every earlier step to its new place.

**How a Stage 3 or 4 step is written.** Each one lists:
- **Goal**, **Prerequisites** and **Scope** (in and out)
- **Files**: new, changed and removed
- **Implementation requirements**
- **Tests to write first**, with their layer
- **Acceptance criteria**: the parts of A01–A16 it delivers
- **Done when**, and the **Verification** commands that prove it, after the checks in [`AGENTS.md`](../AGENTS.md#checks)
- **Dependencies on portled-doc-extractor**

**The two projects move in parallel.** Every step here is tested with the [controlled extractor](testing.md#controlled-extractor), so none waits for the extractor's repository. The extractor's own plan follows [extractor-requirements.md](extractor-requirements.md#suggested-build-plan). Its image joins this repository's CI at step 4.2.

```mermaid
flowchart LR
    S31["3.1 Remove worker"] --> S32["3.2 Object storage, intake"]
    S32 --> S33["3.3 Service auth, claim"]
    S33 --> S34["3.4 Leases, retries"]
    S34 --> S35["3.5 Chunks, checkpoints"]
    S35 --> S36["3.6 Validation"]
    S36 --> S361["3.6.1 Validation hardening"]
    S361 --> S362["3.6.2 Extractor-owned source checks"]
    S362 --> S37["3.7 Matching"]
    S37 --> S38["3.8 Review"]
    S38 --> S39["3.9 Commit"]
    S39 --> S310["3.10 Re-extraction"]
    S39 --> S391["3.9.1 Whole-batch lots"]
    S310 --> S311["3.11 Multi-format"]
    S391 --> S311
    C["Contract v1.0"] -.-> E1["Extractor: protocol client"]
    E1 -.-> E4["Extractor: agent, chunks"]
    E4 -.-> E7["Extractor: recorded results, image"]
    S33 -.->|"claim live"| E1
    S35 -.->|"chunks live"| E4
    E7 -.->|"fixtures, image digest"| S311
    E7 -.-> S42["4.2 Smoke with the extractor image"]
```

### 3.1 Remove the bundled worker and transition database privileges

**Goal.** This repository no longer builds, ships or runs a document worker, and `portled_worker` can neither sign in nor read anything, on a clean installation and on an existing one.

**Prerequisites.** Stage 2 done (step 2.11 merged). [ADR-0019](decisions/0019-document-extraction-service.md).

**Scope.**
- In: removing the worker's code, entry point, settings, Compose service, volume and image directory; the unused `ocr` marker; revision 0016; the bootstrap change; the tests that cover these.
- Out: object storage (3.2), jobs (3.3). Dropping the role itself ([open decision #14](#open-decisions-and-additions-to-the-spec)).

**Files.**
- Removed: `src/worker/__init__.py`, `src/worker/main.py`.
- New: `src/migrations/versions/0016_retire_worker_role.py`, `tests/integration/db/test_upgrade_to_0016.py`, `tests/integration/db/test_downgrade_to_0015.py`.
- Changed: `pyproject.toml` (the `document-import-worker` script and the `ocr` marker go), `uv.lock`, `src/config.py` (`WorkerSettings` goes), `deploy/docker/compose.yaml` (the `worker` service, the `originals` volume and `api`'s mount go), `deploy/docker/Dockerfile` (`/var/lib/portled/files` goes), `deploy/postgres/bootstrap-roles.sql`, `deploy/postgres/initdb/10-bootstrap-roles.sh`, `tests/conftest.py`, `tests/unit/test_cli.py`, `tests/unit/test_config.py`, `tests/unit/test_bootstrap_roles.py`, `tests/integration/db/test_role_privileges.py`, the docstring of `tests/acceptance/test_a14_postgres_isolation.py`.

**Implementation requirements.**
- **Revision 0016** revokes from `portled_worker` every privilege that revisions 0001 to 0015 granted: `USAGE` on schema `portled`, and `SELECT` on the reference, catalog and ledger tables ([data-model.md](data-model.md#roles-bootstrap-and-grants)). Its downgrade grants exactly those back. It touches neither the role nor `CONNECT`.
- **History stays.** Revisions 0001 to 0015 are not edited, so a clean database still replays them. `grant_runtime` keeps its `worker` parameter, and every later revision passes `worker=[]`. The baseline's check that `portled_worker` exists, without superuser or `BYPASSRLS`, stays.
- **Bootstrap.** It creates `portled_worker` with `NOLOGIN` on a new cluster. On every run it sets `NOLOGIN` and `PASSWORD NULL` on it and revokes its `CONNECT` on `portled`. It no longer takes `worker_password`, and it grants `CONNECT` to `portled_api` only. The initdb script passes two passwords.
- **Tests.** `tests/conftest.py::create_database` grants `CONNECT` to `portled_api` only, and `worker_engine` goes. The fixtures `worker_id` and `worker_database` are pytest-xdist's, not the document worker's, and stay. `WorkerSettings` goes with its entry in `DOCUMENTED_VARIABLES` and its three `ANTHROPIC_API_KEY` tests, because the setting moves to the extractor.
- **The user approves every test change.** `AGENTS.md` forbids deleting a test, or code a test uses, without asking. The plan lists each test removed or rewritten, and the step waits for the OK before touching any.
- **Compose** keeps `db`, `keycloak`, `migrate` and `api`.

**Tests to write first.**
- Integration, `tests/integration/db/test_role_privileges.py`:
  - `test_the_retired_worker_role_has_no_privileges`, replacing `test_the_worker_has_exactly_the_documented_privileges`. It reads the role's effective privileges from the catalog by name, so it needs no login as that role.
  - `test_the_retired_worker_role_cannot_sign_in`: `rolcanlogin` is false, and a connection as it is refused.
  - `test_runtime_roles_are_not_privileged`, reading `portled_api` as now and `portled_worker` from the catalog.
- Integration, `tests/integration/db/test_upgrade_to_0016.py`: a database at 0015 holds the worker's grants and some rows; after the upgrade the role holds nothing and the rows are unchanged. `test_downgrade_to_0015.py`: the downgrade restores the documented grants exactly.
- Unit: `tests/unit/test_bootstrap_roles.py` requires only `migrator_password` and `api_password`, and the script makes the worker `NOLOGIN`. `tests/unit/test_cli.py::test_console_scripts_load` finds only `portfolio-ledger`.

**Acceptance criteria.** None new. A14's existing database cases still pass.

**Done when.**
- The tests above pass, and so does the whole suite on a database migrated from empty to 0016.
- `docker compose config --services` prints exactly `db`, `keycloak`, `migrate` and `api`. `docker compose up --build -d` reaches readiness.
- On a Compose volume made before this step, [the upgrade procedure](operations.md#upgrading-past-the-bundled-worker) leaves `portled_worker` with `rolcanlogin = false` and no privilege.
- No name of the worker is left in code, tests or deployment files.

**Verification.**
```bash
uv run --locked pytest tests/integration/db tests/unit/test_cli.py tests/unit/test_config.py tests/unit/test_bootstrap_roles.py
docker compose config --services
docker compose up --build -d && curl -fsS http://127.0.0.1:8000/health/ready
hadolint deploy/docker/Dockerfile
grep -rn "document-import-worker\|WorkerSettings\|worker_engine\|worker_password\|PORTLED_FILES_DIR" src tests deploy pyproject.toml .env.example
docker compose exec db psql -U postgres portled -c "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'portled_worker'"
```
The `grep` prints nothing.

**Dependencies on portled-doc-extractor.** None.

### 3.2 Object storage, document intake and private downloads

**Goal.** Originals are stored durably and privately in S3-compatible storage, every upload gets a queued job, owners download their originals, and each storage failure has a tested recovery.

**Prerequisites.** Step 3.1. [ADR-0020](decisions/0020-originals-in-s3-object-storage.md). Open decisions #10 (the store), #11 (the library) and #12 (`Idempotency-Key` on uploads).

**Scope.**
- In: the Compose store, its one-shot init and the `portled-link` network; `ObjectStoreSettings`; `OriginalStore` and its S3 implementation; the tables `stored_files` and `import_jobs`, with the columns this step uses; `POST /imports`, `GET /imports`, `GET /imports/{id}` and `GET /imports/{id}/file`; `Idempotency-Key` on uploads; `storage sweep` and `storage verify`; the object store test fixtures.
- Out: presigned URLs, claims and consent (3.3); `detected_format` (3.5).

**Files.**
- New: `src/imports/__init__.py`, `imports/tables.py`, `imports/object_store.py`, `imports/uploads.py` (the streaming multipart parser), `imports/repository.py`, `imports/service.py`, `imports/schemas.py`, `imports/routes.py`, `imports/storage_maintenance.py`, revision `0017_imports_and_stored_files.py`, `deploy/objectstore/garage.toml` and `init.py`, `tests/unit/imports/test_uploads.py`, `test_object_store.py`, `tests/integration/imports/test_intake.py`, `test_downloads.py`, `test_intake_recovery.py`, `test_intake_concurrency.py`, `test_object_store_capabilities.py`, `test_object_store_failures.py`, `tests/integration/imports/test_storage_maintenance.py`, `tests/integration/db/test_downgrade_to_0016.py`, `tests/acceptance/test_a16_extractor_offline.py`.
- Changed: `src/config.py`, `src/api/app.py`, `src/api/errors.py`, `src/api/openapi.py`, `src/cli/main.py`, `src/common/errors.py`, `deploy/docker/compose.yaml`, `.env.example`, `.github/workflows/ci.yml` (the image's start check needs the store's settings), `pyproject.toml` and `uv.lock` (`boto3`; `boto3-stubs-lite` in `dev`; `python-multipart` moves from `dev` to runtime, because an application route now parses a form), `tests/conftest.py`, `tests/unit/test_architecture.py`, `tests/unit/test_config.py`, `tests/integration/db/test_role_privileges.py`, `tests/integration/api/test_openapi.py`, `tests/acceptance/test_a11_closed_account_access.py`, `test_a12_api_worker_isolation.py`, `docs/operations.md#pinned-tool-versions`.

**Implementation requirements.**
- Follow the [intake sequence](import-pipeline.md#intake-and-object-storage) exactly: spool and hash, upsert `pending`, put, then `stored` with the job. Enforce `PORTLED_MAX_UPLOAD_BYTES` while streaming, and delete the temporary file in every case.
- Keys are built from `owner_id` and `file_id` only. The client's filename is never part of a key.
- `stored_files.updated_at` is set with `clock_timestamp()` on every touch. The sweep deletes a row only under a condition on it, and an object only after its row.
- Downloads load the import under RLS before any storage call, stream the object, and answer `409 original_unavailable` for a `missing` or `corrupt` file. A store outage gives `503 object_store_unavailable`, and readiness still checks only the database.
- Only `imports/object_store.py` imports `boto3` or `botocore`. Extend the architecture test.
- The storage commands run as `portled_migrator`. They list owners through the auth service, which alone calls `auth_list_users`, and work in each owner's context.
- Pin the store's image and the S3 library, and record them in [pinned tool versions](operations.md#pinned-tool-versions). Before building on the store, prove it signs and honours presigned `GET`s with path-style addressing and expiry.

**Tests to write first.**
- Integration, `test_intake.py`: `202` with `Location`, a `queued` job, the same bytes downloaded back; `413 file_too_large` before the whole body is read; `422 empty_file`; a foreign `account_id` gets `404`; an `owner_id` form field gets `422`.
- Integration, `test_downloads.py`: `401` without a token; Boris gets `404`; the headers of [file privacy](security.md#file-privacy); `application/octet-stream` before extraction; a deleted object gives `409 original_unavailable` and a `missing` file.
- Integration, `test_intake_recovery.py`: a failed put gives `503` and leaves a `pending` row, and a retry of the same bytes heals it; a failure after the put leaves `pending` with its object, and a retry gives `stored` and a job; a lost commit replays with the same `Idempotency-Key` and makes no second job; the same key with another file gets `409 idempotency_key_reused`.
- Integration, `test_intake_concurrency.py`: two uploads of the same bytes by one owner, at once, 20 times: one row, one object, two jobs.
- Integration, `test_storage_maintenance.py`: the sweep removes a `pending` row and its object, and an object with no row, and keeps a row that an upload touched meanwhile; `verify` marks `missing` and `corrupt` files and restores a returned one.
- Integration, `test_object_store_capabilities.py`: the pinned store honours a presigned `GET`, refuses it after expiry, and refuses it for another key.
- Unit: the architecture rule for `boto3`; `ObjectStoreSettings` hides its secret.

**Acceptance criteria.**
- A11: the original of a closed account's statement is downloaded by its owner, gets `401` without credentials and `404` for Boris.
- A12: Alice and Boris upload identical bytes and get independent files, objects and imports.
- A16, first part: with no extractor, readiness is `200`, uploads get `202` and stay `queued`, and originals download.

**Done when.**
- The tests above pass.
- `docker compose up --build -d` brings `objectstore` up healthy and `objectstore-init` completed, and an upload and download with `curl` return the same bytes.
- The versions looked up are recorded.

**Verification.**
```bash
uv run --locked pytest tests/integration/imports tests/acceptance/test_a11_closed_account_access.py tests/acceptance/test_a12_api_worker_isolation.py tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
docker compose up --build -d && docker compose ps
curl -sS -H @"$TOKENS/auth-header" -F file=@statement.csv http://127.0.0.1:8000/api/v1/imports
curl -sS -H @"$TOKENS/auth-header" -o roundtrip.csv http://127.0.0.1:8000/api/v1/imports/<id>/file && cmp statement.csv roundtrip.csv
docker compose run --rm migrate portfolio-ledger storage verify
hadolint deploy/docker/Dockerfile && actionlint
```

**Dependencies on portled-doc-extractor.** None.

### 3.3 Service authentication and atomic job claiming

**Goal.** The extraction service signs in as itself, reaches only `/internal/v1`, and claims each queued job exactly once, with a lease, a presigned URL and the owner's consent checked.

**Prerequisites.** Step 3.2. [ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md), [ADR-0022](decisions/0022-service-authentication-for-internal-endpoints.md), and contract 1.0. Open decision #3 (consent).

**Scope.**
- In: the realm's `portled-doc-extractor` client, `portled-extractor` role and service account; `ExtractorAccessSettings`; `service_caller_dependency` and `ServiceCaller`; the check that the client lists don't overlap; `PORTLED_LOCAL_HOST_ALIASES`; the internal router with `Portled-Contract-Version`; the tables `job_leases` and `import_attempts`, and the queue columns of `import_jobs`; `claim_extraction_job` for jobs without a lease; `POST /internal/v1/jobs/claim` with consent, a new attempt, an empty checkpoint, `limits` and a presigned URL; the job log events and their redaction; the controlled extractor's claim and download; the first contract tests.
- Out: taking over expired leases, heartbeats, URL renewal, context, failures and releases (3.4); chunks and completion (3.5).

**Files.**
- New: `src/imports/jobs.py`, `imports/internal_routes.py`, `imports/internal_schemas.py`, revision `0018_job_leases_and_attempts.py`, `tests/support/controlled_extractor.py`, `tests/contract/test_document_extraction_contract.py`, `tests/integration/auth/test_service_caller.py`, `tests/integration/imports/test_claim.py`, `test_claim_concurrency.py`, `test_cloud_consent.py`.
- Changed: `deploy/keycloak/import/portled-realm.json`, `deploy/docker/compose.yaml` (the `portled-api` and `portled-keycloak` aliases, `PORTLED_LOCAL_HOST_ALIASES`), `src/config.py`, `src/auth/dependencies.py`, `src/auth/identity.py`, `src/api/local_mode.py`, `src/api/app.py`, `src/imports/object_store.py` (`presign_get`), `src/logging.py`, `src/common/errors.py`, `pyproject.toml` (`PyYAML` and `jsonschema` in `dev`), `tests/conftest.py` (`identity_provider.service_token`), `tests/unit/test_architecture.py`, `tests/unit/test_logging_redaction.py`, `tests/integration/api/test_local_mode.py`, `tests/smoke/test_oidc_end_to_end.py`, `tests/acceptance/test_a13_access_lifecycle.py`, `test_a14_postgres_isolation.py`.

**Implementation requirements.**
- The realm import holds no secret. Keycloak generates the client's. The import's one user entry is the client's service account, with `portled-extractor`. Keep the mappers on the client, as on the others ([operations.md](operations.md#the-extractors-client)).
- `service_caller_dependency` reuses `AccessTokenValidator` and the signing keys, then checks the client, then the role, and never finds or provisions a user. Every `/internal/v1` route depends on it, and no other route does. `ApiSettings` refuses a client in both lists.
- `claim_extraction_job` is a SECURITY DEFINER function owned by `portled_job_dispatch`, executable only by `portled_api`, hardened as [data-model.md](data-model.md#security-definer-functions) requires, with policies that name only its owner role. Only `imports/jobs.py` calls it. Extend `test_definer_functions.py` and the architecture test.
- The claim follows [import-pipeline.md](import-pipeline.md#jobs-leases-and-retries): the function in its own transaction, then the owner transaction with the owner from the job row. The token is 32 random bytes from `secrets`, returned once and stored as its SHA-256.
- Consent: an `external` extractor never gets a job whose owner hasn't allowed cloud processing. That job fails with `cloud_processing_disabled`, no URL is made, and the claim tries the next job, at most 10 times.
- The URL expires at the earlier of `PORTLED_OBJECT_STORE__PRESIGN_SECONDS` and the lease's expiry. It is never stored or logged. Redact `Lease-Token`, `lease_token` and `url`.
- `Portled-Contract-Version` is required on every internal request. A newer minor version gets `400 unsupported_contract_version`. Responses carry the API's version.
- Internal request models derive from `RequestModel`. The internal routes stay out of `/openapi.json`.

**Tests to write first.**
- Integration, `test_service_caller.py`: the extractor's token gets in; a person's token, a token without the role and a token of another client get `403 access_denied`, with their log reasons; no token and a bad token get `401`; the extractor's token gets `403` at `/api/v1` and provisions no user; settings with overlapping lists stop the app.
- Integration, `test_claim.py`: `204` on an empty queue; a claim returns the contract's response for a `queued` job and moves it to `reading`; the URL fetches the original and expires with the lease; a second claim gets `204` while the lease is live; a newer contract version gets `400`; an `owner_id` in the body gets `422`.
- Integration, `test_claim_concurrency.py`: 10 concurrent claims for 5 jobs, 20 times: each job leased exactly once, five `204`s.
- Integration, `test_cloud_consent.py`: an `external` claim fails a job without consent and returns the next job; a `local` claim gets it; consent given after upload but before the claim is honoured.
- Integration, `test_local_mode.py`: an alias host is accepted; an alias with a dot is refused at start.
- Contract, `test_document_extraction_contract.py`: the internal routes equal the YAML's paths; the YAML's claim examples validate against the API's models; the claim responses validate against the YAML.
- Unit: redaction of the new names; the architecture rule for the job functions.

**Acceptance criteria.**
- A13: the service token at a user endpoint, Alice's token at an internal endpoint and invalid service credentials.
- A14: claims of Alice's and Boris's jobs in turn on one pooled connection under `portled_api`, without leaking context.

**Done when.**
- The tests above pass.
- On the Compose stack, `tests/smoke/test_oidc_end_to_end.py` gets a client-credentials token for `portled-doc-extractor`, claims through `http://portled-api:8000` from a container on `portled-link`, and gets `403` at `/api/v1/auth/me`.

**Verification.**
```bash
uv run --locked pytest tests/integration/auth tests/integration/imports tests/contract tests/acceptance/test_a13_access_lifecycle.py tests/acceptance/test_a14_postgres_isolation.py
uv run --locked pytest -n auto
docker compose -p portled-smoke up --build -d --wait   # then the smoke tests, as in testing.md
```

**Dependencies on portled-doc-extractor.** The extractor snapshots contract 1.0. From this step its protocol client (E1) can claim against this API.

### 3.4 Job leases, heartbeats, retries and recovery

**Goal.** A valid lease is the only way to act on a job: heartbeats renew it, an expired one is taken over, a stale holder is refused, failures are classified and retried within bounds, and nothing is counted while no extractor runs.

**Prerequisites.** Step 3.3.

**Scope.**
- In: `job_lease_for_token`; the lease check every job-scoped request uses; `heartbeat`, `download-url`, `context`, `fail` and `release`; the claim's takeover of expired leases, with a failure counted for a lease without progress; the retry policy and backoff; checking the object after `original_not_found` or `original_checksum_mismatch`; consent at heartbeat and renewal; `public_stage`; the stored end responses of leases; `JobSettings`.
- Out: chunks and completion (3.5).

**Files.**
- New: revision `0019_lease_lookup_and_takeover.py`, `src/imports/core/__init__.py`, `imports/core/stages.py`, `imports/core/retries.py`, `tests/unit/imports/test_stages.py`, `test_retries.py`, `tests/integration/imports/test_leases.py`, `test_failures.py`, `test_download_urls.py`, `test_job_context.py`.
- Changed: `src/imports/jobs.py`, `imports/internal_routes.py`, `imports/internal_schemas.py`, `imports/service.py`, `imports/routes.py` (`GET /imports/{id}` shows the public stage), `src/config.py`, `src/common/errors.py`, `tests/support/controlled_extractor.py`, `tests/contract/test_document_extraction_contract.py`, `tests/integration/imports/test_cloud_consent.py`, `tests/integration/db/test_definer_functions.py`, `tests/acceptance/test_a16_extractor_offline.py`.

**Implementation requirements.**
- A request is accepted only if its token's lease is the job's current one, not ended, and not expired by the API's `Clock`. Otherwise `409 lease_lost` with `lease_status`. Lock the job row in the owner's context before any write.
- Each heartbeat, renewal and saved chunk extends the lease. The phase never goes backwards.
- The claim's function ends an expired lease, counts it with `lease_expired` if it made no progress, fails the job at `PORTLED_JOBS__MAX_TECHNICAL_FAILURES`, and otherwise leases it again. The job keeps its open attempt.
- The classification of each `FailureReason` and the backoff are pure functions in `imports/core/retries.py`. Permanent: fail. Technical: requeue at the backoff. Original problems: check the object with `head`, and for a mismatch with a hash of the API's own download, then fail with `original_unavailable` or count a technical failure.
- `complete`, `fail` and `release` each end the lease once, and store their request digest and response. The same request again gets the stored response with `Idempotent-Replayed: true`.
- Consent is checked at heartbeat and renewal. A withdrawal fails the job, ends the lease, and answers `409 cloud_processing_disabled`.
- `context` returns only the owner's catalog, read under RLS, and no balances or operations.
- `GET /imports/{id}` shows `public_stage`: `queued` for a job whose lease is gone.
- Log every job event of [import-pipeline.md](import-pipeline.md#jobs-leases-and-retries), with `duration_ms` on claims.

**Tests to write first.**
- Unit, `test_retries.py`: every reason's class; the backoff doubles from the base and stops at the maximum. `test_stages.py`: `public_stage` for each stage, with and without a live lease.
- Integration, `test_leases.py`: a heartbeat extends the lease; after expiry every request gets `409 lease_lost` (`expired`); after a takeover, the first token gets `superseded`; a release makes the job claimable at once and counts nothing; an expired lease without progress counts one failure, and one with a saved chunk counts none (with chunks from step 3.5, a direct insert here); a lost claim response leads to one failure after expiry.
- Integration, `test_failures.py`: permanent, technical and exhausted outcomes with their stages, `next_claim_at` and `failure_reason`; `original_not_found` with the object present counts a technical failure, and with it missing gives `original_unavailable` and a `missing` file; a repeated `fail` or `release` replays, and a different one gets `409`.
- Integration, `test_download_urls.py`: renewal only with a live lease; a renewed URL never outlives the lease; it reads only its object; no URL or token in the captured logs.
- Integration, `test_job_context.py`: Alice's job's context holds her catalog only.
- Integration, `test_cloud_consent.py`: a withdrawal during a lease fails the job at the next heartbeat or renewal.

**Acceptance criteria.**
- A16: with the clock 180 days on and no extractor, the jobs are still `queued` with `technical_failures = 0`, a claim succeeds, and its URL works.
- A10, preparation: a takeover after a stop, with the stale holder refused.

**Done when.** The tests above pass, and the contract tests cover every endpoint of this step.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/contract tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None. From this step the extractor's protocol client (E1) can run its whole loop except results against this API.

### 3.5 Extraction results, chunks and checkpoint persistence

**Goal.** Results arrive chunk by chunk, each saved chunk is durable progress, an interrupted attempt resumes from its last saved chunk, and a completed attempt becomes draft items and evidence exactly once.

**Prerequisites.** Step 3.4.

**Scope.**
- In: `PUT /jobs/{id}/chunks/{n}` and `POST /jobs/{id}/complete`; the tables `import_chunks`, `document_fragments`, `import_account_refs`, `draft_items` and `evidence_refs`, and the attempt's versions, `checkpoint_key`, coverage and usage; the checkpoint in the claim; resuming or superseding an attempt; the merge; `detected_format`, and the download's content type; `progress.chunks_saved`; payload limits; recorded results for a synthetic CSV.
- Out: checks (3.6) and matching (3.7). A completed attempt stops at `checking`.

**Files.**
- New: revision `0020_chunks_fragments_and_drafts.py`, `src/common/fingerprints.py` (the canonical digest, moved from `ledger/idempotency.py` so the pure core can use it), `src/imports/core/results.py` (the contract's result models, pydantic, and the merge), `imports/core/checkpoints.py` (`checkpoint_key`), `imports/results.py` (the queries that save and merge), `tests/fixtures/statements/csv_bank_a.csv`, `tests/fixtures/extraction_results/csv_bank_a/`, `tests/unit/imports/test_results.py`, `test_checkpoints.py`, `tests/integration/imports/test_chunks.py`, `test_complete.py`, `test_resume.py`, `tests/integration/db/test_downgrade_to_0019.py`.
- Changed: `src/imports/jobs.py`, `imports/internal_routes.py`, `imports/internal_schemas.py`, `imports/routes.py`, `imports/service.py`, `imports/repository.py`, `tests/support/controlled_extractor.py`, `tests/contract/test_document_extraction_contract.py`, `tests/acceptance/test_a10_corrections_recovery.py`, `test_a16_extractor_offline.py`.

**Implementation requirements.**
- Follow [Extraction results and checkpoints](import-pipeline.md#extraction-results-and-checkpoints): chunks in order, the same digest replayed, another digest refused, fragment refs unique per attempt, every cited ref known.
- The digest is the SHA-256 of the canonical JSON of the request body. `checkpoint_key` is the SHA-256 of the attempt's versions.
- The merge runs only in `complete`, in one transaction, under `UNIQUE (owner_id, attempt_id, seq)` and `UNIQUE (owner_id, draft_item_id, fragment_id)`. A suggested account that isn't the owner's is dropped.
- Enforce `limits`: `413 payload_too_large` over a byte limit, `422` over a count or length.
- Write the CSV fixture's recorded results by hand, from the synthetic CSV, until the extractor produces them ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)).

**Tests to write first.**
- Unit, `test_results.py`: item numbering, unique refs, unknown refs, the CSV recordings against the models. `test_checkpoints.py`: the digest ignores key order and whitespace; `checkpoint_key` changes with any version.
- Integration, `test_chunks.py`: `201` then `200` with `Idempotent-Replayed`; `409 chunk_conflict`; `409 chunk_out_of_order` with `next_chunk_no`; `422 unknown_fragment_ref`; `413`; a stale lease gets `409` and writes nothing; a saved chunk resets `technical_failures`.
- Integration, `test_complete.py`: the merge's items and evidence; `409 chunks_missing`; a repeated completion after a lost response replays and adds no row; a different completion gets `409`; the download's content type follows `detected_format`.
- Integration, `test_resume.py`: a stop after chunk 1, a takeover, and the claim's checkpoint (`next_chunk_no = 2`, the `carry_out`); the evidence equals an uninterrupted run's; an extractor with another version gets a new attempt, and the old one is `superseded`.

**Acceptance criteria.**
- A10: the extraction part. An extractor stopped after a saved chunk is taken over, and the job resumes without duplicate evidence.
- A16: two instances, a stop and a takeover, a repeated chunk and a repeated completion, up to `checking`.

**Done when.**
- The tests above pass.
- The synthetic CSV reaches `checking` through the controlled extractor.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/contract tests/acceptance/test_a10_corrections_recovery.py tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None. From this step the extractor's agent and chunking (E4) can run end to end against this API.

### 3.6 Financial validation and reconciliation

> **Superseded in part.** [ADR-0024](decisions/0024-extractor-owned-source-checks.md) and [step 3.6.2](#362-extractor-owned-source-checks) remove this step's checks of the document's text. Its reconciliation, issues and `review` stage stay. What follows describes the step as it was built.

**Goal.** The API decides, from the stored excerpts and fragments, whether each extracted value is supported, reconciles each section, and moves a completed attempt to `review` with every issue attached.

**Prerequisites.** Step 3.5.

**Scope.**
- In: `imports/core/checks.py`, `conventions.py` and `reconciliation.py`; the issues the extractor reports, kept as reported; `account_unmapped`; the checks inside `complete`, which now ends in `review`.
- Out: the bounded model retry and the OCR confirmation, which need the model or the image: they are the extractor's ([extractor-requirements.md](extractor-requirements.md#source-validation)). Matching (3.7).

**Files.** New: revision `0021_draft_item_issues.py` (`draft_items.issues`), `src/imports/core/checks.py`, `imports/core/conventions.py`, `imports/core/reconciliation.py`, `tests/unit/imports/test_checks.py`, `test_conventions.py`, `test_reconciliation.py`, `tests/integration/db/test_downgrade_to_0020.py`. Changed: `src/imports/results.py`, `imports/jobs.py`, `imports/repository.py`, `imports/tables.py`, `imports/core/results.py`, `tests/integration/imports/test_complete.py`, `tests/acceptance/test_a16_extractor_offline.py`, the CSV fixture and its recordings (an ambiguous currency, a section with opening and closing balances), and the tests that count its items.

**Implementation requirements.**
- The checks are pure functions over the stored items, excerpts and fragments, with the cell values the fragments carry. They never trust the extractor's verdicts.
- Parse amounts and dates with the document's own conventions from the carry context and the summary. Never guess silently: an ambiguity becomes an issue.
- Reconcile opening + movements = closing per section, account and currency, from the `balance_snapshot` items with a `balance_role`, or report `reconciliation_insufficient_data`.
- Store the extractor's issues with `source: extractor`, and the API's with `source: api`.

**Tests to write first.**
- Unit: every API issue code in [Validation checks](import-pipeline.md#validation-checks) has a test that raises it and one that doesn't. The extractor's codes are kept as they came.
- Integration, `test_complete.py`: a completion ends in `review`, with the issues on their items.

**Acceptance criteria.** A16 in full: every job reaches `review`.

**Done when.** The tests above pass, and the synthetic CSV reaches `review` with its issues.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None. The extractor's preliminary checks (E5) are independent of these.

### 3.6.1 Financial validation hardening

> **Superseded in part.** [ADR-0024](decisions/0024-extractor-owned-source-checks.md) and [step 3.6.2](#362-extractor-owned-source-checks) remove this step's checks of the document's text, which are now the extractor's. Its rules for items without a section and for successive balances stay. What follows describes the step as it was built.

**Goal.** No financial value that its evidence leaves unsupported, ambiguous or contradicted passes the checks of step 3.6 or counts in their reconciliation. This closes the ten gaps the final review of step 3.6 found.

**Prerequisites.** Step 3.6. The prompt is [3.6.1 in build-prompts.md](build-prompts.md#361-financial-validation-hardening), with each reproduction.

**Scope.**
- In: the readings, checks and reconciliation of step 3.6, and what `imports/results.py` feeds them, for percentages read as money, ambiguous signs and grouped suffixes, columns of conflicting meanings, currencies an excerpt or a cell contradicts, fee clauses an excerpt clips, items without a section, successive balances of one ledger, signed contract terms, supplied currency cells, and the net-income exception.
- Out: new issue codes, changes to the contract or the schema, and matching (3.7).

**Files.** Changed: `src/imports/core/conventions.py`, `imports/core/checks.py`, `imports/core/reconciliation.py`, `imports/results.py` if what it feeds them changes, `tests/unit/imports/test_conventions.py`, `test_checks.py`, `test_reconciliation.py`, `tests/integration/imports/test_complete.py`, and [Validation checks](import-pipeline.md#validation-checks).

**Implementation requirements.**
- A number that `%` follows is a rate, never money: no amount check, fee or count reads it.
- A sign or a grouping the convention can't read one way only, such as an en dash or two spaces inside a number, leaves the value unread: never positive, never counted.
- A column whose chunk declares it more than one meaning gives no direction, whatever the `negative_style`: the operation gets `sign_mismatch` and isn't counted.
- A currency that the amount's own cell or currency column contradicts is `currency_ambiguous` and never counts, whatever another excerpt shows. A fee's currency is the fee's, not the amount's.
- A fee clause stands as its fragment writes it: an excerpt that stops before its currency still states the fee.
- An item without a section, or in one no merged section names, could belong to any compatible ledger: those ledgers have insufficient data unless the item's membership is unambiguous.
- Two balances of one role, ledger and date that differ are a conflict, never silently replaced. Successive periods stay reconcilable.
- A term's rate and each payment's amount are signed as the evidence shows them, and must stand in the payment's own evidence, never in a label such as `Term deposit 41`.
- A spreadsheet cell supplied for a currency must store it: an empty or unknown stored value supports nothing. A cell the row leaves out stays out.
- Income counts as its net only when the excerpts citing its components show the gross, the withholdings and the fees. Otherwise its ledger has insufficient data.

**Tests to write first.** For each reproduction in the prompt, a regression test that fails before the fix, and a test of the valid layout beside it. The tests of step 3.6 keep passing, unchanged in what they assert.

**Acceptance criteria.** A16 still passes: every job reaches `review`, and the synthetic CSV keeps its issues.

**Done when.**
- Each regression test passes, and so do the tests of step 3.6.
- [Validation checks](import-pipeline.md#validation-checks) states each rule above.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None.

### 3.6.2 Extractor-owned source checks

**Goal.** The API validates only the contract's structured data and the accounting arithmetic. It stores document text and shows it to the owner, but never interprets it. Everything that needs knowledge of the document belongs to portled-doc-extractor ([ADR-0024](decisions/0024-extractor-owned-source-checks.md)).

This step replaces an earlier 3.6.2, "Financial evidence and reconciliation edge cases", which would have added more text parsing to the API. Its six open findings are now [required cases of the extractor](extractor-requirements.md#required-cases).

**Prerequisites.** Step 3.6.1. [ADR-0024](decisions/0024-extractor-owned-source-checks.md), and spec v1.5. The prompt is [3.6.2 in build-prompts.md](build-prompts.md#362-extractor-owned-source-checks).

**Scope.**
- In: the new issue `invalid_value`; `currency_ambiguous`, `sign_mismatch` and `evidence_missing` from structured data; reconciliation from structured data; removing the five issue codes that came from reading text, which [ADR-0024](decisions/0024-extractor-owned-source-checks.md) lists, with all the code behind them; contract 1.1, which changes prose only; the extractor's source validation as requirements.
- Out: the extractor's own code, matching (3.7), any contract field or schema change, a migration, and a new dependency.

**Files.** New: `src/imports/core/currencies.py`, `tests/unit/imports/test_currencies.py`, `docs/decisions/0024-extractor-owned-source-checks.md`. Changed: `src/imports/core/checks.py`, `imports/core/reconciliation.py`, `imports/core/results.py`, `imports/results.py`, `imports/jobs.py`, `imports/internal_routes.py`, `docs/contracts/document-extraction-v1.yaml`, `tests/support/controlled_extractor.py`, and the tests of these. Removed: `src/imports/core/conventions.py`, `tests/unit/imports/test_conventions.py`.

**Implementation requirements.**
- Follow [Validation checks](import-pipeline.md#validation-checks). An excerpt is only looked up in its cited fragments, as a plain substring.
- Reconciliation counts the structured values. It never infers a direction, and it loads no fragments.
- The API still stores `carry_out`, cells and fragments, and returns the carry context to a resuming extractor.
- A request with contract version 1.0 is still accepted.

**Tests to write first.**
- Unit, `test_checks.py`: each API issue code has a case that raises it and one that doesn't, with each reason of `invalid_value` and an excerpt that no cited fragment holds. The same item with an English, a Russian and a Georgian excerpt gets the same issues, for interest and for an operation with a fee.
- Unit, `test_reconciliation.py`: an operation without a direction is uncounted with `sign`; net income counts once; income whose components don't add up is uncounted; a discrepancy is still found.
- Integration, `test_complete.py`: an amount of a million digits gets `invalid_value` with `scale_exceeded`, and still reaches `review`.
- Contract: the API sends version 1.1.

**Acceptance criteria.** A16 passes with its expected issues unchanged.

**Done when.**
- The tests above pass.
- Nothing in `src/imports` reads words, number or date formats, column meanings or cell values from document text. The contract's models only validate and store them.
- No removed code or name is left in `src`, `tests` or the current docs. Accepted ADRs, and the descriptions and prompts of steps 3.6 and 3.6.1, may keep them.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/contract tests/integration/imports tests/acceptance/test_a16_extractor_offline.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None to build this step. From here the extractor alone verifies values against the source (E5), so real documents need E5 before the owner can rely on their drafts.

### 3.7 Ledger matching

**Goal.** Duplicates and the matching side of a transfer are found within the owner's records only.

**Prerequisites.** Step 3.6.2.

**Scope.**
- In: `imports/core/joining.py` joins the two legs of a transfer or an exchange, and `matching.py` scores the matches and gives each draft item its candidates and at most one proposal. `facts.py` holds what both read of an item. Its repository queries run under the owner's RLS context. The ledger rules, in order: an exact re-upload, an external ID, the receipt of a pending transfer, and the same amount and date (as candidates only, never linked automatically). Matching runs inside `complete`. Revision 0022 adds `draft_items.candidates` and `proposed_decision`, and `evidence_links` with the targets matching reads.
- Out: re-running matching after review changes and the owner's choice of a join (3.8). Writing `evidence_links` and `operation_sources` (3.9).

**Files.** New: `src/imports/core/facts.py`, `imports/core/joining.py`, `imports/core/matching.py`, `src/ledger/core/records.py`, `src/migrations/versions/0022_matching.py`, `tests/unit/imports/test_matching.py`, `tests/acceptance/test_a08_duplicates.py`, `tests/integration/imports/test_matching_queries.py`, `tests/support/drafts.py`, recordings for the A08 fixtures. Changed: `src/imports/results.py`, `imports/tables.py`, `imports/core/checks.py`, `imports/core/reconciliation.py`, `src/ledger/repository.py`, `src/catalog/repository.py`, `tests/acceptance/test_a12_api_worker_isolation.py`.

**Implementation requirements.** The rules of [Ledger matching](import-pipeline.md#ledger-matching), in their order. Scoring is pure, and runs in a worker thread. The candidate queries run under the owner's context only, in batches: an attempt holds up to 500,000 items.

**Joining the two legs.** The two legs stay two draft items, joined through their proposals and only where the document proves it ([Joining two legs](import-pipeline.md#joining-two-legs)). Later steps treat a pair as one unit:
- **3.8:** the owner decides both at once, and chooses between possible joins with `create` and `with_item_id`.
- **3.9:** one operation, with both legs' evidence. A fee taken on the way, once confirmed, is posted as the received quantity and a fee at the sender.
- **3.10:** a pair's decision is kept only if both legs are unchanged, otherwise both are cleared.

**Tests to write first.** Unit: each rule, and two genuine same-day entries kept apart. Acceptance: the candidate lists of A08 before commit; in A12, Boris's import never offers Alice's records.

**Acceptance criteria.** A08's candidates; A12's matching case.

**Done when.**
- The candidate lists for A08 are correct before commit.
- In A12, Boris's import never offers Alice's records as candidates.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports/test_matching.py tests/acceptance/test_a08_duplicates.py tests/acceptance/test_a12_api_worker_isolation.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None.

### 3.8 Review API

**Goal.** The owner reviews and decides on draft items.

**Prerequisites.** Step 3.7.

**Scope.**
- In: `GET /imports/{id}/items` filters by `kind` and status and uses a cursor. `PATCH /imports/{id}/items/{item_id}` accepts field edits, an account mapping, which applies to every item with the same `account_ref`, and `create`, `link` with a target, or `skip` with a reason. `create` takes an optional `with_item_id` that joins two legs, so the owner can choose between possible joins ([Joining two legs](import-pipeline.md#joining-two-legs)). Editing a `cash_in` that may be a transfer's receipt to `transfer` lets matching join or offer the two ([A receipt called `cash_in`](import-pipeline.md#a-receipt-the-document-calls-cash_in)). Each change bumps the revision and re-runs the affected checks and matching.
- Out: commit (3.9).

**Files.** New: `src/imports/review.py`, `imports/drafts.py`, `imports/core/review.py`, `src/migrations/versions/0023_review.py`, `tests/integration/imports/test_review.py`, `tests/unit/imports/test_review_rules.py`. Changed: `src/imports/results.py`, `imports/routes.py`, `imports/schemas.py`, `imports/repository.py`, `imports/tables.py`, `imports/core/checks.py`, `imports/core/facts.py`, `imports/core/joining.py`, `imports/core/matching.py`.

**Implementation requirements.** [Review](import-pipeline.md#review). Every `PATCH` takes `expected_revision`, and a stale one gets `409 stale_revision`. A review action outside `review` gets `409 import_not_in_review`.

**Tests to write first.** Integration, `test_review.py`: an ambiguous currency resolved with `PATCH`; the revision goes up by one; a stale revision gets `409`; a mapping updates every item of the ref and lists them; Boris gets `404` on Alice's item.

**Acceptance criteria.** A07's reviewable ambiguous field, through the API.

**Done when.** `tests/integration/imports/test_review.py` passes:
- An ambiguous currency is resolved with `PATCH`.
- The import revision goes up by one.
- A `PATCH` with a stale `expected_revision` gets `409`.

**Verification.**
```bash
uv run --locked pytest tests/integration/imports/test_review.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None.

### 3.9 Atomic import commit

**Goal.** An approved batch is posted all at once or not at all, and only once.

**Prerequisites.** Step 3.8.

**Scope.**
- In: `POST /imports/{id}/commit` with `expected_revision` and an `Idempotency-Key`. Items without a decision return `409 unresolved_items`. Everything happens in one transaction: operations through `posting_handler`; snapshots and terms; evidence links and `operation_sources`; `source_kind` and `import_job_id` on `operation_revisions` and `balance_snapshots`, `source_kind` on `deposit_terms`, and `source`, the import's ID or `manual`, on `deposit_expected_payments`, so each records where it came from; the import set to `committed` with its `commit_result`. A second commit gets `409 import_already_committed`, even with a new key. `GET /operations/{id}` returns each piece of evidence with its locator and excerpt.
- Out: re-extraction (3.10).

**Files.**
- New: `src/imports/commit.py`, `src/imports/core/commit.py`, `src/imports/core/commit_order.py`, `src/migrations/versions/0024_import_commit.py`.
- Changed in `src/imports/`: `core/checks.py`, `core/facts.py`, `drafts.py`, `repository.py`, `results.py`, `review.py`, `routes.py`, `schemas.py`, `tables.py`.
- Changed in `src/ledger/`: `core/commands.py`, `core/invariants.py`, `idempotency.py`, `locking.py`, `posting_handler.py`, `repository.py`, `routes.py`, `schemas.py`, `service.py`, `tables.py`.
- Changed elsewhere in `src/`: `api/app.py`, `api/errors.py`, `api/openapi.py`, `catalog/repository.py`, `catalog/service.py`, `catalog/tables.py`, `common/errors.py`.
- New tests: `tests/unit/imports/test_commit_rules.py`; in `tests/integration/`, `db/test_downgrade_to_0023.py`, `db/test_upgrade_to_0024.py`, `imports/test_commit.py`, `imports/test_commit_concurrency.py`, `imports/test_matching_consistency.py` and `imports/test_matching_plans.py`; the fixtures `tests/fixtures/extraction_results/a08_sending/` and `tests/fixtures/statements/a08_sending.csv`.
- Changed tests: in `tests/acceptance/`, `test_a08_duplicates.py`, `test_a09_concurrency_rollback.py` and `test_a12_api_worker_isolation.py`; in `tests/integration/`, `api/test_openapi.py`, `imports/test_intake.py`, `ledger/test_balance_snapshots.py`, `ledger/test_operations.py` and `ledger/test_posting_handler.py`; `tests/unit/ledger/test_invariants.py`; `tests/support/drafts.py`.
- Docs: `accounting.md`, `api.md`, `architecture.md`, `build-prompts.md`, `data-model.md`, `development-plan.md`, `import-pipeline.md`, `testing.md`.

**Implementation requirements.** [Commit](import-pipeline.md#commit) and [the shared posting path](architecture.md#the-shared-posting-path). Lock the union of everything the commit touches up front, in the global lock order. There is no second posting path. The [matching](import-pipeline.md#ledger-matching) queries can be very slow right after a bulk commit, until PostgreSQL has fresh statistics, so this step must consider it.

**Tests to write first.** Acceptance: A08 in full; A09's commit part, where a failure injected at the N-th posting leaves no movements, evidence links or idempotency rows, and the import stays in `review`; A12's import parts.

**Acceptance criteria.** A08; A09's commit part; A12's import parts; the definition-of-done path from an operation to its supporting fragment.

**Done when.**
- `test_a08_duplicates.py` passes.
- The commit part of `test_a09_concurrency_rollback.py` passes.
- From an operation you can open its supporting fragment ([definition of done](../portfolio-ledger-spec-en.md#8-acceptance-criteria)).

**Verification.**
```bash
uv run --locked pytest tests/acceptance/test_a08_duplicates.py tests/acceptance/test_a09_concurrency_rollback.py tests/acceptance/test_a12_api_worker_isolation.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None.

### 3.9.1 Whole-batch lots and commit follow-ups

**Goal.** The lots of an import's draws depend on what its whole batch says, whether an opening is adopted by the import or was recorded before it. This closes the five findings the reviews of step 3.9 left open.

**Prerequisites.** Step 3.9. The prompt is [3.9.1 in build-prompts.md](build-prompts.md#391-whole-batch-lots-and-commit-follow-ups), with each reproduction. Do it before step 3.11, whose import variant of A05 builds on it.

**Scope.**
- In: one verdict for each opening that will anchor a holding the batch touches, adopted or recorded, worked out from all the legs before anything is posted; `422 unknown_asset` for income that names an asset the owner doesn't have; no fiat asset for a currency that only values moved units; a name of its own for the ledger's evidence schema in OpenAPI; the documentation and style points of the review.
- Out: manual entry, which checks each posting as it is written; the lots of units sent there and back in one day ([Posting order](import-pipeline.md#posting-order)); a migration, a new dependency, and any contract change; re-extraction (3.10).

**Files.** Changed: `src/ledger/posting_handler.py`, `src/ledger/schemas.py`, `src/ledger/service.py`, `src/imports/commit.py`, `src/imports/core/commit.py`, `src/imports/core/facts.py`, `tests/integration/imports/test_commit.py`, `tests/unit/imports/test_commit_rules.py`, `tests/integration/api/test_openapi.py`, `docs/import-pipeline.md`, `docs/accounting.md`, `docs/testing.md`, and the **Files** list of step 3.9 in this plan.

**Implementation requirements.**
- **The verdict.** Before it posts anything, the commit works out which opening will anchor each touched holding after the batch: the one it adopts, or else the one recorded. The recorded legs, less those the batch replaces, and the batch's own legs, up to that opening's day, either add up to it or don't.
- **Its use.** With `deferred`, `_attribute` takes that verdict instead of `_unknown_through`. Adding it to the current check is not enough: an opening that the whole batch explains must not make a draw uncertain because half of the batch isn't in yet.
- **When the legs explain the opening**, a draw up to its day keeps its single candidate. When they don't, the draw takes only the lots it names, as [attribution](accounting.md#lots-and-cost-lineage) says.
- **Manual entry stays as it is.** Without `deferred`, each posting is judged from the legs recorded so far.
- **Income.** An `asset_hint` that is no identifier of exactly one of the owner's assets gets `422 unknown_asset` at `items.<item_id>.asset_hint`. The owner registers the asset, or clears the field.
- **Fiat assets.** The commit creates one only for a currency that an item posts cash in.
- **OpenAPI.** Each published schema has the short name of its model, so `imports` keeps `Evidence` and the ledger's gets another, such as `RecordEvidence`.

**Tests to write first.** For each finding with a reproduction in the prompt, a regression test that fails before the fix:
- Integration, `test_commit.py`: reproductions A, B and C of the recorded opening, the dividend with an unregistered ISIN, and the joined transfer of units with a yen amount.
- Integration, `test_openapi.py`: the names of the two evidence schemas.

The tests of step 3.9 keep passing, unchanged in what they assert.

**Acceptance criteria.** A08, and the commit parts of A09 and A12, still pass.

**Done when.**
- Each regression test passes, and so do the tests of step 3.9.
- [Posting order](import-pipeline.md#posting-order) and [Deferred checks](accounting.md#deferred-checks) say that a recorded opening is judged by the whole batch too, and [Items that can't be posted](import-pipeline.md#items-that-cant-be-posted) covers the asset that income is paid on.
- The **Files** list of step 3.9 names the files that step really added and changed.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/integration/ledger tests/integration/api/test_openapi.py
uv run --locked pytest tests/acceptance/test_a08_duplicates.py tests/acceptance/test_a09_concurrency_rollback.py tests/acceptance/test_a12_api_worker_isolation.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None.

### 3.10 Re-extraction with preserved decisions

**Goal.** Extracting a document again keeps the owner's earlier decisions where the evidence has not changed.

**Prerequisites.** Step 3.9. Open decision #1.

**Scope.**
- In: `POST /imports/{id}/reextract`, an addition to the spec, with `expected_revision`. It moves the job from `review` to `queued`; the next claim starts a new attempt, under the owner's consent at that time. `imports/core/rediff.py` compares fingerprints when the new attempt completes. Changed items go back to review with `changed_since_revision`.
- Out: anything after commit: a committed import is never re-extracted.

**Files.**
- New: `src/imports/core/rediff.py`, `src/migrations/versions/0025_re_extraction.py`, `tests/unit/imports/test_rediff.py`, `tests/integration/imports/test_reextract.py`, `tests/integration/db/test_downgrade_to_0024.py`.
- Changed in `src/imports/`: `commit.py`, `core/review.py`, `drafts.py`, `jobs.py`, `repository.py`, `results.py`, `review.py`, `routes.py`, `schemas.py`, `service.py`, `tables.py`.
- Changed tests: `tests/integration/api/test_openapi.py`.
- Docs: `api.md`, `data-model.md`, `development-plan.md`, `import-pipeline.md`, `operations.md`, `testing.md`.

**Implementation requirements.** [Re-extraction](import-pipeline.md#re-extraction). The fingerprints exactly as defined there. Re-extraction resets `technical_failures` and `next_claim_at`, and is refused outside `review`.

**Tests to write first.** Unit: the rediff table, row by row. Integration, `test_reextract.py`: after an unchanged re-extraction every decision is kept; a changed item is back in review; a committed import gets `409`; withdrawn consent fails the re-extraction's claim.

**Acceptance criteria.** Spec §6's re-extraction requirement.

**Done when.** `tests/integration/imports/test_reextract.py` passes:
- After an unchanged re-extraction, every earlier decision is still there.
- An item that changed is back in review.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports/test_rediff.py tests/integration/imports/test_reextract.py
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** None. A real re-extraction needs the extractor running, like any other job.

### 3.11 End-to-end multi-format acceptance

**Goal.** Imports of unfamiliar layouts work end to end in every supported format, and the Stage 3 demo runs.

**Prerequisites.** Step 3.10.

**Scope.**
- In: synthetic fixtures for a CSV with no bank hint, an XLS, an XLSX with two accounts and repeated headers, a text PDF, a scanned PDF, an ambiguous currency and an unreadable file, each with its recorded results; `test_a07_unfamiliar_layouts.py`, the import variant of `test_a05_backfill_adoption.py`, and `tests/acceptance/test_stage3_documents.py`, the Stage 3 demo's twin.
- Out: reading itself, which is tested in the extractor's repository. The extractor's image in CI (4.2).

**Files.** New: `tests/fixtures/statements/*`, `tests/fixtures/extraction_results/*`, `tests/acceptance/test_a07_unfamiliar_layouts.py`, `tests/acceptance/test_stage3_documents.py`. Changed: `tests/acceptance/test_a05_backfill_adoption.py`, `tests/contract/test_document_extraction_contract.py`, `tests/support/controlled_extractor.py`, `tests/support/drafts.py`, `docs/testing.md`.

**Implementation requirements.**
- The statements and their recordings come from the extractor's synthetic fixtures and its output on them, copied with a note of the extractor commit. Until the extractor produces them, write the recordings by hand and say so in the report.
- The unreadable file's recording is a `fail` with its reason.
- No bank-specific code path: nothing branches on a bank or a file name.

**Tests to write first.** Acceptance: `test_a07_unfamiliar_layouts.py` (every format traced to its source, the ambiguous field reviewable, the opening balance persists, the unreadable file's actionable reason, the content type of each download); the import variant of A05; the Stage 3 demo's twin.

**Acceptance criteria.** A05's import variant; A07, apart from the reading itself.

**Done when.**
- The tests above pass.
- The [Stage 3 demo](#stage-3-demo) runs against Compose, with the extractor in drain mode and its controlled model if its image exists, and with its twin otherwise.

**Verification.**
```bash
uv run --locked pytest tests/acceptance
uv run --locked pytest -n auto
```

**Dependencies on portled-doc-extractor.** The synthetic fixtures and their recorded results (E7). Hand-written recordings stand in until then.

### 3.12 Saved column mappings *(deferred)*
Per [spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy), this is an optimisation for recurring spreadsheets: an approved column mapping is stored against a layout signature. It comes after the end-to-end import of unfamiliar layouts. It is not part of the first release. When it comes, the API stores the owner's approved mappings, and the extractor receives and applies them through a minor version of the contract ([import-pipeline.md](import-pipeline.md#deferred-saved-column-mappings)).

---

## Stage 4 — Build and acceptance

### 4.1 API image hardening

**Goal.** A production-ready API image, small and locked down.

**Prerequisites.** Stage 3 done.

**Scope.**
- In: a size budget and its record; a container healthcheck for `api`; the non-root user; a read-only root filesystem with a `tmpfs` for upload spooling; a cleanup pass on the layers.
- Out: OCR, models and `HF_HUB_OFFLINE`, which belong to the extractor's image.

**Files.** `deploy/docker/Dockerfile`, `deploy/docker/compose.yaml`, `docs/operations.md#docker-image`.

**Implementation requirements.** The same image runs `api`, `migrate` and the CLI. The upload spool directory is the only writable path. Measure before and after each change.

**Tests to write first.** Smoke: an upload succeeds with the read-only root filesystem.

**Acceptance criteria.** A15's image checks.

**Done when.**
- `hadolint deploy/docker/Dockerfile` is clean.
- The same image runs `api`, `migrate` and the CLI.
- The image size is recorded in [operations.md](operations.md#docker-image).

**Verification.**
```bash
hadolint deploy/docker/Dockerfile
docker build --file deploy/docker/Dockerfile --tag portfolio-ledger:local . && docker image inspect --format '{{.Size}}' portfolio-ledger:local
docker compose up --build -d && docker compose ps
```

**Dependencies on portled-doc-extractor.** None.

### 4.2 Integration smoke tests and restart persistence

**Status: not done.** On 2026-12-23 portled-doc-extractor has no published image, so only the part that needs none is built.

| Part of the step | State |
|---|---|
| Readiness; sign-in through Keycloak; a request with an access token | Built: `tests/smoke/test_a15_compose_smoke.py`, `tests/smoke/test_oidc_end_to_end.py` |
| Uploads while no extractor runs, which stay `queued` and download | Built: `tests/smoke/test_a15_compose_smoke.py` |
| `docker compose down` without `-v`, then `up`: the same account, originals and imports, still `queued` | Built: `tests/smoke/test_a15_compose_smoke.py` |
| The commit SHA and the tested image ID in the job summary | Built: `ci.yml`, `image` job |
| `deploy/docker/compose.extractor.yaml`, with the image pinned by digest | Waits for the image |
| `tests/smoke/test_extractor_end_to_end.py`: drain mode until each job reaches `review` and the extractor exits with status 0; an API restart during an extraction; the extractor stopped and started on its own while the API serves | Waits for the image |
| The restart check on an import that the extractor brought to `review` | Waits for the image |
| The extractor's digest and contract version in the job summary and in [Pinned tool versions](operations.md#pinned-tool-versions) | Waits for the image |

To finish it, portled-doc-extractor publishes an image (E7) that CI can pull, and its owner gives the image's name and the contract version it was built with. The image needs drain mode, the controlled model, and answers for the synthetic fixtures. Then resolve the digest, build the four waiting parts, and run the whole order below in CI.

**Goal.** CI checks the built image the way an operator would use it, together with the extractor's published image.

**Prerequisites.** Step 4.1. A published extractor image (E7), pinned by digest.

**Scope.**
- In: `deploy/docker/compose.extractor.yaml`, which adds the extractor's pinned image with its controlled model and the synthetic fixtures, in drain mode; `tests/smoke/test_a15_compose_smoke.py`; `tests/smoke/test_extractor_end_to_end.py`; the CI `image` job.
- Out: the extractor's own CI.

**Files.** `deploy/docker/compose.extractor.yaml`, `tests/smoke/*`, `.github/workflows/ci.yml`, `docs/operations.md#pinned-tool-versions`.

**Implementation requirements.**
- The smoke tests drive the stack only through HTTP and `docker compose`, as an operator would.
- The order: readiness; sign-in through Keycloak; a request with an access token; uploads while the extractor is stopped, which stay `queued` and download; the extractor in drain mode, until each job reaches `review` and the extractor exits with status 0; an API restart during an extraction, after which the job still reaches `review`; the extractor stopped and started on its own while the API serves; `docker compose down` without `-v`, then `up`, after which the same account, original file and import are there.
- The job summary records the commit SHA, the tested image ID and the extractor's image digest with its contract version.

**Tests to write first.** Smoke, as above.

**Acceptance criteria.** A15; the end-to-end part of A07 and A16; independent deployment of the two services.

**Done when.** The CI `image` job passes these steps, and the job summary shows the commit SHA, the tested image ID and the extractor's digest.

**Verification.**
```bash
docker compose stop
docker compose -p portled-smoke -f deploy/docker/compose.yaml -f deploy/docker/compose.extractor.yaml --env-file .env up --build -d --wait
PORTLED_SMOKE_BASE_URL=http://127.0.0.1:8000 PORTLED_SMOKE_KEYCLOAK_URL=http://localhost:8080 \
  PORTLED_SMOKE_COMPOSE_PROJECT=portled-smoke \
  PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD="$(sed -n 's/^KEYCLOAK_ADMIN_PASSWORD=//p' .env)" \
  uv run --locked pytest -m smoke tests/smoke
docker compose -p portled-smoke down -v
docker compose start
```

**Dependencies on portled-doc-extractor.** A published image and its contract version. If none exists yet, the step stops after the API-only smoke tests and says so: it is not done.

### 4.3 Full acceptance matrix and evaluation evidence

**Status: not done.** On 2026-12-23 the extractor's evaluation report (E8) hasn't been supplied and its image isn't published, so only the part that needs neither is built.

| Part of the step | State |
|---|---|
| The table of each assertion of A01–A16 and the test that proves it | Built: [testing.md](testing.md#acceptance-evidence) |
| A test for every assertion that needs no extractor image | Built: `tests/acceptance/*`, `tests/smoke/test_a15_compose_smoke.py`, and the integration tests the table names |
| The parts of A07, A15 and A16 that run the extractor's image | Wait for the image, in [step 4.2](#42-integration-smoke-tests-and-restart-persistence) |
| `docs/reports/extraction-eval-<date>.md` | Waits for the report |

All of this repository's checks use controlled responses, and none calls a real model. So extraction quality is not measured yet.

To finish it, the user supplies:
1. **The report of a real-model run** of the extractor's evaluation, made in its repository, with everything its [requirements](extractor-requirements.md#evaluation) and the [template](testing.md#extraction-quality-evaluation) list:
   - the extractor's commit and image digest
   - the model, its effort, and the instruction and schema versions
   - the dataset size: documents by format, pages or sheets, labelled facts and held-out layouts
   - recall and precision; the accuracy of amount, date, currency and type; evidence accuracy; manual edits; duration, tokens and cost per document
   - observations, and which of the extractor's checks used a controlled response and which a real model
2. **The extractor's published image**, as step 4.2 asks: its name, and the contract version it was built with.

Then commit the report under `docs/reports/`, finish step 4.2, and replace each **Waiting** in the table with its test.

**Goal.** All of A01–A16 are automated here, and the extractor's real-model evaluation is recorded.

**Prerequisites.** Step 4.2. The extractor's evaluation report (E8).

**Scope.**
- In: closing every gap in the [acceptance matrix](#acceptance-matrix); committing the extractor's evaluation report under `docs/reports/`, with its commit and image digest.
- Out: running the evaluation, which happens in the extractor's repository.

**Files.** `tests/acceptance/*`, `tests/smoke/*`, `docs/reports/extraction-eval-<date>.md`.

**Implementation requirements.** Start with a table of each assertion in the A01–A16 rows of [testing.md](testing.md#acceptance-matrix) and the test that proves it. Fill every gap.

**Tests to write first.** Whatever the table shows missing.

**Acceptance criteria.** A01–A16.

**Done when.**
- CI passes every A01–A16 test.
- The extractor's real-model evaluation report is committed under `docs/reports/`. It gives the dataset size, the model, the per-field accuracy, the cost, and which checks used controlled responses.

**Verification.**
```bash
uv run --locked pytest -n auto tests/acceptance
gh run list --workflow ci.yml --limit 1
```

**Dependencies on portled-doc-extractor.** The evaluation report (E8).

### 4.4 README, quickstart and handoff

**Status: not done.** On 2026-12-24 portled-doc-extractor has no published repository, README or image, so only the part that needs none is built.

| Part of the step | State |
|---|---|
| The README: first run, two people, A01, an upload with the extractor stopped, review, commit, evidence, upgrade, tests, model | Built: [README.md](../README.md) |
| The dry run from a fresh clone of this repository | Done, recorded in [handoff.md](handoff.md#definition-of-done-walkthrough). The controlled extractor stood in for the extractor. |
| The handoff | Written: [handoff.md](handoff.md), with a TODO for each item only the user can supply |
| Starting the extractor from the README, and the link to the extractor's README | Waits for its repository and README |
| The dry run from fresh clones of both repositories | Waits for its repository and image |
| The extractor's digest, release and contract version, its formats, and the evaluation in the handoff | Wait for steps [4.2](#42-integration-smoke-tests-and-restart-persistence) and [4.3](#43-full-acceptance-matrix-and-evaluation-evidence) |

To finish it, the user supplies what the handoff [lists](handoff.md#what-only-the-user-can-supply). Then link the extractor's README from step 6 of the quickstart, repeat the dry run with both clones, and replace each TODO.

**Goal.** A new developer can go from two clean checkouts to a committed statement using only the READMEs.

**Prerequisites.** Step 4.3.

**Scope.** The README covers:
- the [first run](../portfolio-ledger-spec-en.md#image-compose-and-github-actions) of this stack, and starting the extractor from its own repository ([operations.md](operations.md#the-extraction-service))
- inviting two people in Keycloak, and the extractor's client secret
- reproducing A01
- uploading a statement with the extractor stopped, starting it, reviewing, committing, and querying the confirmed position
- opening the supporting fragment of an operation
- upgrading an existing database, including [past the bundled worker](operations.md#upgrading-past-the-bundled-worker)
- running the tests
- where the model is chosen

Fill in the [handoff checklist](#handoff-checklist).

**Files.** `README.md`, `docs/handoff.md`.

**Implementation requirements.** Commands to copy, the output to expect, nothing that depends on one machine. Leave a TODO only where only the user can supply something.

**Tests to write first.** None: the dry run is the test.

**Acceptance criteria.** The spec's definition of done.

**Done when.** A dry run from fresh clones of both repositories, following only the READMEs, succeeds. The handoff document is complete.

**Verification.** The dry run, recorded in `docs/handoff.md`.

**Dependencies on portled-doc-extractor.** Its README's quickstart.

---

## Stage 5 — What the web interface needs

portled-ui, the web interface, is a service of its own with its own repository and plan. The system documents say what the two need from each other: [contracts](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/contracts.md), [architecture](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/architecture.md) and [roadmap](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/roadmap.md). portled-ui's plan names the steps below by their numbers.

- **Every step is additive.** An answer that a client gets today stays as it is, apart from new response fields. Nothing here changes the spec, an accepted ADR or `document-extraction-v1.yaml`.
- **No step waits for another service**, and none waits for what remains of steps 4.2 to 4.4. The smoke tests drive the web client's sign-in themselves, so no portled-ui has to run.
- The steps have the [form of Stages 3 and 4](#stage-3--documents). Each one also updates the documents it names, which until then describe only what is built.

```mermaid
flowchart LR
    S51["5.1 Contract file"] --> S511["5.1.1 Reason codes"]
    S511 --> S52["5.2 Keycloak client"]
    S52 --> S53["5.3 Holdings"]
    S53 --> S54["5.4 Newest first, voided"]
    S54 --> S55["5.5 Currencies, countries"]
    S55 --> S551["5.5.1 Cash in a new currency"]
    S551 --> S552["5.5.2 Facts for a correction"]
    S552 --> S56["5.6 Import counts"]
    S56 --> S561["5.6.1 One item, its record"]
    S561 --> S57["5.7 Controlled extractor"]
```

### 5.1 The public contract as a file

**Goal.** The public API is a versioned file in this repository, so a client can be built and tested without a running API, and every change to `/api/v1` shows as a diff.

**Prerequisites.** Step 4.4 merged. System [ADR-0004](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/decisions/0004-public-api-contract-file.md). Open decision #20.

**Scope.**
- In: `docs/contracts/portled-api-v1.json`; the command that writes it; the contract's version; proper names for the schemas that have none; the test that compares file and app.
- Out: the lists of reason codes (5.1.1), any change to a body that a route takes or answers, and the internal contract.

**Files.**
- New: `docs/contracts/portled-api-v1.json`, `tests/support/public_contract.py`, `tests/contract/test_public_contract.py`.
- Changed: `src/api/openapi.py`, `src/api/app.py`, `src/catalog/schemas.py`, `src/catalog/service.py`, `src/imports/core/results.py`, `tests/contract/test_document_extraction_contract.py` (its map of model names), `AGENTS.md` (the list of contracts at its top), `docs/api.md#openapi`, `docs/testing.md#test-layers` and `#contract-tests`, `docs/README.md#reading-order`.

**Implementation requirements.**
- **The command** is `uv run --locked python tests/support/public_contract.py`. It builds the app from settings of its own, takes `app.openapi()` and writes the file. It needs no environment variable, database, store or network. It is a tool of the repository, so nothing of it is in `src/` or the image.
- **What the file leaves out,** because it depends on the deployment:
  - `servers`, which names the path prefix of `PORTLED_PUBLIC_URL`
  - the security scheme `oidc`, whose required `openIdConnectUrl` holds the issuer, and the `{"oidc": []}` of every operation. `bearerToken` stays, so each operation still says that it needs an access token.

  The running `/openapi.json` keeps both. Leaving the scheme out is better than a made-up issuer, which a client could take for a real one.
- **Format.** UTF-8 JSON, two spaces, keys sorted, non-ASCII characters as they are, one newline at the end. Lists keep the app's order. Don't mark the file as generated in `.gitattributes`: GitHub would fold away the diff that reviewers read.
- **Schema names.** A client's types are named after the schemas, so the names are part of the contract from the first version on. Five of today's come from FastAPI and Pydantic, because one model serves a request and an answer, or because two models share a name. Before the file is first written:

  | Today | In the contract | Model |
  |---|---|---|
  | `DepositTerms-Input` | `DepositTermsRequest` | The request, in `AccountChanges` |
  | `DepositTerms-Output` | `DepositTerms` | The answer, in `Account`: a model of its own |
  | `ExpectedPayment-Input` | `ExpectedPaymentRequest` | The request, in `DepositTermsRequest` |
  | `src__catalog__schemas__ExpectedPayment` | `ExpectedPayment` | The answer, in `DepositTerms`: a model of its own |
  | `src__imports__core__results__ExpectedPayment` | `DraftExpectedPayment` | An import item's, in `DraftTerms`. The internal contract doesn't name it, so `document-extraction-v1.yaml` doesn't change. |

  Every body stays as it is, and so do its refusals. The two models for answers are plain ones, as `Account` is: they don't forbid other fields, which a request does.
- **Version.** `PUBLIC_CONTRACT_VERSION` in `src/api/openapi.py`, `1.0.0` in this step. `create_app` passes it as the app's `version`, so `/openapi.json` names it too, in place of the package's version. `portfolio-ledger --version` still prints the package's.
- **Raising it.** `docs/api.md#openapi` says:
  - An addition raises the minor version: a route, an optional parameter whose default keeps today's answer, a response field, a reason code or another new value.
  - A change of wording, or of what the generator writes for the same API, raises the patch version.
  - Anything that breaks a client which ignores unknown response fields isn't made in v1. It needs `/api/v2` and a new ADR.
  - To do it: change the API, raise the constant, run the command, and read the diff.

**Tests to write first.** Contract, `tests/contract/test_public_contract.py`:
- The file equals the contract of an app, byte for byte. The failure names the command.
- Two apps with different issuers, public URLs (one with a path prefix), clients and upload limits have the same contract.
- The file has no `servers`, no `openIdConnectUrl` and no path outside `/api/v1` but `/health/ready`. Every `/api/v1` operation requires `bearerToken`, and no `security` entry names a scheme that the file doesn't define.
- `info.version` is `PUBLIC_CONTRACT_VERSION`, in the file and at `/openapi.json`.
- No schema name ends in `-Input` or `-Output`, and none holds `__`. The message says which model is used both ways, or which two share a name.
- The existing tests of deposit terms and of imports pass unchanged: the bodies are the same.

**Acceptance criteria.** None of A01–A16 changes.

**Done when.**
- The tests above pass.
- Running the command on a clean checkout leaves `git status --short` empty.
- With one response field renamed by hand in `src/`, `tests/contract/test_public_contract.py` fails. The report shows it, and the edit is undone.

**Verification.**
```bash
uv run --locked python tests/support/public_contract.py && git diff --exit-code docs/contracts
uv run --locked pytest tests/contract tests/integration/api tests/integration/catalog/test_deposit_terms.py tests/integration/imports
```

**Dependencies on portled-doc-extractor.** None.

### 5.1.1 Reason codes in the contract

**Goal.** The contract file lists every reason code that a program can meet at `/api/v1`, so a client can prove that it has words for each.

**Prerequisites.** Step 5.1. Open decision #27.

**Scope.**
- In: the lists in the contract file and in `/openapi.json`; the tests that hold lists and code together.
- Out: new or renamed codes, any change to an answer, the internal contract.

**Files.**
- New: `tests/contract/test_reason_lists.py`.
- Changed: `src/api/openapi.py`, `src/common/errors.py`, `src/imports/core/checks.py`, `retries.py` and `reconciliation.py`, `tests/conftest.py`, `tests/unit/test_reason_codes.py`, `docs/contracts/portled-api-v1.json`.
- Docs: `api.md#reason-codes` and `#openapi`, `testing.md#contract-tests`.

**Implementation requirements.**
- **Reason codes.** Seven named string schemas list the codes a program can meet at `/api/v1`, each as an `enum`:

  | Schema | Where it stands | Codes |
  |---|---|---|
  | `ErrorReason` | `error.reason` | Those of `/api/v1`, `/health/ready` and an unknown route, the ones named after a status (`not_found`, `method_not_allowed`, `bad_request`, `internal_server_error`) and `invalid_host` included |
  | `FieldReason` | `error.fields[].reason` | The API's own, and the Pydantic error types that a public request can get |
  | `ImportFailureReason` | `failure_reason` of an import | The eleven of [Stages](import-pipeline.md#stages). The technical codes of the internal contract aren't among them: they only stand inside the sentence of `failure_detail`. |
  | `IssueCode` | `code` of an item's issue | The ten of [Validation checks](import-pipeline.md#validation-checks), the extractor's three included |
  | `InvalidValueReason` | `detail.reason` of `invalid_value` | `scale_exceeded`, `invalid_date` |
  | `UncountedReason` | `detail.uncounted` of `reconciliation_insufficient_data` | `account`, `amount`, `currency`, `sign`, `components`, `unclassified`, `section` |
  | `StatedBalances` | `detail.unstated` and `detail.conflicting` | `opening`, `closing`, `opening_and_closing` |

  - **Open lists.** The field that holds a code is published as `anyOf` the list and `{"type": "string"}`, and also `null` where it can be. So a generated type knows every code, and a validator still accepts one that was added later. The description says that a client must accept codes it doesn't know. `IssueCode`, a closed `enum` in step 5.1's file, opens the same way. No client reads that file before this step.
  - `detail` stays an object of strings. Its four keys above are named as optional properties. The others hold a ref, a currency, a number or a date. `detail_code` is the extractor's own diagnostic: it is free by the contract, so the file says that it has no list and is not for a person.
  - **Left out:** every code that only `/internal/v1` gives, as an error or of a field. `cloud_processing_disabled` is such an error, but a failed import has it, so it stands in `ImportFailureReason` only.
  - The running `/openapi.json` has the lists too: `src/api/openapi.py` adds them, as it adds the error envelope. No answer changes.
- **One source for each list.** The first two are tuples in `src/common/errors.py`, beside the constants, with a third for the internal codes. The others come from the code that raises them: a type or a tuple in `imports/core` that the raising code uses. No list is typed a second time in `src/api`.

**Tests to write first.** Contract, `tests/contract/test_reason_lists.py`, and `tests/unit/test_reason_codes.py`, which hold each list equal to what the code can raise:
- **Nothing is missing.** Every constant in `common/errors.py` is in the public or the internal lists. Every error body that the test suite gets from `/api/v1` is checked: the `client` fixtures in `tests/conftest.py` fail a test whose response has a reason, or a field reason, outside its list.
- **Nothing is too much.** Every code listed is used by a module that a public route reaches, found as `test_reason_codes.py` finds spelled-out codes. The `409`s are exactly those that the public routes declare through `conflict_responses`.
- **Pydantic's own types.** The test walks the core schemas of every public request body, form, query and header. A table maps each kind of schema node and its constraints to the error types it can give, such as a string with a minimum length to `string_type` and `string_too_short`. Their union, with `json_invalid`, is what `FieldReason` holds beside the API's own codes. A kind of node that the table doesn't know fails the test, so a new kind of field can't slip through.
- A failed import: the permanent reasons of `classify`, and the three that the API sets itself. An issue: `IssueCode`, and for its details the values that `checks.py` and `reconciliation.py` take from their types.
- An error body, an import and an item with a code that no list has are still valid against the file.

**Acceptance criteria.** None of A01–A16 changes.

**Done when.**
- The tests above pass, in the whole suite, and the contract file has the lists at version 1.1.0.
- With a new reason raised by hand in a public route and not listed, the tests fail. The report shows it, and the edit is undone.

**Verification.**
```bash
uv run --locked pytest tests/contract tests/unit/test_reason_codes.py
uv run --locked pytest -n auto   # checks every error body against the lists
```

**Dependencies on portled-doc-extractor.** None.

### 5.2 The web interface's client in Keycloak

**Goal.** portled-ui can sign a person in at this stack's Keycloak as a confidential client, and `/api/v1` accepts the access token it gets.

**Prerequisites.** Step 5.1.1. System [ADR-0002](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/decisions/0002-portled-ui-is-a-backend-for-frontend.md), and [the client's values](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/contracts.md#the-client-portled-ui), which both sides rely on.

**Scope.**
- In: the client in the realm file; `PORTLED_UI_PUBLIC_URL`; the default of `PORTLED_OIDC__USER_CLIENTS`; the operator's instructions; the smoke tests.
- Out: portled-ui itself, and CORS, which stays off. No route changes, so the public contract keeps its version.

**Files.**
- New: `tests/smoke/test_web_client_sign_in.py`.
- Changed: `deploy/keycloak/import/portled-realm.json`, `deploy/docker/compose.yaml` (the `keycloak` service), `.env.example`, `src/config.py`, `tests/support/keycloak.py`, `tests/unit/test_config.py`.
- Docs: `operations.md`, `security.md`, `testing.md#end-to-end-tests-with-keycloak`, as below.

**Implementation requirements.**
- **The client** `portled-ui`, beside the other three:

  | Setting | Value |
  |---|---|
  | Kind | Confidential: `publicClient` false, `clientAuthenticatorType` `client-secret`. The file holds no secret: Keycloak generates one. |
  | Grants | `standardFlowEnabled` only. Implicit flow, direct access grants, service account and the device grant are off. |
  | PKCE | `pkce.code.challenge.method` `S256`, which makes it required |
  | `redirectUris` | `${PORTLED_UI_PUBLIC_URL}/auth/callback`, nothing else |
  | `post.logout.redirect.uris` | `${PORTLED_UI_PUBLIC_URL}/signed-out`, nothing else |
  | `webOrigins` | Empty: only its server calls Keycloak's token endpoint |
  | `frontchannelLogout` | false |
  | Access token | The same attribute and two mappers as `portled-swagger`: `at+jwt`, audience `portled-api`, flat `roles` |

  List no client scopes in the file, for the reason [the realm](operations.md#the-realm) gives. The client then has Keycloak's default ones, `profile` among them.
- **`PORTLED_UI_PUBLIC_URL`** reaches the `keycloak` service with the default `http://127.0.0.1:3000`. It has no trailing slash. The API doesn't read it, so `src/config.py` gets no field for it.
- **`portled-ui` joins the default of `PORTLED_OIDC__USER_CLIENTS`.** An operator who set that variable in `.env` has to add it there: say so in `.env.example` and in the upgrade section.
- **`docs/operations.md`:**
  - The two variables in [Environment variables](operations.md#environment-variables), and the client in [The realm](operations.md#the-realm).
  - A section **The web interface's client**: its settings, and how to read its secret.
  - A section **Rotating the web interface's secret**, with what an open session notices: the refresh fails until portled-ui has the new secret.
  - Under [Upgrading an existing database](operations.md#upgrading-an-existing-database), a section **Upgrading to the web interface's client**: adding the client once to a realm that exists, because Keycloak never re-imports one. Take the client from the realm file, with the address filled in, so that it is defined in one place.
  - **Only commands that were run, on a throwaway stack, and worked** go in. None puts a secret or a password in a command line, a log or the shell history.
- **`docs/security.md`:** [Browser clients](security.md#browser-clients) describes the backend for frontend as real and names system ADR-0002. It cites [RFC 10017](https://www.rfc-editor.org/rfc/rfc10017) in place of the draft. Its authorization code arrives in the query of a request to portled-ui's server, so that server's log must not keep it. It also says how a person [signs out](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/contracts.md#the-client-portled-ui): portled-ui's server revokes the refresh token, which ends Keycloak's session if no other client shares it. If one does, such as `/docs` in the same browser, Keycloak asks, and its session stays until the person confirms or it ends by itself. An access token issued before works until it expires, five minutes at most. [Local users](security.md#local-users) and the [test map](security.md#security-test-map) name the client.
- `sign_in` and `login_page` in `tests/support/keycloak.py` take the client, its secret if it has one, its redirect address, the scope and the response mode. A test that signs out needs a browser that keeps Keycloak's session cookies, `Secure` ones included, over plain HTTP, as `LoginPage` does for one form. The existing tests keep their behaviour.

**What is proved, and what isn't.** On 2026-12-24 the client above was imported into a throwaway Keycloak 26.8.2, on its own and without this API:

| Proved there | Still to prove in this step |
|---|---|
| Both addresses are filled in from the environment, the one in `attributes` too | `/api/v1` accepts the access token |
| The code flow with PKCE and the secret; `typ` `at+jwt`, `portled-api` in `aud`, `roles`, 300 seconds | The second use of a refresh token is refused for this client. Today's test shows it for `portled-swagger`. |
| With scope `openid profile`, the ID token has `name`. It also has `email` and `preferred_username`, from Keycloak's default scopes. | **Adding the client to a realm that exists already, with `kcadm.sh`** |
| A refresh gives a new refresh token. | **Reading the secret with `kcadm.sh`.** Only the admin REST API was tried. |
| Without PKCE, or with `plain`: back to the redirect address with `error=invalid_request`, and no sign-in page | **Rotating the secret**, and that the old one stops working |
| Another redirect address: `400`, with no redirect | **Signing out as portled-ui does it.** That the revocation ends the session, and that Keycloak then doesn't ask, was read in the source of 26.8.2 (`DefaultRefreshTokenProvider.revokeToken`, `LogoutEndpoint.logout`) and never run. |
| Client credentials, the password grant and the device grant are refused | |

The step proved the right column on 2026-12-24, on throwaway stacks with Keycloak 26.8.2: the smoke tests cover the API, the refresh token and signing out, and the commands are in [operations.md](operations.md#upgrading-to-the-web-interfaces-client). Signing out behaves as the source said.

**If signing out behaves differently on the running Keycloak, stop and report it.** System [ADR-0002](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/decisions/0002-portled-ui-is-a-backend-for-frontend.md) rests on it, so the step neither changes a test to fit nor looks for another way. Try it first, before the rest of the step is built.

**Tests to write first.**
- Smoke, `tests/smoke/test_web_client_sign_in.py`, against the real Keycloak:
  - The code flow with PKCE and the secret. The ID token's `name` is the person's, with scope `openid profile`. `GET /api/v1/auth/me` accepts the access token, and names the same user as a sign-in through `portled-swagger`.
  - A refresh rotates the refresh token. A second use of the old one gets `400 invalid_grant`.
  - **Signing out.** With the refresh token of a browser that signed in, the test does what portled-ui does: its server's part revokes the token at the revocation endpoint with the client's secret, which answers `200`. Then the browser opens the end-session endpoint with `client_id` and `post_logout_redirect_uri`, and nothing else. It is redirected to `<PORTLED_UI_PUBLIC_URL>/signed-out` at once, with no page. The refresh token gets `400 invalid_grant`. A new sign-in in the same browser shows the password form.
  - **Another client in the session.** The same browser has also signed in through `portled-swagger`, without a password. After the same revocation, the end-session request shows Keycloak's question. Confirmed, the browser ends at the same address, and a new sign-in shows the password form. Left alone, a new sign-in gets a code without a password. In both cases portled-ui's refresh token is refused.
  - **Revoking again.** Revoking the same token a second time, and one that has expired, answers `200`. For the expired one, the client's session settings are made short through the admin API and put back afterwards, and the test waits once, until the token's own `exp`.
  - Another redirect address, and another address after signing out, are refused with no redirect.
  - A sign-in without PKCE is sent back with an error and no code.
  - A code exchanged without the secret gets `401`. Client credentials get no token.
  - The realm holds exactly the settings above. The secret has at least 32 characters, compared without printing it.
- Unit, `tests/unit/test_config.py`: the default of `user_clients`; the realm file holds no `secret`.

**Acceptance criteria.** A13 for the third client that acts for a person.

**Done when.**
- The tests above pass in CI's `image` job.
- On a throwaway stack whose realm was imported from the realm file of the commit before this step, the commands of **Upgrading to the web interface's client** add the client. `pytest -m smoke tests/smoke/test_web_client_sign_in.py` then passes against it.
- On that stack, the commands that read and rotate the secret were run: a sign-in works with the new secret, and the old one gets `401`.
- The report shows the commands with their output, secrets left out. A command that didn't work isn't in `docs/operations.md`.

**Verification.** The commands of [End-to-end tests with Keycloak](testing.md#end-to-end-tests-with-keycloak), then:
```bash
uv run --locked pytest tests/unit/test_config.py
grep -n '"secret"' deploy/keycloak/import/portled-realm.json   # prints nothing
```

**Dependencies on portled-doc-extractor.** None.

### 5.3 The value of each holding

**Goal.** One request gives every holding with its value, its group, and how it compares with its latest statement, from the reading the totals come from.

**Prerequisites.** Step 5.2. [ADR-0025](decisions/0025-holdings-in-the-portfolio-summary.md). Open decision #21.

**Scope.**
- In: `holdings` on `GET /portfolio/summary`.
- Out: any change to `GET /positions`, to a total or to a group. Pagination.

**Files.** Changed: `src/portfolio/service.py`, `schemas.py`, `routes.py`, `src/ledger/core/balances.py`, `src/ledger/service.py`, `src/ledger/schemas.py`, `src/api/schemas.py`, `src/api/openapi.py` (the version), `tests/unit/ledger/test_balances.py`, `tests/integration/portfolio/test_summary.py`, `docs/contracts/portled-api-v1.json`. Docs: `api.md` (the number row of Conventions, the portfolio summary, its example, Spec additions), `accounting.md#valuation-and-report-currency` and `#statement-checkpoints`.

**Implementation requirements.**
- The parameter, the entry, the order and the rounding exactly as [ADR-0025](decisions/0025-holdings-in-the-portfolio-summary.md) says. `holdings` is left out of the answer unless it was asked for, as `groups` is.
- The entry extends `Position`, so the two routes can't drift apart. `reason` has the values of `unvalued`.
- `group_key`, `value_holding` and `round_to_minor_units` stay the only places of their rules. Work out each key once, for the entry and for the groups. An entry of nothing gets its key too, and still joins no group.
- **`statement`** is the holding's latest active `statement` snapshot dated on or before `as_of`: `{id, observed_on, document_date, source, reconciliation}`, with `reconciliation` `{calculated, stated, difference, history_status}` as `GET /balance-snapshots` gives it. Of two on one day the later recorded one counts, then the greater ID, as for an observation. It is `null` without one, for units in transit, and at a snapshot-mode account, whose `observation` says it already.
  - The latest statement is picked by a pure function in `ledger/core/balances.py`, beside `snapshot_mode_balance`. Which snapshots are checkpoints (active, a statement, at a ledger-mode account) is decided in `ledger/service.py::_checkpoints` today. Move that rule there too, so that both routes use it.
  - `reconcile_checkpoint` compares it, with the anchor and the legs that the position is worked out from.
  - **It reads nothing more.** `_read_holdings` already reads every snapshot, superseded ones included, and every leg through `as_of`, and a statement is never dated later. So the summary sends the same statements with and without `holdings`. Each holding gets one more pass over its own legs, for one statement, whatever number it has, and only when `holdings` was asked for.
  - The wire model `Reconciliation` moves to `src/api/schemas.py` and keeps its name. A second class of that name would rename both in the contract.
- `docs/api.md` says in one sentence each: the rounded values may not add up to a total; a zero holding's key may be missing from `groups`; the list is as long as that of `GET /positions`.

**Tests to write first.** Integration, `test_summary.py`:
- Without `holdings`, and with `holdings=false`, the body is what it was, key for key.
- For the state of A06 with a blocked part, a transfer in transit, a pension before its first statement and an unpriced security: every entry equals the entry of `GET /positions` in its shared fields, in the same order. Values, available values and reasons are as worked out by hand.
- For each `group_by`, the values of each key's entries add up to its group, with amounts chosen so that nothing rounds. Units in transit have the key `null`, but not by `currency`.
- Three holdings worth a third of a dollar each, through an inverse rate of 3: the rounded values add up to 0.99, and the total is 1.00.
- A holding of nothing has the value `0.00`, its key, and no group of its own.
- **The statement:** for a holding with statements before, on and after `as_of`, a corrected one, two on one day and an adopted opening, the entry has the right one, and its reconciliation equals that of `GET /balance-snapshots` for the same ID, field by field. A statement before the anchor has `calculated` and `difference` `null` with `before_first_anchor`. A zero holding whose statement says 5.00 has the difference `5.00`. `null` for no statement, in transit, and at a snapshot-mode account.
- The summary sends the same number of statements to the database with `holdings=true` as without, for one holding and for 50, each with 20 statements. No more than one checkpoint per holding is reconciled.
- Boris's holdings are never in Alice's answer.
- A quote and an operation committed between two statements of the reading change neither the totals nor the entries.

**Acceptance criteria.** The spec's row for `GET /portfolio/summary`, whose answer without `holdings` is unchanged: `test_a06_display_currency.py` passes as it is.

**Done when.** The tests above pass, `tests/acceptance/test_a06_display_currency.py` passes unchanged, and the contract file has the addition at version 1.2.0.

**Verification.**
```bash
uv run --locked pytest tests/integration/portfolio tests/unit/portfolio tests/acceptance/test_a06_display_currency.py tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.4 Newest first

**Goal.** A client can page through operations and imports from the newest on, and an account's history can show what was voided in it.

**Prerequisites.** Step 5.3. Open decision #22.

**Scope.**
- In: `order` on `GET /operations` and `GET /imports`; the indexes both orders read; `include_voided` on `GET /operations`.
- Out: other sort keys; `order` on lots, import items and the lists that aren't paginated.

**Files.**
- New: revision `0026_list_order_indexes.py`, `tests/integration/api/test_list_plans.py`, `tests/integration/db/test_downgrade_to_0025.py`.
- Changed: `src/api/pagination.py`, `src/api/openapi.py` (the version), and in `src/ledger/` and `src/imports/`: `schemas.py`, `service.py`, `repository.py`, `routes.py`. Tests: `tests/unit/test_pagination.py`, `tests/integration/ledger/test_operations.py`, `tests/integration/imports/test_intake.py`. `docs/contracts/portled-api-v1.json`.
- Docs: `api.md#pagination` with the two rows, Spec additions, `data-model.md`, `testing.md#query-plans`.

**Implementation requirements.**
- **The parameter** is `order`: `asc`, the default and today's order, or `desc`, its exact reverse. So `desc` is by `occurred_on` or `queued_at`, then by ID, both descending. Any other value gets `422`.
- **Cursors.** An ascending cursor stays the bytes it is today, `[<sort value>, <id>]`, so a client can go on with one it holds. A descending one is `["desc", <sort value>, <id>]`. Each order decodes only its own form, so the other's gets `422` with `invalid_cursor` at `cursor`. `CursorPagination` holds this once, for both lists.
- **Filters** work with either order, and keep their meaning.
- **Indexes.** No index has the sort keys today. The revision adds `operations (owner_id, occurred_on, id)` and `import_jobs (owner_id, queued_at, id)`. PostgreSQL reads one index in both directions, so one per table is enough. It changes no row.
- **`include_voided`** on `GET /operations`, a boolean, `false` by default.
  - Today a voided operation stands in the list without filters, and in one by type or date. The filters `account_id`, `asset_id` and `lot_id` look for a current leg, and a void leaves none, so it vanishes there. That stays the default.
  - With `true`, those filters also match a voided operation through the legs of the last revision that stated any, the last one that isn't a void. One leg has to meet all the filters sent, as for a current one. An active operation is matched as before, never through a leg that a correction replaced.
  - The operation is shown as everywhere: `status` `voided`, its `type` and `occurred_on`, and no `movements`. What it stated is in `GET /operations/{id}`.
  - Without one of the three filters the parameter changes nothing. It goes with either order, and the cursor doesn't hold it: like a filter, it is sent again with each page.
  - The legs of a voided operation are looked up by the operation, through `ix_movements_owner_id_operation_id`, and only for operations that are voided.

**Tests to write first.**
- Unit, `test_pagination.py`: each form decodes only in its order; a cursor written today still decodes; a forged third form is refused.
- Integration, for each list: pages of two in `desc` give the reverse of the whole `asc` list, with days shared by several records; the filters in both orders; the other order's cursor gets `422 invalid_cursor`; without `order` the answer is today's. A record added while a client pages from the newest on is neither repeated nor makes another one go missing.
- Integration, `test_operations.py`, for `include_voided`:
  - A voided transfer is in the list of its sender, of its receiver and of its asset, in its old place, in both orders and across pages. It isn't in that of another account. Without the parameter, or with `false`, it is in none of them.
  - An operation corrected from account A to account B and then voided is only in B's list. One corrected from A to B and still active is only in B's. One voided twice is there once.
  - An account and an asset that only two different legs meet don't match. A lot matches as the other two do.
  - Without filters the list is the same with and without the parameter. Boris's voided operations are never in Alice's.
- Integration, `test_list_plans.py`, as [Query plans](testing.md#query-plans) does it: with 2,000 records of the owner and 2,000 of another, the first page and one from the middle, in each order, read a few rows for each record of the page, not the owner's 2,000. It asserts on rows, never on time, and fails if a page is empty. It also runs with `account_id`, with and without `include_voided` and with 200 voided operations, and may then read each of the owner's operations and each leg once at most.

**Acceptance criteria.** The spec's "chronological history" stays the default.

**Done when.** The tests above pass, the suite passes on a database migrated from empty to 0026, and the contract file has the addition at version 1.3.0.

**Verification.**
```bash
uv run --locked pytest tests/unit/test_pagination.py tests/integration/ledger/test_operations.py tests/integration/imports tests/integration/api/test_list_plans.py tests/integration/db tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.5 Currencies and countries

**Goal.** A client can offer exactly the currencies and countries that the API takes, by name.

**Prerequisites.** Step 5.4. Open decision #23.

**Scope.**
- In: `GET /currencies` and `GET /countries`.
- Out: changing the lists, other languages, symbols, and which countries or currencies the owner uses.

**Files.** New: `tests/integration/catalog/test_reference_lists.py`. Changed: `src/catalog/tables.py` (`ref_countries.name`), `repository.py`, `service.py`, `schemas.py`, `routes.py`, `src/api/openapi.py` (the version), `docs/contracts/portled-api-v1.json`. Docs: `api.md#catalog-and-settings` and Spec additions.

**Implementation requirements.**
- **`GET /api/v1/currencies`** returns a JSON array of `{code, name, minor_units}` by code. `minor_units` is `null` where ISO 4217 states none: amounts in such a currency are rounded to 18 places.
- **`GET /api/v1/countries`** returns a JSON array of `{code, name}` by code.
- They are arrays without pagination, like `GET /institutions`: 176 and 249 entries. They take no parameter.
- **Both come from the tables that the API checks a code against**, so the lists can't differ from what it accepts. The currencies leave out `XTS` and `XXX`, which name no currency: some fields take them, a review refuses them, and no one should be offered them. So every currency listed is accepted by every field that takes one. A test holds the answer equal to `CURRENCIES` in `imports/core/currencies.py`.
- Names are the ISO lists' English ones, as they are stored.
- **Behind the Bearer token** like every `/api/v1` route, from `current_user_dependency`.
- **`Cache-Control: private, max-age=86400`.** A client may keep a list for one day. `private` keeps it out of caches on the way, because the request carries a token. The lists are the same for everyone, so `docs/api.md` says that a server which calls the API for several people, as portled-ui does, may keep one copy for all of them. It changes only with an upgrade of the API, and a day later at most every client has the new one. OpenAPI declares the header.

**Tests to write first.** Integration, `test_reference_lists.py`: codes, names and minor units of a few entries, `XAU` with `null` and `JPY` with `0` among them; the order; the currencies equal `CURRENCIES`, and the countries every code of `ref_countries`; the header; `401` without a token; an `owner_id` in the query gets `422`. An account can be created in the first and the last currency listed, and an institution in the first and the last country.

**Acceptance criteria.** None new.

**Done when.** The tests above pass, and the contract file has the two routes at version 1.4.0.

**Verification.**
```bash
uv run --locked pytest tests/integration/catalog/test_reference_lists.py tests/integration/api tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.5.1 Cash in a currency that wasn't used before

**Goal.** A person can record an exchange, income, a fee, a tax, a balance and a rate in a currency they have never used, by naming the currency.

**Prerequisites.** Step 5.5. [ADR-0028](decisions/0028-a-currency-beside-the-asset-id.md). Open decision #25.

**Scope.**
- In: `currency` beside `asset_id` in the commands below, in `POST /operations` and in a correction's `replace`.
- Out: `transfer`, `restrict`, `release` and `related_asset_id`, which name what is there already; new currencies for an existing account; filters; the import's commit, which makes its fiat assets already.

**Files.** Changed: `src/ledger/schemas.py`, `src/ledger/service.py`, `src/portfolio/schemas.py`, `src/portfolio/service.py`, `src/api/openapi.py` (the version). Tests: `tests/integration/catalog/test_fiat_assets.py`, `tests/integration/ledger/test_operations.py`, `test_balance_snapshots.py`, `test_idempotency.py`, `tests/integration/portfolio/test_quotes.py`, `tests/unit/ledger/test_request_fingerprint.py`. `docs/contracts/portled-api-v1.json`. Docs: `api.md#ledger-and-portfolio` and Spec additions, `accounting.md#operation-variants` and `#idempotency`.

**Implementation requirements.**
- **Where it stands:**

  | Body | Place |
  |---|---|
  | `fx` | `debit`, `credit` |
  | `interest`, `dividend` | the operation itself, `components.gross`, each of `components.withholding` and `components.fees` |
  | `fee`, `tax_withheld` | the operation itself |
  | `transfer`, `fx`, `buy`, `sell` | each of `fees` |
  | `POST /balance-snapshots` | the snapshot itself |
  | `POST /quotes` | the quote itself: the currency that is priced. `{"currency": "USD", "quote_currency": "GEL", "price": "2.70", …}` says that 1 USD is 2.70 GEL. |

- **Exactly one of the two**, with the refusals of `cash_in` at the field's own path, such as `fees.0.currency`. Every such field at fault is named in one answer. A quote of a currency in itself gets `same_currency` at `quote_currency`, before any asset is made.
- **All currencies of a command in one call** of `ensure_fiat_assets`, with those of a `buy`, a `sell` and their fees together, right after the idempotency key is claimed and before any other lock. Two calls in one transaction could take two currencies in opposite orders and deadlock with another command.
- **The rule of "one of the two" stands once**, for all bodies, `cash_in` and `cash_out` included.
- **Fingerprints.** `currency` is excluded from the dump when it is `None`, as `related_asset_id` is. `cash_in` and `cash_out` keep the dump they have, `null` included. Some request models build their command from their own dump (`FxLeg.leg`, `DisclosedAmount.disclosed`): name the fields there.
- Commands, payloads, plans and answers keep the asset's ID.

**Tests to write first.**
- Integration, `test_fiat_assets.py`: a new owner with an account in GEL records, each in a currency never used before, both legs of an `fx`, an `interest` and a `dividend` with every component, a `fee`, a `tax_withheld`, an itemised fee of a `transfer`, an `fx`, a `buy` and a `sell`, a balance snapshot, and a quote. Each gives one fiat asset per currency, and the answer names it.
- **Refused commands make nothing:** for each of them, a refusal of the body, of the plan, of the invariants and of a foreign account leaves the owner's list of assets as it was.
- **Concurrency**, as [Concurrency tests](testing.md#concurrency-tests) does it: a quote, a snapshot and an exchange that need the same new currency at once give one asset. Two exchanges at once, USD to GEL and GEL to USD, for an owner who has neither, both succeed, 20 times.
- Refusals: both, neither, an unknown code, at each place, with its path; several at once in one answer.
- Unit, `test_request_fingerprint.py`: the fingerprint of one full body of each type and place, as it is on `main` before this step, written down as a constant. Integration, `test_idempotency.py`: a key stored under it replays.
- The same body with `asset_id` and with `currency` posts the same payload and legs.

**Acceptance criteria.** The spec's `POST` rows for operations, balance snapshots and quotes. A01 to A06 pass unchanged.

**Done when.** The tests above pass, `tests/acceptance` passes unchanged, and the contract file has the addition at version 1.5.0.

**Verification.**
```bash
uv run --locked pytest tests/unit/ledger tests/integration/catalog tests/integration/ledger tests/integration/portfolio tests/acceptance tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.5.2 An operation in the form its correction takes

**Goal.** A client can open an operation, change one field and send the rest back as it got it, without translating a recorded payload.

**Prerequisites.** Step 5.5.1. [ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md). Open decision #26.

**Scope.**
- In: `facts` on `GET /operations/{id}`, and so in the `operation` that a correction answers with.
- Out: `payload`, which stays; `GET /operations`; how a correction works, the new lot of a corrected `buy` included.

**Files.** New: `tests/integration/ledger/test_operation_facts.py`. Changed: `src/ledger/schemas.py`, `service.py`, `repository.py`, `src/api/openapi.py` (the version, and the reference to the request's schemas), `tests/integration/api/test_openapi.py`, `docs/contracts/portled-api-v1.json`. Docs: `api.md#ledger-and-portfolio` and Spec additions, `accounting.md#corrections`.

**Implementation requirements.**
- **From the payload to the request:** the payload is read back into its core `Command`, whose defaults stand for fields that were added later, and the command into the request model of its type. A `match` over the twelve commands does the second part, so the type checkers fail when one is missing.
  - `buy`: `trade_currency` is the code of its asset. `sell`: `currency` is the code of the asset `cash_asset_id` names, read with the operation. Everything else keeps its name, and cash is named by `asset_id`.
  - Numbers go through `DecimalStr`, never as the payload's text: JSON of a `Decimal` may have an exponent there.
- **Which revision:** the current one, or for a voided operation the last one before it that isn't a void. The original never is one, so there always is one.
- **The field** is always in the answer of `GET /operations/{id}`. It isn't required in the schema, because an old answer that an `Idempotency-Key` replays lacks it, as with `evidence`.
- **The contract's schemas keep their names.** `facts` refers to the schemas that the body of `POST /operations` has. FastAPI makes `…-Input` and `…-Output` twins of a model used both ways, which would rename published schemas. The test of step 5.1 fails on such a name.
- `docs/api.md` says what sending it back does and doesn't change, with the two exceptions of [ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md).

**Tests to write first.** Integration, `test_operation_facts.py`:
- **The round trip.** For each of the twelve types, with every optional field set and again with none: read the operation, send `facts` as `replace`, read it again.
  - `facts` is the same. The new revision's payload equals the old one's. `type`, `status`, `occurred_on`, every leg with its components and lots, the evidence, the related operation and every position are the same.
  - `revision` is one higher, and the reason is the one sent. The answer's `balances` have `before` equal to `after`.
  - The one exception: the lot of a `buy`, which has a new ID and otherwise the same facts.
- The list of types and of optional fields comes from the request models, so a new one fails the test until it has a case.
- A quantity of `0.0000001` comes back as it was sent.
- **Posted by an import:** the same round trip for one of each type that a commit posts, among them a joined exchange, a joined transfer with a fee taken on the way, a pending transfer, a completed one, income with components, and a restriction. The evidence stays linked.
- After two corrections, `facts` is the latest. After a void, it is what was stated before, also after a second void. Sent back as `replace`, it makes the operation active, with the legs it had. Sent to `POST /operations`, it posts a new one.
- A `buy` whose lot was sold from: `facts` as `replace` gets `409 lot_allocation_conflict`, as any correction of it does today.
- Boris gets `404`. An answer replayed from before this step still validates against the contract.

**Acceptance criteria.** The spec's `replace` "with the full replacement". `test_a10_corrections_recovery.py` passes unchanged.

**Done when.** The tests above pass, `tests/contract/test_public_contract.py` with its test of the schema names among them, no schema of the contract has another name than before, and the file has the addition at version 1.6.0.

**Verification.**
```bash
uv run --locked pytest tests/integration/ledger tests/integration/imports/test_commit.py tests/integration/api tests/acceptance/test_a10_corrections_recovery.py tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.6 What an import needs from its owner

**Goal.** The list of imports tells, for each statement, whose accounts it covers, for which period, and how many items still need a decision. A client can page through just those.

**Prerequisites.** Step 5.5.2. [ADR-0026](decisions/0026-stored-counts-of-an-imports-items.md). Open decision #24.

**Scope.**
- In: `item_counts`, `accounts` and `period` on `GET /imports` and `GET /imports/{id}`; `clear` on every item; the filter `needs_decision` on `GET /imports/{id}/items`; what is stored for them, and a revision that fills it in.
- Out: coverage and checks on `GET /imports/{id}`; any change to the rule itself or to the internal contract.

**Files.**
- New: revision `0027_clear_items_and_counts.py`, `tests/integration/imports/test_item_counts.py`, `tests/integration/db/test_upgrade_to_0027.py`, `test_downgrade_to_0026.py`.
- Changed in `src/imports/`: `core/commit.py`, `commit.py`, `drafts.py`, `jobs.py`, `repository.py`, `review.py`, `routes.py`, `schemas.py`, `service.py`, `tables.py`. `src/api/openapi.py` (the version). Tests: `tests/unit/imports/test_commit_rules.py`, `tests/integration/imports/test_review.py`. `docs/contracts/portled-api-v1.json`.
- Docs: `api.md#documents-and-review` and Spec additions, `import-pipeline.md#review`, `data-model.md#imports`.

**Implementation requirements.**
- **The fields** of an import, in the list and alone:

  | Field | Value |
  |---|---|
  | `item_counts` | `{total, clear, needs_decision, decided}`, or `null` until the current extraction has completed. The last three add up to `total`. Withdrawn items don't count. |
  | `accounts` | Each account the document names, by `ref`: `{ref, label, number_tail, currency, institution_hint, account_id}`. `account_id` is the owner's account it is mapped to, or `null`. Empty until the extraction has completed. A ref that only the owner added at review (`owner:<uuid>`) isn't among them. |
  | `period` | `{start, end}`, dates, either of them `null` if unknown. `null` if neither is known. |

- **`clear`** on an item is `true` when it has no decision yet and the commit would take its proposal: it has one, it has no blocking issue, no re-extraction changed it, and the same holds for the leg its proposal joins it to. A decided or withdrawn item has `false`, so the items agree with the counts.
- **One rule.** `imports/core/commit.py::units` holds it today. Move the test for one undecided item and its partner into a pure function there, and call it from `units` and from the function that stores its result. The commit behaves as before.
- **Its result is stored**, by one repository function: `is_clear` on each item where it changed, and the counts on the attempt. It is called last in each transaction that can move them: a completion, a review change, a refused commit that saved new proposals, and a commit, after which every item is `decided`. A re-extraction leaves the import without a current attempt, so without counts.
- **The filter** `needs_decision=true` on `GET /imports/{id}/items` gives the items that are pending and not clear, in the document's order, with today's `limit` and `cursor`. `false` gives the others. It combines with `kind` and `status`. It is a condition on the two stored columns, so it needs neither the rule nor the partner, which may be on another page. The partial index `draft_items (owner_id, attempt_id, seq, id) WHERE status = 'pending' AND NOT is_clear` lets a page read only what it shows.
- **The list stays cheap.** The counts and the period are columns of the attempt's row, which the list joins already. The accounts of a whole page come from one more statement, by an array of attempt IDs. So a page takes the same number of statements whatever it holds, and reads no draft item. The two statements run in one `REPEATABLE READ` transaction.
- **The period** is the document's own, `document.period` of the completion, which is received and not stored today. Without one, it runs from the earliest `period_start` to the latest `period_end` of the sections.
- **`affected`** of a review change also lists an item whose `clear` changed only because the leg it is joined to did: the storing function returns every item it changed.
- **Revision 0027** adds the index and the columns. An attempt that hasn't completed has `NULL` counts and period, and an item that isn't its import's current one, or is decided, is not clear. It fills in the completed attempts and their items. The period comes from the stored sections, because the document's own was never kept. Its SQL sees every owner's rows as revision 0025's downgrade does. The runtime role's grants on `import_attempts` cover the new columns. On `draft_items` it gets `UPDATE (is_clear)`, as revision 0023 granted the columns of a review.

**Tests to write first.**
- Unit, `test_commit_rules.py`: the rule, case by case: no proposal, a blocking issue, a warning, a changed item, a clear pair, a pair with one blocked leg. The existing tests of `units` pass unchanged.
- Integration, `test_item_counts.py`:
  - After each kind of change, every item's `clear` and the counts equal what the function gives for the whole draft worked out again: an extraction, a mapping that clears the whole statement, an edit that blocks one leg of a pair, each decision, a decision taken back by an edit, a refused commit that changed a proposal, a commit, a re-extraction.
  - `needs_decision=true`, in pages of one, gives exactly the pending items that aren't clear, in order, with a joined pair whose legs are on different pages and only one of them blocked: both are in it. Deciding or clearing an item takes it out of the next page. `false` gives the rest, and `kind` narrows either. A cursor goes on across a change.
  - With 2,000 items of which 3 need a decision, the last three among them, a page reads a few rows for each item it shows, as [Query plans](testing.md#query-plans) checks it.
  - An import whose `needs_decision` is 0 commits. One with 1 gets `409 unresolved_items`, naming that item.
  - `accounts` with and without a mapping, and without an account the owner added. The period of the document, of its sections, and of neither.
  - A queued and a failed import have `null` counts, no accounts and no period.
  - A list of 20 imports sends as many statements as a list of 2, and none of them names `draft_items`.
  - Boris sees nothing of Alice's.
- Integration, `test_upgrade_to_0027.py`: a database at 0026 holds attempts in review, committed, extracted again, joined pairs with and without a blocked leg, and an open attempt. After the upgrade, each item's `is_clear` and each count equal the function's result.

**Acceptance criteria.** The spec's "inferred accounts and period" in the row for `GET /imports/{id}`.

**Done when.** The tests above pass, `tests/acceptance` passes unchanged, and the contract file has the additions at version 1.7.0.

**Verification.**
```bash
uv run --locked pytest tests/unit/imports tests/integration/imports tests/integration/db tests/acceptance tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.6.1 One item, its place, and what became of it

**Goal.** A client can open one item by its ID, go to the next one that needs a decision after a place in the document, and follow an item of a recorded import to its record.

**Prerequisites.** Step 5.6. Open decision #28.

**Scope.**
- In: `GET /imports/{id}/items/{item_id}`; `after_seq` on `GET /imports/{id}/items`; `record` on every item.
- Out: a way backwards; records by external ID; a route for one balance snapshot or one version of deposit terms; any change to the commit.

**Files.** New: `tests/integration/imports/test_items.py`. Changed in `src/imports/`: `drafts.py`, `review.py`, `routes.py`, `schemas.py`. `src/api/openapi.py` (the version), `tests/integration/api/test_openapi.py`, `docs/contracts/portled-api-v1.json`. Docs: `api.md#documents-and-review` and Spec additions, `import-pipeline.md#evidence-after-the-commit`, `data-model.md#imports`, which announces a column `result_target_id` that isn't needed.

**Implementation requirements.**
- **`GET /imports/{id}/items/{item_id}`** returns the item as the list shows it, the same schema with the same fields. It finds what the list can show: an item of the current extraction, or a withdrawn one of the extraction before. `404` for any other, for an item of another import, and for another owner's. After a [re-extraction](import-pipeline.md#re-extraction) the items have new IDs, so an old address gets `404`, unless the item was withdrawn.
- **`after_seq`**, a whole number from 0: only items whose `seq` is greater. It is a filter like the others: it combines with `kind`, `status`, `needs_decision` and `limit`, and with `cursor`, where both must hold. So `needs_decision=true&after_seq=37&limit=1` is the next item that needs the owner after place 37. An empty page means that none follows, and the client asks again from the start if it wants to go round. An `after_seq` past the end is no error. With `needs_decision`, the partial index of step 5.6 answers it.
- **`record`** is `{kind, id}`, or `null`. `kind` is `operation`, `balance_snapshot` or `deposit_terms`, as in a candidate's `target_kind`.
  - It names the record that the commit created from the item, or linked it to. Both legs of a pair name the same one. A receipt that completed a pending transfer names that transfer.
  - `null` until the import is committed, and for a skipped item.
  - **Read from the evidence links,** which the commit writes for every item it creates or links. Every item has evidence, so every such item has a link, and all of its links name one record. No column, migration or backfill is needed, and imports committed before this step have it too.
  - One statement for a page, by the array of its item IDs, and only for a committed import. `evidence_refs` and `evidence_links` are looked up by their unique indexes.
  - The record is named as it was at the commit. If the owner voided or superseded it since, the ID still leads to it, and it says so itself.

**Tests to write first.** Integration, `test_items.py`:
- **One item** equals its entry in the list, for a pending, a clear, a decided, a joined, a withdrawn and a committed one. `404` for an unknown ID, an item of another import of the owner, one of an extraction before that isn't withdrawn, while a re-extraction waits, and for Boris.
- **The place:** `after_seq` of 0, of the middle, of the last item and beyond it; with `needs_decision=true&limit=1`, a walk from each answer's `seq` meets every item that needs a decision once, in order, while each one is decided on the way. With `kind`, with `status=withdrawn`, and with a cursor. A negative number and text get `422`.
- **The record**, after a commit with a created operation of each kind, a joined exchange, a transfer with a fee on the way, a balance, terms, a link by the owner, a proposed link, a completed receipt and a skipped item: `record` leads to what `GET /operations/{id}`, `GET /balance-snapshots` or the account's terms show, and the IDs created are those of the commit's answer. It is `null` before the commit and for the skipped item.
- A voided operation, and an opening demoted since: the item still names it.
- An import committed by the code of before this step is no special case: the test reads one whose rows the commit wrote, and no other write happens.
- A page of 50 items of a committed import sends as many statements as a page of 2.

**Acceptance criteria.** The definition of done's way from an operation to its fragment now goes back as well.

**Done when.** The tests above pass, and the contract file has the additions at version 1.8.0.

**Verification.**
```bash
uv run --locked pytest tests/integration/imports tests/integration/api tests/acceptance/test_a07_unfamiliar_layouts.py tests/acceptance/test_a08_duplicates.py tests/contract
```

**Dependencies on portled-doc-extractor.** None.

### 5.7 A controlled extractor that runs against a local stack

**Goal.** With one command, anyone with Docker and this checkout can bring the synthetic statements on a throwaway stack to review, and no command of this repository can spoil a real statement.

**Prerequisites.** Step 5.6.1. [ADR-0027](decisions/0027-controlled-extractor-against-a-throwaway-stack.md).

**Scope.**
- In: the command, its image, its refusals, its tests in CI, and its documentation as an interface.
- Out: reading a document; a daemon; fixtures for new layouts; the extractor's own image, which stays with step 4.2.

**Files.**
- New: `tests/support/controlled-extractor` (the command, executable), `tests/support/controlled_extraction.py` (what runs in the container), `tests/support/controlled_extractor.Dockerfile` with its `.dockerignore`, `tests/unit/test_controlled_extraction.py`, `tests/integration/imports/test_controlled_extraction.py`, `tests/smoke/test_controlled_extraction.py`.
- Changed: `tests/support/controlled_extractor.py`, `pyproject.toml` and `uv.lock` (a dependency group with the image's one library, `httpx2`, which `dev` includes), `.github/workflows/ci.yml` (hadolint and shellcheck), `AGENTS.md#checks`.
- Docs: `testing.md#controlled-extractor`, the marker table and the smoke tests, `operations.md#ci-workflow`.

**Implementation requirements.**
- **The interface**, documented in `docs/testing.md`. Another repository's CI relies on it.

  | | |
  |---|---|
  | Command | `tests/support/controlled-extractor <compose-project>`, from any folder. It needs Docker and nothing else. |
  | Environment | It reads no variable of its own, no `.env` and no secret from the caller. Docker's own variables, such as `DOCKER_HOST`, work as usual. |
  | Standard output | One JSON object per line for each job it claimed: `{"import_id", "statement", "stage"}`. `statement` is the recording's name, or `null` for an unknown file. `stage` is `review`, `failed` or `queued`. |
  | Standard error | Progress and errors, in words. Never a token, a secret, a presigned URL, a file name or document text. |
  | Exit status 0 | The queue is empty, and every file was known. Also when there was nothing to do. |
  | 1 | Something else went wrong, such as an answer that isn't the contract's. Every job it held was released. |
  | 2 | Refused before anything was claimed: a missing or extra argument, or a project that isn't a running throwaway one |
  | 3 | The queue is empty, but some files had no recording. They are `queued` again. |

- **The refusals and the handling of an unknown file** exactly as [ADR-0027](decisions/0027-controlled-extractor-against-a-throwaway-stack.md) says. The name is checked first, before Docker is called. Held leases are kept alive with heartbeats, and released on every way out, SIGINT and SIGTERM included.
- **The network** is the one on which the project's API answers to `portled-api`, so the command also works with the [override beside a running stack](testing.md#end-to-end-tests-with-keycloak).
- **Only the contract.** `controlled_extraction.py` uses `ControlledExtractor`, and imports nothing from `src`. Asserts in `run()` become errors that end in a release, because an optimised Python drops asserts.
- **The account.** For a recording that names exactly one account, `suggested_account_id` becomes `hints.account_id` of the job's context, if it has one. So a statement uploaded for an account arrives mapped.
- **The image** is built from the Python image and the uv version that `deploy/docker/Dockerfile` pins, runs as its own user, and holds no recording's private twin: `tests/fixtures/private/` never enters its build context. CI lints its Dockerfile, and the script with the shellcheck in the pinned actionlint image.
- **What a caller can count on**, as a table in `docs/testing.md`:

  | Statement in `tests/fixtures/statements/` | After the command |
  |---|---|
  | `bank_a_deposit_gel.xlsx`, uploaded with the `account_id` of a GEL term deposit opened on 2026-10-01 | `review`, and all four items are clear. Without the hint, one mapping clears them. |
  | `ambiguous_currency.csv` | `review`, and every item needs a decision |
  | `bank_c_card_eur.pdf` | `review`. The evidence has pages 1 and 2, each with a `bbox` in PDF points from the bottom left. |
  | `password_protected.pdf` | `failed` with `password_protected` |

  The recording of `bank_c_card_eur.pdf` has its boxes already. On 2026-12-24 they were compared with the positions of the text in the file's content streams, and enclose them. So no new recording is needed.

**Tests to write first.**
- Unit, `test_controlled_extraction.py`:
  - No argument, two arguments and `portled` exit with 2, with a stand-in `docker` first in `PATH` that fails the test if it is called.
  - Every file in `tests/fixtures/statements/` has a recording, and no two have the same SHA-256.
  - The suggestion: one account with a hint, two accounts, no hint.
- Integration, `test_controlled_extraction.py`, over the real internal API:
  - Known files of two owners reach `review` or `failed` as recorded.
  - An unknown file, first in the queue, is never downloaded, and doesn't stop those behind it. Afterwards its import is `queued`, with no technical failure, no chunk and the same `next_claim_at`, and a second extractor can claim it.
  - An answer of `500` in the middle of a run releases every held job, and sends no `fail`.
- Smoke, `tests/smoke/test_controlled_extraction.py`, on the throwaway stack, with the command itself:
  - Alice uploads the four statements above and one unknown file. The command exits with 3 and prints five lines. The API then shows what the table says, with the counts of step 5.6. The unknown file still downloads.
  - The output holds no secret, URL or file name.
  - A project that doesn't exist exits with 2.

**Acceptance criteria.** None new. A07 and A16 still wait for the extractor's image in step 4.2: this command doesn't replace it.

**Done when.**
- The tests above pass, the smoke tests in CI's `image` job.
- On a throwaway stack made only from the documentation, on a machine or in a shell without uv and Python, the command brings the four statements to the states in the table. The report shows its output.
- `docker run --rm --entrypoint find portfolio-ledger:local / -name '*controlled*' -not -path '/proc/*'` prints nothing: the API's image has none of it.

**Verification.** The commands of [End-to-end tests with Keycloak](testing.md#end-to-end-tests-with-keycloak), and:
```bash
uv run --locked pytest tests/unit/test_controlled_extraction.py tests/integration/imports/test_controlled_extraction.py tests/contract
hadolint tests/support/controlled_extractor.Dockerfile
tests/support/controlled-extractor portled; echo $?   # refuses, 2
```

**Dependencies on portled-doc-extractor.** None. Its recorded output replaces the hand-written recordings once it exists (open decision #19).

---

## Step migration from the previous plan

Every step of the earlier Stages 3 and 4 has a destination. "Extractor" means [portled-doc-extractor's plan](extractor-requirements.md#suggested-build-plan).

| Earlier step | Destination | What moved where |
|---|---|---|
| 3.1 Intake and private download | **3.2** | Object storage replaces the volume and `LocalFileStore` ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)). `files sweep-orphans` becomes `storage sweep` and `storage verify`. The A11 and A12 file parts stay. |
| 3.2 Worker runtime and leases | **3.1**, **3.3**, **3.4**, extractor E1 | Removing the stub and the role's privileges: 3.1. The claim function, now run by `portled_api`: 3.3. Lease renewal by token, the stage machine, retries with backoff, `failed` with a reason: 3.4. The entry point, signal handling and polling loop: extractor E1. The housekeeping loop: `storage sweep` (3.2). A14's worker part: 3.3. |
| 3.3 CSV, XLSX and XLS readers | Extractor E2 | All of it. The failure reasons reach the API through `fail` (3.4). |
| 3.4 PDF reader with OCR | Extractor E3 | All of it, with the OCR marker, `PORTLED_REQUIRE_OCR_TESTS` and the in-image OCR test. This repository proves the image end to end at 4.2. |
| 3.5 Extraction agent and chunk persistence | Extractor E4, **3.5**, **3.3**, **3.4** | `DocumentDraft`, instructions, tools, chunking, carry context and the controlled model: extractor E4. Chunk persistence, attempts and the final merge: 3.5. The consent check: 3.3 at claim, 3.4 at heartbeat. A10's worker part: 3.5. |
| 3.6 Validation checks | **3.6**, **3.6.2**, extractor E5 | The checks of the structured data and reconciliation: 3.6, as 3.6.2 leaves them. Every check against the source, OCR confirmation and the bounded model retry: extractor E5 ([ADR-0024](decisions/0024-extractor-owned-source-checks.md)). |
| 3.7 Ledger matching | **3.7** | Unchanged. It runs inside `complete`. |
| 3.8 Review API | **3.8** | Unchanged. |
| 3.9 Atomic commit | **3.9** | Unchanged. |
| 3.10 Re-extraction with preserved decisions | **3.10** | The same endpoint. The new attempt starts at the next claim. |
| 3.11 Multi-format acceptance | **3.11**, extractor E7 | The acceptance tests here, with recorded results. The reading of each format: extractor E2, E3 and E7. |
| 3.12 Saved column mappings (deferred) | **3.12** (deferred) | Still deferred. Split between the API, which would store mappings, and the extractor, which would apply them. |
| 4.1 Image hardening | **4.1**, extractor image | The API image's hardening: 4.1. `HF_HUB_OFFLINE`, `OMP_NUM_THREADS`, the models and the 2.5 GB budget: the extractor's image. |
| 4.2 Compose smoke test and restart persistence | **4.2** | With the object store and the extractor's pinned image. `compose.ci.yaml` becomes `compose.extractor.yaml`. |
| 4.3 Full acceptance matrix and real-model evaluation | **4.3**, extractor E8 | A01–A16 here. `extraction-eval.yml` and `scripts/evaluate_extraction.py`: extractor E8. The report is committed here. |
| 4.4 README quickstart and handoff | **4.4** | With both repositories. |

**Requirements by owner.** The requirements of the earlier plan that changed hands, one by one:

| Requirement | Earlier | Now | Owner |
|---|---|---|---|
| `document-import-worker` and `src/worker/` | 0.1, 3.2 | Removed | API (3.1) |
| `portled_worker` and its grants | 0.3–2.11 | NOLOGIN, no privilege | API (3.1) |
| Originals on a shared volume (`PORTLED_FILES_DIR`) | 3.1 | A private S3 bucket | API (3.2) |
| `claim_import_job`, executed by the worker | 3.2 | `claim_extraction_job` and `job_lease_for_token`, executed by `portled_api` | API (3.3, 3.4) |
| Lease renewal and lost-lease abandonment | 3.2 | Lease tokens, heartbeats, `409 lease_lost` | API (3.4) and extractor (E1) |
| Retries with backoff, `worker_retries_exhausted` | 3.2 | `extraction_retries_exhausted`, classified by the API | API (3.4) |
| Format detection, CSV, XLS, XLSX, `xls_is_html` (open decision #6) | 3.3 | — | Extractor (E2) |
| Docling, Tesseract `eng+rus+kat`, CPU torch, models at build time ([ADR-0010](decisions/0010-docling-tesseract-cpu-torch.md)) | 3.4, 4.1 | — | Extractor (E3, image) |
| `DocumentDraft`, instructions, tools, chunking, carry context | 3.5 | Its wire form is the contract's `ChunkResult` | Extractor (E4); API stores it (3.5) |
| Model configuration, `PORTLED_EXTRACTION__*`, `ANTHROPIC_API_KEY`, default model (open decision #9) | 3.5 | The extractor's settings | Extractor (E4) |
| Controlled model in CI ([ADR-0012](decisions/0012-controlled-model-in-ci.md)) | 3.5 | The controlled extractor here ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)) | Extractor (E4); API (3.3–3.11) |
| Cloud processing consent (open decision #3) | 3.5 | Checked by the API at claim, heartbeat, renewal and chunk; obeyed by the extractor | API (3.3, 3.4) and extractor (E1) |
| Chunk persistence and resume | 3.5 | Chunks through the internal API; checkpoint in the claim | API (3.5) and extractor (E4) |
| Checks of values against the source | 3.6 | Once, in the extractor. The API only looks an excerpt up in its fragments. | Extractor (E5); API (3.6.2) |
| OCR correction confirmation, bounded model retry | 3.6 | — | Extractor (E5) |
| Reconciliation, `insufficient_data` | 3.6 | — | API (3.6) |
| Matching, review, commit, re-extraction | 3.7–3.10 | — | API |
| `tests/smoke/test_pdf_ocr_in_image.py` | 3.4 | The extractor's image test; this repository's `test_extractor_end_to_end.py` | Extractor; API (4.2) |
| `compose.ci.yaml` with `PORTLED_EXTRACTION__MODEL=controlled` | 4.2 | `compose.extractor.yaml` | API (4.2) |
| `extraction-eval.yml`, `scripts/evaluate_extraction.py` | 4.3 | — | Extractor (E8); report here (4.3) |
| Saved column mappings | 3.12 | — | Deferred |

---

## Stage demos

The demos are run by hand at the end of a stage. Each one has an automated twin in `tests/acceptance/`. They assume the Compose stack is running on `http://127.0.0.1:8000`.

### Stage 1 demo
Its automated twin is `tests/acceptance/test_stage1_identity_catalog.py`.

```bash
# 1. Invite alice and boris in Keycloak with the portled-user role
#    (operations.md#inviting-a-person). Put alice's access token in the file
#    "$TOKENS/auth-header" with the device grant, in a directory only you can
#    open (operations.md#getting-an-access-token), so it is never in a command
#    line. It lasts five minutes. Then:
API=http://127.0.0.1:8000/api/v1
curl -sS -H @"$TOKENS/auth-header" "$API/auth/me"
curl -sS -H @"$TOKENS/auth-header" -H 'Content-Type: application/json' \
  -d '{"name":"Bank A","type":"bank","country":"GE"}' "$API/institutions"
curl -sS -H @"$TOKENS/auth-header" -H 'Content-Type: application/json' \
  -d '{"kind":"term_deposit","label":"Term deposit 41","tracking_mode":"ledger","institution_id":"<id>","currencies":["GEL"]}' \
  "$API/accounts"
curl -sS -X PATCH -H @"$TOKENS/auth-header" -H 'Content-Type: application/json' \
  -d '{"terms":{"effective_on":"2026-10-02","maturity_on":"2027-10-02","rate":"4.00","rate_unit":"percent_per_year","compounding":"none","expected_payments":[{"due_on":"2027-10-02","amount":"80.00","currency":"GEL","kind":"interest"}]}}' \
  "$API/accounts/<deposit-id>"
curl -sS -X PATCH -H @"$TOKENS/auth-header" -H 'Content-Type: application/json' \
  -d '{"display_currency":"GEL"}' "$API/settings"
# 2. Repeat as boris and confirm he cannot see alice's IDs (each request returns 404).
```

### Stage 2 demo
Its automated twin is `tests/acceptance/test_stage2_manual_accounting.py`.

Continue from the Stage 1 demo as alice, and enter A01 by hand. A01 also needs her current account at Bank A, in USD and GEL:

```bash
H=(-sS -H @"$TOKENS/auth-header" -H 'Content-Type: application/json')
curl "${H[@]}" -d '{"kind":"bank","label":"Current","tracking_mode":"ledger","institution_id":"<id>","currencies":["USD","GEL"]}' \
  "$API/accounts"
curl "${H[@]}" "$API/assets?identifier=USD"   # and GEL: the IDs of her fiat assets
# 1. Opening snapshots of USD 1000 and GEL 0, at the end of 30 September:
curl "${H[@]}" -d '{"account_id":"<current-id>","asset_id":"<usd-id>","observed_on":"2026-09-30","quantity":"1000","purpose":"opening","source":"Bank A statement for September"}' \
  "$API/balance-snapshots"
curl "${H[@]}" -d '{"account_id":"<current-id>","asset_id":"<gel-id>","observed_on":"2026-09-30","quantity":"0","purpose":"opening","source":"Bank A statement for September"}' \
  "$API/balance-snapshots"
# 2. The conversion of 1000 USD into 2700 GEL:
curl "${H[@]}" -d '{"type":"fx","debit":{"account_id":"<current-id>","asset_id":"<usd-id>","amount":"1000","booked_on":"2026-10-01"},"credit":{"account_id":"<current-id>","asset_id":"<gel-id>","amount":"2700","booked_on":"2026-10-01"}}' \
  "$API/operations"
# 3. The same-day transfer of 2000 GEL to the deposit:
curl "${H[@]}" -d '{"type":"transfer","from_account_id":"<current-id>","to_account_id":"<deposit-id>","asset_id":"<gel-id>","quantity":"2000","sent_on":"2026-10-02","received_on":"2026-10-02"}' \
  "$API/operations"
# 4. The interest credit of 20 GEL:
curl "${H[@]}" -d '{"type":"interest","account_id":"<deposit-id>","asset_id":"<gel-id>","net_amount":"20","booked_on":"2026-10-31"}' \
  "$API/operations"
```

Then:
- `GET /positions?as_of=2026-10-31` shows 0 USD, 700 GEL and 2,020 GEL. The deposit's `history_status` is `unanchored`, because its opening day is unknown.
- `GET /portfolio/summary?as_of=2026-10-31&currency=GEL` shows a `known_total` of `2720.00`.
- After `PATCH /accounts/<current-id> {"closed_on":"2026-11-30"}`, a `cash_in` there dated 2026-11-30 is posted, and one dated 2026-12-01 gets `422 account_closed` at `booked_on`. `GET /operations?account_id=<current-id>` still lists its history.
- As boris, `GET /positions?as_of=2026-10-31` is empty, and alice's account gets `404`.

### Stage 3 demo
Its automated twin is `tests/acceptance/test_stage3_documents.py`.

1. Get an access token, and enable cloud processing with `PATCH /settings {"allow_cloud_processing": true}`.
2. With the extractor stopped, upload: `curl -H @"$TOKENS/auth-header" -F file=@tests/fixtures/statements/bank_a_deposit_gel.xlsx "$API/imports"`. `GET /imports/{id}` shows `queued`, `GET /imports/{id}/file` returns the same bytes, and `/health/ready` is `200`.
3. Start the extractor once, in its own project: `docker compose run --rm extractor --drain`, with its controlled model unless you choose a real one. It exits when the queue is empty.
4. `GET /imports/{id}` now shows `review`. Inspect the items with `GET /imports/{id}/items`.
5. Create the statement's account, a `term_deposit` in GEL at Bank A opened on 2026-10-01, and map it with `PATCH /imports/{id}/items/{item_id} {"account_id": "<account-id>"}` on any item. It applies to the whole import.
6. Commit with `POST /imports/{id}/commit {"expected_revision": <revision>}`, the revision `GET /imports/{id}` shows. Every item takes its proposal: four are created. `GET /positions?as_of=2026-10-31` shows 2,020 GEL at the account.
7. Open the operation with `GET /operations/{id}` and follow its evidence to `GET /imports/{id}/file`.

### Stage 5 demo
Run it on a throwaway project, never on the stack you keep: step 3 takes every job in the queue. `tests/smoke/test_web_client_sign_in.py` and `tests/smoke/test_controlled_extraction.py` are its automated twins.

1. Start the project and invite alice, as [testing.md](testing.md#end-to-end-tests-with-keycloak) and [operations.md](operations.md#inviting-a-person) say. `GET /currencies` and `GET /countries` fill the choices for her first bank and account.
2. Create a `term_deposit` in GEL at Bank A opened on 2026-10-01. Upload `bank_a_deposit_gel.xlsx` with its `account_id`, then `ambiguous_currency.csv` and `password_protected.pdf` without one.
3. Run `tests/support/controlled-extractor <project>`. It prints three lines and exits with 0.
4. `GET /imports?order=desc` lists the three from the newest on. The deposit's statement has the period of October 2026, its account mapped, and four of four items clear. The ambiguous one says how many items need a decision, and the third why it failed.
5. Commit the deposit's statement. `GET /portfolio/summary?as_of=2026-10-31&currency=GEL&group_by=country&holdings=true` lists the deposit with a `value` of `2020.00` and the `group_key` `GE`.

---

## Acceptance matrix

Every criterion in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) has one owning test file. "Layer" says what the test runs against. The extractor's own scenarios, such as reading each format, are in its plan.

| ID | Scenario | Delivered by steps | Test | Layer |
|---|---|---|---|---|
| A01 | Bank A: FX, deposit, interest | 2.4, 2.10 | `tests/acceptance/test_a01_fx_deposit_interest.py` | HTTP + PostgreSQL |
| A02 | Broker B → Broker C → Broker D: transit, lots, restriction | 2.6, 2.7 | `tests/acceptance/test_a02_securities_transit_lots.py` | HTTP |
| A03 | Pension snapshots | 2.8, 2.10 | `tests/acceptance/test_a03_pension_snapshots.py` | HTTP |
| A04 | Crypto transfer with fee, rename | 1.6, 2.4 | `tests/acceptance/test_a04_crypto_transfer_fee.py` | HTTP |
| A05 | Backfill and adopting an earlier anchor | 2.8, 3.11 | `tests/acceptance/test_a05_backfill_adoption.py` | HTTP + controlled extractor |
| A06 | Changing the display currency | 1.8, 2.10 | `tests/acceptance/test_a06_display_currency.py` | HTTP |
| A07 | Unfamiliar layouts in every format | 3.5–3.11, 4.2; extractor E2–E7 | `tests/acceptance/test_a07_unfamiliar_layouts.py`, `tests/smoke/test_extractor_end_to_end.py` | HTTP + controlled extractor (+ the extractor's image) |
| A08 | Duplicates and the receiving leg of a transfer | 3.7, 3.9 | `tests/acceptance/test_a08_duplicates.py` | HTTP + controlled extractor |
| A09 | Concurrency and rollback | 2.5, 3.9 | `tests/acceptance/test_a09_concurrency_rollback.py` | `live_server` + PostgreSQL |
| A10 | Corrections and extraction recovery | 2.9, 3.4, 3.5 | `tests/acceptance/test_a10_corrections_recovery.py` | HTTP + controlled extractor |
| A11 | Closed account history and file access | 2.11, 3.2 | `tests/acceptance/test_a11_closed_account_access.py` | HTTP + object store |
| A12 | Isolation through the API and the extraction service | 1.6, 1.7, 2.4, 2.11, 3.2–3.9 | `tests/acceptance/test_a12_api_worker_isolation.py` | HTTP + controlled extractor |
| A13 | Access lifecycle, people and the service | 1.2–1.4, 2.11, 3.3, 5.2 | `tests/acceptance/test_a13_access_lifecycle.py`, `tests/smoke/test_oidc_end_to_end.py`, `tests/smoke/test_web_client_sign_in.py` | HTTP + stand-in provider; Keycloak |
| A14 | Isolation in PostgreSQL | 1.1, 2.1, 3.1, 3.3 | `tests/acceptance/test_a14_postgres_isolation.py` | PostgreSQL under runtime roles |
| A15 | Build and startup | 0.6, 0.7, 4.1, 4.2 | `tests/smoke/test_a15_compose_smoke.py` + `ci.yml` | Compose + built image + the extractor's image |
| A16 | The extraction service offline, and recovery | 3.2, 3.4, 3.5, 3.6, 4.2 | `tests/acceptance/test_a16_extractor_offline.py`, `tests/smoke/test_extractor_end_to_end.py` | HTTP + object store + controlled extractor (+ the extractor's image) |

`tests/smoke/test_extractor_end_to_end.py` doesn't exist yet: it waits for the extractor's published image ([step 4.2](#42-integration-smoke-tests-and-restart-persistence)).

The test file of A12 keeps its name, `test_a12_api_worker_isolation.py`, so its history stays in one place.

---

## Handoff checklist

The spec requires a handoff ([§1](../portfolio-ledger-spec-en.md#1-assignment-for-the-coding-agent), [§8 Definition of done](../portfolio-ledger-spec-en.md#8-acceptance-criteria)). Copy this template into `docs/handoff.md` at step 4.4:

- [ ] **Startup commands** that were actually run, with their output (Compose up, the extractor's start, inviting a person in Keycloak, first sign-in).
- [ ] **Checks actually run:** for each check in the spec's table, the command, the result, and a link to the CI run.
- [ ] **Verified commit:** the SHA, the CI run URL and the image build result, including the image ID and size.
- [ ] **The extractor tested with it:** its image digest, its release and the contract version both sides used.
- [ ] **Supported formats:** CSV, XLS (BIFF), XLSX, text PDF and scanned PDF, plus known exclusions such as HTML disguised as XLS, as the extractor's handoff states them.
- [ ] **Model usage:** which checks used controlled responses (all of this repository's), which ones called the real model (the extractor's evaluation, with the model's name and version), and what was observed.
- [ ] **Extraction evaluation:** dataset size, model, missed and spurious items, per-field accuracy, evidence accuracy, manual edits, duration and cost, from the extractor's report.
- [ ] **Offline operation:** the result of A16, and of a manual run with the extractor stopped and then started in drain mode.
- [ ] **Definition-of-done walkthrough:** fresh clones, READMEs only, two users, A01, a committed reviewed statement, and the supporting fragment opened from the operation.
- [ ] **Outstanding limitations** and the open decisions below, with their status.

---

## Open decisions and additions to the spec

Each item below has a working default that the plan builds on. The user, as product owner, can confirm or override it before the step named.

| # | Decision | Default in this plan | Decide before |
|---|---|---|---|
| 1 | `POST /imports/{id}/reextract` endpoint, which is not in the spec's table | Add it. Without it there is no way to trigger the [re-extraction behaviour that §6 requires](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy). | 3.10 |
| 2 | `adopt_as_opening` flag on `POST /balance-snapshots` | Add it. It is the explicit owner action that A05 needs. | 2.8 |
| 3 | `allow_cloud_processing` owner setting | Add it, defaulting to **false**. §6 says external inference is used only when the owner selects cloud processing. The API checks the current value at every claim, heartbeat, URL renewal and chunk of an extractor with an external model. The README quickstart turns it on. | 3.3 |
| 4 | `allow_negative` account flag | Add it, defaulting to **false**. A09 needs over-debits rejected. Overdraft and margin accounts can opt in. | 2.5 |
| 5 | `csrf_token` field on `GET /auth/me` for session callers | Withdrawn: [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md) removed sessions. `GET /auth/me` returns `issuer` and `subject` instead. | — |
| 6 | "XLS" files that are really HTML or SpreadsheetML | The extractor rejects them with `xls_is_html`, and the owner is told to save as XLSX or CSV. Moved to the extractor's plan. | Extractor E2 |
| 7 | How long idempotency keys are kept | Indefinitely in v1. A purge job comes later. | 2.5 |
| 8 | Business dates | Dates are calendar dates as stated in the statement, with no time-zone conversion. `recorded_at` is UTC `timestamptz`. | 2.1 |
| 9 | Default extraction model | `anthropic:claude-opus-5-5` at effort `high`, configured in the extractor. Whether a cheaper model is good enough is decided from the extractor's evaluation. | Extractor E4 |
| 10 | The local S3-compatible store | Garage, single node. SeaweedFS if Garage fails a requirement in step 3.2 ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)). Production may use any store with the [operations the API needs](operations.md#object-storage). | 3.2 |
| 11 | The S3 client library | `boto3`, called through `run_in_threadpool`, behind `OriginalStore`. An async client is an alternative if uploads ever block the event loop measurably. | 3.2 |
| 12 | `Idempotency-Key` on `POST /imports` | Add it, optional. It makes an upload with an unknown commit outcome safe to retry. | 3.2 |
| 13 | How two PCs are connected | **Open, no default.** The options: a private network such as WireGuard; the LAN with TLS from a private CA; public HTTPS, possibly with mTLS for `/internal/`. Every option keeps HTTPS on every hop ([architecture.md](architecture.md#separate-pcs)). | The first deployment on two PCs |
| 14 | Dropping the `portled_worker` role | Keep it, with no login and no privilege, because revisions 0001 to 0015 grant to it. Drop it only when a new baseline replaces those revisions. | A future baseline |
| 15 | Retrying a failed import | Upload the same file again, which makes a new import of the stored file. No requeue endpoint in v1. | 3.4 |
| 16 | Lease and retry defaults | A 120-second lease with a heartbeat every 40 seconds; 5 consecutive technical failures; backoff from 30 seconds to 1 hour. Revisit with the [queue metrics](operations.md#job-queue-metrics-and-scaling). | 3.4 |
| 17 | The extractor's polling backoff | 2 seconds, doubling to 60 seconds when the queue is empty ([extractor-requirements.md](extractor-requirements.md#operating-modes)). | Extractor E1 |
| 18 | How the extractor authenticates its client | A client secret on one PC. Signed JWT (`private_key_jwt`) on separate PCs. | The first deployment on two PCs |
| 19 | Where the controlled extractor's recordings come from | Hand-written from the synthetic fixtures until the extractor produces them, then its real output ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)). | 3.5 |
| 20 | The public contract as a file, and what `info.version` means | Decided by the architect: `docs/contracts/portled-api-v1.json`, from `1.0.0` on. `/openapi.json` names this version in place of the package's. The file has no `servers` and no `oidc` scheme, because both depend on the deployment. Five schemas with generated names get proper ones first. | 5.1 |
| 21 | `holdings` on `GET /portfolio/summary`, which is not in the spec's table | Decided by the architect: a boolean, off by default. Each entry is one of `GET /positions` with `value`, `available_value`, `reason`, `group_key` and its latest `statement`, reconciled ([ADR-0025](decisions/0025-holdings-in-the-portfolio-summary.md)). | 5.3 |
| 22 | `order` on `GET /operations` and `GET /imports`, and `include_voided` on `GET /operations` | Decided by the architect: `asc`, the default, or `desc`. A cursor belongs to its order. `include_voided` is off by default. With it, the filters by account, asset and lot also find an operation by what it stated last before its void. | 5.4 |
| 23 | `GET /currencies` and `GET /countries`, which are not in the spec's table | Decided by the architect: two arrays behind the access token, which a client may keep for a day. `XTS` and `XXX` are left out. | 5.5 |
| 24 | `item_counts`, `accounts` and `period` on `GET /imports` and `GET /imports/{id}`, `clear` on each item, and the filter `needs_decision` on `GET /imports/{id}/items`. The spec asks for the accounts and the period of one import. | Decided by the architect: add them to the list too, and store which items are clear and the counts ([ADR-0026](decisions/0026-stored-counts-of-an-imports-items.md)). | 5.6 |
| 25 | `currency` beside `asset_id` in an `fx` leg, income and its components, a `fee`, a `tax_withheld`, an itemised fee, a balance snapshot and a quote | Decided by the architect: exactly one of the two, as in `cash_in`. The fiat asset is made in the command's transaction ([ADR-0028](decisions/0028-a-currency-beside-the-asset-id.md)). | 5.5.1 |
| 26 | `facts` on `GET /operations/{id}` | Decided by the architect: the current facts in the schema of `POST /operations`, and for a voided operation the ones it stated last ([ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md)). | 5.5.2 |
| 27 | The reason codes in the contract file | Decided by the architect: a named `enum` for each place, and a field that also takes any other string. Codes that only `/internal/v1` gives are left out. | 5.1.1 |
| 28 | `GET /imports/{id}/items/{item_id}`, `after_seq` on the list of items, and `record` on each item | Decided by the architect: `after_seq` is a filter by place, and `record` is read from the evidence links that the commit writes. | 5.6.1 |

## Risks

| Risk | Mitigation | Details |
|---|---|---|
| The contract drifts between the two repositories | One owner (this repository); additive minor versions with the API shipped first; contract tests on both sides; the extractor's image pinned by digest in this repository's CI | [ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md), [testing.md](testing.md#contract-tests) |
| A presigned URL leaks | A few minutes, never past the lease; one object; never stored or logged; HTTPS between PCs | [security.md](security.md#presigned-urls) |
| The database and the object store disagree | Row first, then object; a sweep with a grace period; `storage verify` after a restore; backups in the right order | [import-pipeline.md](import-pipeline.md#storage-recovery) |
| A stale or duplicate extractor corrupts a job | Hashed lease tokens with fencing; chunk digests; one merge per attempt under unique keys | [import-pipeline.md](import-pipeline.md#jobs-leases-and-retries) |
| Polling load, or a queue no extractor drains | Bounded backoff; metrics that tell capacity from coordination; no broker without measurements | [operations.md](operations.md#job-queue-metrics-and-scaling) |
| Stage 3 waits for the extractor | The controlled extractor drives every API step; the extractor's image joins only at 4.2 | [ADR-0023](decisions/0023-controlled-extractor-in-ci.md) |
| A large extractor image, OCR not exercised in CI | The extractor's own budget, CI and in-image test | [extractor-requirements.md](extractor-requirements.md#image) |
| RLS context leaking through pooled connections | Only transaction-local `set_config` is used; sessions come only from the unit of work; pool-reuse test, now with consecutive jobs | [data-model.md](data-model.md#owner-context-per-transaction) |
| Ambiguous lot attribution | No FIFO default; flagged `unresolved` for review; resolved later by a correction | [accounting.md](accounting.md#lots-and-cost-lineage) |
| Decimal precision for crypto | `NUMERIC(38,18)`; input with more than 18 decimals rejected; rounding only on output | [data-model.md](data-model.md#conventions) |
| Unreliable model output | The extractor verifies every value against the source, with a bounded retry; the API checks structure, bounds, citations and arithmetic; the owner reviews everything beside its excerpt; a separate real-model evaluation. An invented value the extractor misses is caught only by reconciliation or the owner. | [extractor-requirements.md](extractor-requirements.md#source-validation), [import-pipeline.md](import-pipeline.md#validation-checks), [ADR-0024](decisions/0024-extractor-owned-source-checks.md) |
| Delayed revocation of access tokens | Five-minute tokens; `users disable` ends access at the next request; refresh-token rotation; disabling the extractor's client stops new service tokens | [security.md](security.md#revocation) |
| An identity provider outage | Keys cached and used up to an hour past their lifetime; `503` and recovery without a restart | [security.md](security.md#signing-keys) |
| Prompt injection through document text | Document text is treated as data; tools are read-only; the extractor has no path to the ledger; the application owns every write | [security.md](security.md#llm-data-handling-and-prompt-injection) |
