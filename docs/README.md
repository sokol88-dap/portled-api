# Portfolio Ledger documentation

This folder holds the design and the build plan for `portfolio-ledger`, the service behind the "Asset ledger" section, also called portled-api. The requirements themselves are in the [specification](../portfolio-ledger-spec-en.md) at the repository root. Document extraction runs as a separate service, portled-doc-extractor, with its own repository and plan. This folder holds the contract between the two and the requirements handed over to it.

How the three kinds of document relate:
- **The spec** says *what* the service must do.
- **These documents** say *how*, in what *order*, and *why*.
- **The ADRs** in [`decisions/`](#architecture-decision-records) record the choices the spec leaves open.

If a document here disagrees with the spec, the spec wins. Fix the document.

## Status

| Stage | Scope | Status |
|---|---|---|
| 0. Foundation | Tooling, config, roles and baseline migration, test DB, app and readiness, Docker and Compose, CI | Done: steps 0.1–0.7 merged |
| 1. Identity and catalog | RLS, Keycloak and local users, access tokens, institutions, accounts, assets, deposit terms, settings | Done: steps 1.1–1.8 merged, authentication rebuilt on Keycloak ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)) |
| 2. Manual accounting | Ledger, transfers, lots, restrictions, snapshots, corrections, valuation | Done: steps 2.1–2.11 merged |
| 3. Documents | Retiring the bundled worker, object storage and intake, service authentication, the job queue and leases, results and checkpoints, checks, matching, review, commit, re-extraction | Done: steps 3.1–3.11 merged, tested with the controlled extractor. Replanned on 2026-12-15 for the separate extraction service ([ADR-0019](decisions/0019-document-extraction-service.md)). Step 3.12 is deferred. |
| 4. Build and acceptance | API image hardening, Compose smoke test with the extractor's image, A01–A16, evaluation evidence, handoff | In progress: step 4.1 merged. Step 4.2 is not done: it [waits for the extractor's published image](development-plan.md#42-integration-smoke-tests-and-restart-persistence). Step 4.3 is not done: the acceptance tests that need no image are complete, and the [evaluation report](development-plan.md#43-full-acceptance-matrix-and-evaluation-evidence) hasn't been supplied. Step 4.4 is not done: the README and the [handoff](handoff.md) are written, and the dry run [waits for the extractor's repository](development-plan.md#44-readme-quickstart-and-handoff). |
| 5. What the web interface needs | The public contract as a file, with its reason codes, the web interface's Keycloak client, the value and the latest statement of each holding, newest first and what was voided, currencies and countries, cash in a new currency, an operation in the form its correction takes, what an import still needs, one item and its record, a controlled extractor for a throwaway stack | In progress: steps 5.1, 5.1.1 and 5.2 to 5.4 are built. Steps 5.5 to 5.7, with 5.5.1, 5.5.2 and 5.6.1, are [planned](development-plan.md#stage-5--what-the-web-interface-needs). |

Update this table when a stage's *Done when* checks pass in CI.

## Reading order

| # | Document | Read it to learn |
|---|---|---|
| 1 | [development-plan.md](development-plan.md) | The ordered steps, what *done* means for each one, the acceptance matrix, demos, the handoff checklist and the open decisions |
| 2 | [architecture.md](architecture.md) | The five components, processes, deployments on one PC and on two, module layout, layering, request lifecycle, and the trace of one transfer |
| 3 | [data-model.md](data-model.md) | Tables, keys, row-level security, roles, grants, definer functions and the owner context |
| 4 | [security.md](security.md) | Keycloak and access tokens, signing keys, local users and their lifecycle, revocation, service access for the extractor, presigned URLs, isolation, logging, file privacy and the LLM posture |
| 5 | [accounting.md](accounting.md) | Operation variants, transit, lots, availability, balances, corrections, concurrency, idempotency, valuation and worked examples |
| 6 | [api.md](api.md) | Conventions, errors and reason codes, auth for each endpoint, the internal job API, examples, spec additions and OpenAPI |
| 7 | [import-pipeline.md](import-pipeline.md) | Stages, intake and object storage, storage recovery, the job queue, leases and retries, results and checkpoints, checks, matching, review, commit, re-extraction and consent |
| 8 | [contracts/portled-api-v1.json](contracts/portled-api-v1.json) | The public contract, for clients of `/api/v1`: the OpenAPI document as a versioned file, generated from the code. Read its diff, not the file. |
| 9 | [contracts/document-extraction-v1.yaml](contracts/document-extraction-v1.yaml) | The internal contract with portled-doc-extractor: endpoints, schemas, leases, retries, idempotency, limits and versioning. This repository owns it. |
| 10 | [extractor-requirements.md](extractor-requirements.md) | What portled-doc-extractor must do: modes, protocol duties, readers, chunking, the agent, model configuration, source validation, image, tests and evaluation |
| 11 | [operations.md](operations.md) | Environment variables, Compose, object storage, running the extractor, Keycloak (realm, people, the clients of the extractor and the web interface, tokens, production, troubleshooting), upgrades, backups, the image, CI, vulnerability scanning, model selection and queue metrics |
| 12 | [testing.md](testing.md) | Test layers, database and object store fixtures, the controlled extractor, contract tests, running the tests, the A01–A16 matrix with the test that proves each assertion, and the extraction evaluation |
| 13 | [handoff.md](handoff.md) | What was run and verified, with its output, what waits for portled-doc-extractor, what only the user can supply, and the outstanding limitations |
| 14 | [engineering-practices.md](engineering-practices.md) | How code is written and reviewed: Clean Code, SOLID, KISS, DRY, YAGNI, PEP 8, docstrings, type annotations, and which tool enforces each practice |
| 15 | [build-prompts.md](build-prompts.md) | The prompt for each step, plus the ship, review, CI-fix, stage-gate, contract and hand-over prompts. The standing rules for every AI agent are in [`AGENTS.md`](../AGENTS.md), and the agent skills are in `.agents/skills/`. |

## Architecture decision records

| ADR | Decision |
|---|---|
| [0001](decisions/0001-python-3-14.md) | Python 3.14 everywhere |
| [0002](decisions/0002-sync-sqlalchemy.md) | Synchronous SQLAlchemy with psycopg 3. **Superseded** by [0018](decisions/0018-async-sqlalchemy-with-asyncpg.md): async SQLAlchemy, with asyncpg by default. |
| [0003](decisions/0003-uuidv7-ids.md) | UUIDv7 identifiers |
| [0004](decisions/0004-rls-roles-and-definer-functions.md) | Row-level security, separate roles, SECURITY DEFINER lookups. Its lookups are `auth_find_identity` and `auth_list_users` since [0017](decisions/0017-keycloak-oidc-local-authorization.md). `portled_worker` is retired and the job lookups are `claim_extraction_job` and `job_lease_for_token`, run by `portled_api`, since [0019](decisions/0019-document-extraction-service.md) and [0021](decisions/0021-internal-job-api-over-postgresql-queue.md). |
| [0005](decisions/0005-derived-balances.md) | Balances are derived, not stored |
| [0006](decisions/0006-holders-buckets-transit.md) | Holders, buckets, and a transit holder for each transfer |
| [0007](decisions/0007-unsplit-lots-with-allocations.md) | Lots are never split; allocations move portions |
| [0008](decisions/0008-db-backed-login-throttle.md) | Login rate limiting stored in PostgreSQL. **Superseded** by [0017](decisions/0017-keycloak-oidc-local-authorization.md): Keycloak's brute-force protection. |
| [0009](decisions/0009-hmac-csrf-tokens.md) | Stateless HMAC CSRF tokens. **Superseded** by [0017](decisions/0017-keycloak-oidc-local-authorization.md): the API has no cookies. |
| [0010](decisions/0010-docling-tesseract-cpu-torch.md) | Docling with Tesseract OCR and CPU-only torch. **Superseded** for this repository by [0019](decisions/0019-document-extraction-service.md): the decision moves to portled-doc-extractor. |
| [0011](decisions/0011-file-then-row-intake.md) | Durable file first, then database rows. **Superseded** by [0020](decisions/0020-originals-in-s3-object-storage.md): a `pending` row first, then the object, then `stored` with the job. |
| [0012](decisions/0012-controlled-model-in-ci.md) | Controlled model responses in CI, real model run separately. Its `PORTLED_EXTRACTION_MODEL` is named `PORTLED_EXTRACTION__MODEL` since [0016](decisions/0016-settings-groups.md). **Superseded** by [0023](decisions/0023-controlled-extractor-in-ci.md): a controlled extractor here; the controlled model and the evaluation move to the extractor. |
| [0013](decisions/0013-idempotency-in-write-transaction.md) | Idempotency keys inside the write transaction |
| [0014](decisions/0014-modules-directly-in-src.md) | The modules sit directly in `src/`, which is the package. The `document-import-worker` script goes with [0019](decisions/0019-document-extraction-service.md). |
| [0015](decisions/0015-user-administration-lookups.md) | User administration through definer functions. `users create` is gone and `users link` is new since [0017](decisions/0017-keycloak-oidc-local-authorization.md); `users list` still runs only as `portled_migrator`. |
| [0016](decisions/0016-settings-groups.md) | Settings of one concern form a group. Its session, throttle and token groups are gone since [0017](decisions/0017-keycloak-oidc-local-authorization.md). Its `jobs` group moves to `ApiSettings`, and its `extraction` group to the extractor, since [0019](decisions/0019-document-extraction-service.md). |
| [0017](decisions/0017-keycloak-oidc-local-authorization.md) | Keycloak as the identity provider, standard OpenID Connect, local token validation, and authorization inside Portled. Services reach `/internal/v1` since [0022](decisions/0022-service-authentication-for-internal-endpoints.md). |
| [0018](decisions/0018-async-sqlalchemy-with-asyncpg.md) | Async SQLAlchemy, with asyncpg by default or psycopg, and each image built with one of them. There is no asyncio worker here since [0019](decisions/0019-document-extraction-service.md). |
| [0019](decisions/0019-document-extraction-service.md) | Document extraction runs as a separate service, portled-doc-extractor, with no database access and no shared code. The API no longer repeats its source checks since [0024](decisions/0024-extractor-owned-source-checks.md). |
| [0020](decisions/0020-originals-in-s3-object-storage.md) | Originals in a private S3-compatible bucket, read by the extractor through presigned URLs; Garage for local development |
| [0021](decisions/0021-internal-job-api-over-postgresql-queue.md) | A versioned internal job API over a PostgreSQL job queue: claims, leases with fencing tokens, heartbeats, checkpoints, retries, no broker |
| [0022](decisions/0022-service-authentication-for-internal-endpoints.md) | The extractor's Keycloak client and role, a service-caller dependency for `/internal/v1`, and local HTTP mode's host aliases |
| [0023](decisions/0023-controlled-extractor-in-ci.md) | A controlled extractor in this repository's CI, the extractor's image pinned by digest end to end |
| [0024](decisions/0024-extractor-owned-source-checks.md) | The extractor owns every check against the source, and the API never interprets document text |
| [0025](decisions/0025-holdings-in-the-portfolio-summary.md) | The portfolio summary returns each holding with its value and its latest statement, when asked. Built in step 5.3. |
| [0026](decisions/0026-stored-counts-of-an-imports-items.md) | Which items are clear, and an import's item counts, are stored. Built in step 5.6. |
| [0027](decisions/0027-controlled-extractor-against-a-throwaway-stack.md) | The controlled extractor runs from this checkout against a throwaway stack. Built in step 5.7. |
| [0028](decisions/0028-a-currency-beside-the-asset-id.md) | A command names cash by its currency wherever it names an asset. Built in step 5.5.1. |
| [0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md) | An operation shows its facts in the form a command takes. Built in step 5.5.2. |

**Writing a new ADR.** Copy the shape of an existing one: Status, Spec reference, Context, Decision, Consequences, and Alternatives considered where there were any. Give it the next number. Never rewrite an accepted ADR. Add a new one that supersedes it.

## Glossary

| Term | Meaning |
|---|---|
| **Identity** | A person or service at the identity provider, named by the pair (issuer, subject) of its access tokens. |
| **Local user** | Portled's user of an identity, provisioned on its first request. `users.id` is the `owner_id` that scopes every private row. |
| **Owner** | A signed-in local user. |
| **Owner context** | The transaction-local setting `app.owner_id`, set from the local user of a validated access token, or, at `/internal/v1`, from the job row that the request's lease names. Row policies compare every private row against it. |
| **Access token** | A short-lived JWT from the identity provider (RFC 9068), sent as `Authorization: Bearer`. The API validates it locally. |
| **Holder** | Where a quantity sits: either an account, or the transit holder of one specific transfer. |
| **Bucket** | The stored availability class of a quantity: `available`, `blocked` or `in_transit`. Contractual and pension restrictions are derived, not stored. |
| **Operation / revision** | An operation is one real-world event with a stable ID. A revision is an immutable version of its facts. Corrections add revisions. |
| **Movement** | One signed leg of a revision on a (holder, asset, bucket) cell, with its own booking date. |
| **Posting plan** | What one command posts, worked out without the database: its legs in order, each with its lot allocations, and an income credit's leg with its components. |
| **Component** | A disclosed part of an amount that is not posted separately, such as gross income, withholding or a fee inside an income credit. |
| **Anchor (opening)** | An end-of-day `opening` balance snapshot. In ledger mode, balances start from it and add only the movements dated strictly after it. |
| **Checkpoint (statement)** | A `statement` balance snapshot that is compared with the calculated balance. The difference is `stated − calculated`. |
| **Tracking mode** | `ledger` means the balance comes from the anchor plus movements. `snapshot` means it is the latest confirmed observation, as for pensions. |
| **Lot / lot allocation** | A lot is one acquisition: its quantity, cost and date. A lot allocation is the signed part of a lot that one movement carries. Lots are never split. |
| **Coverage** | `complete` when every holding could be valued, otherwise `partial`. Partial coverage comes with an itemised `unvalued` list. |
| **Import job / attempt / chunk** | A job is one upload being processed, of the job type `document_extraction`. An attempt is one extraction run, with its versions recorded. A chunk is a window of pages or rows that is extracted and saved on its own; the saved chunks are the attempt's checkpoint. |
| **Extractor** | portled-doc-extractor, the separate service that reads and extracts documents. It runs in `--drain` or `--daemon` mode, and has no database access. |
| **Lease / lease token** | A lease is the right of one extractor instance to work on one job until it expires. Its token is a random value the claim returns once; every later request about the job carries it, and the API keeps only its hash. |
| **Service caller** | The extractor, as `/internal/v1` sees it: a validated token of an extractor client with the `portled-extractor` role. It never becomes a user. |
| **Presigned URL** | A short-lived URL, signed by the API, that lets the extractor download one original from the object store without credentials of its own. |
| **Internal contract** | [`contracts/document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml): the versioned API between portled-api and the extractor. |
| **Fragment** | A citable unit of a source document: a sheet range, CSV rows, or a PDF text block with page and coordinates. |
| **Draft item** | One proposed fact from extraction (`operation`, `balance_snapshot`, `contract_terms` or `unclassified`), together with its issues, candidates and the owner's decision. |
| **Evidence ref / evidence link** | An evidence ref ties a draft item's fields to fragments of the original file. An evidence link connects a committed fact to its evidence refs. |
| **Idempotency key** | A client-chosen key that makes a command safe to retry. It is scoped to the owner, method and resource. |
| **Controlled model** | A deterministic PydanticAI `FunctionModel` that the extractor's CI uses in place of a real LLM. |
| **Controlled extractor** | A test client in this repository that drives the internal API with recorded results, in place of the real extractor. |
