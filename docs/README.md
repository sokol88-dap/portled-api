# Portfolio Ledger documentation

This folder holds the design and the build plan for `portfolio-ledger`, the service behind the "Asset ledger" section. The requirements themselves are in the [specification](../portfolio-ledger-spec-en.md) at the repository root.

How the three kinds of document relate:
- **The spec** says *what* the service must do.
- **These documents** say *how*, in what *order*, and *why*.
- **The ADRs** in [`decisions/`](#architecture-decision-records) record the choices the spec leaves open.

If a document here disagrees with the spec, the spec wins. Fix the document.

## Status

| Stage | Scope | Status |
|---|---|---|
| 0. Foundation | Tooling, config, roles and baseline migration, test DB, app and readiness, Docker and Compose, CI | Done: steps 0.1–0.7 merged |
| 1. Identity and catalog | RLS, Keycloak and local users, access tokens, institutions, accounts, assets, deposit terms, settings | In progress: 1.1–1.7 done, authentication rebuilt on Keycloak ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)); 1.8 in progress |
| 2. Manual accounting | Ledger, transfers, lots, restrictions, snapshots, corrections, valuation | Not started |
| 3. Documents | Intake, worker, readers, extraction, checks, matching, review, commit | Not started |
| 4. Build and acceptance | Image hardening, Compose smoke test, A01–A15, evaluation, handoff | Not started |

Update this table when a stage's *Done when* checks pass in CI.

## Reading order

| # | Document | Read it to learn |
|---|---|---|
| 1 | [development-plan.md](development-plan.md) | The ordered steps, what *done* means for each one, the acceptance matrix, demos, the handoff checklist and the open decisions |
| 2 | [architecture.md](architecture.md) | Processes, module layout, layering, request lifecycle, and the trace of one transfer |
| 3 | [data-model.md](data-model.md) | Tables, keys, row-level security, roles, grants, definer functions and the owner context |
| 4 | [security.md](security.md) | Keycloak and access tokens, signing keys, local users and their lifecycle, revocation, isolation, logging, file privacy and the LLM posture |
| 5 | [accounting.md](accounting.md) | Operation variants, transit, lots, availability, balances, corrections, concurrency, idempotency, valuation and worked examples |
| 6 | [api.md](api.md) | Conventions, errors and reason codes, auth for each endpoint, examples, spec additions and OpenAPI |
| 7 | [import-pipeline.md](import-pipeline.md) | Stages, leases, intake, readers, chunking, the PydanticAI agent, model configuration, checks, matching, review, commit and re-extraction |
| 8 | [operations.md](operations.md) | Environment variables, Compose, Keycloak (realm, people, tokens, production, troubleshooting), upgrades, backups, the image, CI, vulnerability scanning and model selection |
| 9 | [testing.md](testing.md) | Test layers, database fixtures, running the tests, the A01–A15 matrix and the extraction evaluation |
| 10 | [engineering-practices.md](engineering-practices.md) | How code is written and reviewed: Clean Code, SOLID, KISS, DRY, YAGNI, PEP 8, docstrings, type annotations, and which tool enforces each practice |
| 11 | [build-prompts.md](build-prompts.md) | The prompt for each step, plus the ship, review, CI-fix and stage-gate prompts. The standing rules for every AI agent are in [`AGENTS.md`](../AGENTS.md), and the agent skills are in `.agents/skills/`. |

## Architecture decision records

