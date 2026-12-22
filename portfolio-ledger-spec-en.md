# Portfolio Ledger API — implementation specification

Version 1.5 · 22 December 2026 · Service `portfolio-ledger` · UI section “Asset ledger” · API base path `/api/v1`

## 1. Assignment for the coding agent

Build the first asset ledger service for several independent portfolio owners. Each person signs in to their own account, selects a date and sees their holdings by country, institution and financial account. They can trace a balance to its underlying movements and the statement that supports them. Owners can enter transactions manually and upload documents with unfamiliar layouts. Imported records enter the ledger after the owner confirms them.

Read the existing repository and follow its conventions where compatible with this specification. Deliver a working API, sign-in through a Keycloak identity provider, private object storage for originals, the internal job API that the separate document extraction service uses, migrations, Dockerfile, Docker Compose setup and GitHub Actions workflow. The extraction service, `portled-doc-extractor`, is built and released from its own repository, under its own plan. Each stage must have an outcome that can be exercised through the UI or HTTP. In the handoff, give the startup commands, checks actually run and observed limitations. Section 8 defines acceptance.

### First-release coverage

| Group in “My assets” | What the API provides |
|---|---|
| Bank cash | Balances in original currencies by institution and account, movements, internal transfers and both executed amounts of an FX conversion. |
| Term deposits | A separate account for each contract, principal placed, top-ups, credited interest, dates, compounding, renewal and early withdrawal terms. |
| Pension savings | A restricted retirement account, latest known balance and statement date. The owner can create the account while its provider or amount is unknown. |
| Cryptoassets | Balances on exchanges and in self-custody wallets, transfers and network fees. A renamed wallet retains its full history. |
| Securities | Positions by broker, acquisition lots, partial transfers, assets in transit and restrictions on part of a position. |

Each owner’s financial accounts make up their personal portfolio. One person, for example, has accounts in Russia, Georgia and Canada, plans spending in Russia in RUB and uses USD as their goal currency. A second owner chooses their own countries and currencies. Each owner chooses their display currency and can change it at any time. The owner of a closed Canadian account can still query its history and upload its older statements.

The first release includes the service, the document extraction service and a Keycloak realm for signing in and managing access. The full portfolio UI, direct bank sync, budgeting, opportunity analytics, alerts, retirement planning and tax calculations by residency period belong to later stages. Capture actual income, fees, withholding, dates and sources in this release for those future calculations.

## 2. Architecture and local runtime

Use a modular Python/FastAPI backend, PostgreSQL, SQLAlchemy, Alembic migrations and private S3-compatible object storage for original files. Document extraction runs as a separate service, `portled-doc-extractor`, with its own repository, dependencies, image, configuration, CI and releases. The two services share no code. They communicate only through a versioned internal HTTP API that the API owns, and the extraction service starts every exchange. Modules inside the API communicate through Python calls. PostgreSQL holds jobs, leases, draft revisions and progress, and only the API reaches it.

```mermaid
flowchart TD
    U["Browser or API client"] -->|"OpenID Connect sign-in"| K["Keycloak identity provider"]
    U -->|"HTTPS, Bearer access token"| A["Portfolio Ledger API"]
    A -.->|"discovery and JWKS, cached"| K
    K --> KD[(Keycloak database)]
    A --> C["Catalog and contracts"]
    A --> J["Ledger and balance observations"]
    A --> Q["Positions and valuation"]
    A --> I["Import and review"]
    I -->|confirmed facts| J
    I -->|contract terms| C
    C --> D[(PostgreSQL)]
    J --> D
    Q --> D
    I --> D
    I --> F[("Private object storage")]
    X["Extraction service with PydanticAI"] -->|"client credentials"| K
    X -->|"claims jobs, saves results<br/>(internal API, service token)"| I
    X -->|"presigned GET, one original"| F
```

- The **catalog** owns institutions, accounts, assets, owner settings and dated versions of deposit terms.
- The **ledger** posts all movements and records balance observations. Manual entry and approved imports call the same handlers.
- **Portfolio queries** calculate positions and their value as of a date from confirmed records. Responses carry provenance and valuation coverage.
- **Import and review** accepts files, keeps the job queue, checks extraction results, records owner decisions and commits the approved batch in one transaction.
- The **extraction service** downloads a claimed original from object storage, reads it, extracts data with the model, checks it against the source and returns structured results. It has no database access and never changes portfolio data. The model has read tools for authorized document fragments and catalog entries.

The API, its migrations and its administration commands run from one Docker image. The extraction service has its own image. PostgreSQL data and the object store use separate persistent volumes. The extraction service can run on the same PC as the API or on another one, and it can stay stopped for months: the API stays ready, accepts uploads and serves originals, and jobs wait in the queue. The extraction model and provider are configurable in the extraction service. Section 7 specifies the Compose services and startup order.

### Owner accounts and access

