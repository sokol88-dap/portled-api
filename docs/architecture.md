# Architecture

This document describes how the service is put together: its processes, its modules, and the path a request takes through them. It implements [spec §2](../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime) and the code-readability rules in [spec §7](../portfolio-ledger-spec-en.md#code-readability).

## System overview

Portled is five components ([ADR-0019](decisions/0019-document-extraction-service.md)). This repository is the first. The extractor is a separate project with its own repository, image, configuration, CI and releases. The two share no code: they agree on the [internal contract](contracts/document-extraction-v1.yaml), which this repository owns.

| Component | Responsibility | Reaches |
|---|---|---|
| **portled-api** (this repository) | Identity mapping and authorization, the catalog, the ledger, valuation, uploads and downloads of originals, the job queue, extraction results, final validation, matching, review, commit, storage cleanup | PostgreSQL, the object store, Keycloak's discovery document and JWKS |
| **portled-doc-extractor** | Downloading a claimed original, format detection, reading, OCR, chunking, the PydanticAI agent, evidence, validation against the source, structured results ([extractor-requirements.md](extractor-requirements.md)) | The API's `/internal/v1`, one object at a time through presigned URLs, Keycloak's token endpoint, the model provider with the owner's consent |
| **PostgreSQL 18** | Every durable state of the API: the ledger, imports and the job queue | — |
| **Keycloak** | People, the extractor's service client, credentials and tokens ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)) | Its own database |
| **S3-compatible object store** | Original documents, in one private bucket ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)) | — |

```mermaid
flowchart LR
    B["Browser or API client"] -->|"OIDC sign-in: code flow + PKCE,<br/>device grant"| KC["Keycloak"]
    B -->|"HTTPS (or loopback HTTP)<br/>Bearer token of a person"| API["portled-api<br/>/api/v1"]
    X["portled-doc-extractor<br/>--drain or --daemon"] -->|"client credentials"| KC
    X -->|"Bearer token of the service<br/>/internal/v1: claim, heartbeat,<br/>chunks, complete, fail"| API
    API -.->|"discovery and JWKS,<br/>cached; never per request"| KC
    KC -->|"keycloak role"| KDB[("database keycloak")]
    API -->|"portled_api role"| DB[("PostgreSQL 18<br/>database portled<br/>ledger + job queue")]
    API -->|"put, get, head, delete, list<br/>(the API's own key)"| S3[("object store<br/>private bucket")]
    X -->|"presigned GET,<br/>one object, minutes"| S3
    X -->|"fragments, with consent"| LLM["Model provider"]
    M["migrate<br/>alembic upgrade head"] -->|"portled_migrator role"| DB
```

- The extractor starts every exchange and needs no incoming connection.
- Original bytes go from the object store straight to the extractor, never over the internal API.
- PostgreSQL holds every state the two services coordinate through: jobs, leases, attempts, checkpoints and drafts. Only the API reaches it, and there is no message broker ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)).
- The API's readiness depends only on its database. It works fully while the extractor is off.
- Keycloak's database lives on the same server, as a separate database with its own role, which the portled roles cannot reach ([data-model.md](data-model.md#roles-bootstrap-and-grants)).

## Runtime processes

This repository's processes run from **one Docker image**. They differ only in the command they start with. Keycloak, the object store and the extractor each run from their own image. `objectstore-init` runs this repository's script in the Python image the project image is built on, because the store's image has no shell.

