# HTTP API

This document adds the conventions and design decisions behind the [HTTP API contract in spec §5](../portfolio-ledger-spec-en.md#5-http-api-contract). The live, authoritative schema is the generated OpenAPI document at `GET /openapi.json`, which can be browsed at `/docs`.

## Conventions

| Topic | Rule |
|---|---|
| Base path | `/api/v1`. `GET /login`, its script `GET /static/login.js`, `GET /health/ready`, `/openapi.json` and `/docs` live outside it. Paths match exactly: one with an extra trailing slash gets `404`, never a redirect ([security.md](security.md#http-security-headers)). |
| Media types | Requests and responses use `application/json`. The sign-in form uses `application/x-www-form-urlencoded`. Uploads use `multipart/form-data`. |
| Money, quantities, prices, rates | **Decimal strings** such as `"2700.00"` or `"0.005"`. A JSON number in one of these fields is rejected with `422 invalid_decimal`. So are an exponent, `NaN` and `Infinity`. More than 18 decimal places, or more than 38 digits, gives `422 scale_exceeded`. Responses keep the stored precision, and only valuation totals are rounded to minor units. |
| Dates | `YYYY-MM-DD` business dates. `as_of` includes the whole business day. |
| Timestamps | RFC 3339 in UTC, for example `recorded_at`. |
| IDs | UUIDv7 strings. |
| Unknown values | `null`, together with a `status` or `reason` field. A known zero is `"0"`. |
| Unknown fields | Rejected with `422 extra_forbidden`, because request models use `extra="forbid"`. |
| Owner | Never accepted from the client. `owner_id` anywhere in a request returns `422 owner_override_forbidden` ([security.md](security.md#owner-override)). |

### Pagination

- These lists are paginated: operations, lots, import items, and the import list.
- Each one has a deterministic order with an ID tie-breaker. For example, operations are ordered by `(occurred_on, id)`.
- Parameters: `limit` (default 50, maximum 200) and `cursor`. The cursor is an opaque base64url value that encodes the last sort key.
- The response has the shape `{"items": [...], "next_cursor": "…" | null}`. The last page has `next_cursor: null`.

### Idempotency

`POST /operations`, `POST /operations/{id}/corrections` and `POST /imports/{id}/commit` accept `Idempotency-Key`, a string of 1–255 printable ASCII characters.
- A retry with the same key and the same body returns the original status and body, plus `Idempotent-Replayed: true`.
- The same key with a different body returns `409 idempotency_key_reused`.
- A key is scoped to the owner, the method and the concrete resource path.

The full mechanism is in [accounting.md](accounting.md#idempotency).

### Errors

Every error uses the same envelope. FastAPI's default `422` body is replaced with it.

```json
{
  "error": {
    "reason": "validation_error",
    "message": "Request has invalid fields.",
    "fields": [
      {"path": "quantity", "reason": "scale_exceeded"},
      {"path": "owner_id", "reason": "owner_override_forbidden"}
    ]
  }
}
```

- `reason` is machine-readable and stable. `message` is meant for people and may change.
- `fields[].path` uses dotted paths with list indexes, for example `lots.0.quantity`. It leaves out where the field was sent (body, query string or path). An empty path means the whole body.
- `fields[].reason` is a field-level reason from the [table below](#reason-codes), or else Pydantic's error type, such as `string_type`. A body that is not valid JSON gives one field with an empty path and the reason `json_invalid`.
- Errors that the framework raises, and exceptions that nothing handles, are named after their HTTP status: `not_found`, `method_not_allowed` or `internal_server_error`. A `405` keeps its `Allow` header.
- An unhandled exception gets `500 internal_server_error` with a generic message. Its log line names the route and the exception's class, never its message or the request body ([operations.md](operations.md#observability)).
- An error body never echoes a submitted value, which can be a password or document text.
- Errors include only details of objects the current owner can see.

### Reason codes

| Status | `reason` | When |
|---|---|---|
| 400 | `invalid_host` | Local HTTP mode, and the `Host` header is not a loopback name ([security.md](security.md#sessions-and-cookies)). |
| 401 | `not_authenticated` | No credentials were sent. |
| 401 | `invalid_credentials` | The login and password don't match, including an unknown login. |
| 401 | `invalid_token` | The Bearer token is unknown, expired or revoked. The response carries `WWW-Authenticate: Bearer error="invalid_token"` ([security.md](security.md#identity-resolution)). |
| 401 | `invalid_session` | The session cookie is unknown, expired, idle too long or revoked. |
| 403 | `csrf_invalid` | A cookie-authenticated unsafe request has a missing or wrong CSRF token. |
| 403 | `session_required` | A valid Bearer token was used on a session-only endpoint. |
| 404 | `not_found` | The resource is missing or belongs to another owner, including references inside a command. Also an unknown route. |
| 405 | `method_not_allowed` | The route exists, but not for this method. The `Allow` header lists the methods it takes. |
| 409 | `idempotency_key_reused` | The same key was sent with a different body. |
| 409 | `stale_revision` | `expected_revision` is behind the current revision. |
| 409 | `insufficient_quantity` | The change would make an end-of-day balance negative. |
| 409 | `lot_not_available` | A lot allocation is more than the lot's portion at that holder. |
| 409 | `lot_allocation_conflict` | A correction or void would break later allocations. |
| 409 | `opening_exists` | A second opening was sent without `adopt_as_opening`. |
| 409 | `asset_identifier_exists` | The identifier is already registered. The response includes the existing asset ID. |
| 409 | `import_not_in_review` | A review or commit action was sent while the import is in another stage. |
| 409 | `unresolved_items` | The commit includes items that have no decision. The IDs are listed. |
| 409 | `import_already_committed` | The import was already committed. This applies even with a new idempotency key. |
| 409 | `candidate_already_linked` | Two items try to link the same target. |
| 413 | `content_too_large` | The body sent to an `/auth` route is larger than 16 KiB ([security.md](security.md#rate-limiting)). |
| 413 | `file_too_large` | The upload is larger than `PORTLED_MAX_UPLOAD_BYTES`. |
| 422 | `validation_error` | Wraps field-level reasons: `missing`, `extra_forbidden`, `invalid_decimal`, `scale_exceeded`, `invalid_date`, `invalid_timestamp`, `unknown_currency`, `owner_override_forbidden`, `account_closed`, `expires_at_out_of_range`, `empty_file`, `invalid_variant`. |
| 429 | `rate_limited` | Too many failed sign-ins. The response includes `Retry-After`. |
| 500 | `internal_server_error` | An exception that nothing handled. |
| 503 | — | `/health/ready` while startup is incomplete. The body is `{"status":"starting"}`. |

## Authentication per endpoint

**Auth legend:**
- **S**: session cookie. Unsafe methods also need CSRF.
- **B**: personal Bearer token.
- **S-only**: session only. A Bearer token gets `403 session_required`.
- **Idem.**: the endpoint accepts `Idempotency-Key`.

### Sign-in, tokens and pages

| Method and path | Auth | Notes |
|---|---|---|
| `GET /login` | none | The HTML form. It sets a pre-session CSRF cookie. When the visitor is signed in, the page shows the login, the tokens, an issue form, revoke buttons and a sign-out button. |
| `POST /auth/login` | none, plus the form `_csrf` | Form fields: `login`, `password`, `_csrf`. On success: `303` with `Location: /login` and a new session cookie. Errors: `401`, `429`, `403`. |
| `GET /auth/me` | S or B | `200 {"id", "login"}`, with `Cache-Control: no-store`. A session caller also gets `csrf_token`. |
| `POST /auth/logout` | S-only | Returns `204`. Revokes the session on the server and expires the cookie. |
| `GET /auth/tokens` | S-only | `200`, a list of `{id, name, created_at, expires_at, revoked_at, last_used_at, status}`, ordered by `created_at`, then `id`, revoked and expired tokens included. `status` is `active`, `expired` or `revoked`, as of the request. Secrets are never included. Answered with `Cache-Control: no-store`. |
| `POST /auth/tokens` | S-only | JSON body `{name, expires_at?}`: a name of 1–100 characters after trimming, without NUL, and RFC 3339 text with an offset. The body is read only after the credentials pass. Returns `201 {id, name, expires_at, token}` with `Cache-Control: no-store`. This is the only time the secret is shown. Expiry rules: [security.md](security.md#personal-api-tokens). |
| `DELETE /auth/tokens/{id}` | S-only | Returns `204`. A foreign ID returns `404`. |
| `GET /health/ready` | none | `200 {"status":"ready"}` or `503 {"status":"starting"}`. The response contains only the status. |

### Catalog and settings

| Method and path | Auth | Notes |
|---|---|---|
| `GET /institutions` | S or B | Filters: `country`, `type`. |
| `POST /institutions` | S or B | Body `{name, type, country}`. Returns `201 {id, …}`. |
| `GET /institutions/{id}` | S or B | |
| `PATCH /institutions/{id}` | S or B | Partial update of the metadata. |
| `GET /accounts` | S or B | Filters: `institution_id`, `kind`, `status` (`open` \| `closed`), `maturity_from`, `maturity_to`. |
| `POST /accounts` | S or B | Body `{kind, label, tracking_mode, institution_id?, currencies?, custody_country?, opened_on?, allow_negative?}`. `institution_id` can be omitted for a wallet, or for a pension account whose provider is unknown. |
| `GET /accounts/{id}` | S or B | Optional `as_of`. Returns the details, the status, and the deposit terms in effect on that date. |
| `PATCH /accounts/{id}` | S or B | Accepts `label`, `closed_on`, `institution_id` (to record a pension provider once it is known), or `terms` with `effective_on`. The last one adds a new terms version. |
| `GET /assets` | S or B | Filters: `class`, `q` (name), `identifier` (ISIN, ticker or contract). |
| `POST /assets` | S or B | Body `{class, name, identifiers[]}`. If an identifier already exists, the response is `409 asset_identifier_exists` with the existing ID. |
| `GET /assets/{id}` | S or B | |
| `PATCH /assets/{id}` | S or B | Descriptive fields and identifiers. The ID stays the same. |
| `GET /settings` | S or B | `{display_currency, goal_currency, spending_currency, spending_country, allow_cloud_processing}` |
| `PATCH /settings` | S or B | Each field can be changed on its own. An unknown currency returns `422 unknown_currency`. |

### Ledger and portfolio

| Method and path | Auth | Notes |
|---|---|---|
| `POST /operations` | S or B, Idem. | A discriminated union on `type`, with twelve variants ([accounting.md](accounting.md#operation-variants)). Returns `201 {id, revision, movements[]}`. |
| `GET /operations` | S or B | Filters: `account_id`, `asset_id`, `lot_id`, `type`, `from_date`, `to_date`. Chronological. Includes transfers sent or received by the selected account. |
| `GET /operations/{id}` | S or B | Movements, fees, withholding components, lot allocations, revisions, and evidence links that include a file locator and an excerpt. |
| `POST /operations/{id}/corrections` | S or B, Idem. | Body `{expected_revision, reason, replace: {…full operation…}}` or `{expected_revision, reason, void: true}`. Returns the new revision, the history, and the affected balances before and after. |
| `GET /balance-snapshots` | S or B | Filters: `account_id`, `asset_id`, `date`, `purpose`. Each snapshot comes with its evidence and its checkpoint reconciliation. |
| `POST /balance-snapshots` | S or B | Body `{account_id, asset_id, observed_on, quantity, available?, blocked?, restricted?, in_transit?, purpose, document_date?, source, supersedes_id?, reason?, adopt_as_opening?}`. |
| `GET /positions` | S or B | Requires `as_of`. Optional `account_id` and `asset_id`. Returns native quantities by holder, with the availability breakdown and the history status. |
| `GET /lots` | S or B | Requires `as_of` and `asset_id`. Optional `account_id`. Returns open lot portions, the attributable cost, the currency, and the original purchase. |
| `GET /portfolio/summary` | S or B | Requires `as_of`. Optional `currency` and `group_by` (`account_kind` \| `institution` \| `country` \| `currency`). |
| `GET /quotes` | S or B | Filters: `asset_id`, `quote_currency`, `from_date`, `to_date`. |
| `POST /quotes` | S or B | Body `{asset_id, quote_currency, quoted_on, price, source}`. |

### Documents and review

| Method and path | Auth | Notes |
|---|---|---|
| `POST /imports` | S or B | Multipart: `file`, plus optional `account_id` and `language`. Returns `202 {import_id, stage: "queued"}` with `Location: /api/v1/imports/{id}`. Uploading only the file is enough. |
| `GET /imports` | S or B | Filters: `account_id`, `stage`. Paginated. |
| `GET /imports/{id}` | S or B | Stage, revision, inferred accounts and period, page/sheet coverage, checks, errors (`failure_reason`, `failure_detail`), and `file_url`. |
| `GET /imports/{id}/items` | S or B | Filters: `cursor`, `kind`, `status`. Each item has its fields, evidence, issues and matching candidates. |
| `PATCH /imports/{id}/items/{item_id}` | S or B | Body `{expected_revision?, edits?, account_id?, decision?: "create" \| "link" \| "skip", target_id?, reason?, adopt_as_opening?}`. Increments the import revision and re-runs the affected checks. |
| `POST /imports/{id}/commit` | S or B, Idem. | Body `{expected_revision}`. Returns `200 {created, linked, skipped, operation_ids[], snapshot_ids[], terms_ids[]}` in one atomic step. Unresolved items return `409 unresolved_items`. |
| `GET /imports/{id}/file` | S or B | The original bytes, with the detected content type, `Content-Disposition: attachment` and `Cache-Control: private, no-store`. |
| `POST /imports/{id}/reextract` | S or B | **Addition.** Body `{expected_revision}`. Runs extraction again and keeps the earlier decisions ([import-pipeline.md](import-pipeline.md#re-extraction)). |

## Examples

### Transfer (spec example, with real IDs substituted)

```http
POST /api/v1/operations
Authorization: Bearer plt_…
Content-Type: application/json
Idempotency-Key: example-broker-c-broker-d-04

{
  "type": "transfer",
  "from_account_id": "0193a6c1-…-broker-c",
  "to_account_id": "0193a6c1-…-broker-d",
  "asset_id": "0193a6c1-…-share",
  "quantity": "4",
  "sent_on": "2024-06-11",
  "received_on": "2024-06-13",
  "lots": [{"lot_id": "0193a6c1-…-lot1", "quantity": "4"}]
}
```

```json
{
  "id": "0193a6d0-…",
  "revision": 1,
  "type": "transfer",
  "movements": [
    {"leg_no": 1, "holder": {"kind": "account", "account_id": "…-broker-c"}, "asset_id": "…-share", "bucket": "available", "quantity": "-4", "effective_on": "2024-06-11", "role": "transfer_out", "lots": [{"lot_id": "…-lot1", "quantity": "-4"}]},
    {"leg_no": 2, "holder": {"kind": "transit", "operation_id": "0193a6d0-…"}, "asset_id": "…-share", "bucket": "in_transit", "quantity": "4", "effective_on": "2024-06-11", "role": "transit_in", "lots": [{"lot_id": "…-lot1", "quantity": "4"}]},
    {"leg_no": 3, "holder": {"kind": "transit", "operation_id": "0193a6d0-…"}, "asset_id": "…-share", "bucket": "in_transit", "quantity": "-4", "effective_on": "2024-06-13", "role": "transit_out", "lots": [{"lot_id": "…-lot1", "quantity": "-4"}]},
    {"leg_no": 4, "holder": {"kind": "account", "account_id": "…-broker-d"}, "asset_id": "…-share", "bucket": "available", "quantity": "4", "effective_on": "2024-06-13", "role": "transfer_in", "lots": [{"lot_id": "…-lot1", "quantity": "4"}]}
  ]
}
```

### Positions

`GET /api/v1/positions?as_of=2024-06-14&asset_id=…-share`

```json
{
  "as_of": "2024-06-14",
  "positions": [
    {
      "holder": {"kind": "account", "account_id": "…-broker-c"},
      "asset_id": "…-share",
      "quantity": "6",
      "availability": {"available": "4", "blocked": "2", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
      "history_status": "anchored"
    },
    {
      "holder": {"kind": "account", "account_id": "…-broker-d"},
      "asset_id": "…-share",
      "quantity": "4",
      "availability": {"available": "4", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
      "history_status": "anchored"
    }
  ]
}
```

A transit holder appears with `"holder": {"kind": "transit", "operation_id": …, "from_account_id": …, "to_account_id": …, "sent_on": …}`. Its whole quantity sits in `in_transit`.

### Portfolio summary (A06, `currency=USD`)

The response matches the [spec's example](../portfolio-ledger-spec-en.md#8-acceptance-criteria). Each entry in `quotes_used` adds `source`:

```json
{
  "as_of": "2026-10-31",
  "currency": "USD",
  "known_total": "200.00",
  "available_known_total": "200.00",
  "coverage": "partial",
  "unvalued": [{"account_id": "…-pension", "reason": "unknown_quantity"}],
  "quotes_used": [{"asset_id": "…-usd", "quote_currency": "GEL", "price": "2.70", "date": "2026-10-31", "source": "manual"}]
}
```

With `group_by`, the response also contains `groups: [{"key": …, "known_total": …, "available_known_total": …, "coverage": …}]`.

### Upload

```http
POST /api/v1/imports
Authorization: Bearer plt_…
Content-Type: multipart/form-data; boundary=…

(file=statement.xlsx)
```

```http
HTTP/1.1 202 Accepted
Location: /api/v1/imports/0193b0aa-…

{"import_id": "0193b0aa-…", "stage": "queued"}
```

## Spec additions

The plan adds these to the spec's API surface. Each one is also listed under [open decisions](development-plan.md#open-decisions-and-additions-to-the-spec).

| Addition | Why |
|---|---|
| `POST /imports/{id}/reextract` | Spec §6 requires re-extraction that keeps manual decisions, but defines no endpoint to start it. |
| `adopt_as_opening` on `POST /balance-snapshots` and on review `PATCH` | The owner needs an explicit way to adopt an earlier anchor (A05). |
| `allow_cloud_processing` in settings | Spec §6 makes external inference depend on the owner's choice. |
| `allow_negative` on accounts | Overdraft and margin accounts. All other accounts reject negative balances (A09). |
| `csrf_token` in `GET /auth/me` for session callers | Script clients that use a session can find their CSRF token. |
| The `Idempotent-Replayed: true` response header | Tells a client that a response was replayed. |

## OpenAPI

- Generated by FastAPI and post-processed in `api/openapi.py`.
- **Security schemes:**
  - `sessionCookie`: an apiKey in a cookie
  - `csrfToken`: an apiKey in the `X-CSRF-Token` header
  - `bearerToken`: HTTP bearer
- **Security requirements per endpoint:**
  - Financial `GET` endpoints: `[{sessionCookie: []}, {bearerToken: []}]`.
  - Financial writes: `[{sessionCookie: [], csrfToken: []}, {bearerToken: []}]`.
  - Session-only endpoints: `[{sessionCookie: [], csrfToken: []}]`, or `[{sessionCookie: []}]` for `GET /auth/tokens`, which as a safe method needs no CSRF token. They are also marked `x-session-only: true` and document a `403 session_required` response.
  - `POST /auth/login`: `[]`. It takes no credentials, only the form's `_csrf`.
  - Each route states its requirement through `openapi_extra`, with the values in `api/openapi.py`. FastAPI's own security classes can't express a requirement that needs two schemes together.
- **Errors.** Each route lists the error statuses it answers with, through `error_responses(...)` in `api/openapi.py`. FastAPI adds a `422` to any route that takes parameters, with a schema of its own. `publish_validation_errors_as_envelopes` points those at `ErrorEnvelope` too, and removes FastAPI's `HTTPValidationError` and `ValidationError` schemas.
- **Request bodies** read through `json_body` are published with `json_request_body(...)`, because FastAPI doesn't see them.
- Operation variants are published as a `oneOf` with `discriminator.propertyName = "type"`.
- Every error response references the shared `ErrorEnvelope` schema.
- `tests/integration/api/test_openapi.py` checks that every route declares its security, its request and response types, and its error responses. So far it checks each `/api/v1` route's security and error statuses, and the request body of `POST /auth/tokens`.