| ADR | Decision |
|---|---|
| [0001](decisions/0001-python-3-14.md) | Python 3.14 everywhere |
| [0002](decisions/0002-sync-sqlalchemy.md) | Synchronous SQLAlchemy with psycopg 3. **Superseded** by [0018](decisions/0018-async-sqlalchemy-with-asyncpg.md): async SQLAlchemy, with asyncpg by default. |
| [0003](decisions/0003-uuidv7-ids.md) | UUIDv7 identifiers |
| [0004](decisions/0004-rls-roles-and-definer-functions.md) | Row-level security, separate roles, SECURITY DEFINER lookups. Its lookups are `auth_find_identity` and `auth_list_users` since [0017](decisions/0017-keycloak-oidc-local-authorization.md). |
| [0005](decisions/0005-derived-balances.md) | Balances are derived, not stored |
| [0006](decisions/0006-holders-buckets-transit.md) | Holders, buckets, and a transit holder for each transfer |
| [0007](decisions/0007-unsplit-lots-with-allocations.md) | Lots are never split; allocations move portions |
| [0008](decisions/0008-db-backed-login-throttle.md) | Login rate limiting stored in PostgreSQL. **Superseded** by [0017](decisions/0017-keycloak-oidc-local-authorization.md): Keycloak's brute-force protection. |
| [0009](decisions/0009-hmac-csrf-tokens.md) | Stateless HMAC CSRF tokens. **Superseded** by [0017](decisions/0017-keycloak-oidc-local-authorization.md): the API has no cookies. |
| [0010](decisions/0010-docling-tesseract-cpu-torch.md) | Docling with Tesseract OCR and CPU-only torch |
| [0011](decisions/0011-file-then-row-intake.md) | Durable file first, then database rows |
| [0012](decisions/0012-controlled-model-in-ci.md) | Controlled model responses in CI, real model run separately. Its `PORTLED_EXTRACTION_MODEL` is named `PORTLED_EXTRACTION__MODEL` since [0016](decisions/0016-settings-groups.md). |
| [0013](decisions/0013-idempotency-in-write-transaction.md) | Idempotency keys inside the write transaction |
| [0014](decisions/0014-modules-directly-in-src.md) | The modules sit directly in `src/`, which is the package |
| [0015](decisions/0015-user-administration-lookups.md) | User administration through definer functions. `users create` is gone and `users link` is new since [0017](decisions/0017-keycloak-oidc-local-authorization.md); `users list` still runs only as `portled_migrator`. |
| [0016](decisions/0016-settings-groups.md) | Settings of one concern form a group. Its session, throttle and token groups are gone since [0017](decisions/0017-keycloak-oidc-local-authorization.md). |
| [0017](decisions/0017-keycloak-oidc-local-authorization.md) | Keycloak as the identity provider, standard OpenID Connect, local token validation, and authorization inside Portled |
| [0018](decisions/0018-async-sqlalchemy-with-asyncpg.md) | Async SQLAlchemy, with asyncpg by default or psycopg, and each image built with one of them |

**Writing a new ADR.** Copy the shape of an existing one: Status, Spec reference, Context, Decision, Consequences, and Alternatives considered where there were any. Give it the next number. Never rewrite an accepted ADR. Add a new one that supersedes it.

## Glossary

| Term | Meaning |
|---|---|
| **Identity** | A person or service at the identity provider, named by the pair (issuer, subject) of its access tokens. |
| **Local user** | Portled's user of an identity, provisioned on its first request. `users.id` is the `owner_id` that scopes every private row. |
| **Owner** | A signed-in local user. |
| **Owner context** | The transaction-local setting `app.owner_id`, set from the local user of a validated access token, or from the trusted job record in the worker. Row policies compare every private row against it. |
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
| **Import job / attempt / chunk** | A job is one upload being processed. An attempt is one extraction run, with its versions recorded. A chunk is a window of pages or rows that is extracted and saved on its own. |
| **Fragment** | A citable unit of a source document: a sheet range, CSV rows, or a PDF text block with page and coordinates. |
| **Draft item** | One proposed fact from extraction (`operation`, `balance_snapshot`, `contract_terms` or `unclassified`), together with its issues, candidates and the owner's decision. |
| **Evidence ref / evidence link** | An evidence ref ties a draft item's fields to fragments of the original file. An evidence link connects a committed fact to its evidence refs. |
| **Idempotency key** | A client-chosen key that makes a command safe to retry. It is scoped to the owner, method and resource. |
| **Controlled model** | A deterministic PydanticAI `FunctionModel` that CI uses in place of a real LLM. |