| Process | Command | Database role | Responsibility |
|---|---|---|---|
| `migrate` (one-shot) | `alembic upgrade head` | `portled_migrator` | Creates and upgrades the schema, the row policies, the functions and the grants. |
| `api` | `uvicorn src.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers` | `portled_api` | Serves `/api/v1`, `/internal/v1`, `/docs` and `/health/ready`. Validates access tokens locally, provisions local users, and lets services in only at `/internal/v1`. Accepts uploads, keeps the job queue, accepts extraction results, records review decisions, commits imports. |
| CLI | `portfolio-ledger …` | `portled_api`; `portled_migrator` for `users list` and `storage …` | Runs admin tasks: `users list`, `users disable`, `users link`, `storage sweep`, `storage verify` and `db check`. `users list` and the `storage` commands run in the `migrate` service ([ADR-0015](decisions/0015-user-administration-lookups.md), [operations.md](operations.md#object-storage)). |
| `keycloak` | `start --import-realm` | its own role `keycloak`, in database `keycloak` | Signs people and the extractor in, and issues tokens. Keeps every credential, session and token. Imports `deploy/keycloak/import/portled-realm.json` when the realm doesn't exist. |
| `objectstore` | the store's own | — | Holds the originals ([operations.md](operations.md#local-object-store)). |
| `objectstore-init` (one-shot) | `python -I /opt/portled/objectstore-init.py` (`deploy/objectstore/init.py`) | — | Imports the API's key into a new store, creates the bucket and lets the key read and write it, through Garage's admin API. Does nothing on a store that already has them. |
| portled-doc-extractor | `--drain` or `--daemon` | none | Its own Compose project, image and settings ([operations.md](operations.md#the-extraction-service)). |

Until step 3.1 the image also had a `document-import-worker` stub, run as a `worker` service that did nothing. Step 3.1 removes both ([ADR-0019](decisions/0019-document-extraction-service.md)).

## Deployments

The services are deployed independently. Moving the extractor to another PC changes only configuration: URLs, TLS and secrets. How the two PCs are connected is an [open decision](development-plan.md#open-decisions-and-additions-to-the-spec).

### One PC

Today both projects run on one PC with Docker. They are two Compose projects that share one Docker network, `portled-link`, which the API's project creates.

```mermaid
flowchart TB
    subgraph PC["One PC (Docker)"]
        subgraph P1["Compose project portled (this repository)"]
            DB[("db<br/>postgres:18")]
            KC["keycloak"]
            OS[("objectstore")]
            MIG["migrate (one-shot)"]
            API["api"]
        end
        subgraph P2["Compose project portled-doc-extractor (its repository)"]
            X["extractor --daemon"]
        end
        NET{{"network portled-link<br/>aliases: portled-api, portled-keycloak,<br/>portled-objectstore"}}
    end
    USER["Browser, curl"] -->|"127.0.0.1:8000"| API
    USER -->|"localhost:8080"| KC
    API --- NET
    KC --- NET
    OS --- NET
    X --- NET
    X -->|"http://portled-api:8000/internal/v1"| API
    X -->|"http://portled-keycloak:8080 (token)"| KC
    X -->|"http://portled-objectstore:3900 (presigned)"| OS
```

- The API and Keycloak are published on `127.0.0.1` only. The object store is published on `127.0.0.1` too, for maintenance. The extractor publishes nothing.
- Traffic between the projects stays on the host's Docker network. The API runs in local HTTP mode, and `PORTLED_LOCAL_HOST_ALIASES=["portled-api"]` lets it answer to the extractor by that name ([ADR-0022](decisions/0022-service-authentication-for-internal-endpoints.md)).
- The API signs presigned URLs for `http://portled-objectstore:3900`, the address the extractor uses.
- Keycloak issues every token with the public issuer, `http://localhost:8080/realms/portled`, wherever it was fetched from, so the extractor's tokens validate.
- Either project can be stopped, rebuilt or upgraded without the other. The API's project must be up once, to create the network.

### Separate PCs

Later the extractor can run on another PC, with no change to the architecture.

```mermaid
flowchart LR
    subgraph A["PC 1: portled-api's stack"]
        PX["TLS reverse proxy"]
        API["api"]
        KC["keycloak"]
        OS[("object store")]
        DB[("PostgreSQL")]
    end
    subgraph B["PC 2"]
        X["portled-doc-extractor"]
    end
    X -->|"HTTPS: /internal/v1"| PX
    X -->|"HTTPS: token endpoint"| PX
    X -->|"HTTPS: presigned GET"| PX
    PX --> API
    PX --> KC
    PX --> OS
    API --> DB
    API --> OS
```

- Every hop is HTTPS. `PORTLED_PUBLIC_URL` and the issuer are `https://`, so local HTTP mode is off. `PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL` is the store's HTTPS address as PC 2 sees it.
- The extractor verifies every certificate, with its own CA bundle for a private CA.
- PC 2 needs only outgoing connections. PC 1 opens HTTPS to it for three hosts or paths, and the proxy may limit `/internal/` to PC 2's address.
- Nothing else changes: the same images, the same contract, the same client. Signed-JWT client authentication can replace the client secret ([ADR-0022](decisions/0022-service-authentication-for-internal-endpoints.md)).

## Source layout

There is one package, `src/`, and its import name is `src` ([ADR-0014](decisions/0014-modules-directly-in-src.md)). It is divided **by feature**. Inside each feature, a pure `core/` package is surrounded by adapters.

```
src/
  common/          PURE: ids (NewTypes, new_id = uuid7), decimals (context, parse, format), dates, errors, clock, sort order
  config.py        one settings class per process, made of groups such as DatabaseSettings
  logging.py       JSON formatter + redaction filter
  db/              engine per role, unit of work (owner_transaction / system_transaction), declarative base, the order of a page's rows, database errors read alike from either driver
  migrations/      Alembic env, versions, helpers (enable_owner_rls, grants)
  auth/            access-token validation, signing keys (discovery + JWKS), the current-user and service-caller dependencies, local users
  catalog/         institutions, accounts, assets, deposit terms, currencies and countries, owner settings
    core/          PURE: owner settings, account rules, canonical asset identifiers, an asset named by its ID or its currency, terms in effect, maturity
  ledger/          operations, movements, lots, balance snapshots, corrections, idempotency
    core/          PURE: commands, posting plans, balances, lots, invariants, corrections, the records matching reads
    posting_handler.py   the single posting path (manual entry and import commit)
  portfolio/       positions, quotes, valuation, summary
    core/          PURE: valuation, availability, grouping
  imports/         intake, object store, downloads, the job queue and leases, the internal API, results, checks, matching, review, commit (`commit.py`)
    core/          PURE (pydantic allowed): result wire models, stages, checkpoint keys, checks, currencies, reconciliation, draft item facts, joining, matching, review, commit and its posting order, rediff
    object_store.py      OriginalStore and its S3 implementation, the only module that imports the S3 library
    jobs.py              claim, leases, heartbeats, retries: the only caller of the job definer functions
    internal_routes.py   /internal/v1, behind the service caller dependency
  api/             app factory, error envelope, shared wire types, pagination, owner-override guard, OpenAPI and its sign-in, health
  cli/             Typer commands
```

Each feature package that has an HTTP surface contains the same set of files:

| File | Contains | May import |
|---|---|---|
| `core/*.py` | Domain rules as pure functions and frozen dataclasses | `common`, stdlib, `pydantic` (imports only) |
| `tables.py` | SQLAlchemy table definitions | `db` |
| `repository.py` | Queries. Receives an open session and never commits. | `tables`, `db` |
| `service.py` | Use cases. Opens the owner transaction and calls core and the repository. | everything in the feature |
| `schemas.py` | Pydantic wire models: requests, responses, discriminated unions | `api`, `common`, and the feature's `core` for a rule that validation applies, such as the canonical form of an identifier. `ledger` also uses `catalog/core/named_assets.py`, for cash named by its currency. |
| `routes.py` | HTTP handlers. They parse the request, call the service and build the response. Nothing else. A feature's routes come from a function such as `catalog_router(current_user, uow)`, which `api/app.py` calls. | `service`, `schemas`, `api`, and for the router's arguments `auth.identity` and `db.uow` |
| `internal_routes.py` | The same, for `/internal/v1`, from `imports_internal_router(service_caller, uow, …)`. Only `imports` has one. | as `routes.py` |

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
fastapi, starlette, sqlalchemy, asyncpg, psycopg, alembic, boto3, botocore, pydantic_ai, anthropic, docling, openpyxl, xlrd
```

It also rejects float literals and `float(...)` calls ([coding conventions](#coding-conventions)).

Step 3.2 adds `boto3` and `botocore` to that list. The extractor's libraries stay on it, so nothing of theirs comes back by accident.

The same test enforces more rules:
- Only `db/uow.py` opens sessions or names `app.owner_id` ([data-model.md](data-model.md#owner-context-per-transaction)).
- The pre-authentication lookup functions (`auth_find_identity`, `auth_list_users`) are referenced only in `auth/repository.py`.
- The job functions `claim_extraction_job` and `job_lease_for_token` are referenced only in `imports/jobs.py`.
- Only `imports/object_store.py` imports `boto3` or `botocore` (from step 3.2).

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
- **Owner IDs come only from the server.** They are taken from the identity, or, at `/internal/v1`, from the job row that the request's lease names. A request that carries `owner_id` is rejected with `422` ([security.md](security.md#owner-override)).
- **Services use their own dependency.** Every `/internal/v1` route depends on `auth/dependencies.py::service_caller_dependency` and receives a `ServiceCaller`, never a `CurrentUser`. No other route accepts a service token ([security.md](security.md#service-access)).

## The shared posting path

Spec §7 (DRY) requires manual entries and confirmed imports to share one posting handler:

| Caller | Transaction opened by | Calls |
|---|---|---|
| `POST /operations` | `ledger.service.create_operation` | `posting_handler.post_operation(session, owner, command)` |
| `POST /operations/{id}/corrections` | `ledger.service.correct_operation` | `posting_handler.correct_operation(...)` |
| `POST /balance-snapshots` | `ledger.service.record_snapshot` | `posting_handler.record_snapshot(...)` |
| `POST /imports/{id}/commit` | `imports.commit.commit` | the same three functions, plus `catalog.service.add_terms_version`, once per item or joined pair, with `source=ImportSource(job, document_date)` |

`post_operation` plans the command, locks its accounts ([accounting.md](accounting.md#concurrency-and-locking)) and checks its legs against their [opening](accounting.md#opening-day) and [closing](accounting.md#closing-day) days first, so a command they refuse writes nothing. It then writes the operation, its original revision with the command as the payload, and the legs with their components. Last, it checks the [invariants](accounting.md#invariants) against what the transaction now holds. It returns the operation's ID.

`correct_operation` locks the operation and checks `expected_revision` first. It then plans the replacement, if there is one, locks the accounts and lots both revisions touch, and runs the same checks on the replacement as a posting does. It retires the old legs, writes the new revision with its reason, and checks the invariants again from the earliest day either revision changes. It returns the balances it changed ([accounting.md](accounting.md#corrections)).

`record_snapshot` locks the snapshot's account in the same way, checks the snapshot against the others of its account and asset, and writes it, together with the checkpoint an adopted opening leaves behind. If the anchor moved, it checks the holding's balances again from the new anchor on. It returns the snapshot's ID ([accounting.md](accounting.md#recording-snapshots)). A snapshot's `source` text is one of its own facts.

All three take two options that only an import commit uses. `source` is the import the record comes from, which the revision or the snapshot records ([data-model.md](data-model.md#ledger)); without it, the record is the owner's own. `deferred` puts the balance and lot checks off to the end of the batch ([accounting.md](accounting.md#deferred-checks)). The commit itself writes the evidence links and the external IDs, once every record exists.

`catalog.service.add_terms_version` stores a version of a deposit's terms, for `PATCH /accounts/{id}` and the commit alike. Its caller has locked the account.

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
| `OriginalStore` | `imports/object_store.py` | `S3OriginalStore`, for any S3-compatible store ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)). |
| Document extraction | the [internal contract](contracts/document-extraction-v1.yaml) | portled-doc-extractor, and in tests the controlled extractor ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)). Another job type would get a contract of its own. |
| `Clock` | `common/clock.py` | `SystemClock`, and `FixedClock` for tests (the signing keys' cache, leases, backoffs). |
| Identity provider | `auth/signing_keys.py`, `auth/access_tokens.py` | Any OpenID Connect provider that issues RFC 9068 access tokens: its issuer, audience and algorithms are settings, `PORTLED_OIDC__*`. Keycloak in Compose. |

Readers and the extraction model live in the extractor ([extractor-requirements.md](extractor-requirements.md)).

## Coding conventions

- **Names come from the domain.** A function name says whether it calculates a balance (`balance_as_of`), validates a draft item (`check_item`) or posts a transaction (`post_operation`).
- **Handlers stay short.** A route parses, calls one service function and builds the response.
- **Comments explain why.** A complex rule, such as how the opening anchor is chosen, gets a comment that explains the reason and links to the matching section in [accounting.md](accounting.md).
- **Money is `Decimal` everywhere.**
  - Arithmetic runs in `common.decimals.LEDGER_CONTEXT` (precision 50, `ROUND_HALF_EVEN`). A valuation keeps its values as exact `fractions.Fraction`s until its total is rounded, since an inverse FX rate divides ([accounting.md](accounting.md#valuation-and-report-currency)).
  - Rounding for display happens only when the response is built.
  - Python `float` is not allowed in core modules. The architecture test rejects float literals and `float(...)` calls in `core/`.
- **Operation variants are explicit.** There is one frozen dataclass and one plan function per type. `posting.PLANS` maps each command class to its function, in place of a `match` on the type. Complex rules are split into named steps.
- **Abstractions must earn their place.** One is added only when it removes duplication that already exists, or makes a needed substitution possible.

## Configuration overview

All settings come from environment variables prefixed with `PORTLED_`. Each process reads its own settings class, and signs in as its own database role. The API and the CLI also read the identity provider's settings, `PORTLED_OIDC__*`. The API reads the object store's, `PORTLED_OBJECT_STORE__*`, the queue's, `PORTLED_JOBS__*`, and which clients are extractors, `PORTLED_EXTRACTOR__*`. In Compose the two login roles share one password ([operations.md](operations.md#environment-variables)). The extractor's settings, including the model provider's key, belong to its own project. The full list is in [operations.md](operations.md#environment-variables).
