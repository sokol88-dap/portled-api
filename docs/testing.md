# Testing

This document explains how the checks in [spec §7](../portfolio-ledger-spec-en.md#environment-and-checks) and the acceptance criteria in [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) are automated.

## Test layers

| Layer | Directory | Runs against | Purpose |
|---|---|---|---|
| Unit | `tests/unit/` | No database and no network | Accounting rules on `Decimal` values, readers on fixture files, checks, matching, rediff, logging redaction, architecture rules |
| Integration | `tests/integration/` | Real PostgreSQL, under the runtime roles | Routes, RLS, grants, definer functions, leases, idempotency, concurrent transactions |
| Acceptance | `tests/acceptance/` | The HTTP API (TestClient or `live_server`) plus an in-process worker | One file per scenario A01–A14, plus the stage demos |
| Smoke | `tests/smoke/` | A running Compose stack built from the real image | A15, and the PDF/OCR readers inside the image |

Fast tests cover the accounting rules. Routes, RLS and concurrency always use real PostgreSQL. **They never use SQLite or mocks.**

## Markers

| Marker | Meaning | Default |
|---|---|---|
| `ocr` | Needs Tesseract and the Docling models | Skipped locally when Tesseract is missing. In CI, `PORTLED_REQUIRE_OCR_TESTS=1` turns a skip into a failure. |
| `smoke` | Needs `PORTLED_SMOKE_BASE_URL` pointing at a running stack | Excluded by `addopts = "-m 'not smoke'"`. The CI `image` job runs these. |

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
2. **Roles.** It runs `deploy/postgres/bootstrap-roles.sql` through `psql` once per session, which means once per xdist worker. This is the same script that production uses.
   - Workers that share a server take turns, under a PostgreSQL advisory lock. Two runs at once can both find a role missing and both try to create it.
   - Every role gets the run's ID (`testrun_uid`) as its password. All xdist workers share that ID, so a worker that reruns the bootstrap leaves the other workers' passwords unchanged.
3. **Database per xdist worker.** It creates `portled_test_<worker>`, or `portled_test_master` without `-n`. The database gets the same owner and `CONNECT` grants that the bootstrap gives `portled`. Then the fixture runs `alembic upgrade head` on it as `portled_migrator`, in a subprocess, as the Compose `migrate` service does. The database is dropped when the session ends. A database left behind by a crashed run is dropped before the new one is created.
   - `unmigrated_database` gives one test a database of its own, as the bootstrap leaves `portled` before the first migration: no schema and no `alembic_version`. The test can migrate it with `migrate()`. The readiness test uses it to see `503` before migrations and `200` after.
   - `database_server` creates and drops these databases. It keeps the superuser engine to itself.
4. **Engines per role.** It provides `api_engine` and `worker_engine`. Application code under test always uses these runtime-role engines. The superuser URL is used only for setup and teardown, and no fixture exposes it.
   - `api_uow` is a `UnitOfWork` on `api_engine`.
   - `single_connection_engine` signs in as `portled_api` with a pool of one connection, so consecutive transactions share one server session. The pool-reuse tests use it.
5. **Isolation by owner, not by truncation.** Every test creates fresh users with random logins. `make_user("alice")` creates a user named `alice-<random>`, with a random password and the default `owner_settings`, and returns its `OwnerId`. It calls `create_user` in `auth/service.py`, the service behind `users create`, so test users are made as an administrator makes them. Row policies keep the users' data apart. xdist workers never collide, and tables are not truncated between tests.
   - `make_credentials("alice")` makes a user the same way and returns its `OwnerId`, login and password, for tests that sign in.
6. **The app.** `api_settings` points the API at this worker's database as `portled_api`, with a random secret key, served over HTTPS at `https://ledger.example`. `local_api_settings` is the same API in local HTTP mode at `http://127.0.0.1:8000`. A route test builds the app with `create_app(api_settings)` and calls it through `TestClient`.
   - **`clock`.** A `FixedClock` that starts at 2026-12-01 09:00 UTC. A test that needs time to pass calls `clock.advance(...)`, never `sleep`.
   - **`browser` and `open_browser`.** A `Browser` is a `TestClient` on `create_app(settings, clock)` at the settings' public URL. It keeps cookies, reads the hidden `_csrf` from `GET /login` (`form_token()`, `sign_in()`, `sign_out()`) and doesn't follow redirects. `issue_token(body)` and `revoke_token(id)` call the token endpoints with that token in `X-CSRF-Token`, as the signed-in page's script does. Each browser has a random address from `2001:db8::/32`, so the per-address sign-in limit that one test reaches never refuses another's sign-ins. `open_browser()` opens another one, `open_browser(local_api_settings)` one in local HTTP mode.
   - **`live_server`.** Concurrency tests need real parallel connections, so this fixture starts uvicorn in a background thread on a free port, and returns the base URL.
   - The socket listens before the thread starts. A request sent at once waits in the backlog until uvicorn accepts it, so nothing polls for startup.
7. **Worker in process.** `run_worker_until(stage, job_id)` runs the worker loop in a thread with the controlled model, until the job reaches the given stage.

## Running the tests

```bash
uv sync --locked --group dev

uv run --locked pytest tests/unit                       # fast, no Docker needed
uv run --locked pytest                                  # everything except smoke (needs Docker or PORTLED_TEST_DATABASE__*)
uv run --locked pytest -n auto                          # in parallel
PORTLED_TEST_DATABASE__HOST=localhost PORTLED_TEST_DATABASE__PASSWORD=… \
  uv run --locked pytest                                # on an existing throwaway server (needs psql)
uv run --locked pytest tests/acceptance/test_a01_fx_deposit_interest.py -v

# smoke, against the real image
docker compose --env-file .env -f deploy/docker/compose.yaml -f deploy/docker/compose.ci.yaml up --build -d
PORTLED_SMOKE_BASE_URL=http://127.0.0.1:8000 uv run --locked pytest -m smoke tests/smoke
```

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
| A11 | `tests/acceptance/test_a11_closed_account_access.py` | The history of a closed account. An older statement can be attached. A request without credentials gets `401`. Another owner gets `404`. |
| A12 | `tests/acceptance/test_a12_api_worker_isolation.py` | Identical bytes and identical keys from two owners are independent. Foreign IDs and references return `404`. An owner override returns `422`. Lists, candidates and summaries contain only the caller's records. |
| A13 | `tests/acceptance/test_a13_access_lifecycle.py` | Form sign-in. Two tokens. A missing CSRF token or a Bearer token on token creation gets `403`. An ended session, an expired token or a revoked token gets `401`. The other token keeps working. Secrets are never listed. |
| A14 | `tests/acceptance/test_a14_postgres_isolation.py` | A `SELECT` without `WHERE` returns only the owner's rows. A foreign reference is rejected. With no owner, there are zero rows and writes fail. A pooled connection is reused safely. The worker processes consecutive jobs for two owners. |
| A15 | `tests/smoke/test_a15_compose_smoke.py` + `.github/workflows/ci.yml` | Every check passes. Migrations run before the API and the worker. Readiness, sign-in, a token request, a statement reaching review, and persistence across a restart. |

### Concurrency tests

A09 and A14 use real threads, each with its own connection, against `live_server` or the role engines. They are not simulated.
- A `threading.Barrier` releases the requests at the same moment.
- Each test repeats the race 20 times, to make an ordering it would otherwise miss more likely.
- The assertions are about end state, such as how many rows exist and the final balance. They do not depend on timing.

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
