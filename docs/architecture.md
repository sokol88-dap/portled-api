# Architecture

This document describes how the service is put together: its processes, its modules, and the path a request takes through them. It implements [spec §2](../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime) and the code-readability rules in [spec §7](../portfolio-ledger-spec-en.md#code-readability).

## Runtime processes

Every Portled process runs from **one Docker image**. They differ only in the command they start with. Keycloak, the identity provider, is a separate service with its own image and database ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)).

| Process | Command | Database role | Responsibility |
|---|---|---|---|
| `migrate` (one-shot) | `alembic upgrade head` | `portled_migrator` | Creates and upgrades the schema, the row policies, the functions and the grants. |
| `api` | `uvicorn src.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers` | `portled_api` | Serves the HTTP API, `/docs` and `/health/ready`. Validates access tokens locally and provisions local users. Accepts uploads, records review decisions, commits imports. |
| `worker` | `document-import-worker` | `portled_worker` | Claims import jobs. Reads, extracts, checks and matches documents, then saves drafts. Never posts to the ledger. |
| CLI | `portfolio-ledger …` | `portled_api`; `portled_migrator` for `users list` | Runs admin tasks: `users list`, `users disable`, `users link`, `files sweep-orphans` and `db check`. `users list` runs in the `migrate` service ([ADR-0015](decisions/0015-user-administration-lookups.md)). |
| `keycloak` | `start --import-realm` | its own role `keycloak`, in database `keycloak` | Signs people in and issues tokens. Keeps every credential, session and token. Imports `deploy/keycloak/import/portled-realm.json` when the realm doesn't exist. |

```mermaid
flowchart LR
    B["Browser or API client"] -->|"OIDC sign-in: code flow + PKCE,<br/>device grant"| KC["keycloak<br/>identity provider"]
    B -->|"HTTPS (or loopback HTTP)<br/>Bearer access token"| API["api<br/>FastAPI"]
    API -.->|"discovery and JWKS,<br/>cached; never per request"| KC
    KC -->|"keycloak role"| KDB[("database keycloak")]
    API -->|"portled_api role"| DB[("PostgreSQL 18<br/>database portled")]
    API -->|"write and read originals"| FS[("originals volume")]
    W["worker<br/>document-import-worker"] -->|"portled_worker role"| DB
    W -->|"read originals"| FS
    W -->|"fragments the owner authorized<br/>(cloud processing only)"| LLM["Model provider<br/>(Anthropic by default)"]
    M["migrate<br/>alembic upgrade head"] -->|"portled_migrator role"| DB
    ADM["Administrator"] -->|"docker compose exec api portfolio-ledger"| API
```

PostgreSQL holds all of the state that the API and the worker coordinate through: jobs, leases, draft revisions and progress. There is no message broker. Keycloak's database lives on the same server but is a separate database with its own role, which the portled roles cannot reach ([data-model.md](data-model.md#roles-bootstrap-and-grants)).

## Source layout

There is one package, `src/`, and its import name is `src` ([ADR-0014](decisions/0014-modules-directly-in-src.md)). It is divided **by feature**. Inside each feature, a pure `core/` package is surrounded by adapters.

```
src/
  common/          PURE: ids (NewTypes, new_id = uuid7), decimals (context, parse, format), dates, errors, clock
  config.py        one settings class per process, made of groups such as DatabaseSettings
  logging.py       JSON formatter + redaction filter
  db/              engine per role, unit of work (owner_transaction / system_transaction), declarative base, database errors read alike from either driver
  migrations/      Alembic env, versions, helpers (enable_owner_rls, grants)
  auth/            access-token validation, signing keys (discovery + JWKS), the current-user dependency, local users
  catalog/         institutions, accounts, assets, deposit terms, owner settings
    core/          PURE: owner settings, account rules, canonical asset identifiers, terms in effect, maturity
  ledger/          operations, movements, lots, balance snapshots, corrections, idempotency
    core/          PURE: commands, posting plans, balances, lots, invariants, corrections
    posting_handler.py   the single posting path (manual entry and import commit)
  portfolio/       positions, quotes, valuation, summary
    core/          PURE: valuation, availability, grouping
  imports/         intake, file store, jobs and leases, readers, extraction, checks, matching, review, commit
    core/          PURE (pydantic allowed): DocumentDraft, checks, conventions, reconciliation, matching, rediff, stages, chunking
    readers/       csv, xlsx, xls, pdf (Docling)
    extraction/    PydanticAI agent, tools, versioned instructions, controlled model
  api/             app factory, error envelope, shared wire types, pagination, owner-override guard, OpenAPI and its sign-in, health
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
| `schemas.py` | Pydantic wire models: requests, responses, discriminated unions | `api`, `common`, and the feature's `core` for a rule that validation applies, such as the canonical form of an identifier |
| `routes.py` | HTTP handlers. They parse the request, call the service and build the response. Nothing else. A feature's routes come from a function such as `catalog_router(current_user, uow)`, which `api/app.py` calls. | `service`, `schemas`, `api`, and for the router's arguments `auth.identity` and `db.uow` |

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
fastapi, starlette, sqlalchemy, asyncpg, psycopg, alembic, pydantic_ai, anthropic, docling, openpyxl, xlrd
```