- **Identity provider.** Keycloak runs as a separate service with its own database and keeps people and their credentials: passwords and the password policy, recovery, email verification, multi-factor authentication (TOTP, WebAuthn and passkeys), brute-force protection, sessions and tokens. Registration is closed: the administrator invites each person and grants the realm role `portled-user`. Version the realm configuration in the repository, without secrets or users. The API never accepts a password and never issues a token. [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html)
- **Signing in.** Clients use standard OAuth 2.0 flows: the authorization code flow with PKCE for interactive clients, including the API documentation, the device authorization grant for terminals, and client credentials for services. Do not use the password grant or the implicit grant. Rotate refresh tokens and refuse a reused one. [OAuth 2.0 Security Best Current Practice](https://www.rfc-editor.org/rfc/rfc9700)
- **Access tokens.** Each API request carries a JWT access token (RFC 9068) in `Authorization: Bearer <token>`. Validate it locally with the provider's public keys, found through OpenID Connect Discovery and its JWKS and cached: an allowed asymmetric algorithm, the signature, the token type, the exact issuer, the `portled-api` audience, the expiry and the subject. Refuse ID tokens. Access tokens live five minutes. Keep tokens out of logs and URLs. [JWT access tokens](https://www.rfc-editor.org/rfc/rfc9068)
- **Local users.** The issuer and subject of a token identify the person's local user, whose stable `User.id` is the `owner_id`. The first request of an identity with the `portled-user` role creates its user with default settings, once, even under concurrent requests. Only tokens of clients that act for a person reach or create a user: a service's client credentials never do, whatever its roles. An email address or a user name never identifies a user or links two identities. The administrator lists, disables and links local users with `portfolio-ledger users`. Disabling a user denies its next request, even with an unexpired token.
- **Services.** The extraction service signs in with client credentials of its own confidential client. Only the internal endpoints accept its tokens, and they accept no person's token. A service token never reaches or creates a user and never names an owner: the API takes the owner of internal work from its own job record.
- **One authenticated identity.** After validating the token, the server establishes the owner context from the local user. Every financial read and write uses it. Reject a client-supplied `owner_id` in command bodies or query parameters with `422`. A role from the identity provider never opens another owner's data.

## 3. Data model

The names below describe logical entities. The implementation can combine or split physical tables while preserving the API behavior.

| Entity | Identity and data |
|---|---|
| `User` | The stable `User.id` is the `owner_id`. A user has an external identity, the issuer and subject of the identity provider, and an account status. Credentials, sessions and tokens live in the identity provider. |
| `Institution`, `Account` | Stable IDs within the owner’s catalog. An institution has a name, type and country. An account has an owner, an optional institution, custody country, type, currency or set of currencies, tracking mode and opening/closing dates. A self-custody wallet or a pension account whose provider is unknown may omit the institution. |
| `Asset` | Fiat currency, security or cryptoasset. The same security has one ID across brokers. Store known identifiers for lookup, including ISIN, exchange and ticker, network and token contract address. A shared display name alone is insufficient evidence to merge assets. |
| `DepositTerms` | Deposit account, version effective date, maturity, rate and rate unit, compounding, top-ups, renewal and early withdrawal terms. An expected payment stated in the contract is stored with its source as a contract term. |
| `Operation`, `Movement` | Type, revision, sources and dates. An operation has one or more movements across accounts, assets and dates, including fees. Preserve the document date, each leg’s effective booking date and a time-zone-aware recording timestamp. |
| `Lot`, `LotAllocation` | Original acquisition, date, quantity, known cost and currency, and the portion held in an account or in transit. Partial transfers preserve both portions’ acquisition lineage. Unknown cost has an explicit status. |
| `BalanceSnapshot` | Account, asset, end-of-business-day date, quantity, known availability breakdown, `opening` or `statement` purpose, and source. A correction references the previous observation via `supersedes_id`. |
| `Position`, `Quote` | A position is derived from the ledger or confirmed observations. A quote is the price of one asset unit in `quote_currency`, with a date and source. Use the same direction convention for an FX rate. |
| `ImportJob`, `ImportAttempt`, `DraftItem`, `EvidenceRef` | Owner and original-file hash, stage, revision, lease, extraction attempt and item decision. Evidence identifies the source file and PDF page/region, worksheet and cell range, or CSV rows. Multiple sources can corroborate a single movement. |
| `Settings` | One row per owner. `spending_country`, `spending_currency`, `goal_currency` and `display_currency` change independently. The display preference persists across sign-ins. An account’s country alone does not establish tax residency. |

Represent money, quantities, prices and rates as decimal strings on the wire. Use `Decimal` in Python and an appropriate `NUMERIC` in PostgreSQL, including for fractional crypto units. Apply display rounding separately from fact storage. Record a zero balance when supported by evidence. Return an unknown value as `null` with a status and reason.

### How PostgreSQL separates portfolios

1. **Data ownership.** Require `owner_id NOT NULL` on every table that holds private data. This covers settings, owner-created institutions and assets, accounts, stored positions, manual quotes, ledger entries, lots, statements, drafts, evidence and idempotency records. Read-only system lists of country and currency codes can be shared. A single ISIN can identify one asset across two brokers for the same person. Different owners manage their catalogs independently.
2. **Database relationships.** Make `(owner_id, id)` unique on parent records. Use composite foreign keys between private entities. For example, a movement’s `(owner_id, account_id)` references `accounts(owner_id, id)`. Apply the same check to the other side of a transfer, lot allocations and evidence links. Index frequent queries starting with `owner_id`. Scope command-key uniqueness and file-hash matching to the owner.
3. **Row policies.** Apply `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` to private financial tables. At the start of each transaction, set the authenticated context with `set_config('app.owner_id', …, true)`. Compare it to row ownership in both `USING` and `WITH CHECK`. An absent or empty context exposes zero private rows and prevents writes. The transaction scope clears the owner when a pooled connection is reused. Runtime roles must lack superuser privileges, table ownership and `BYPASSRLS`. Use a separate migration role. Limit pre-authentication identity lookups to the authentication module. [PostgreSQL row policies](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
4. **Extraction jobs and files.** The API's claim may look up a job across owners and return its ID, its owner ID and a lease. The API then reads the catalog and saves results under the owner taken from its trusted job record. The extraction service never supplies an owner. Namespace originals by owner in object storage. Give the extraction service a short-lived URL for one original only while it holds that job's lease, and authorize an owner's access to the import before serving the file. Agent tools, matching and portfolio aggregates use the same boundary.
5. **Existing databases.** If legacy records lack an owner, migrate them using an explicitly designated user or a verified mapping. Reconcile row counts and balances before enforcing mandatory keys and policies. If a mapping is ambiguous, preserve the records and identify the items that need attribution.

## 4. Accounting rules

### Operation types

The `type` field in `POST /operations` selects a request variant. For disclosed fees and withholding, store the account, amount and original currency or asset. The movements below must reconcile to the amounts actually booked to each account.

| `type` | Inputs and effect |
|---|---|
| `cash_in`, `cash_out` | Account, date, asset/currency and quantity. An external inflow or outflow changes one account’s balance. |
| `transfer` | `from_account_id`, `to_account_id`, `asset_id`, `quantity`, `sent_on`, `received_on` when known, and lot allocation when known. One transfer covers both legs, even when different statements document them. A network fee can use a third asset. |
| `fx` | Debit and credit legs with their actual accounts, currencies and amounts. Preserve both amounts, including for a multicurrency account. Reference quotes are used for portfolio valuation only. |
| `buy`, `sell` | Custody account, asset, units, cash account, actual trade amount and currency, date and itemized fees. A purchase opens a lot and a sale reduces the holding. Preserve confirmed lot allocations. |
| `interest`, `dividend` | Account, related asset if applicable and actual credit. Preserve gross income, withholding and fees in their currencies when disclosed. Post the net amount once and link its breakdown. |
| `fee`, `tax_withheld` | A separately booked debit denominated in its actual asset or currency. During reconciliation, link it to any matching debit already accounted for in the related operation. |
| `restrict`, `release` | Account, asset, quantity, date and evidence. Change the availability of the specified portion. Total units held stay the same. |

**Transfers and lots.** Between dispatch and receipt, count the quantity once under the owner’s in-transit holdings. A receiving statement can complete a pending transfer. Securities carry the known proportional acquisition cost and original purchase date. Where several lot allocations are possible, preserve the known facts and flag unresolved attribution for review. Subsequent evidence can complete the cost history.

**Balances and incomplete history.** In ledger mode, start each account/asset pair at its agreed end-of-day opening balance and include movements strictly after that day. A `statement` observation is a reconciliation checkpoint. For a discrepancy, return the calculated amount, the stated amount and the difference `stated − calculated`. When earlier history is backfilled, the owner can adopt an earlier `opening` and atomically turn the former opening into a checkpoint. Indicate incomplete history before the first confirmed anchor. In snapshot mode, such as for pension savings, return the latest confirmed observation on or before the query date and identify its document date. The difference between two pension statements alone does not establish a contribution or income amount.

**History and corrections.** `as_of` is inclusive through the end of the specified business date. Historical reads reflect corrections confirmed by the time of the request. `replace` and `void` create a new revision with a reason and retain the original facts and evidence. Recalculate affected accounts from the earliest changed date. Return a conflict with details when the change would contradict confirmed lot allocations or balances. Lock affected balances/lots in a consistent order and post both sides atomically under concurrency.

**Valuation.** Return the native quantity and the known availability breakdown — available, blocked, contractually or pension restricted, and in transit. Value holdings using quotes dated on or before `as_of`. Cash already in the report currency has a conversion factor of one. Identify prices and dates used, including any FX step from a security’s quote currency. For missing data, return `known_total`, `coverage: partial` and an itemized list of unknown quantities, prices or exchange rates. A priced blocked asset counts once toward the known total and its restriction is reflected in the available amount.

**Report currency.** An explicit `?currency=USD` returns that report in USD. When omitted, use the authenticated owner’s saved `display_currency`. A `PATCH /settings` with `{"display_currency":"GEL"}` changes the default for subsequent requests, including reports for past dates. Revalue the presentation using quotes as of the requested date. Original quantities and currencies, the spending currency and the goal currency retain their values. A one-off `currency` parameter leaves preferences intact. Return `422` for an unknown currency code. For a supported currency with a missing exchange rate, return partial coverage and the reason.

## 5. HTTP API contract

Paths in the tables are relative to `/api/v1`. Normal payloads use JSON. Dates use `YYYY-MM-DD`. Operation, lot and import-item lists support `limit`, an opaque `cursor`, deterministic ordering with an ID tie-breaker and `next_cursor`. The last page has `next_cursor: null`. Each financial endpoint requires the owner’s Bearer access token.

### Identity

| Method and path | Input | Result |
|---|---|---|
| `GET /auth/me` | Bearer access token | `200` with the current user’s ID and the token’s issuer and subject. The first request of an identity creates its user. |

Sign-in, sign-out, token issuance and token revocation happen at the identity provider. Outside the API prefix, serve the API documentation at `GET /docs`, which signs in through the identity provider, and a readiness check at `GET /health/ready`. Readiness returns `200` when the API can serve requests against the current database schema, and `503` while startup is incomplete. Return only status. Describe the OpenID Connect and Bearer schemes in OpenAPI.

### Catalog and settings

| Method and path | Input | Result |
|---|---|---|
| `GET /institutions` | Optional country and type | List banks, brokers, exchanges and pension providers. |
| `POST /institutions` | Name, type and country | Create an institution and return its ID. |
| `GET /institutions/{id}` | ID | Get the institution. |
| `PATCH /institutions/{id}` | Changed fields | Update metadata and return the record. |
| `GET /accounts` | Institution, account kind, status, deposit maturity range | List matching accounts. |
| `POST /accounts` | Type, label, tracking mode, institution and currencies when known | Create a bank, deposit, wallet, brokerage or pension account. |
| `GET /accounts/{id}` | ID and optional `as_of` | Account details, status and terms effective on the date. |
| `PATCH /accounts/{id}` | Label, `closed_on`, resolved pension provider or terms with `effective_on` | Update metadata or add a new version of the contract terms. |
| `GET /assets` | Class, name or identifier | Search assets in the catalog. |
| `POST /assets` | Class, name and known identifiers | Register an asset usable across accounts. |
| `GET /assets/{id}` | ID | Get the asset. |
| `PATCH /assets/{id}` | Descriptive fields and identifiers | Update the asset under its stable ID. |
| `GET /settings` | Current owner | Get currency preferences and spending country. |
| `PATCH /settings` | Changed fields, e.g. `display_currency` | Persist the authenticated owner’s preferences and return the new values. |

### Ledger and portfolio

| Method and path | Input | Result |
|---|---|---|
| `POST /operations` | Payload selected by `type`, dates and available evidence | `201` with the posted operation ID, revision and movements. |
| `GET /operations` | `account_id`, `asset_id`, `lot_id`, `type`, `from_date`, `to_date`, cursor | Chronological history, including transfers sent or received by the selected account. |
| `GET /operations/{id}` | ID | Movements, fees, withholding, lots, revisions and evidence links. |
| `POST /operations/{id}/corrections` | `expected_revision`, reason, `replace` with the full replacement or `void` | New revision, audit history and updated balances. |
| `GET /balance-snapshots` | Account, asset, date and/or purpose | Opening anchors and statement checkpoints with evidence. |
| `POST /balance-snapshots` | Account, asset, date, quantity, known availability breakdown, purpose and source | Record an observation. A correction supplies `supersedes_id` and a reason. |
| `GET /positions` | `as_of` and optional `account_id` and `asset_id` | Native holdings by location and availability as of the date. |
| `GET /lots` | `as_of`, `asset_id` and optional `account_id` | Open lots, units, acquisition cost, currency and original purchase. |
| `GET /portfolio/summary` | `as_of`, optional `currency` and `group_by` | Known total in the requested or saved display currency, available value, missing inputs and quote dates. Group by account kind, institution, country or currency. |
| `GET /quotes` | `asset_id`, `quote_currency` and date range | FX/price history with dates and sources. |
| `POST /quotes` | Asset, quote currency, date, unit price and source | Record a manual quote. |

### Documents and review

| Method and path | Input | Result |
|---|---|---|
| `POST /imports` | `multipart/form-data` with `file`, optional `account_id` and `language` | `202 Accepted`, `import_id`, stage and a `Location` header. A file alone is sufficient. |
| `GET /imports` | Optional account and stage | List the owner’s imports. |
| `GET /imports/{id}` | ID | Stage, revision, inferred accounts and period, page coverage, checks, errors and original-file link. |
| `GET /imports/{id}/items` | Cursor, `kind` and/or status | Draft items, fields, evidence, issues and matching candidates. |
| `PATCH /imports/{id}/items/{item_id}` | Field edits, account mapping, `create`, `link` with target, or `skip` with reason | Save the decision, advance the import revision and rerun affected checks. |
| `POST /imports/{id}/commit` | `expected_revision` and `Idempotency-Key` | Atomic result with counts of created, linked and skipped items. `409` identifies unresolved items. |
| `GET /imports/{id}/file` | ID | Return the owner’s original bytes with the appropriate content type. |

### Internal job API

Paths under `/internal/v1`, outside `/api/v1`, serve only the extraction service: claiming a job, renewing its lease, saving results chunk by chunk, and completing or failing an attempt. The API project owns their contract, `docs/contracts/document-extraction-v1.yaml`, and versions it. Original bytes never travel over these paths.

### Example command and errors

Identifiers in this example are illustrative. An integration test substitutes IDs created through the API.

```http
POST /api/v1/operations
Authorization: Bearer <access-token>
Content-Type: application/json
Idempotency-Key: example-broker-c-broker-d-04

{
  "type": "transfer",
  "from_account_id": "acc-broker-c",
  "to_account_id": "acc-broker-d",
  "asset_id": "asset-example",
  "quantity": "4",
  "sent_on": "2024-06-11",
  "received_on": "2024-06-13",
  "lots": [{"lot_id": "lot-broker-b-01", "quantity": "4"}]
}
```

Support `Idempotency-Key` for operation creation, correction and import commit. Scope a command key to owner, method and resource. Persist the body fingerprint and response in the same transaction as the write. A retry with the same key and payload returns the original result. A different body under the same key, a stale `expected_revision` or unresolved review items returns `409`. Retrying a successful `commit` cannot post items twice, even with a new key.

`401` means the access token is missing or invalid, including an expired token, an ID token and a token for another audience or issuer. Return `403` when a valid token lacks the `portled-user` role or its user is disabled. Return `503` when no trusted signing key can decide the token. `404` covers missing and foreign resources, including references to another owner’s account, lot or import inside an otherwise valid command. `422` indicates invalid request fields or values. Errors carry a machine-readable reason and field path. Include only object details visible to the current owner. Publish request types, operation variants, responses and errors in OpenAPI.

## 6. Document import with PydanticAI

### From original file to draft

1. **Intake.** Save the original bytes privately in object storage, bind them to the owner, compute their hash and create a job. Return `202` after both the stored original and the job are durable. The extraction service must see only available originals, each through a short-lived URL that the API issues with a job lease. Recover or clean up an interrupted upload if storage and database writes do not both succeed.
2. **Reading.** The extraction service supports CSV, XLS, XLSX, text PDFs and scanned PDF pages. For spreadsheets, retain sheet names, row numbers, cell ranges and source values. For PDFs, retain page and text fragment with coordinates where available. Apply OCR to pages that need it, for example with Docling. Report a specific failure reason for unreadable, password-protected or unsupported files.
3. **Extraction.** One PydanticAI agent in the extraction service returns `DocumentDraft` using `output_type=DocumentDraft`. Infer the institution, accounts, period, language and number conventions, sections and financial facts from the content. The bank profile and manual column mapping are optional. For long documents, cover every sheet or page and carry headings, currency and account context across chunks. Record skipped or unreadable regions. Save the results through the internal API one chunk at a time.
4. **Python validation.** The extraction service verifies every value against the source, in any language of the documents: amounts, dates, signs, currencies, classifications, decimal separators, stored cell values, fees and terms. It confirms OCR corrections against the source image, and may revisit a disputed fragment with a bounded model retry. The API stores document text and shows it to the owner, but never interprets it. It checks the structured results: that numbers and dates are valid, that currencies are known and agree with their section or account, that directions agree with signs and types, and that each material field cites an excerpt its fragment contains. For each account/currency pair it reconciles opening balance, movements and closing balance. Where the necessary totals are absent, return an insufficient-data status. The API alone decides what goes to review.
5. **Ledger matching.** Prefer stable external IDs scoped to owner, source and account. Match exact reuploads by `(owner_id, file_hash)`. Two owners importing identical bytes get independent imports. Offer amount/date matches to the owner for review. If a statement contains both sides of a transfer, it can produce one item supported by two pieces of evidence. A receiving statement may link to a pending transfer and supply its receipt date under a revision check.
6. **Owner decision.** Give the client proposed records, original excerpts, discrepancies and possible matches. Allow clear items to be confirmed together. The owner can correct ambiguous fields, link evidence to an existing record, or skip an item with a reason. Route accepted contract terms to the catalog and operations and observations to the ledger. Commit records, evidence, decisions and the import result together.

### Model output contract

`DocumentDraft` contains document-local sections, account references and a list of items. The extraction service delivers it in the chunk results that the internal contract defines. Resolve a raw `account_ref` to the owner’s actual `account_id` during review. Unknown draft fields may be `null`. Posting uses a stricter schema selected by `kind` and `type`.

| `kind` | Content | Effect after confirmation |
|---|---|---|
| `operation` | Dated movement, booked income or change in availability. | Post the fact or link the source to an existing fact. |
| `balance_snapshot` | A stated balance as of a date, including pension savings or blocked units. | Record an observation. A reported balance alone does not establish the date units became blocked. |
| `contract_terms` | Stated term, rate, expected interest and term-deposit conditions. | Add a version of the terms with an effective date. Income is posted when actually credited. |
| `unclassified` | An ambiguous fragment with an unclear meaning or currency. | Show its evidence and reason so the owner can clarify, classify or skip it. |

In this draft, the amount and currency can be traced to four cells in the source worksheet.

```json
{
  "schema_version": "1",
  "sections": [{"ref": "s1", "account_refs": ["dep-01"]}],
  "accounts": [{"ref": "dep-01", "label": "Term deposit 41"}],
  "items": [{
    "section_ref": "s1",
    "kind": "operation",
    "type": "interest",
    "account_ref": "dep-01",
    "booked_on": "2026-10-31",
    "amount": "20.00",
    "currency": "GEL",
    "evidence": [{
      "fields": ["type", "booked_on", "amount", "currency"],
      "sheet": "Deposit GEL",
      "cells": "A8:D8",
      "text": "31.10.2026 | Interest credited | 20.00 | GEL"
    }]
  }]
}
```

### Failure recovery, revisions and privacy

- Normal stages are `queued → reading → extracting → checking → review → committed`. A technical error that exhausts bounded retries produces `failed` with a reason. Financial ambiguity goes to `review`. Persist chunk results and progress across restarts of either service. Extraction service instances claim jobs through the API with an expiring, renewable lease, and an instance that has lost its lease can no longer change the job. After an instance dies, another can resume from the last saved chunk when the lease expires. A request repeated after a lost response has no further effect.
- The extraction service can be stopped for months. Meanwhile the API stays ready and fully usable, accepts uploads and serves originals. Queued jobs neither expire nor use up retries, and the service picks them up when it starts again.
- Record the file ID, schema version, instruction version, model identifier and document coverage for each attempt. On re-extraction, compare drafts and preserve manual decisions with the evidence that supports them. Return changed fragments to review. A successful import is protected against reposting.
- Originals and their previews are private to the owner. Agent tools read authorized fragments and catalog entries. Treat document text as input data. The application owns write and posting permissions. External inference is available when the owner selects cloud processing, sending the fragments needed for the task. The API checks that choice each time it hands out or renews a job, so a job queued long ago follows the owner's current choice. Configure provider credentials externally. For diagnostics, record IDs, stages, timings and reason codes while protecting document contents.
- Start with PydanticAI and PostgreSQL job state, with no message broker. For recurring spreadsheets, an approved column mapping can be saved with a layout signature. New columns, unknown row types or reconciliation discrepancies send the section back for extraction. This optimization follows the end-to-end unfamiliar-layout import.

## 7. Delivery sequence and artifacts

| Stage | Demonstrable result |
|---|---|
| 1. Identity and catalog | Migrations create the schema and row policies on an empty PostgreSQL database. Two people sign in separately, create and close accounts, change preferences and version deposit terms in their respective portfolios. |
| 2. Manual accounting | Operations, transfers, lots, restrictions, observations, corrections and as-of queries work through the shared ledger. The banking, pension, crypto and brokerage scenarios in section 8 pass. |
| 3. Documents | Upload, private download of originals, extraction by the separate service, typed PydanticAI extraction, validation, review and atomic confirmation work end to end, also after the extraction service was stopped for a long time. |
| 4. Build and acceptance | GitHub Actions checks the code, builds the image and runs a smoke test with PostgreSQL, object storage, Keycloak and the extraction service's published image. Verify owner isolation, concurrent writes, repeated imports and data persistence across a Compose restart. |

### Code readability

- **Clean Code.** Name functions and fields after domain concepts. A reader should be able to tell whether a function calculates a balance, validates a draft or posts a transaction. A short HTTP handler parses the request, calls the use case and builds the response. Comments explain the reason for a complex rule, such as the choice of opening balance.
- **SOLID.** Keep balance and lot calculations independent of FastAPI, SQLAlchemy, file storage and model calls. Exercise calculations with `Decimal` values without starting a database. Use narrow interfaces where implementations actually vary, such as the original-file store in the API and the extraction model in the extraction service.
- **DRY and KISS.** Manual entries and confirmed imports share one posting handler. Represent operation variants explicitly and break complex rules into named steps. Introduce an abstraction when it removes a concrete duplication or enables a needed substitution. During review, trace one transfer from its HTTP handler to its journal entry and test.

### Environment and checks

Commit `pyproject.toml`, `uv.lock`, `.python-version`, `Dockerfile`, `.dockerignore`, `compose.yaml`, `.env.example`, `.github/workflows/ci.yml`, the Keycloak realm import, Alembic migrations, API code, the internal contract, a README and tests. The extraction service's repository holds its own files of these kinds. Use one supported Python minor version across development, CI and the image. Pin the uv version for CI and image builds. Manage dependencies and the `dev` group with uv. Put Ruff and mypy settings in `pyproject.toml`. [uv lockfile checks](https://docs.astral.sh/uv/concepts/projects/sync/)

| Check | Command | What it verifies |
|---|---|---|
| Dependencies | `uv lock --check`, then `uv sync --locked --group dev` | A clean environment installs from the committed `uv.lock`. |
| Lint and format | `uv run --locked ruff check .` and `uv run --locked ruff format --check .` | Python errors, import order, common mistakes and consistent formatting. Use the Ruff default groups plus `I`, `B` and `UP`. |
| Types | `uv run --locked mypy src` | Enable `strict = true` for the package. Give a reason for each targeted exception. |
| Behavior | `uv run --locked pytest` | Fast tests cover accounting rules. Use real PostgreSQL for routes, RLS and concurrent transactions, and real S3-compatible storage for originals. |
| Build files | `actionlint` and `hadolint Dockerfile` | The first checks the GitHub Actions workflow and the second checks the Dockerfile. Pin their versions in CI. |
| Vulnerabilities | `pip-audit` on the locked runtime dependencies, and an image scanner on the images | Known vulnerabilities in what the image installs and in the images the stack runs. Pin their versions in CI. |

### Image, Compose and GitHub Actions

1. **Dockerfile.** Use a multi-stage build to produce one image. Install runtime dependencies from `uv.lock` with `uv sync --locked --no-dev`. Include the application and Alembic in the final stage. The extraction service's image holds the libraries and resources needed for supported inputs, including OCR. Run as a non-root user. Exclude local secrets, statements, caches and the virtual environment from the build context. [Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/)
2. **Compose.** Define `db`, `keycloak`, an S3-compatible object store with a one-shot step that creates its private bucket, a one-shot `migrate` service and `api`. Give `db` and `keycloak` health checks. Keycloak runs in production mode, imports the versioned realm, and keeps its data in its own database and role on the same server, which the application roles cannot reach. Pin its image. Once healthy, run `alembic upgrade head` through `migrate`. The API starts after migrations finish successfully. Use `service_healthy` and `service_completed_successfully`. Mount persistent volumes for PostgreSQL and the object store. Separate connection settings by database role. Document local settings in `.env.example` with placeholders for secrets. The extraction service runs from its own image, in a Compose project of its own that joins the API's network, and starts and stops on its own. [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/)
3. **First run.** In the README, explain how to fill in settings from `.env.example`. After that, `docker compose up --build -d` brings up the system on a clean host with Docker and Compose. The administrator creates a person in Keycloak and grants the `portled-user` role. Provide the local URLs of `/docs` and of Keycloak, and an example request with an access token. Also document upgrades of an existing database, test execution and model selection.
4. **GitHub Actions.** Trigger `.github/workflows/ci.yml` on `pull_request` and `push`. Start a PostgreSQL service for integration tests. Run the table’s checks, then build the Docker image and use that same image to run the API and migrations with Compose, together with object storage and the extraction service's image pinned by digest. Check `/health/ready`, sign-in through Keycloak, a request with an access token and processing a synthetic statement to `review`. Required checks use controlled extraction responses. Any failing check fails the workflow. Record the commit SHA and tested image ID in the job summary. `contents: read` is sufficient for this build. Pin external actions by commit SHA and record the version in a comment. [uv in GitHub Actions](https://docs.astral.sh/uv/guides/integration/github/) · [actionlint](https://github.com/rhysd/actionlint) · [Hadolint](https://github.com/hadolint/hadolint)

In the README, show the path from inviting a person in Keycloak and creating a financial account to uploading a statement and querying a confirmed position. Use synthetic or anonymized documents for examples and tests.

Use controlled responses in CI for reproducibility: a controlled extraction service in this project's CI, and a controlled model in the extraction service's own CI. Provide a separate run of the extraction service with a configured real model and an anonymized document. State which checks used a test response, which ones actually called the model and what was observed. Use PydanticAI on the normal extraction path. LangChain is an alternative for a different implementation. LangGraph can be evaluated if long-running, branching workflows emerge.

## 8. Acceptance criteria

All amounts and dates below are synthetic fixtures. For access tests, provision two real test identities, Alice and Boris, each signing in through the identity provider with their own tokens. Exercise financial scenarios through HTTP. Test atomicity, row policies and extraction recovery against PostgreSQL under the application’s runtime roles, with real S3-compatible storage for originals.

| ID | Scenario | Expected result |
|---|---|---|
| A01 | **Bank A (Georgia).** Start with 1,000 USD and zero GEL balances. Exchange 1,000 USD for 2,700 GEL, move 2,000 GEL to a term deposit, and credit 20 GEL in interest. The contract quotes 80 GEL expected interest. | 0 USD, 700 GEL in the current account and 2,020 GEL on deposit. Known total is 2,720 GEL. The ledger contains an FX conversion, an internal transfer and 20 GEL income. The 80 GEL is stored with the terms. |
| A02 | **Broker B → Broker C → Broker D.** Buy 10 shares at 100 RUB each without fees. By 10 June 2024 all 10 have moved to Broker C. Send 4 on 11 June, receive them at Broker D on 13 June and restrict 2 at Broker C on 14 June. | At the end of 12 June, 6 at Broker C, 4 in transit, 0 at Broker D. At the end of 14 June, 4 available and 2 blocked at Broker C, 4 available at Broker D. Total 10. The 4 transferred shares link to the original purchase and its attributable cost of 400 RUB. |
| A03 | **Pension.** Create a retirement account with unknown provider and balance. Enter statements of 75,000 and 78,000 RUB on different dates. | Before the first statement, quantity is unknown and coverage is partial. Between dates, report 75,000 RUB. After the second, report 78,000 RUB, each with its source and date. The difference of 3,000 RUB alone does not create income. |
| A04 | **Crypto.** Wallet A holds 1 ETH. Transfer 0.400 ETH to B, paying a 0.005 ETH network fee from A. Rename B. | A = 0.595 ETH, B = 0.400 ETH, total 0.995 ETH. The transfer and fee can be traced, and wallet B retains its ID and history. |
| A05 | **Backfill.** Start from a 100 GEL closing balance on 30 September. Receive another 20 GEL on 1 October. Import an earlier zero opening on 31 August and the original 100 GEL September credit. The owner adopts the earlier anchor. | The 1 October balance is 120 GEL. The former 100 GEL opening on 30 September becomes a checkpoint. If a 1 October statement shows 125 GEL, return a calculated 120 GEL and a +5 GEL discrepancy. |
| A06 | **Changing display currency.** On 31 October Alice holds 100 USD, 270 GEL and a pension account with unknown balance. The dated quote is 2.70 GEL per USD. Alice starts with display and goal in USD and spending in RUB. Boris displays CAD. Alice saves `display_currency=GEL`, signs in again and queries the same date with and without `currency=USD`. | Before the change the known total is 200.00 USD. After it the default is 540.00 GEL and the one-off override is 200.00 USD. All known value in this fixture is available. Both reports have `coverage: partial`. The next default query still uses GEL. Native balances of 100 USD and 270 GEL, goal USD, spending RUB and Boris’s CAD preference are preserved. Later quotes are excluded. |
| A07 | **Unfamiliar layout.** Exercise CSV, XLS, XLSX, a text PDF and a scanned PDF. Include a file without a bank hint, a two-account statement, repeated table headers and an ambiguous currency. | Each accepted amount, date, currency and type can be traced to its source. The ambiguous field is reviewable. The initial balance persists until confirmation. Unreadable files receive an actionable reason. |
| A08 | **Duplicates.** Upload one file twice, an overlapping statement and evidence for the receiving leg of a transfer. Include two distinct real-world entries of the same amount on the same day with different IDs. | One transfer with both evidence references. A repeated commit adds no movements. The two genuine same-day entries remain distinct. |
| A09 | **Concurrency and rollback.** Post the same command concurrently using the same key and payload. Reuse the key with a changed payload. Submit two independent debits whose combined quantity exceeds available units. Inject failure partway through `commit`. | One record for the identical requests, `409` for the changed payload, and correct available units. After failure the batch is either fully posted or entirely available for safe retry. |
| A10 | **Corrections and recovery.** Correct or void a historical operation, then retry using a stale revision. Stop the extraction service after it saves a chunk and start it again. | The original and reason are traceable. Affected balances are restated and the stale revision returns `409`. Extraction resumes from the saved chunk without duplicating evidence or postings. |
| A11 | **Access and history.** Close an account, query an earlier date and attach an older statement to it. Try to fetch the original with no credentials and under a distinct owner in an isolation test. | The owner can inspect the closed account’s history. Other identities cannot retrieve its contents. The unauthenticated request returns `401` and the foreign ID returns `404`. |
| A12 | **Isolation through the API and the extraction service.** Alice and Boris upload identical bytes, which the extraction service processes, and use the same command key. As Boris, request Alice’s account, operation, original and draft, then list records and request a summary. Use Alice’s account in a transfer and link to her operation during import review. Send Alice’s `owner_id` in a request. | Both imports and both commands are independent. Lists, matching candidates, extraction results and summaries contain only the caller’s records. Foreign IDs and cross-owner references return `404`. Supplying an owner override returns `422`. Both owners’ balances and files remain intact. |
| A13 | **Access lifecycle.** Alice and Boris sign in through the identity provider and query positions with their access tokens. Try a request without a token, with a tampered, expired or foreign-audience token, with an ID token, with a token that lacks the `portled-user` role, and after the administrator disables Alice’s user. Call a user endpoint with the extraction service's token, an internal endpoint with Alice's token, and an internal endpoint with invalid service credentials. | Each token reaches only its owner’s portfolio, and every token of one identity reaches the same user. Missing and invalid tokens return `401`. A token without the role and a disabled user return `403`, and no refused request creates a user. Boris keeps his access. The service token gets `403` at the user endpoint, Alice's token gets `403` at the internal endpoint, and invalid service credentials get `401`. |
| A14 | **Isolation in PostgreSQL.** As the runtime role, query a private table without a `WHERE` filter and attempt to insert a movement referencing a foreign account. Reuse one pooled connection for Alice, Boris and a transaction with no owner. Claim and complete extraction jobs of both owners in turn, on one pooled connection under the API's runtime role. | Only the current owner’s rows are visible. Policies and composite foreign keys reject a foreign row or link. An empty owner context returns zero private rows and rejects writes. Switching owners on the connection and processing consecutive jobs do not leak context. |
| A15 | **Build and startup.** From a clean checkout, run the section 7 checks, start Compose, sign in through Keycloak, upload a synthetic statement, start the extraction service and wait for review. Restart the stack, then retrieve the same account and original file. | The workflow runs on pull requests and pushes. Ruff, mypy, pytest, actionlint, Hadolint, the vulnerability checks and image build succeed. Migrations finish before the API starts, which uses the built image. Verify readiness, job processing by the extraction service's pinned image, and persistence of the database and object storage. |
| A16 | **Extraction service offline.** Keep the extraction service stopped for six months on the test clock. Meanwhile upload statements as Alice and Boris, query positions, download the originals and check readiness. Then start two extraction service instances, stop one after it saves a chunk, repeat a chunk and a completion whose response was lost, and process the queue until it is empty. | Readiness stays `200`, and every accounting request works while the service is stopped. Each upload returns `202` and stays `queued` with no retry used, and its original can be downloaded. Once started, the instances process every job to `review`, each job under one lease at a time. The stopped instance's lease is taken over, and that instance can no longer change the job. The repeated chunk and completion change nothing, and no evidence or item is duplicated. |

In A06, explicitly requesting `GET /portfolio/summary` with `currency=USD` produces the following result for the fixture on 31 October 2026.

```json
{
  "as_of": "2026-10-31",
  "currency": "USD",
  "known_total": "200.00",
  "available_known_total": "200.00",
  "coverage": "partial",
  "unvalued": [{"account_id": "acc-pension", "reason": "unknown_quantity"}],
  "quotes_used": [{
    "asset_id": "usd",
    "quote_currency": "GEL",
    "price": "2.70",
    "date": "2026-10-31"
  }]
}
```

**Extraction quality evaluation.** Prepare a held-out set with labeled facts and source locations. Keep new layouts outside the examples supplied to the model. Report missed and spurious items, amount/date/currency/type accuracy, evidence accuracy, number of manual edits, duration and cost where available. Give the dataset size and model used. The extraction service runs this evaluation. Tests with controlled responses verify integration. A separate real-model run establishes observed extraction quality.

**Definition of done.** A new developer can start the service using the README, invite two people in Keycloak, reproduce A01, commit a reviewed statement and open its supporting fragment from the operation. Automated checks cover A01–A16. The handoff lists supported formats, the verified commit, image-build result, results of actual runs and outstanding limitations.
