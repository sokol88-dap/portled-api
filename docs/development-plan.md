# Development plan

This is the ordered build plan for the Portfolio Ledger service. The behaviour it implements is defined in the [specification](../portfolio-ledger-spec-en.md). The design decisions behind each step are in the other documents in this folder.

- **Spec version:** 1.3, 4 December 2026
- **Plan status:** in progress. Stages 0 and 1 are done, with authentication rebuilt on Keycloak ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)). Steps 2.1–2.11 are done.

## How to use this plan

- The work runs in **five stages**. Stage 0 adds the foundation that the spec takes for granted. Stages 1–4 match the [spec's delivery sequence](../portfolio-ledger-spec-en.md#7-delivery-sequence-and-artifacts).
- Every step lists:
  - **Goal:** what the step achieves.
  - **Build:** the main pieces of work.
  - **Files:** the main modules or files touched.
  - **Done when:** a check you can run over HTTP, in the browser, or as a named test.
- Do not start a step until the previous step's *Done when* passes in CI.
- One pull request per step is the default. Two small adjacent steps can share one.
- The CI workflow from step 0.7 must stay green from then on. A failing check is never merged.
- Acceptance tests (`tests/acceptance/test_aNN_*.py`) are written **at the step that first delivers the behaviour** and extended later. They are not left until Stage 4.
- Update the status table in [docs/README.md](README.md) when a stage is finished.

```mermaid
flowchart LR
    S0["Stage 0<br/>Foundation"] --> S1["Stage 1<br/>Identity and catalog"]
    S1 --> S2["Stage 2<br/>Manual accounting"]
    S2 --> S3["Stage 3<br/>Documents"]
    S3 --> S4["Stage 4<br/>Build and acceptance"]
```

| Stage | Outcome you can demonstrate | Steps |
|---|---|---|
| 0. Foundation | `docker compose up` brings up an empty but healthy stack. CI runs every check. | 0.1–0.7 |
| 1. Identity and catalog | Two people sign in separately. Each one creates and closes accounts, changes preferences and versions deposit terms in their own portfolio. Migrations create the schema and row policies on an empty database. | 1.1–1.8 |
| 2. Manual accounting | Operations, transfers, lots, restrictions, balance observations, corrections and as-of queries all go through the shared ledger. A01–A06 pass. | 2.1–2.11 |
| 3. Documents | Upload, private download, background reading, typed extraction, validation, review and atomic commit work end to end. A07, A08 and A10 pass. | 3.1–3.11 (3.12 deferred) |
| 4. Build and acceptance | CI builds the image and smoke-tests it with Compose, PostgreSQL and the worker. A01–A15 pass. The handoff is written. | 4.1–4.4 |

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

### 3.1 Intake and private download
**Goal.** Original files are stored durably and privately, and every upload gets a job.

**Build.**
- Tables `stored_files` and `import_jobs`.
- An `OriginalFileStore` protocol with a `LocalFileStore` implementation, namespaced by owner.
- The intake order: write a temporary file, fsync, rename, then insert the rows ([ADR-0011](decisions/0011-file-then-row-intake.md)).
- `POST /imports` returns `202` with `import_id`, `stage` and a `Location` header.
- `GET /imports`, `GET /imports/{id}` and `GET /imports/{id}/file`.
- Re-uploads are detected on `(owner_id, sha256)`.
- `portfolio-ledger files sweep-orphans`.

**Files.** `imports/files.py`, `imports/tables.py`, `imports/service.py`, `imports/routes.py`

**Done when.**
- An upload and then a download return the same bytes.
- A request without credentials gets `401`, and Boris gets `404`. This is the file part of A11.
- When Alice and Boris upload identical bytes, they get independent imports. This is part of A12.

### 3.2 Worker runtime and leases
**Goal.** A background worker that claims jobs safely and resumes after a crash.

**Build.**
- The definer function `claim_import_job()`, which uses `FOR UPDATE SKIP LOCKED`.
- Lease renewal by token.
- The stage machine, retries with backoff, and `failed` with a reason code.
- The `document-import-worker` entry point, with signal handling and a housekeeping loop.
- The Compose `worker` service runs the real worker from this step on.

See [import-pipeline.md](import-pipeline.md#jobs-leases-and-retries).

**Files.** `imports/jobs.py`, `imports/core/stages.py`, `worker/main.py`, a migration

**Done when.** `tests/integration/worker/test_leases.py` passes:
- A job whose lease has expired is taken over by a second worker.
- Consecutive jobs for Alice and Boris on the same worker connection never mix owner context. This is the worker part of A14.

### 3.3 CSV, XLSX and XLS readers
**Goal.** Spreadsheets become fragments with exact source locations.

**Build.**
- Format detection by magic bytes.
- The CSV reader:
  - detects the encoding (charset-normalizer) and sniffs the delimiter
  - gives each fragment a locator of the form `rows:12`
- The XLSX reader (openpyxl, `read_only`, `data_only`) and the XLS reader (xlrd). Fragment locators look like `Deposit GEL!A8:D8`. The reader keeps the raw value and number format.
- Specific failure reasons: `unsupported_format`, `xls_is_html`, `password_protected`, `corrupt_file` and `empty_document`.

**Files.** `imports/readers/*`

**Done when.**
- `tests/unit/readers/` fixtures produce the expected locators and source values.
- A password-protected XLSX fails with a reason that tells the owner what to do, and so does a `.txt` file.

### 3.4 PDF reader with OCR
**Goal.** Text PDFs and scanned PDFs become fragments with page and coordinates.

**Build.**
- A Docling reader with Tesseract CLI OCR for the languages `eng+rus+kat`.
- Each fragment gets a page number, a bounding box, an `ocr` flag and a confidence value.
- Add Docling and CPU-only torch to the lockfile ([ADR-0010](decisions/0010-docling-tesseract-cpu-torch.md)).
- Install Tesseract and the language packs in the image, and download the Docling models at build time.
- The pytest marker `ocr`.

**Files.** `imports/readers/pdf_reader.py`, `pyproject.toml`, `deploy/docker/Dockerfile`

**Done when.** The text-PDF and scanned-PDF fixtures produce page and bbox fragments in two places:
- in CI, where `PORTLED_REQUIRE_OCR_TESTS=1` turns a skip into a failure
- inside the built image, through `tests/smoke/test_pdf_ocr_in_image.py`

### 3.5 Extraction agent and chunk persistence
**Goal.** A typed PydanticAI extraction that resumes chunk by chunk.

**Build.**
- The `DocumentDraft` model and instructions v1.
- `ExtractionDeps`, plus the read-only tools `read_fragments`, `read_unit` and `search_catalog`.
- Chunking with carry context.
- The tables `import_attempts`, `import_chunks`, `document_fragments`, `import_account_refs`, `draft_items` and `evidence_refs`.
- A final merge transaction that writes the draft items.
- The controlled model for CI ([ADR-0012](decisions/0012-controlled-model-in-ci.md)).
- The cloud-processing consent check.

See [import-pipeline.md](import-pipeline.md#extraction).

**Files.** `imports/core/draft.py`, `imports/core/chunking.py`, `imports/extraction/*`, `imports/pipeline.py`

**Done when.**
- A synthetic CSV reaches `checking` using the controlled model.
- The worker part of `test_a10_corrections_recovery.py` passes. The test stops the worker after it has saved the first chunk and starts it again. Progress resumes, and the evidence rows are identical to an uninterrupted run.

### 3.6 Validation checks
**Goal.** Python, not the model, decides whether each extracted value is supported by its source.

**Build.** `imports/core/checks.py`, `conventions.py` and `reconciliation.py`:
- Each cited value is matched against its excerpt.
- Dates, signs, currencies, decimal separators and fees are checked.
- Opening, movements and closing are reconciled per account and currency, or the result is `insufficient_data`.
- OCR corrections need confirmation.
- A model retry on a disputed fragment is bounded.

**Files.** `imports/core/checks.py`, `imports/core/conventions.py`, `imports/core/reconciliation.py`

**Done when.**
- Every issue code in [import-pipeline.md](import-pipeline.md#validation-checks) has a unit test.
- A processed job reaches `review` with the issues attached to its items.

### 3.7 Ledger matching
**Goal.** Duplicates and the matching side of a transfer are found within the owner's records only.

**Build.** `imports/core/matching.py` scores matches. Its repository queries run under the owner's RLS context. It matches on:
- external ID
- an exact re-upload
- the receipt of a pending transfer
- candidates with the same amount and date, which are never linked automatically
- the two sides of a transfer in the same document, which are merged into one item

**Files.** `imports/core/matching.py`, `imports/repository.py`

**Done when.**
- The candidate lists for A08 are correct before commit.
- In A12, Boris's import never offers Alice's records as candidates.

### 3.8 Review API
**Goal.** The owner reviews and decides on draft items.

**Build.**
- `GET /imports/{id}/items` filters by `kind` and status and uses a cursor.
- `PATCH /imports/{id}/items/{item_id}` accepts:
  - field edits
  - an account mapping, which applies to every item with the same `account_ref`
  - `create`, `link` with a target, or `skip` with a reason
- Each change bumps the revision and re-runs the affected checks and matching.

**Files.** `imports/service.py`, `imports/routes.py`, `imports/schemas.py`

**Done when.** `tests/integration/imports/test_review.py` passes:
- An ambiguous currency is resolved with `PATCH`.
- The import revision goes up by one.
- A `PATCH` with a stale `expected_revision` gets `409`.

### 3.9 Atomic commit
**Goal.** An approved batch is posted all at once or not at all, and only once.

**Build.** `POST /imports/{id}/commit` takes `expected_revision` and an `Idempotency-Key`.
- Items without a decision return `409 unresolved_items`.
- Everything happens in one transaction:
  - operations go through `posting_handler`
  - snapshots and terms are written
  - evidence links and `operation_sources` are written
  - `source_kind` and `import_job_id` are added to `operation_revisions` and `balance_snapshots`, so a revision or snapshot records the import it came from
  - the import is set to `committed` with its `commit_result`
- A second commit gets `409 import_already_committed`, even with a new key.
- `GET /operations/{id}` returns each piece of evidence with its file locator and excerpt.

**Files.** `imports/service.py::commit`, `ledger/posting_handler.py`

**Done when.**
- `test_a08_duplicates.py` passes.
- The commit part of `test_a09_concurrency_rollback.py` passes: a failure injected partway through the commit leaves the batch fully available for a retry.
- The [definition-of-done](../portfolio-ledger-spec-en.md#8-acceptance-criteria) path works: from an operation you can open its supporting fragment.

### 3.10 Re-extraction with preserved decisions
**Goal.** Extracting a document again keeps the owner's earlier decisions where the evidence has not changed.

**Build.**
- `POST /imports/{id}/reextract`, an addition to the spec, which takes `expected_revision`.
- `imports/core/rediff.py` compares fingerprints.
- Changed fragments go back to review with `changed_since_revision`.

**Files.** `imports/core/rediff.py`, `imports/service.py`

**Done when.** `tests/integration/imports/test_reextract.py` passes:
- After an unchanged re-extraction, every earlier decision is still there.
- An item that changed is back in review.

### 3.11 Multi-format acceptance
**Goal.** Imports of unfamiliar layouts work in every supported format.

**Build.** Synthetic fixtures:
- CSV with no bank hint
- XLS
- XLSX with two accounts and repeated table headers
- a text PDF
- a scanned PDF
- an ambiguous currency
- an unreadable file

Each fixture comes with its recorded controlled-model responses.

**Files.** `tests/fixtures/statements/*`, `tests/fixtures/model_responses/*`

**Done when.** These pass:
- `test_a07_unfamiliar_layouts.py`
- the import variant of `test_a05_backfill_adoption.py`

### 3.12 Saved column mappings *(deferred)*
Per [spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy), this is an optimisation for recurring spreadsheets: an approved column mapping is stored against a layout signature. It comes after the end-to-end import of unfamiliar layouts. It is not part of the first release.

---

## Stage 4 — Build and acceptance

### 4.1 Image hardening
**Goal.** A production-ready image that ships every format reader.

**Build.**
- A size budget.
- `HF_HUB_OFFLINE=1` and `OMP_NUM_THREADS`.
- A container healthcheck for `api`.
- A non-root user.
- A cleanup pass on the image layers.

**Files.** `deploy/docker/Dockerfile`, `deploy/docker/compose.yaml`

**Done when.**
- `hadolint deploy/docker/Dockerfile` is clean.
- The same image runs `api`, `migrate` and `worker`.
- The image size is recorded in [operations.md](operations.md#docker-image).

### 4.2 Compose smoke test and restart persistence
**Goal.** CI checks the built image the way an operator would use it.

**Build.**
- `deploy/docker/compose.ci.yaml` switches on the controlled model and mounts the fixtures.
- `tests/smoke/test_a15_compose_smoke.py` covers:
  - readiness
  - sign-in through Keycloak
  - a request with an access token
  - a synthetic statement that reaches `review`
  - `docker compose down` without `-v`, then `up`, after which the same account and original file can still be fetched

**Files.** `deploy/docker/compose.ci.yaml`, `tests/smoke/*`, `.github/workflows/ci.yml`

**Done when.** The CI `image` job passes these steps, and the job summary shows the commit SHA and the tested image ID. This is A15.

### 4.3 Full acceptance matrix and real-model evaluation
**Goal.** All of A01–A15 are automated. Extraction quality is measured separately against a real model.

**Build.**
- Fill any gaps in the acceptance tests.
- `.github/workflows/extraction-eval.yml`:
  - triggered by `workflow_dispatch` only
  - uses the `ANTHROPIC_API_KEY` secret
- `scripts/evaluate_extraction.py`.
- A held-out set of labelled facts ([testing.md](testing.md#extraction-quality-evaluation)).

**Files.** `tests/acceptance/*`, `.github/workflows/extraction-eval.yml`, `scripts/evaluate_extraction.py`, `docs/reports/`

**Done when.**
- CI passes every A01–A15 test.
- One real-model evaluation report is committed under `docs/reports/`. It gives the dataset size, the model, the per-field accuracy and the cost.

### 4.4 README quickstart and handoff
**Goal.** A new developer can go from a clean checkout to a committed statement using only the README.

**Build.** The README covers:
- the [first run](../portfolio-ledger-spec-en.md#image-compose-and-github-actions)
- inviting two people in Keycloak
- reproducing A01
- uploading a statement, reviewing it, committing it, and querying the confirmed position
- opening the supporting fragment of an operation
- upgrading an existing database
- running the tests
- choosing a model

Fill in the [handoff checklist](#handoff-checklist).

**Files.** `README.md`, `docs/handoff.md`

**Done when.** A dry run from a fresh clone, following only the README, succeeds. The handoff document is complete.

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
1. Get an access token, and enable cloud processing with `PATCH /settings {"allow_cloud_processing": true}`.
2. Upload: `curl -H @"$TOKENS/auth-header" -F file=@tests/fixtures/statements/bog_deposit_gel.xlsx "$API/imports"`.
3. Poll `GET /imports/{id}` until the stage is `review`.
4. Inspect the items with `GET /imports/{id}/items`.
5. Map the account with `PATCH`.
6. Commit with `POST /imports/{id}/commit`.
7. Open the operation with `GET /operations/{id}` and follow its evidence to `GET /imports/{id}/file`.

---

## Acceptance matrix

Every criterion in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) has one owning test file. "Layer" says what the test runs against.

| ID | Scenario | Delivered by steps | Test | Layer |
|---|---|---|---|---|
| A01 | Bank A: FX, deposit, interest | 2.4, 2.10 | `tests/acceptance/test_a01_fx_deposit_interest.py` | HTTP + PostgreSQL |
| A02 | Broker B → Broker C → Broker D: transit, lots, restriction | 2.6, 2.7 | `tests/acceptance/test_a02_securities_transit_lots.py` | HTTP |
| A03 | Pension snapshots | 2.8, 2.10 | `tests/acceptance/test_a03_pension_snapshots.py` | HTTP |
| A04 | Crypto transfer with fee, rename | 1.6, 2.4 | `tests/acceptance/test_a04_crypto_transfer_fee.py` | HTTP |
| A05 | Backfill and adopting an earlier anchor | 2.8, 3.11 | `tests/acceptance/test_a05_backfill_adoption.py` | HTTP + worker |
| A06 | Changing the display currency | 1.8, 2.10 | `tests/acceptance/test_a06_display_currency.py` | HTTP |
| A07 | Unfamiliar layouts in every format | 3.3–3.11 | `tests/acceptance/test_a07_unfamiliar_layouts.py`, `tests/smoke/test_pdf_ocr_in_image.py` | HTTP + worker (+ image) |
| A08 | Duplicates and the receiving leg of a transfer | 3.7, 3.9 | `tests/acceptance/test_a08_duplicates.py` | HTTP + worker |
| A09 | Concurrency and rollback | 2.5, 3.9 | `tests/acceptance/test_a09_concurrency_rollback.py` | `live_server` + PostgreSQL |
| A10 | Corrections and worker recovery | 2.9, 3.5 | `tests/acceptance/test_a10_corrections_recovery.py` | HTTP + worker |
| A11 | Closed account history and file access | 2.11, 3.1 | `tests/acceptance/test_a11_closed_account_access.py` | HTTP |
| A12 | Isolation through the API and the worker | 1.6, 1.7, 2.4, 2.11, 3.1–3.9 | `tests/acceptance/test_a12_api_worker_isolation.py` | HTTP + worker |
| A13 | Access lifecycle | 1.2–1.4, 2.11 | `tests/acceptance/test_a13_access_lifecycle.py`, `tests/smoke/test_oidc_end_to_end.py` | HTTP + stand-in provider; Keycloak |
| A14 | Isolation in PostgreSQL | 1.1, 2.1, 3.2 | `tests/acceptance/test_a14_postgres_isolation.py` | PostgreSQL under runtime roles |
| A15 | Build and startup | 0.6, 0.7, 4.1, 4.2 | `tests/smoke/test_a15_compose_smoke.py` + `ci.yml` | Compose + built image |

---

## Handoff checklist

The spec requires a handoff ([§1](../portfolio-ledger-spec-en.md#1-assignment-for-the-coding-agent), [§8 Definition of done](../portfolio-ledger-spec-en.md#8-acceptance-criteria)). Copy this template into `docs/handoff.md` at step 4.4:

- [ ] **Startup commands** that were actually run, with their output (Compose up, inviting a person in Keycloak, first sign-in).
- [ ] **Checks actually run:** for each check in the spec's table, the command, the result, and a link to the CI run.
- [ ] **Verified commit:** the SHA, the CI run URL and the image build result, including the image ID and size.
- [ ] **Supported formats:** CSV, XLS (BIFF), XLSX, text PDF and scanned PDF, plus known exclusions such as HTML disguised as XLS.
- [ ] **Model usage:** which checks used the controlled model response, which ones called the real model (name and version), and what was observed.
- [ ] **Extraction evaluation:** dataset size, model, missed and spurious items, per-field accuracy, evidence accuracy, manual edits, duration and cost.
- [ ] **Definition-of-done walkthrough:** fresh clone, README only, two users, A01, a committed reviewed statement, and the supporting fragment opened from the operation.
- [ ] **Outstanding limitations** and the open decisions below, with their status.

---

## Open decisions and additions to the spec

Each item below has a working default that the plan builds on. The user, as product owner, can confirm or override it before the step named.

| # | Decision | Default in this plan | Decide before |
|---|---|---|---|
| 1 | `POST /imports/{id}/reextract` endpoint, which is not in the spec's table | Add it. Without it there is no way to trigger the [re-extraction behaviour that §6 requires](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy). | 3.10 |
| 2 | `adopt_as_opening` flag on `POST /balance-snapshots` | Add it. It is the explicit owner action that A05 needs. | 2.8 |
| 3 | `allow_cloud_processing` owner setting | Add it, defaulting to **false**. §6 says external inference is used only when the owner selects cloud processing. The README quickstart turns it on. | 3.5 |
| 4 | `allow_negative` account flag | Add it, defaulting to **false**. A09 needs over-debits rejected. Overdraft and margin accounts can opt in. | 2.5 |
| 5 | `csrf_token` field on `GET /auth/me` for session callers | Withdrawn: [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md) removed sessions. `GET /auth/me` returns `issuer` and `subject` instead. | — |
| 6 | "XLS" files that are really HTML or SpreadsheetML | v1 rejects them with `unsupported_format` and the detail `xls_is_html`, and advises saving as XLSX or CSV. | 3.3 |
| 7 | How long idempotency keys are kept | Indefinitely in v1. A purge job comes later. | 2.5 |
| 8 | Business dates | Dates are calendar dates as stated in the statement, with no time-zone conversion. `recorded_at` is UTC `timestamptz`. | 2.1 |
| 9 | Default extraction model | `anthropic:claude-opus-5-5` at effort `high`. Whether a cheaper model is good enough is decided from the evaluation in step 4.3. | 3.5 |

## Risks

| Risk | Mitigation | Details |
|---|---|---|
| A large image (torch plus Docling models) | CPU-only torch, multi-stage build, models downloaded at build time, size recorded | [operations.md](operations.md#docker-image) |
| OCR is not exercised in CI | Tesseract installed on the runner; `ocr` marker enforced by `PORTLED_REQUIRE_OCR_TESTS=1`; image smoke test | [testing.md](testing.md#markers) |
| RLS context leaking through pooled connections | Only transaction-local `set_config` is used; sessions come only from the unit of work; pool-reuse test | [data-model.md](data-model.md#owner-context-per-transaction) |
| Ambiguous lot attribution | No FIFO default; flagged `unresolved` for review; resolved later by a correction | [accounting.md](accounting.md#lots-and-cost-lineage) |
| Decimal precision for crypto | `NUMERIC(38,18)`; input with more than 18 decimals rejected; rounding only on output | [data-model.md](data-model.md#conventions) |
| Unreliable model output | Python validation of every cited value; the owner reviews everything; controlled model in CI and a separate real-model evaluation | [import-pipeline.md](import-pipeline.md#validation-checks) |
| Delayed revocation of access tokens | Five-minute tokens; `users disable` ends access at the next request; refresh-token rotation | [security.md](security.md#revocation) |
| An identity provider outage | Keys cached and used up to an hour past their lifetime; `503` and recovery without a restart | [security.md](security.md#signing-keys) |
| Prompt injection through document text | Document text is treated as data; tools are read-only; the application owns every write | [security.md](security.md#llm-data-handling-and-prompt-injection) |