It also rejects float literals and `float(...)` calls ([coding conventions](#coding-conventions)).

The same test enforces three more rules:
- Only `db/uow.py` opens sessions or names `app.owner_id` ([data-model.md](data-model.md#owner-context-per-transaction)).
- The pre-authentication lookup functions (`auth_find_identity`, `auth_list_users`) are referenced only in `auth/repository.py`.
- The worker claim function `claim_import_job` is referenced only in `imports/jobs.py`.

## Request lifecycle

```mermaid
sequenceDiagram
    participant C as Client
    participant R as routes.py
    participant D as auth.dependencies
    participant K as SigningKeys (cache)
    participant S as service.py
    participant U as UnitOfWork
    participant PG as PostgreSQL
    C->>R: POST /api/v1/operations (Authorization: Bearer access token)
    R->>D: current_user()
    D->>K: key(kid) - from memory; discovery + JWKS only when stale or unknown
    D->>D: verify signature, typ, iss, aud, exp; require the portled-user role
    D->>PG: auth_find_identity(iss, sub) [SECURITY DEFINER]
    PG-->>D: owner_id, status (or provision the user on first use)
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
- **Identity first.** Every financial endpoint depends on the dependency that `auth/dependencies.py::current_user_dependency` builds, and receives a `CurrentUser` (`auth/identity.py`): the local `owner_id` and the `AuthenticatedIdentity` of the token. Services and repositories receive the `owner_id`, never a token or a claim ([security.md](security.md#identity-and-access)).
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
| `POST /operations` | `ledger.service.create_operation` | `posting_handler.post_operation(session, owner, command)` |
| `POST /operations/{id}/corrections` | `ledger.service.correct_operation` | `posting_handler.correct_operation(...)` |
| `POST /balance-snapshots` | `ledger.service.record_snapshot` | `posting_handler.record_snapshot(...)` |
| `POST /imports/{id}/commit` | `imports.service.commit` | the same three functions, plus `catalog.service.add_terms_version`, once per item, with `source=ImportSource(job, evidence)` |

`post_operation` plans the command, locks its accounts ([accounting.md](accounting.md#concurrency-and-locking)) and checks its legs against their [opening](accounting.md#opening-day) and [closing](accounting.md#closing-day) days first, so a command they refuse writes nothing. It then writes the operation, its original revision with the command as the payload, and the legs with their components. Last, it checks the [invariants](accounting.md#invariants) against what the transaction now holds. It returns the operation's ID. It takes no `source` yet: every revision is the owner's own until step 3.9 adds the columns that record one ([data-model.md](data-model.md#ledger)).

`correct_operation` locks the operation and checks `expected_revision` first. It then plans the replacement, if there is one, locks the accounts and lots both revisions touch, and runs the same checks on the replacement as a posting does. It retires the old legs, writes the new revision with its reason, and checks the invariants again from the earliest day either revision changes. It returns the balances it changed ([accounting.md](accounting.md#corrections)).

`record_snapshot` locks the snapshot's account in the same way, checks the snapshot against the others of its account and asset, and writes it, together with the checkpoint an adopted opening leaves behind. If the anchor moved, it checks the holding's balances again from the new anchor on. It returns the snapshot's ID ([accounting.md](accounting.md#recording-snapshots)). A snapshot's `source` text is one of its own facts. The import that recorded a snapshot is recorded from step 3.9 on.

## Tracing one transfer

The spec asks reviewers to trace a transfer from its HTTP handler to its journal entry and its test. The path is:

1. `ledger/routes.py::create_operation` parses a `TransferRequest` (variant `type="transfer"`) and calls the service.
2. `ledger/service.py::create_operation`:
   - opens `owner_transaction`
   - claims the `Idempotency-Key`
   - resolves `from_account_id`, `to_account_id`, `asset_id` and the lots under RLS. Any foreign ID returns `404`.
3. `ledger/posting_handler.py::post_operation` calls `ledger/core/posting.py::plan_transfer(command)`, which returns a `PostingPlan`:
   - a debit at `from`
   - a credit to transit and a debit from transit, when the transfer is not same-day
   - a credit at `to`
   - any fee legs
   - the lot allocations
4. `ledger/locking.py::lock_for_posting` locks the accounts the plan's legs are at, sorted by ID, `FOR NO KEY UPDATE` ([lock order](accounting.md#concurrency-and-locking)).
5. For each draw of the plan in an asset that isn't fiat, here the units and any fee in them, `ledger/repository.py::lot_legs` reads the source's legs up to the draw's day, and `ledger/core/posting.py::attribute_draws` puts the lots they come from on the legs that carry them ([attribution](accounting.md#lots-and-cost-lineage)).
6. `ledger/repository.py::insert_operation` and `insert_movements` write `operations`, `operation_revisions`, `movements` and `lot_allocations`.
7. `ledger/core/invariants.py::refuse_shortfall` checks every affected (holder, asset, bucket) series for a day the transfer leaves below zero and lower than it was. A violation returns `409 insufficient_quantity`.
8. At each account and asset the transfer has a leg at, `ledger/repository.py::lot_legs` reads the legs again, now with the transfer's own. `invariants.py::lot_overdrafts` checks that no draw takes more of a lot than the account could still hold of it, and `unsettled_inferences` that each later single-candidate draw still has only one lot it could be. The transfer's own draw beyond its lot returns `409 lot_not_available`. A later operation's draw it would break returns `409 lot_allocation_conflict`, naming that operation ([invariants](accounting.md#invariants)).
9. The test is `tests/acceptance/test_a02_securities_transit_lots.py`, with unit coverage in `tests/unit/ledger/test_plan_variants.py` and `tests/unit/ledger/test_plan_attribution.py`.

## Extension points

Narrow interfaces exist only where the implementation really varies ([spec §7](../portfolio-ledger-spec-en.md#code-readability)):

| Interface | Module | Implementations |
|---|---|---|
| `OriginalFileStore` | `imports/files.py` | `LocalFileStore` (a volume namespaced by owner). An object store can be added later. |
| Extraction model | `imports/extraction/agent.py` | Any PydanticAI model string from `PORTLED_EXTRACTION__MODEL` (default `anthropic:claude-opus-5-5`), or `controlled` for CI ([ADR-0012](decisions/0012-controlled-model-in-ci.md)). |
| `Clock` | `common/clock.py` | `SystemClock`, and `FixedClock` for tests (the signing keys' cache, leases). |
| Identity provider | `auth/signing_keys.py`, `auth/access_tokens.py` | Any OpenID Connect provider that issues RFC 9068 access tokens: its issuer, audience and algorithms are settings, `PORTLED_OIDC__*`. Keycloak in Compose. |

Readers are chosen by format, through a small registry. They are plain functions, not plugins.

## Coding conventions

- **Names come from the domain.** A function name says whether it calculates a balance (`balance_as_of`), validates a draft (`check_amount_against_excerpt`) or posts a transaction (`post_operation`).
- **Handlers stay short.** A route parses, calls one service function and builds the response.
- **Comments explain why.** A complex rule, such as how the opening anchor is chosen, gets a comment that explains the reason and links to the matching section in [accounting.md](accounting.md).
- **Money is `Decimal` everywhere.**
  - Arithmetic runs in `common.decimals.LEDGER_CONTEXT` (precision 50, `ROUND_HALF_EVEN`). A valuation keeps its values as exact `fractions.Fraction`s until its total is rounded, since an inverse FX rate divides ([accounting.md](accounting.md#valuation-and-report-currency)).
  - Rounding for display happens only when the response is built.
  - Python `float` is not allowed in core modules. The architecture test rejects float literals and `float(...)` calls in `core/`.
- **Operation variants are explicit.** There is one frozen dataclass and one plan function per type. `posting.PLANS` maps each command class to its function, in place of a `match` on the type. Complex rules are split into named steps.
- **Abstractions must earn their place.** One is added only when it removes duplication that already exists, or makes a needed substitution possible.

## Configuration overview

All settings come from environment variables prefixed with `PORTLED_`. Each process reads its own settings class, and signs in as its own database role. The API and the CLI also read the identity provider's settings, `PORTLED_OIDC__*`. In Compose the three login roles share one password ([operations.md](operations.md#environment-variables)). Provider credentials such as `ANTHROPIC_API_KEY` are configured outside the image. The full list is in [operations.md](operations.md#environment-variables).
