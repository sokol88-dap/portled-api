# HTTP API

This document adds the conventions and design decisions behind the [HTTP API contract in spec §5](../portfolio-ledger-spec-en.md#5-http-api-contract). The live, authoritative schema is the generated OpenAPI document at `GET /openapi.json`, which can be browsed at `/docs`.

## Conventions

| Topic | Rule |
|---|---|
| Base path | `/api/v1`. `GET /health/ready`, `/openapi.json`, `/docs` and `/docs/oauth2-redirect` live outside it. Paths match exactly: one with an extra trailing slash gets `404`, never a redirect ([security.md](security.md#http-security-headers)). |
| Media types | Requests and responses use `application/json`. Uploads use `multipart/form-data`. |
| Money, quantities, prices, rates | **Decimal strings** such as `"2700.00"` or `"0.005"`: an optional `-`, ASCII digits, and optionally a point and more digits. A JSON number in one of these fields is rejected with `422 invalid_decimal`. So are an exponent, `NaN`, `Infinity`, a `+` sign, whitespace and a bare point such as `".5"`. More digits than `NUMERIC(38,18)` holds, which is more than 18 decimal places or more than 20 digits before the point, gives `422 scale_exceeded`. Leading zeros don't count as digits; trailing zeros after the point do, because they are kept. Responses never use an exponent. They keep the stored precision, and only valuation totals are rounded to minor units. OpenAPI publishes the same limits as the pattern `^-?0*[0-9]{1,20}(\.[0-9]{1,18})?$`. `DecimalStr` in `api/schemas.py`. |
| Dates | `YYYY-MM-DD` business dates, `Date` in `api/schemas.py`. Any other form, or a day the calendar doesn't have, gives `422 invalid_date`. `as_of` includes the whole business day. |
| Timestamps | RFC 3339 in UTC, for example `recorded_at`. |
| IDs | UUIDv7 strings. |
| Unknown values | `null`, together with a `status` or `reason` field. A known zero is `"0"`. |
| Unknown fields | Rejected with `422 extra_forbidden`, because request models derive from `RequestModel` (`api/schemas.py`), which sets `extra="forbid"`. |
| Credentials | Every `/api/v1` endpoint takes an access token from the identity provider in `Authorization: Bearer <token>` ([security.md](security.md#identity-and-access)). |
| Owner | Never accepted from the client. `owner_id` in the query string, or anywhere in a body the route takes, returns `422 owner_override_forbidden` ([security.md](security.md#owner-override)). |

### Pagination

- These lists are paginated: operations, lots, import items, and the import list.
- Each one has a deterministic order with an ID tie-breaker. For example, operations are ordered by `(occurred_on, id)`.
- Parameters: `limit` (default 50, maximum 200) and `cursor`. The cursor is an opaque base64url value that encodes the last sort key. A cursor that isn't written exactly as the API writes one gets `422`, with the field reason `invalid_cursor`: not base64url without padding, or not the compact JSON of a sort key. A cursor isn't signed, so a client can still write a valid one of its own. That only moves where its own list starts.
- The response has the shape `{"items": [...], "next_cursor": "…" | null}`. The last page has `next_cursor: null`.
- `api/pagination.py` provides `Page[T]`, the `Limit` parameter and `CursorPagination`. A repository fetches one row more than `limit` after the cursor's key. `CursorPagination.page` keeps `limit` rows, and the extra row, if there is one, means there is a next page.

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
- An error body never echoes a submitted value, which can be a token or document text.
- A service raises `NotFound` or `InvalidField` from `common/errors.py`. The app answers `NotFound` with `404 not_found`, the same answer as an unknown route, and `InvalidField` with `422 validation_error`, naming the field and its reason. `InvalidField` is for a value only the database can refuse, such as a country code that `ref_countries` doesn't hold.
- Errors include only details of objects the current owner can see.

### Reason codes

| Status | `reason` | When |
|---|---|---|
| 400 | `invalid_host` | Local HTTP mode, and the `Host` header is not a loopback name ([security.md](security.md#local-http-mode)). |
| 401 | `not_authenticated` | No `Authorization` header was sent. The response carries `WWW-Authenticate: Bearer`. |
| 401 | `invalid_token` | The header isn't `Bearer <token>`, or the token isn't a valid access token for this API: forged, expired, for another audience or issuer, or an ID token. The response carries `WWW-Authenticate: Bearer error="invalid_token"` ([security.md](security.md#access-tokens)). |
| 403 | `access_denied` | The token is valid, but it wasn't issued to a client that acts for a person, such as a service's client credentials, or the identity lacks the `portled-user` role. The response carries `WWW-Authenticate: Bearer error="insufficient_scope"`. No user is provisioned ([security.md](security.md#local-users)). |
| 403 | `account_disabled` | The identity's local user is disabled ([security.md](security.md#account-lifecycle)). |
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
| 413 | `file_too_large` | The upload is larger than `PORTLED_MAX_UPLOAD_BYTES`. |
| 422 | `validation_error` | Wraps field-level reasons: `missing`, `extra_forbidden`, `invalid_decimal`, `scale_exceeded`, `invalid_date`, `invalid_timestamp`, `invalid_cursor`, `unknown_currency`, `unknown_country`, `owner_override_forbidden`, `account_closed`, `empty_file`, `invalid_variant`. |
| 500 | `internal_server_error` | An exception that nothing handled. |
| 503 | `identity_provider_unavailable` | No trusted signing key can decide the access token, because the identity provider can't be reached. The response includes `Retry-After` ([security.md](security.md#signing-keys)). |
| 503 | — | `/health/ready` while startup is incomplete. The body is `{"status":"starting"}`. |

## Authentication per endpoint

**Auth legend:**
- **B**: a Bearer access token from the identity provider, whose identity has the `portled-user` role. Every `/api/v1` endpoint needs one.
- **Idem.**: the endpoint accepts `Idempotency-Key`.

Signing in, signing out, and issuing, refreshing and revoking tokens happen at the identity provider, never at the API ([operations.md](operations.md#getting-an-access-token)).

### Identity

| Method and path | Auth | Notes |
|---|---|---|
| `GET /auth/me` | B | `200 {"id", "issuer", "subject"}`, with `Cache-Control: no-store`. `id` is the caller's local user, the owner of their rows. The identity's first request creates the user ([security.md](security.md#local-users)). |
| `GET /health/ready` | none | `200 {"status":"ready"}` or `503 {"status":"starting"}`. The response contains only the status. It doesn't depend on the identity provider. |
| `GET /docs` | none | Swagger UI. Its Authorize button signs in at the identity provider ([OpenAPI](#openapi)). |

### Catalog and settings

| Method and path | Auth | Notes |
|---|---|---|
| `GET /institutions` | B | Filters: `country`, `type`. |
| `POST /institutions` | B | Body `{name, type, country}`. Returns `201 {id, …}`. |
| `GET /institutions/{id}` | B | |
| `PATCH /institutions/{id}` | B | Partial update of the metadata. |
| `GET /accounts` | B | Filters: `institution_id`, `kind`, `status` (`open` \| `closed`), `maturity_from`, `maturity_to`. |
| `POST /accounts` | B | Body `{kind, label, tracking_mode, institution_id?, currencies?, custody_country?, opened_on?, allow_negative?}`. `institution_id` can be omitted for a wallet, or for a pension account whose provider is unknown. |
| `GET /accounts/{id}` | B | Optional `as_of`. Returns the details, the status, and the deposit terms in effect on that date. |
| `PATCH /accounts/{id}` | B | Accepts `label`, `closed_on`, `institution_id` (to record a pension provider once it is known), or `terms` with `effective_on`. The last one adds a new terms version. |
| `GET /assets` | B | Filters: `class`, `q` (name), `identifier` (ISIN, ticker or contract). |
| `POST /assets` | B | Body `{class, name, identifiers[]}`. If an identifier already exists, the response is `409 asset_identifier_exists` with the existing ID. |
| `GET /assets/{id}` | B | |
| `PATCH /assets/{id}` | B | Descriptive fields and identifiers. The ID stays the same. |
| `GET /settings` | B | `{display_currency, goal_currency, spending_currency, spending_country, allow_cloud_processing}` |
| `PATCH /settings` | B | Each field can be changed on its own. An unknown currency returns `422 unknown_currency`. |

- **Lists.** `GET /institutions` and `GET /accounts` return a JSON array, oldest first. They aren't paginated: a catalog is small.
- **Records.** An institution is `{id, name, type, country}`. An account is `{id, institution_id, kind, label, tracking_mode, currencies, custody_country, opened_on, closed_on, status}`. `status` is `open` until the account has a `closed_on`, then `closed`. `currencies` are in alphabetical order, and a currency sent twice is held once.
- **Codes.** `country`, `custody_country` and each currency are upper-case ISO codes. A code of the right form that the reference list doesn't hold gets `422 unknown_country` or `unknown_currency`.
- **Changes.** A `PATCH` sets only the fields it sends. `null` is refused (`422`): no field can be cleared, and a closed account isn't reopened. Renaming an account keeps its ID.
- **Other owners.** Another owner's institution or account gets `404`, as a missing one does. So does a command that refers to one, such as an account at Alice's institution created by Boris: the composite foreign key refuses it ([data-model.md](data-model.md#conventions)).

### Ledger and portfolio

| Method and path | Auth | Notes |
|---|---|---|
| `POST /operations` | B, Idem. | A discriminated union on `type`, with twelve variants ([accounting.md](accounting.md#operation-variants)). Returns `201 {id, revision, movements[]}`. |
| `GET /operations` | B | Filters: `account_id`, `asset_id`, `lot_id`, `type`, `from_date`, `to_date`. Chronological. Includes transfers sent or received by the selected account. |
| `GET /operations/{id}` | B | Movements, fees, withholding components, lot allocations, revisions, and evidence links that include a file locator and an excerpt. |
| `POST /operations/{id}/corrections` | B, Idem. | Body `{expected_revision, reason, replace: {…full operation…}}` or `{expected_revision, reason, void: true}`. Returns the new revision, the history, and the affected balances before and after. |
| `GET /balance-snapshots` | B | Filters: `account_id`, `asset_id`, `date`, `purpose`. Each snapshot comes with its evidence and its checkpoint reconciliation. |
| `POST /balance-snapshots` | B | Body `{account_id, asset_id, observed_on, quantity, available?, blocked?, restricted?, in_transit?, purpose, document_date?, source, supersedes_id?, reason?, adopt_as_opening?}`. |
| `GET /positions` | B | Requires `as_of`. Optional `account_id` and `asset_id`. Returns native quantities by holder, with the availability breakdown and the history status. |
| `GET /lots` | B | Requires `as_of` and `asset_id`. Optional `account_id`. Returns open lot portions, the attributable cost, the currency, and the original purchase. |
| `GET /portfolio/summary` | B | Requires `as_of`. Optional `currency` and `group_by` (`account_kind` \| `institution` \| `country` \| `currency`). |
| `GET /quotes` | B | Filters: `asset_id`, `quote_currency`, `from_date`, `to_date`. |
| `POST /quotes` | B | Body `{asset_id, quote_currency, quoted_on, price, source}`. |

### Documents and review

| Method and path | Auth | Notes |
|---|---|---|
| `POST /imports` | B | Multipart: `file`, plus optional `account_id` and `language`. Returns `202 {import_id, stage: "queued"}` with `Location: /api/v1/imports/{id}`. Uploading only the file is enough. |
| `GET /imports` | B | Filters: `account_id`, `stage`. Paginated. |
| `GET /imports/{id}` | B | Stage, revision, inferred accounts and period, page/sheet coverage, checks, errors (`failure_reason`, `failure_detail`), and `file_url`. |
| `GET /imports/{id}/items` | B | Filters: `cursor`, `kind`, `status`. Each item has its fields, evidence, issues and matching candidates. |
| `PATCH /imports/{id}/items/{item_id}` | B | Body `{expected_revision?, edits?, account_id?, decision?: "create" \| "link" \| "skip", target_id?, reason?, adopt_as_opening?}`. Increments the import revision and re-runs the affected checks. |
| `POST /imports/{id}/commit` | B, Idem. | Body `{expected_revision}`. Returns `200 {created, linked, skipped, operation_ids[], snapshot_ids[], terms_ids[]}` in one atomic step. Unresolved items return `409 unresolved_items`. |
| `GET /imports/{id}/file` | B | The original bytes, with the detected content type, `Content-Disposition: attachment` and `Cache-Control: private, no-store`. |
| `POST /imports/{id}/reextract` | B | **Addition.** Body `{expected_revision}`. Runs extraction again and keeps the earlier decisions ([import-pipeline.md](import-pipeline.md#re-extraction)). |

## Examples

### Transfer (spec example, with real IDs substituted)

```http
POST /api/v1/operations
Authorization: Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6ImF0K2p3dCJ9…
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
Authorization: Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6ImF0K2p3dCJ9…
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
| `issuer` and `subject` in `GET /auth/me` | A client can see which identity it is signed in as, and an administrator can find the subject to disable or link ([operations.md](operations.md#managing-users)). |
| The `Idempotent-Replayed: true` response header | Tells a client that a response was replayed. |

## OpenAPI

- Generated by FastAPI and post-processed in `api/openapi.py`.
- **Security schemes:**
  - `oidc`: `openIdConnect`, with `openIdConnectUrl` set to the discovery document of `PORTLED_OIDC__ISSUER`. Swagger UI reads it in the browser, which Keycloak's CORS allows for the documentation client's origin.
  - `bearerToken`: HTTP bearer, `bearerFormat: JWT`, for a token obtained elsewhere, such as with the device grant.
- **Servers.** When `PORTLED_PUBLIC_URL` has a path, such as `https://ledger.example/ledger`, the document names it as its one server, `{"url": "/ledger"}`, so **Try it out** sends each request, and its token, under the prefix. At the root it names no server.
- **Security requirements per endpoint:** every `/api/v1` endpoint declares `[{oidc: []}, {bearerToken: []}]`, `ACCESS_TOKEN` in `api/openapi.py`. Both send the same access token. Each route states it through `openapi_extra`.
- **Signing in from `/docs`.** Swagger UI's Authorize dialog lists one entry per grant type in the provider's discovery document. Use **authorization_code with PKCE**: the client ID `portled-swagger` (`PORTLED_OIDC__SWAGGER_CLIENT_ID`) is filled in, and no secret is needed. The page asks for the code in the fragment (`response_mode=fragment`), which never reaches the server. The provider sends the browser back to `<PORTLED_PUBLIC_URL>/docs/oauth2-redirect`, path prefix included, which must be registered for that client; a proxy that serves the API under a prefix strips it before the API. The other entries are refused by the client's settings in Keycloak.
- **Errors.** Each route lists the error statuses it answers with, through `error_responses(...)` in `api/openapi.py`. Every `/api/v1` route lists `422`, because the owner guard can refuse its query string (`api_v1_router` in `api/app.py`). FastAPI adds a `422` to any route that takes parameters, with a schema of its own. `publish_validation_errors_as_envelopes` points those at `ErrorEnvelope` too, and removes FastAPI's `HTTPValidationError` and `ValidationError` schemas.
- Operation variants are published as a `oneOf` with `discriminator.propertyName = "type"`.
- Every error response references the shared `ErrorEnvelope` schema.
- `tests/integration/api/test_openapi.py` checks that every route declares its security, its request and response types, and its error responses. So far it checks the security schemes, and each `/api/v1` route's security and error statuses.
