# Architecture

This document describes how the service is put together: its processes, its modules, and the path a request takes through them. It implements [spec §2](../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime) and the code-readability rules in [spec §7](../portfolio-ledger-spec-en.md#code-readability).

## Runtime processes

Every process runs from **one Docker image**. They differ only in the command they start with.

| Process | Command | Database role | Responsibility |
|---|---|---|---|
| `migrate` (one-shot) | `alembic upgrade head` | `portled_migrator` | Creates and upgrades the schema, the row policies, the functions and the grants. |
| `api` | `uvicorn src.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers` | `portled_api` | Serves the HTTP API, `/login` and `/health/ready`. Accepts uploads, records review decisions, commits imports. |
| `worker` | `document-import-worker` | `portled_worker` | Claims import jobs. Reads, extracts, checks and matches documents, then saves drafts. Never posts to the ledger. |
| CLI | `portfolio-ledger …` | `portled_api`; `portled_migrator` for `users list` | Runs admin tasks: `users create`, `users disable`, `users list`, `files sweep-orphans` and `db check`. `users list` runs in the `migrate` service ([ADR-0015](decisions/0015-user-administration-lookups.md)). |

```mermaid
flowchart LR
    B["Browser or API client"] -->|"HTTPS (or loopback HTTP)"| API["api<br/>FastAPI"]
    API -->|"portled_api role"| DB[("PostgreSQL 18")]
    API -->|"write and read originals"| FS[("originals volume")]
    W["worker<br/>document-import-worker"] -->|"portled_worker role"| DB
    W -->|"read originals"| FS
    W -->|"fragments the owner authorized<br/>(cloud processing only)"| LLM["Model provider<br/>(Anthropic by default)"]
    M["migrate<br/>alembic upgrade head"] -->|"portled_migrator role"| DB
    ADM["Administrator"] -->|"docker compose exec api portfolio-ledger"| API
```

PostgreSQL holds all of the state that the API and the worker coordinate through: jobs, leases, draft revisions and progress. There is no message broker.

## Source layout

There is one package, `src/`, and its import name is `src` ([ADR-0014](decisions/0014-modules-directly-in-src.md)). It is divided **by feature**. Inside each feature, a pure `core/` package is surrounded by adapters.

```
src/
  common/          PURE: ids (NewTypes, new_id = uuid7), decimals (context, parse, format), dates, errors, clock
  config.py        one settings class per process, made of groups such as DatabaseSettings
  logging.py       JSON formatter + redaction filter
  db/              engine per role, unit of work (owner_transaction / system_transaction), declarative base
  migrations/      Alembic env, versions, helpers (enable_owner_rls, grants)
  auth/            passwords, sessions, tokens, CSRF, rate limiting, login page, identity dependencies
  catalog/         institutions, accounts, assets, deposit terms, owner settings
    core/          PURE: owner settings, terms in effect, maturity
  ledger/          operations, movements, lots, balance snapshots, corrections, idempotency
    core/          PURE: commands, posting plans, balances, lots, invariants, corrections
    posting_handler.py   the single posting path (manual entry and import commit)
  portfolio/       positions, quotes, valuation, summary
    core/          PURE: valuation, availability, grouping
  imports/         intake, file store, jobs and leases, readers, extraction, checks, matching, review, commit
    core/          PURE (pydantic allowed): DocumentDraft, checks, conventions, reconciliation, matching, rediff, stages, chunking
    readers/       csv, xlsx, xls, pdf (Docling)
    extraction/    PydanticAI agent, tools, versioned instructions, controlled model
  api/             app factory, error envelope, JSON bodies read after the identity check, pagination, owner-override guard, OpenAPI, health
  worker/          worker loop, signals, housekeeping
  cli/             Typer commands
```

Each feature package that has an HTTP surface contains the same set of files:

| File | Contains | May import |
|---|---|---|
| `core/*.py` | Domain rules as pure functions and frozen dataclasses | `common`, stdlib, `pydantic` (imports only) |
| `tables.py` | SQLAlchemy table definitions | `db` |
| `repository.py` | Queries. Receives an open session and never commits. | `tables`, `db` |
| `service.py` | Use cases. Opens the owner transaction and calls core and the repository. | everything in the feature |
| `schemas.py` | Pydantic wire models: requests, responses, discriminated unions | `api`, `common` |
| `routes.py` | HTTP handlers. They parse the request, call the service and build the response. Nothing else. | `service`, `schemas`, `api` |

## Layering and the purity rule

```mermaid
flowchart TD
    R["routes.py<br/>(parse → call → respond)"] --> S["service.py<br/>(owner transaction, idempotency, locking)"]
    S --> C["core/<br/>(pure Decimal rules)"]
    S --> P["repository.py<br/>(SQL under RLS)"]
    S --> H["ledger/posting_handler.py<br/>(shared posting path)"]
    H --> C
    H --> P
```

Spec §7 asks for balance and lot calculations that do not depend on FastAPI, SQLAlchemy, file storage or model calls ([SOLID](../portfolio-ledger-spec-en.md#code-readability)). `tests/unit/test_architecture.py` enforces this by parsing the AST of every module in `src.common.*` and `src.*.core.*`. The test fails if any of these modules imports anything other than:
- the standard library
- `src.common` or a `src.*.core` package
- `pydantic`, in `imports/core` only (see the table above)

It checks every import statement, including those inside functions and `if TYPE_CHECKING:` blocks. Because it is an allow-list, it also rejects indirect routes such as importing `src.db`. It rejects these in particular:

```
fastapi, starlette, sqlalchemy, psycopg, alembic, pydantic_ai, anthropic, docling, openpyxl, xlrd
```

It also rejects float literals and `float(...)` calls ([coding conventions](#coding-conventions)).

The same test enforces three more rules:
- Only `db/uow.py` opens sessions or names `app.owner_id` ([data-model.md](data-model.md#owner-context-per-transaction)).
- The pre-authentication lookup functions (`auth_find_login`, `auth_resolve_session`, `auth_resolve_token`) are referenced only in `auth/repository.py`.
- The worker claim function `claim_import_job` is referenced only in `imports/jobs.py`.

## Request lifecycle

```mermaid
sequenceDiagram
    participant C as Client
    participant R as routes.py
    participant D as auth.dependencies
    participant S as service.py
    participant U as UnitOfWork
    participant PG as PostgreSQL
    C->>R: POST /api/v1/operations (Bearer or cookie + CSRF)
    R->>D: resolve_identity()
    D->>PG: auth_resolve_token(digest, now) [SECURITY DEFINER]
    PG-->>D: owner_id
    R->>R: owner-override guard, parse discriminated union
    R->>S: create_operation(identity, command, idempotency_key)
    S->>U: owner_transaction(owner_id)
    U->>PG: BEGIN, then SELECT set_config('app.owner_id', owner, true)
    S->>PG: idempotency row, locks, posting, invariant check
    U->>PG: COMMIT (owner context dies with the transaction)
    S-->>R: PostedOperation
    R-->>C: 201 {id, revision, movements}
```

The rules this lifecycle follows:
- **Identity first.** Every financial endpoint depends on `Identity` (`auth/identity.py`). An identity is a `SessionIdentity`, from the session cookie, or a `TokenIdentity`, from a Bearer token: its type is the kind of credential. Both hold `owner_id` and `login`. Only a `SessionIdentity` holds `session_id`, which derives the CSRF token and is what sign-out ends. Session-only endpoints accept only a `SessionIdentity` ([security.md](security.md#identity-resolution)).
- **Owner context.** It is set once per transaction, with `set_config(..., true)`, which lasts only until the transaction ends ([data-model.md](data-model.md#owner-context-per-transaction)).
- **Who owns the transaction.**
  - Services open it.
  - `posting_handler` and the repositories receive an open session and never commit.
  - Because of this, an import commit can call the same handler many times inside one transaction.
- **Owner IDs come only from the server.** They are taken from the identity, or from the trusted job record in the worker. A request that carries `owner_id` is rejected with `422` ([security.md](security.md#owner-override)).

## The shared posting path

Spec §7 (DRY) requires manual entries and confirmed imports to share one posting handler:

| Caller | Transaction opened by | Calls |
|---|---|---|
| `POST /operations` | `ledger.service.create_operation` | `posting_handler.post_operation(uow, command, source=ManualSource)` |
| `POST /operations/{id}/corrections` | `ledger.service.correct_operation` | `posting_handler.correct_operation(...)` |
| `POST /balance-snapshots` | `ledger.service.record_snapshot` | `posting_handler.record_snapshot(...)` |
| `POST /imports/{id}/commit` | `imports.service.commit` | the same three functions, plus `catalog.service.add_terms_version`, once per item, with `source=ImportSource(job, evidence)` |

## Tracing one transfer

The spec asks reviewers to trace a transfer from its HTTP handler to its journal entry and its test. The path is:

1. `ledger/routes.py::create_operation` parses a `TransferRequest` (variant `type="transfer"`) and calls the service.
2. `ledger/service.py::create_operation`:
   - opens `owner_transaction`
   - claims the `Idempotency-Key`
   - resolves `from_account_id`, `to_account_id`, `asset_id` and the lots under RLS. Any foreign ID returns `404`.
3. `ledger/locking.py::lock_for_posting` locks the operation, then the accounts sorted by ID, then the lots sorted by ID.
4. `ledger/posting_handler.py::post_operation` calls `ledger/core/posting.py::plan_transfer(command)`, which returns a `PostingPlan`:
   - a debit at `from`
   - a credit to transit and a debit from transit, when the transfer is not same-day
   - a credit at `to`
   - any fee legs
   - the lot allocations
5. `ledger/repository.py::insert_revision` and `insert_movements` write `operation_revisions`, `movements` and `lot_allocations`.
6. `ledger/core/invariants.py::first_negative_end_of_day` checks every affected (holder, asset, bucket) series. A violation returns `409 insufficient_quantity`.
7. The test is `tests/acceptance/test_a02_securities_transit_lots.py`, with unit coverage in `tests/unit/ledger/test_plan_transfer.py`.

## Extension points

Narrow interfaces exist only where the implementation really varies ([spec §7](../portfolio-ledger-spec-en.md#code-readability)):

| Interface | Module | Implementations |
|---|---|---|
| `OriginalFileStore` | `imports/files.py` | `LocalFileStore` (a volume namespaced by owner). An object store can be added later. |
| Extraction model | `imports/extraction/agent.py` | Any PydanticAI model string from `PORTLED_EXTRACTION__MODEL` (default `anthropic:claude-opus-5-5`), or `controlled` for CI ([ADR-0012](decisions/0012-controlled-model-in-ci.md)). |
| `Clock` | `common/clock.py` | `SystemClock`, and `FixedClock` for tests (token expiry, leases, rate-limit windows). |

Readers are chosen by format, through a small registry. They are plain functions, not plugins.

## Coding conventions

- **Names come from the domain.** A function name says whether it calculates a balance (`balance_as_of`), validates a draft (`check_amount_against_excerpt`) or posts a transaction (`post_operation`).
- **Handlers stay short.** A route parses, calls one service function and builds the response.
- **Comments explain why.** A complex rule, such as how the opening anchor is chosen, gets a comment that explains the reason and links to the matching section in [accounting.md](accounting.md).
- **Money is `Decimal` everywhere.**
  - Arithmetic runs in `common.decimals.LEDGER_CONTEXT` (precision 50, `ROUND_HALF_EVEN`).
  - Rounding for display happens only when the response is built.
  - Python `float` is not allowed in core modules. The architecture test rejects float literals and `float(...)` calls in `core/`.
- **Operation variants are explicit.** There is one frozen dataclass and one plan function per type. Complex rules are split into named steps.
- **Abstractions must earn their place.** One is added only when it removes duplication that already exists, or makes a needed substitution possible.

## Configuration overview

All settings come from environment variables prefixed with `PORTLED_`. Each process reads its own settings class, and signs in as its own database role. In Compose the three login roles share one password ([operations.md](operations.md#environment-variables)). Provider credentials such as `ANTHROPIC_API_KEY` are configured outside the image. The full list is in [operations.md](operations.md#environment-variables).
