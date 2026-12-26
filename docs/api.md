# HTTP API

This document adds the conventions and design decisions behind the [HTTP API contract in spec §5](../portfolio-ledger-spec-en.md#5-http-api-contract). The live, authoritative schema is the generated OpenAPI document at `GET /openapi.json`, which can be browsed at `/docs`. The same document, without what depends on the deployment, is a versioned file: the [public contract](#the-public-contract).

## Conventions

| Topic | Rule |
|---|---|
| Base path | `/api/v1`. `GET /health/ready`, `/openapi.json`, `/docs` and `/docs/oauth2-redirect` live outside it, and so does `/internal/v1`, which only the extraction service may use ([Internal job API](#internal-job-api)). Paths match exactly: one with an extra trailing slash gets `404`, never a redirect ([security.md](security.md#http-security-headers)). |
| Media types | Requests and responses use `application/json`. Uploads use `multipart/form-data`. |
| Money, quantities, prices, rates | **Decimal strings** such as `"2700.00"` or `"0.005"`: an optional `-`, ASCII digits, and optionally a point and more digits. A JSON number in one of these fields is rejected with `422 invalid_decimal`. So are an exponent, `NaN`, `Infinity`, a `+` sign, whitespace and a bare point such as `".5"`. More digits than `NUMERIC(38,18)` holds, which is more than 18 decimal places or more than 20 digits before the point, gives `422 scale_exceeded`. A rate is held in `NUMERIC(12,8)`, so for a rate the limits are 8 decimal places and 4 digits before the point (`RateStr`, pattern `^-?0*[0-9]{1,4}(\.[0-9]{1,8})?$`). Leading zeros don't count as digits; trailing zeros after the point do, because they are kept. Responses never use an exponent. They keep the stored precision, and only the totals and values of a valuation are rounded to minor units. OpenAPI publishes the same limits as the pattern `^-?0*[0-9]{1,20}(\.[0-9]{1,18})?$`. `DecimalStr` in `api/schemas.py`. A total the API derives, such as a position's `quantity` or a shortfall, can need more digits than one stored value. It is written out in full, never refused, and published as `^-?[0-9]+(\.[0-9]+)?$` (`TotalStr`). |
| Dates | `YYYY-MM-DD` business dates, `Date` in `api/schemas.py`. Any other form, or a day the calendar doesn't have, gives `422 invalid_date`. `as_of` includes the whole business day. Where a date defaults to today, today is the current date in UTC. |
| Timestamps | RFC 3339 in UTC, for example `recorded_at`. |
| IDs | UUIDv7 strings. |
| Unknown values | `null`, together with a `status` or `reason` field. A known zero is `"0"`. |
| Unknown fields | Rejected with `422 extra_forbidden` in a body, and in the query string of a route that takes filters, because request and filter models derive from `RequestModel` (`api/schemas.py`), which sets `extra="forbid"`. A route with no query parameters ignores the query string, except an `owner_id`. |
| Text | A name, a label or a search is at least one character long, and never holds the NUL character, which PostgreSQL can't store. Either one gets `422`: `string_too_short` or `string_pattern_mismatch`. `Text` in `api/schemas.py`. |
| Credentials | Every `/api/v1` endpoint takes an access token from the identity provider in `Authorization: Bearer <token>` ([security.md](security.md#identity-and-access)). |
| Owner | Never accepted from the client. `owner_id` in the query string, or anywhere in a body the route takes, returns `422 owner_override_forbidden` ([security.md](security.md#owner-override)). |

### Pagination

- These lists are paginated: operations, lots, import items, and the import list.
- Each one has a deterministic order with an ID tie-breaker. For example, operations are ordered by `(occurred_on, id)`, and lots by holder, then lot ([lots](#ledger-and-portfolio)).
- Parameters: `limit` (default 50, maximum 200) and `cursor`. The cursor is an opaque base64url value that encodes the last sort key. A cursor that isn't written exactly as the API writes one gets `422`, with the field reason `invalid_cursor`: not base64url without padding, or not the compact JSON of a sort key. A cursor isn't signed, so a client can still write a valid one of its own. That only moves where its own list starts.
- **Order.** `GET /operations` and `GET /imports` take `order`: `asc`, the default, or `desc`, its exact reverse. So `desc` is by `occurred_on` or `queued_at`, then by ID, both descending. Any other value gets `422`. The filters mean the same in either order.
  - A cursor belongs to its order. An ascending one encodes `[<sort value>, <id>]`, as on every other list, and a descending one `["desc", <sort value>, <id>]`. The cursor of the other order gets `422`, with `invalid_cursor` at `cursor`.
  - A record added while a client pages from the newest on is not on the pages that follow, unless its sort key comes after the cursor's. No other record is repeated or left out because of it.
  - The two lists read one index each, in both directions ([data-model.md](data-model.md#ledger)).
- The response has the shape `{"items": [...], "next_cursor": "…" | null}`. The last page has `next_cursor: null`.
- `api/pagination.py` provides `Page[T]`, the `Limit` parameter and `CursorPagination`, which holds both forms of a cursor. `ordered_after` in `db/ordering.py` turns the sort columns and the comparison after a cursor around together, for the repositories. `SortOrder` in `common/ordering.py` names the two orders. A repository fetches one row more than `limit` after the cursor's key. `CursorPagination.page` keeps `limit` rows, and the extra row, if there is one, means there is a next page. Lot holdings are derived from the legs, so `portfolio/service.py::lots` derives them all, keeps the `limit + 1` after the cursor's key, and only then reads their lots.

### Idempotency

`POST /operations`, `POST /operations/{id}/corrections`, `POST /imports/{id}/commit` and, from step 3.2, `POST /imports` accept `Idempotency-Key`, a string of 1–255 printable ASCII characters. For an upload the key is optional, and the body's fingerprint is the file's SHA-256 with `account_id` and `language`. Any other value gets `422` with the path `Idempotency-Key`.
- A retry with the same key and the same body returns the original status and body, plus `Idempotent-Replayed: true`. The body is the same JSON value. It is stored as `jsonb`, which keeps no key order, so its keys may come in another order.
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
- `fields[].path` uses dotted paths with list indexes, for example `lots.0.quantity`. It leaves out where the field was sent (body, query string or path). An empty path means the whole body. Inside a discriminated union, Pydantic names the variant after the index, for example `identifiers.0.ticker.exchange`. An operation's own fields are the exception: in `POST /operations` and its corrections, paths are relative to the operation and leave out its `type`, as in `lots.0.quantity`. The ledger core refuses some of those fields itself ([accounting.md](accounting.md#operation-variants)), so a field has the same path whichever check refuses it. An `owner_id` in a JSON body is the exception: it is named by its place in the body, such as `identifiers.0.owner_id`, and listed after the other fields. A field refused twice for one reason is listed once.
- `fields[].reason` is a field-level reason from the [table below](#reason-codes), or else Pydantic's error type, such as `string_type`. The public contract lists the types that a public request can get, as `FieldReason`. A body that is not valid JSON gives one field with an empty path and the reason `json_invalid`.
- Errors that the framework raises, and exceptions that nothing handles, are named after their HTTP status: `bad_request`, `not_found`, `method_not_allowed` or `internal_server_error`. A `405` keeps its `Allow` header.
- An unhandled exception gets `500 internal_server_error` with a generic message. Its log line names the route and the exception's class, never its message or the request body ([operations.md](operations.md#observability)).
- An error body never echoes a submitted value, which can be a token or document text.
- A service raises `NotFound`, `InvalidFields` (or `InvalidField` for one field) or `AssetIdentifierExists` from `common/errors.py`. The app answers `NotFound` with `404 not_found`, the same answer as an unknown route, `InvalidFields` with `422 validation_error`, naming each field and its reason, and `AssetIdentifierExists` with `409 asset_identifier_exists`. `InvalidFields` is for a value whose answer depends on what the database holds, such as a country code that `ref_countries` doesn't hold, or a change that the stored record rules out. The ledger core raises it too, for a rule on a command that every entry point shares, such as `received_before_sent` ([accounting.md](accounting.md#operation-variants)).
- `409 asset_identifier_exists` adds `asset_id` to the error: the owner's asset that has the identifier. No other error has it.
- `409 insufficient_quantity` adds `shortfall` to the error: `{holder, asset_id, bucket, on, quantity}`. The holder's bucket of that asset would end the day `on` with `quantity` units too few ([accounting.md](accounting.md#invariants)). `holder` has a leg's shape, `{"kind": "account", "account_id"}`, and `bucket` a leg's values. No other error has it. The ledger core raises it as `InsufficientQuantity` (`ledger/core/invariants.py`).
- `409 lot_allocation_conflict` adds `operation_ids` to the error: the later operations whose lot allocations the change would break ([accounting.md](accounting.md#invariants)). No other error has it. An import's commit adds `item_ids` if some of them are its own ([import-pipeline.md](import-pipeline.md#posting-order)).
- `409 stale_revision` adds `current_revision` to the error: the current revision of the operation or the import, which a correction or a review change must name as its `expected_revision`. No other error has it.
- `409 unresolved_items` adds `item_ids` to the error: the draft items that keep the import from being committed. Only a commit's `lot_allocation_conflict` has it too.
- Errors include only details of objects the current owner can see.

### Reason codes

The codes live in `common/errors.py`, where each belongs to one of three tuples:

- `ERROR_REASONS`: an error's `reason` at `/api/v1`, at `/health/ready` or for an unknown route.
- `FIELD_REASONS`: a field's `reason` at `/api/v1`, Pydantic's error types included.
- `INTERNAL_REASONS`: the codes that only `/internal/v1` gives, as an error or of a field.

The [public contract](#the-public-contract) publishes the first two. A new code goes into its tuple and into this table.

| Status | `reason` | When |
|---|---|---|
| 400 | `invalid_host` | Local HTTP mode, and the `Host` header is not a loopback name or one of `PORTLED_LOCAL_HOST_ALIASES` ([security.md](security.md#local-http-mode)). |
| 400 | `bad_request` | An upload's multipart body is malformed, ends early or has no boundary, or a JSON body can't be read: it isn't UTF-8, it nests too deep, or a number in it has too many digits. A body that is only invalid JSON gets `422` with the field reason `json_invalid`. |
| 400 | `unsupported_contract_version` | `/internal/v1` only: `Portled-Contract-Version` names a minor version newer than the API's ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)). |
| 401 | `not_authenticated` | No `Authorization` header was sent. The response carries `WWW-Authenticate: Bearer`. |
| 401 | `invalid_token` | The header isn't `Bearer <token>`, or the token isn't a valid access token for this API: forged, expired, for another audience or issuer, or an ID token. The response carries `WWW-Authenticate: Bearer error="invalid_token"` ([security.md](security.md#access-tokens)). |
| 403 | `access_denied` | The token is valid, but it wasn't issued to a client that acts for a person, such as a service's client credentials, or the identity lacks the `portled-user` role. At `/internal/v1`: it wasn't issued to an extractor client, or lacks `portled-extractor`. The response carries `WWW-Authenticate: Bearer error="insufficient_scope"`. No user is provisioned ([security.md](security.md#local-users), [security.md](security.md#service-access)). |
| 403 | `account_disabled` | The identity's local user is disabled ([security.md](security.md#account-lifecycle)). |
| 404 | `not_found` | The resource is missing or belongs to another owner, including references inside a command. Also an unknown route. |
| 405 | `method_not_allowed` | The route exists, but not for this method. The `Allow` header lists the methods it takes. |
| 409 | `idempotency_key_reused` | The same key was sent with a different body. |
| 409 | `stale_revision` | `expected_revision` isn't the current revision of the operation, or of the import under review, behind it or ahead of it. |
| 409 | `insufficient_quantity` | The change would make an end-of-day balance negative. |
| 409 | `lot_not_available` | A lot allocation is more than the lot's portion at that holder, or than the holder could still hold of it after units left with no lot named. |
| 409 | `lot_allocation_conflict` | A change would break later allocations: a correction or void, or a posting dated on or before a later draw that it would leave short of its lot, or whose single candidate it would unsettle, or a balance snapshot that moves an anchor and does either. `operation_ids` names them. |
| 409 | `opening_exists` | A second opening was sent without `adopt_as_opening`. |
| 409 | `asset_identifier_exists` | An identifier sent is already another asset's. The error's `asset_id` names that asset. |
| 409 | `import_not_in_review` | A review change, a commit or a re-extraction was sent while the import is in another stage. |
| 409 | `unresolved_items` | The commit includes items that need a decision, or whose proposal the owner's records no longer bear out. `item_ids` lists them ([import-pipeline.md](import-pipeline.md#outdated-proposals)). |
| 409 | `import_already_committed` | The import was already committed. This applies even with a new idempotency key. |
| 409 | `candidate_already_linked` | Two items, or [joined pairs](import-pipeline.md#joining-two-legs), try to link the same target. |
| 409 | `original_unavailable` | The stored original is missing or damaged ([import-pipeline.md](import-pipeline.md#storage-recovery)). |
| 409 | `cloud_processing_disabled` | The owner hasn't allowed cloud processing, and the extractor's model is external. A claim fails such a job with this reason and offers the next one. A heartbeat or a URL renewal fails the job and answers with it, and from step 3.5 so does a chunk ([import-pipeline.md](import-pipeline.md#cloud-processing-consent)). |
| 409 | `lease_lost` | Internal API only. The request's lease isn't its job's current, live lease. `lease_status` says why: `expired`, `superseded`, `released`, `failed` or `completed`. A token that names no lease of the job in the path gets `superseded` ([import-pipeline.md](import-pipeline.md#jobs-leases-and-retries)). |
| 409 | `attempt_mismatch` | Internal API only. The body names another attempt than the lease's. |
| 409 | `chunk_out_of_order` | Internal API only. The chunk is past the attempt's next one. `next_chunk_no` names that one. |
| 409 | `chunk_conflict` | Internal API only. A saved chunk was sent again with other content. |
| 409 | `chunks_missing` | Internal API only. `complete` named another number of chunks than are saved. `next_chunk_no` is the one after the last saved. |
| 413 | `file_too_large` | The upload is larger than `PORTLED_MAX_UPLOAD_BYTES`. |
| 413 | `payload_too_large` | Internal API only. The body is over the byte limit of the contract's `limits`: 2 MiB for a chunk, 64 KiB for any other request. It is answered before the body is parsed or the token checked. |
| 422 | `validation_error` | Wraps field-level reasons: `missing`, `extra_forbidden`, `invalid_decimal`, `scale_exceeded`, `invalid_date`, `invalid_cursor`, `unknown_currency`, `unknown_country`, `invalid_isin`, `closed_before_opened`, `institution_change_forbidden`, `not_a_term_deposit`, `received_before_sent`, `settled_before_traded`, `not_positive`, `duplicate_lot`, `lots_exceed_quantity`, `not_before_opening`, `owner_override_forbidden`, `account_closed`, `empty_file`, `invalid_variant`, `ambiguous_asset`, `account_not_opened`, `legs_before_opening`, `snapshots_before_opening`, `legs_after_closing`, `snapshots_after_closing`, `same_account`, `fiat_asset`, `already_superseded`, `below_zero`, `breakdown_mismatch`, `in_transit_at_account`, `same_currency`, `duplicate_job_type`, and at the internal API's chunks `chunk_no_mismatch`, `duplicate_fragment_ref`, `unknown_fragment_ref`, `duplicate_item_no` and `item_numbers_not_contiguous`, and at a [review change](import-pipeline.md#which-decisions-are-possible) `not_applicable`, `not_classified`, `not_joinable`, `not_active` and `unknown_account_ref`, and at a [commit](import-pipeline.md#items-that-cant-be-posted) `unknown_asset` and `duplicate_terms`. |
| 500 | `internal_server_error` | An exception that nothing handled. |
| 503 | `object_store_unavailable` | An upload or a download can't reach the object store. Everything else works. |
| 503 | `identity_provider_unavailable` | No trusted signing key can decide the access token, because the identity provider can't be reached. The response includes `Retry-After` ([security.md](security.md#signing-keys)). |
| 503 | — | `/health/ready` while startup is incomplete. The body is `{"status":"starting"}`. |

## Authentication per endpoint

**Auth legend:**
- **B**: a Bearer access token from the identity provider, whose identity has the `portled-user` role. Every `/api/v1` endpoint needs one.
- **Idem.**: the endpoint accepts `Idempotency-Key`.
- The internal routes have their own legend, in [Internal job API](#internal-job-api).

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
| `GET /accounts` | B | Filters: `institution_id`, `kind`, `status` (`open` \| `closed`), `maturity_from`, `maturity_to`. `status` compares each account's status today. The maturity range compares the `maturity_on` of the [deposit terms](#deposit-terms) in effect today, and both bounds count. An account without such terms, or whose terms state no maturity, matches no range. |
| `POST /accounts` | B | Body `{kind, label, tracking_mode, institution_id?, currencies?, custody_country?, opened_on?, allow_negative?}`. `institution_id` can be omitted only for a wallet, or for a pension account whose provider is unknown. Any other kind without one gets `422` with `missing`. Each currency gets the owner's [fiat asset](#assets), if the owner has none yet. |
| `GET /accounts/{id}` | B | Optional `as_of`, by default today. Returns the details, and the status and the [deposit terms](#deposit-terms) in effect on that date. |
| `PATCH /accounts/{id}` | B | Accepts `label`, `opened_on`, `closed_on`, `institution_id` (to record a pension provider once it is known), and, for a term deposit only, `terms`: a version of the [deposit terms](#deposit-terms) with its `effective_on`. Returns the account as it is today. |
| `GET /assets` | B | Filters: `class` (`fiat` \| `security` \| `crypto`), `q` (part of the name, in any case), `identifier` (an identifier's value of any scheme, each compared in its scheme's canonical form, or a fiat asset's currency code). |
| `POST /assets` | B | Body `{class, name, identifiers?}`, where `class` is `security` or `crypto`. Returns `201 {id, …}`. If another asset has one of the identifiers, the response is `409 asset_identifier_exists` with that asset's ID. |
| `GET /assets/{id}` | B | |
| `PATCH /assets/{id}` | B | Accepts `name`, and `identifiers`, which replaces all of the asset's identifiers. The ID and the class stay the same. An identifier of another asset gets `409 asset_identifier_exists`, and nothing changes. |
| `GET /currencies` | B | Every currency a client can offer, by code: `[{code, name, minor_units}]` ([currencies and countries](#currencies-and-countries)). |
| `GET /countries` | B | Every country a client can offer, by code: `[{code, name}]`. |
| `GET /settings` | B | `{display_currency, goal_currency, spending_currency, spending_country, allow_cloud_processing}`. A new owner has `USD`, `USD`, `null`, `null` and `false`. |
| `PATCH /settings` | B | Each field can be changed on its own, and the others keep their values. An unknown currency returns `422 unknown_currency`, and an unknown `spending_country` `422 unknown_country`, each named by its field. `allow_cloud_processing` is `true` or `false`; anything else gets `422 bool_type`. Returns the settings as they are now. |

- **Lists.** `GET /institutions`, `GET /accounts` and `GET /assets` return a JSON array, oldest first, of the records that match every filter sent. They aren't paginated: a catalog is small. An unknown query parameter gets `422 extra_forbidden`.
- **Records.** An institution is `{id, name, type, country}`. An account is `{id, institution_id, kind, label, tracking_mode, currencies, custody_country, opened_on, closed_on, allow_negative, status, terms}`, where `status` and `terms` are those of the day the account is shown for: the `as_of` of `GET /accounts/{id}`, and today for every other response. `status` is `open` before the account's `closed_on`, and `closed` from that day on, so an account closed on a later day is still open today. `terms` is the version of its [deposit terms](#deposit-terms) in effect on that day, or `null`. `currencies` are in alphabetical order, and a currency sent twice is held once. `allow_negative` is `false` unless it is sent as `true`: then the account's available fiat may go below zero ([accounting.md](accounting.md#invariants)). An asset is `{id, class, name, fiat_code, identifiers}`.
- **Codes.** `country`, `custody_country` and each currency are upper-case ISO codes, in a body and in the `country` filter. A code of the right form that the [reference list](#currencies-and-countries) doesn't hold gets `422 unknown_country` or `unknown_currency`. An unknown currency is named by its place in the list, such as `currencies.1`.
- **Changes.** A `PATCH` sets only the fields it sends. `null` is refused (`422`): no field can be cleared, and a closed account isn't reopened. Renaming an account keeps its ID.
  - `closed_on` before the account's `opened_on` gets `422 closed_before_opened`. A day before the account's latest current leg gets `422 legs_after_closing`, and a day before its latest active balance snapshot gets `422 snapshots_after_closing`, all at `closed_on`: nothing happens at an account after it closed ([accounting.md](accounting.md#closing-day)). A later day is always accepted.
  - `opened_on` corrects the day the account opened. A day after its `closed_on` gets `422 closed_before_opened`, a day after the account's earliest current leg gets `422 legs_before_opening`, and a day more than one after its earliest active balance snapshot gets `422 snapshots_before_opening`, all at `opened_on`. An earlier day is always accepted, so older history can then be posted ([accounting.md](accounting.md#opening-day)).
  - `institution_id` records a pension account's provider when the account has none. Any other change of institution gets `422 institution_change_forbidden`. Sending the institution the account already has changes nothing.
- **Other owners.** Another owner's institution, account or asset gets `404`, as a missing one does. So does a command that refers to one, such as an account at Alice's institution created by Boris: the composite foreign key refuses it ([data-model.md](data-model.md#conventions)).

#### Currencies and countries

`GET /currencies` and `GET /countries` list what a client can offer a person to choose from. Both read the tables that the API checks a code against, `ref_currencies` and `ref_countries` ([data-model.md](data-model.md#conventions)), so every code listed is accepted by every field that takes one.

- **Shape.** Each is a JSON array in order of code, without pagination: 176 currencies and 249 countries. They take no parameter, and an `owner_id` gets `422 owner_override_forbidden` as everywhere.
- **Names** are the English ones of ISO 4217 and ISO 3166-1, as the tables hold them.
- **`minor_units`** is how many decimal places ISO 4217 states for the currency. `0` is a known zero, as for `JPY`. `null` means that ISO 4217 states none, as for gold (`XAU`): amounts in such a currency are rounded to 18 places.
- **Left out:** `XTS`, which is for testing, and `XXX`, which says that no currency is involved. Neither names a currency. Some fields take them, and a review refuses them ([import-pipeline.md](import-pipeline.md#validation-checks)).
- **Keeping a copy.** The `200` has `Cache-Control: private, max-age=86400`, so a client may keep a list for one day. An error has no such header.
  - `private` keeps the answer out of the caches on the way, because the request carries a token.
  - The lists are the same for everyone. So a server that calls the API for several people, as portled-ui does, may keep one copy for all of them.
  - A list changes only with an upgrade of the API. At most a day later, every client has the new one.

#### Deposit terms

A term deposit's contract terms are versioned by the date each version takes effect ([spec §3](../portfolio-ledger-spec-en.md#3-data-model)). Only an account of kind `term_deposit` has them. `terms` sent for any other account gets `422 not_a_term_deposit`, and nothing in the request changes: terms would give the account a maturity, and a version is never removed. The version in effect on a day is the latest one whose `effective_on` is on or before it (`catalog/core/deposit_terms.py::terms_in_effect`). Before the first version, an account has no terms in effect.

- **A version** is `{effective_on, rate, rate_unit, maturity_on, compounding, top_ups, renewal, early_withdrawal, notes, expected_payments}`. `effective_on`, `rate` and `rate_unit` are required. Every other term is optional, and `null` when the contract doesn't state it:

  | Term | Values |
  |---|---|
  | `rate` | A [rate](#conventions): a decimal string of at most 4 digits before the point and 8 after it. |
  | `rate_unit` | `percent_per_year` |
  | `maturity_on` | A date. |
  | `compounding` | `none`, `daily`, `monthly`, `quarterly`, `annually` |
  | `top_ups` | `true` or `false`: whether the deposit takes top-ups. |
  | `renewal` | `none`, `automatic` |
  | `early_withdrawal` | `allowed`, `with_penalty`, `not_allowed` |
  | `notes` | Text. |
  | `expected_payments` | A list of `{due_on, amount, currency, kind}`, where `kind` is `interest` or `principal`. By default empty. |

- **Adding a version.** `PATCH /accounts/{id}` with `terms` stores the version of its `effective_on`. A version sent for a date that already has one replaces it, expected payments included, so sending the same terms again changes nothing and a mistake can be corrected. A `PATCH` can change the label and add terms at once.
- **Expected payments** are terms of the contract, such as the 80 GEL of interest in [A01](../portfolio-ledger-spec-en.md#8-acceptance-criteria). They are stored with their version only, and never post a movement or create an asset. A currency the ISO 4217 list doesn't hold gets `422 unknown_currency`, named by its place, such as `terms.expected_payments.1.currency`. Nothing is stored then.
- **Precision.** A rate comes back with the 8 decimal places of `NUMERIC(12,8)`, and an amount with the 18 of `NUMERIC(38,18)`: `"4.00"` is returned as `"4.00000000"` ([conventions](#conventions)).
- **One read.** An account and its terms are read in one statement, so a read sees a change of both whole or not at all. A `PATCH` locks the account first, in a statement of its own, and only then reads it: one that waited for another's lock reads what that one committed.

#### Assets

One security or cryptoasset has one asset in an owner's catalog, whichever broker or wallet holds it ([spec §3](../portfolio-ledger-spec-en.md#3-data-model)). Its identifiers find it.

- **Identifiers.** Each one is a `scheme` and a `value`, plus what qualifies it:

  | `scheme` | Fields | Canonical form |
  |---|---|---|
  | `isin` | `value` | Upper case. The form and the check digit of ISO 6166 are verified, or the field gets `422 invalid_isin`. |
  | `ticker` | `value`, `exchange` | Both in upper case. The same ticker on another exchange is another identifier. |
  | `contract` | `value`, `network` | The network in lower case. A hexadecimal address (`0x…` or `0X…`) in lower case; any other address as sent, because its case matters. |

  Whitespace around a value is removed. An identifier is stored and compared in canonical form (`catalog/core/identifiers.py`), so one written in two ways is the same identifier, and is held once. An asset lists its identifiers in order of scheme and value.
- **Limits.** Each value, exchange and network has at most 128 characters in canonical form, or the field gets `422 too_long`. A change of case can lengthen a value: 64 `ß` make a ticker of 128 `S`. An asset has at most 100 identifiers, or `identifiers` gets `422 too_long`.
- **Search.** `identifier` takes the canonical form of each scheme, and each scheme is compared only in its own: `abcd` finds the ticker `ABCD` and the address `abcd`, but not the address `ABCD`. A value finds an ISIN only if registration would accept it as one, and a currency code only if it is three ASCII letters, in either case.
- **Unique per owner.** No two of an owner's assets share an identifier. Another owner can register the same one, and never learns of the first: `409 asset_identifier_exists` names only the caller's own asset.
- **One write at a time.** A request that writes an owner's identifiers first takes that owner's lock, `lock_identifiers` (`catalog/repository.py`), a transaction-level advisory lock. Two changes that swap identifiers then both get `409`, where at once they could deadlock. A read sees a change whole or not at all.
- **Names.** A display name is never compared. Two assets with the same name stay two assets until an identifier says otherwise.
- **Fiat assets.** Each owner has one fiat asset per currency, with the currency's ISO 4217 code in `fiat_code` and its ISO name. `ensure_fiat_assets` (`catalog/repository.py`) creates it the first time the owner uses the currency: when an account lists it, when a command [names cash by it](#ledger-and-portfolio), or when an import's commit posts cash or states a balance in it. It is made in the transaction of what needs it, all of its currencies in one call, so a refused request leaves none behind. Requests that need the same one at once get the same asset. A fiat asset is never registered with `POST /assets`.

### Ledger and portfolio

| Method and path | Auth | Notes |
|---|---|---|
| `POST /operations` | B, Idem. | A discriminated union on `type`, with twelve variants ([accounting.md](accounting.md#operation-variants)). Returns `201 {id, revision, movements[]}`. |
| `GET /operations` | B | Filters: `account_id`, `asset_id`, `lot_id`, `type`, `from_date`, `to_date`. Chronological, or from the newest on with `order=desc`. Includes transfers sent or received by the selected account, and with `include_voided=true` the voided ones too. |
| `GET /operations/{id}` | B | Movements, fees, withholding components, lot allocations, revisions, the evidence of the imports that posted it or were linked to it, each piece with its place in the document, its excerpt and a link to the file, and its `facts` in the form a correction takes. |
| `POST /operations/{id}/corrections` | B, Idem. | Body `{expected_revision, reason, replace: {…full operation…}}` or `{expected_revision, reason, void: true}`. Returns `201 {operation, balances}`: the operation as `GET /operations/{id}` reads it, with the new revision and the history, and the affected balances before and after. |
| `GET /balance-snapshots` | B | Filters: `account_id`, `asset_id`, `date`, `purpose`. Each snapshot comes with whether it is active and its checkpoint reconciliation, and its evidence. |
| `POST /balance-snapshots` | B | Body `{account_id, asset_id?, currency?, observed_on, quantity, available?, blocked?, restricted?, in_transit?, purpose, document_date?, source, supersedes_id?, reason?, adopt_as_opening?}`, with exactly one of `asset_id` and `currency`. Returns `201` with the snapshot as `GET /balance-snapshots` lists it. |
| `GET /positions` | B | Requires `as_of`. Optional `account_id` and `asset_id`. Returns native quantities by holder, with the availability breakdown and the history status. |
| `GET /lots` | B | Requires `as_of` and `asset_id`. Optional `account_id`. Paginated. Returns open lot portions, the attributable cost, the currency, and the original purchase, and the units no lot accounts for, with a reason. |
| `GET /portfolio/summary` | B | Requires `as_of`. Optional `currency`, `group_by` (`account_kind` \| `institution` \| `country` \| `currency`) and `holdings` (`true` or `false`, by default `false`). Returns the holdings at the end of `as_of` valued in `currency`, by default the saved `display_currency`, and with `holdings=true` lists each one ([summary](#portfolio-summary-a06-currencyusd)). |
| `GET /quotes` | B | Filters: `asset_id`, `quote_currency`, `from_date`, `to_date`. |
| `POST /quotes` | B | Body `{asset_id?, currency?, quote_currency, quoted_on, price, source}`, with exactly one of `asset_id` and `currency`. Returns `201` with the quote as `GET /quotes` lists it. |

- **Operations.** An operation is `{id, type, status, revision, occurred_on, movements}`.
  - `status` is `active` or `voided`. `occurred_on` is the date of its earliest leg.
  - Each leg is `{leg_no, holder, asset_id, bucket, quantity, effective_on, role, components, lots, lot_status}`, in leg order ([leg roles](accounting.md#leg-roles)). A reply an `Idempotency-Key` replays from before lots existed has neither `lots` nor `lot_status`, so OpenAPI marks both optional.
  - A holder is `{"kind": "account", "account_id"}`, or `{"kind": "transit", "operation_id"}` for units in transit, where `operation_id` is the transfer's own.
  - `components` lists the parts an `interest` or `dividend` leg nets, each `{kind, asset_id, amount, account_id}`. Every other leg has none.
  - `lots` lists the lot portions a leg carries, each `{lot_id, quantity, basis}`, signed like the leg. `basis` is `explicit` for a lot the command named, and for a buy's new lot, or `single_candidate` ([accounting.md](accounting.md#lots-and-cost-lineage)).
  - `lot_status` is `unresolved` on a leg that carries non-fiat units no lot was named for: a leg taking them out of an account, and a transfer's legs carrying them on. Otherwise it is `null`.
  - `POST /operations` returns the operation as `GET /operations/{id}` reads it, quantities at their stored precision included, but without its revisions: a new operation has only its original. `GET /operations` lists operations without their revisions too.
  - `GET /operations/{id}` adds `revisions`, the original first. A revision is `{revision, kind, type, reason, recorded_at, payload}`. `kind` is `original`, `replace` or `void`. `reason` is the correction's, and `null` on the original. `payload` holds the facts the revision recorded, with every reference resolved, such as a currency to its fiat asset, and a restriction's `evidence`. A void's is `{}`.
  - `GET /operations/{id}` adds `evidence` too, in the order of the imports and of each document. A piece is `{import_id, fields, excerpt, locator, page, bbox, sheet, cell_range, row_start, row_end, file_url}`: the fields of the item it supports, the document's words, where they stand, and the import's file, under the path prefix of `PORTLED_PUBLIC_URL`. An operation entered by hand that no import is linked to has none. A correction's reply that an `Idempotency-Key` replays from before imports were committed has no `evidence`, so OpenAPI marks it optional.
  - `GET /operations/{id}` adds `facts`: the operation in the schema that `POST /operations` takes, with its `type` ([ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md)). A client changes one field and sends the rest back as it got it, as a correction's `replace`.
    - They are the current revision's. A voided operation has the ones it stated last, and `status` says that they no longer count. Sent as `replace`, they make it active again. Sent to `POST /operations`, they post a new operation.
    - Cash is named by its `asset_id`, whichever of `asset_id` and `currency` was sent. Only a trade names its currency, a `buy` in `trade_currency` and a `sell` in `currency`, because its request takes nothing else.
    - A number is written out, never with an exponent, which a `payload` may have. `payload` is the record, not a request.
    - OpenAPI refers to the schemas of the request body. It marks `facts` optional, because a correction's reply that an `Idempotency-Key` replays from before the field existed has none. Every new answer of these two routes has it.
- **Type.** An unknown `type` gets `422 invalid_variant` at `type`. A body without one gets `422 missing` there.
- **Cash in a currency.** Where a command names an asset that may be cash, it takes `asset_id`, or `currency` for the owner's fiat asset of that currency: exactly one of the two ([ADR-0028](decisions/0028-a-currency-beside-the-asset-id.md)). A currency the owner hasn't used yet gets its fiat asset ([assets](#assets)).

  | Body | Where |
  |---|---|
  | `cash_in`, `cash_out`, `fee`, `tax_withheld` | the operation itself |
  | `fx` | `debit`, `credit` |
  | `interest`, `dividend` | the operation itself, `components.gross`, each of `components.withholding` and `components.fees` |
  | `transfer`, `fx`, `buy`, `sell` | each of `fees` |
  | `POST /balance-snapshots` | the snapshot itself |
  | `POST /quotes` | the quote itself: the currency that is priced |

  - Neither gets `422 missing` at `asset_id`, and both get `422 ambiguous_asset` at `asset_id`.
  - A code the ISO 4217 list doesn't hold gets `422 unknown_currency` at `currency`.
  - Each is named under the path of its part, such as `debit.currency` or `fees.0.asset_id`, and one answer names every part at fault, with a trade's own currency among them. The checks of the body's form come before this one, and the ledger's rules after it, so an invalid date or an amount of zero is named in an answer of its own.
  - The answer, and the revision's `payload`, hold the asset's ID, whichever of the two was sent. An `asset_id` and its `currency` are still two bodies: sent under one `Idempotency-Key`, the second gets `409 idempotency_key_reused`.
  - `transfer`, `restrict` and `release` take only `asset_id` for the units they move, and so does `related_asset_id`: that asset exists already.
- **Trades.** A `buy` takes its `trade_currency`, and a `sell` its `currency`, as an ISO 4217 code. The cash leg is in the owner's fiat asset of that currency, which a currency the owner hasn't used yet gets ([assets](#assets)). A code the list doesn't hold gets `422 unknown_currency` at that field. A `buy` or `sell` of a fiat asset gets `422 fiat_asset` at `asset_id`: cash is in no lot, and an exchange of currencies is an `fx`. A `transfer` to the account it is sent from gets `422 same_account` at `to_account_id`.
- **References.** A command that names another owner's account, asset or lot, anywhere in its body, gets `404`, as a missing one does. So does a lot of another asset than the one moved. The composite foreign key refuses it, and nothing is posted. An `interest` or `dividend` may name its `related_asset_id`, and a `fee` or `tax_withheld` its `related_operation_id` ([accounting.md](accounting.md#related-operations)). One the owner doesn't have gets `404` too. Each is kept in the revision's `payload`.
- **Balances.** A command that would leave a balance below zero at the end of a day gets `409 insufficient_quantity`, and nothing is posted ([accounting.md](accounting.md#invariants)).
- **Lots.** A command whose lot allocations would leave a lot's portion at an account below zero at the end of a day gets `409 lot_not_available`, and nothing is posted. So does `lots[]` that names more of a lot than the source could still hold, or a lot it doesn't hold. A command that would break a later operation's allocations, or leave its single candidate no longer the only lot it could be, gets `409 lot_allocation_conflict`.
- **Opening day.** A leg at an account whose `opened_on` is known is dated on or after it. A command with an earlier leg gets `422 account_not_opened` at the field that dates the leg, such as `booked_on`, `received_on`, `credit.booked_on` or `fees.0.booked_on`, and nothing is posted ([accounting.md](accounting.md#opening-day)).
- **Closing day.** A leg at a closed account is dated on or before its `closed_on`. A command with a later leg gets `422 account_closed` at the field that dates the leg, and nothing is posted. History up to and including `closed_on` can still be added, and every query reads a closed account as it reads an open one ([accounting.md](accounting.md#closing-day)).
- **The list.** `GET /operations` is [paginated](#pagination) by `(occurred_on, id)`, in either `order`.
  - `account_id`, `asset_id` and `lot_id` match an operation that has one current leg meeting every one of them sent. `lot_id` matches through the leg's lot allocations.
  - So an account finds the transfers it sent and those it received, each with all its legs, fees included. With `asset_id` as well, it finds only those with a leg of that asset at that account.
  - `from_date` and `to_date` bound `occurred_on`, and both count.
  - **Voided operations** stand in the list without filters, and in one by type or date. A void leaves no current leg, so by default `account_id`, `asset_id` and `lot_id` don't find them. With `include_voided=true` they do, through the legs of the last revision that isn't a void: one of those legs has to meet every one of the three that was sent.
    - An active operation is matched as before, never through a leg that a correction replaced.
    - A voided operation is shown as everywhere: `status` `voided`, its `type` and `occurred_on`, and no `movements`. `GET /operations/{id}` says what it stated.
    - Without one of the three filters `include_voided` changes nothing. It goes with either order. The cursor doesn't hold it, so a client sends it again with each page, as it does a filter.
  - A filter that names another owner's record matches nothing. A filter isn't a reference, so the answer is an empty list, not `404`.
- **Corrections.** `POST /operations/{id}/corrections` adds a revision that replaces the operation or voids it ([accounting.md](accounting.md#corrections)). Every earlier revision stays.
  - `replace` is a whole operation, as `POST /operations` takes it. Its type may differ from the operation's. A field inside it is named as in `POST /operations`, such as `lots.0.quantity` or `type` ([errors](#errors)). `void` is `true` only.
  - A body with neither gets `422 missing` at `replace`. A body with both gets `422 extra_forbidden` at `void`.
  - `expected_revision` must be the operation's current revision. Any other gets `409 stale_revision` with `current_revision`, and nothing is written. An operation of another owner gets `404`.
  - A void leaves the operation with no legs and `status: "voided"`. It keeps its `type` and `occurred_on`. A voided operation can be replaced, which makes it `active` again, or voided again.
  - **The operation's own `facts`** as `replace` state the same facts: the new revision has the same payload, and the legs, the dates, the evidence and the balances stay as they were. Two things may differ, as with every correction ([accounting.md](accounting.md#corrections)):
    - A `buy` opens a new lot, so its lot has a new ID. If a later operation draws on the old one, the answer is `409 lot_allocation_conflict`.
    - Lots that no one named are attributed again, from what the ledger holds now.
  - A pending transfer is completed by a replacement that adds `received_on` ([accounting.md](accounting.md#transfers-and-transit)).
  - The checks of `POST /operations` apply to the replacement, and the balances and lots it affects are checked again from the earliest day either revision changes. A correction that would leave a balance short gets `409 insufficient_quantity`. One that leaves a later operation's lot draw short, or unsettles its single candidate, gets `409 lot_allocation_conflict`, naming those operations. A replaced `buy` opens a new lot, so a buy whose lot a later operation draws on can't be corrected until that operation names other lots or is voided.
  - `balances` lists each account and asset in ledger mode that the old or new revision has a leg at, ordered by account and asset, as `{account_id, asset_id, before, after}`. `before` and `after` are `{quantity, history_status}`: the whole holding once every leg is counted. Units in transit and snapshot-mode accounts aren't listed.
- **Restrictions.** `restrict` and `release` take `{account_id, asset_id, quantity, on, evidence}` ([accounting.md](accounting.md#operation-variants)). `evidence` is required text: what blocks or releases the units, such as the statement that reports it. A `restrict` of more than is available, or a `release` of more than is blocked, gets `409 insufficient_quantity` with that `bucket` in its `shortfall`. Blocked units can't be moved out either: a debit that needs them gets the same answer for `available`. Two holdings are exempt, as [accounting.md](accounting.md#invariants) sets out: an `allow_negative` account's available fiat may go below zero, though its blocked fiat may not, and a snapshot-mode account's legs are never checked.
- **Balance snapshots.** A snapshot is an end-of-day balance of one account's asset, as `source` states it ([accounting.md](accounting.md#balances)). A balance of cash may name its `currency` instead of `asset_id`, as [above](#ledger-and-portfolio).
  - `quantity` is the whole holding. `available`, `blocked`, `restricted` and `in_transit` are the breakdown the source gives, each `null` when it gives none. They are stored and returned as stated. An opening's `blocked` sets how much of it is blocked, without creating a `restrict` ([accounting.md](accounting.md#ledger-mode)). A breakdown that leaves out only one part states that one as the rest of `quantity`. An opening at a ledger-mode account that states units `in_transit`, or whose breakdown leaves them as its one missing part, gets `422 in_transit_at_account` at `in_transit`: they are their transfer's, held by its transit holder. A snapshot-mode position takes its breakdown from the observation it reports.
  - A part blocked, restricted or in transit below zero gets `422 below_zero` at that field. `available` may be below zero, as an overdraft's is. When `available` is stated, the parts stated add up to no more than `quantity`, and with all four stated, to exactly `quantity`. Otherwise the body gets `422 breakdown_mismatch` (an empty path).
  - `observed_on` is no earlier than the day before the account's `opened_on`, when that day is known: the account held nothing before it opened, and the end of the day before is its starting point, where a balance at the start of the opening day is dated. An earlier one gets `422 account_not_opened` at `observed_on` ([opening day](accounting.md#opening-day)). `observed_on` is also no later than the account's `closed_on`, or gets `422 account_closed` there ([closing day](accounting.md#closing-day)).
  - `source` is required text: where the figure comes from, such as the statement that reports it. `document_date` is the date of that document.
  - `purpose` is `opening`, an anchor, or `statement`, a checkpoint. An account and asset has at most one active opening.
  - A second opening gets `409 opening_exists`, unless it is sent with `adopt_as_opening: true` and an earlier `observed_on` than the current one. A later or equal date gets `422 not_before_opening` at `observed_on`. `adopt_as_opening` on a statement changes nothing ([adopting an earlier opening](accounting.md#adopting-an-earlier-opening-backfill)).
  - A correction sends `supersedes_id` and `reason`, each with the other. Without a reason it gets `422 missing` at `reason`, and a reason without `supersedes_id` gets `422 missing` at `supersedes_id`. A snapshot is superseded once, so a second correction of it gets `422 already_superseded` at `supersedes_id`. A snapshot of another account, asset or owner gets `404`, as a missing one does. A correction of the active opening replaces it, whatever its date.
  - An account or asset of another owner gets `404`.
  - A snapshot that moves the anchor, such as an opening recorded, corrected or adopted, gets `409 insufficient_quantity` if a checked bucket would then end a day below zero, and lower than it did: the opening's own day, or a later one ([invariants](accounting.md#invariants)). It gets `409 lot_allocation_conflict` if it breaks a later lot draw there, naming the operations: a draw beyond what its lot could still hold, or a single candidate the opening's units of no lot rule out. Either way nothing is recorded.
  - `GET /balance-snapshots` is not paginated. It lists every snapshot that matches the filters, superseded ones too, ordered by account, asset, `observed_on` and ID. `date` matches `observed_on`. Only the statements listed are reconciled, each holding's in one pass over its legs, and only their holdings' legs are read, as each bucket's net per day.
  - An entry is `{id, account_id, asset_id, observed_on, quantity, available, blocked, restricted, in_transit, purpose, document_date, source, supersedes_id, reason, active, reconciliation, evidence}`. `evidence` is as on an operation. A snapshot is `active` until another one supersedes it.
  - `reconciliation` is `{calculated, stated, difference, history_status}` on an active statement at a ledger-mode account, and `null` on every other snapshot. `difference` is `stated − calculated`. `calculated` and `difference` are `null`, with `history_status: "before_first_anchor"`, before the holding's history starts. The whole holding is reconciled. The stated breakdown is not.
- **Positions.** `GET /positions` returns `{as_of, positions}`: one entry per account and asset known by the end of `as_of`, and one per transfer and asset with units in transit then ([example](#positions)).
  - A ledger-mode account and asset is known from its first leg, or from its first active snapshot, by the end of `as_of`. Its balance starts from its active opening ([accounting.md](accounting.md#ledger-mode)). A statement is a checkpoint, never an anchor, but it shows the holding: before the anchor it is listed with its history unknown, and after it with what the ledger holds.
  - A snapshot-mode account and asset is known from any active observation, whatever its date, and from each currency the account declares in `currencies`, so a pension created in RUB is listed before its first statement is entered. It is listed from the day its account opens, when that day is known, or from the day before with the balance at the start of that day. Its balance is its latest observation on or before `as_of`, never its legs ([accounting.md](accounting.md#snapshot-mode)). Before its first observation, it is listed with `quantity` and `availability` `null` and `history_status: "before_first_anchor"`. Its availability is the observation's: the units it states are blocked or in transit stay so. When the observation says what is available or restricted, the units it doesn't call available are restricted, `pension_restricted` at a pension account and `contractually_restricted` at any other. When it says both, each stays as stated, and the units it calls neither, nor places elsewhere, are `blocked`. Otherwise the rest is available, restricted as its account's kind says, so a pension's is `pension_restricted`. When what the account's kind and terms restrict on `as_of` differs from what they restricted on the observation's day, they decide the rest instead ([accounting.md](accounting.md#snapshot-mode)).
  - An entry is `{holder, asset_id, quantity, availability, history_status, observation}`. An account with nothing left is still listed, with a quantity of zero.
  - `observation` is `{id, observed_on, document_date, source}`: the snapshot a snapshot-mode position reports. It is `null` at a ledger-mode account, in transit, and before the first observation.
  - `availability` is `{available, blocked, contractually_restricted, pension_restricted, in_transit}`. The parts add up to `quantity`. Only `available`, `blocked` and `in_transit` are stored. The contractual and pension parts are derived from the account's kind and the [deposit terms](#deposit-terms) in effect on `as_of` ([accounting.md](accounting.md#availability)).
  - A transit holder is `{"kind": "transit", "operation_id", "from_account_id", "to_account_id", "sent_on"}`, where `operation_id` is the transfer's. It is listed from `sent_on` until the units are received, and while a transfer with no `received_on` stays pending. A transfer a snapshot-mode account sent has none listed when the account's latest observation counts its units: one taken before they left, or one taken since that states units in transit ([accounting.md](accounting.md#snapshot-mode)). Its whole quantity is `in_transit`, and its `history_status` is `anchored`: it starts from nothing when the transfer sends the units.
  - Legs at accounts and in transit are read in one statement, so they see the same committed postings. A transfer committed between two reads would count its units twice: still at its sender, and already in transit.
  - The snapshots are read in a statement of their own, in the same `REPEATABLE READ` transaction, so both reads see one committed state ([concurrency](accounting.md#concurrency-and-locking)). Under `READ COMMITTED`, an opening corrected and a credit posted between them would pair the old legs with the new opening: a balance that never was.
  - The order is by holder, then by asset. A transit holder's place is its transfer's ID. `account_id` leaves transit holders out, as in `GET /lots`, and `asset_id` keeps those of the asset.
  - `quantity` and `availability` are `null`, with `history_status: "before_first_anchor"`, before the account's history starts ([accounting.md](accounting.md#ledger-mode)).
- **Lot holdings.** `GET /lots` returns a [page](#pagination) of the asset's units at each holder at the end of `as_of`. Cash is in no lot, so a fiat asset has none. At a ledger-mode account with an opening by then, the units the opening holds beyond what the legs up to its day say are listed as `no_lot`, and fewer as `unresolved_attribution` ([lots](accounting.md#lots-and-cost-lineage)). The legs and the snapshots are read in one `REPEATABLE READ` transaction. At a snapshot-mode account, whose balance never comes from its legs, no units with no lot are listed: only its lots' portions and the units that moved in or out of it unresolved. An asset the owner doesn't have has none either: a filter isn't a reference.
  - An entry is `{holder, lot, quantity, attributable_cost, reason}`. `holder` has a leg's shape: units in transit are at their transfer's transit holder. `account_id` leaves transit holders out.
  - A lot's portion has `lot: {id, origin_operation_id, acquired_on, original_quantity, cost_amount, cost_currency, fee_amount, cost_status}`, where `origin_operation_id` is the buy. `attributable_cost` is in `cost_currency`, written out in full (`TotalStr`), and `null` when the cost is unknown. `reason` is `null`.
  - Totals and lots' portions are read in one statement, so they see the same committed postings.
  - Units no lot accounts for have `lot: null` and `attributable_cost: null`, one entry per `reason`: `unresolved_attribution` or `no_lot` ([accounting.md](accounting.md#lots-and-cost-lineage)). A holder's entries add up to its holding, so this entry is below zero where units left without their lots named.
  - The order is by holder, then by lot. Units outside every lot follow the holder's lots. A transit holder's place is its transfer's ID. A quantity of zero is left out.
- **Quotes.** A quote is the price of one unit of `asset_id` in `quote_currency` on `quoted_on`, as `source` states it. An FX rate is a fiat asset's price in another currency: USD priced in GEL at 2.70 is 2.70 GEL per USD ([data-model.md](data-model.md#ledger)). The priced currency may be sent as `currency` instead of `asset_id`: `{"currency": "USD", "quote_currency": "GEL", "price": "2.70", …}`.
  - An entry is `{id, asset_id, quote_currency, quoted_on, price, source, recorded_at}`. `recorded_at` is the start of the transaction that recorded it, and orders two quotes of one day ([valuation](accounting.md#valuation-and-report-currency)).
  - `price` is above zero, or gets `422 not_positive` at `price`: an FX step can divide by it. A `quote_currency` the ISO 4217 list doesn't hold gets `422 unknown_currency` there, and a currency priced in itself, named by its fiat asset or its code, gets `422 same_currency` there: no valuation reads it, as cash in its own currency has a factor of one. These are refused at once, with an asset that isn't named by exactly one of `asset_id` and `currency`. No fiat asset is made before that. An asset of another owner gets `404`, as a missing one does.
  - `GET /quotes` is not paginated. It lists every quote that matches the filters, ordered by asset, currency, `quoted_on`, `recorded_at` and ID. `from_date` and `to_date` bound `quoted_on`, and both count. A filter that names another owner's asset matches nothing.
- **Portfolio summary.** `GET /portfolio/summary` values every position `GET /positions` lists for `as_of`, the units in transit included, with the quotes dated on or before it ([valuation](accounting.md#valuation-and-report-currency)).
  - The response is `{as_of, currency, known_total, available_known_total, coverage, unvalued, quotes_used}`, and `groups` with `group_by` and `holdings` with `holdings=true` ([example](#portfolio-summary-a06-currencyusd)). The totals are rounded to the minor units of `currency`, or to 18 places where ISO 4217 states none.
  - `currency` falls back to the owner's saved `display_currency`. A code the ISO 4217 list doesn't hold gets `422 unknown_currency` at `currency`.
  - `unvalued` lists each position with no value, in the positions' order, as `{account_id, operation_id, asset_id, reason}`. `reason` is `unknown_quantity`, `missing_price` or `missing_fx_rate`. `account_id` is `null` for units in transit, which `operation_id` names by their transfer, and `operation_id` is `null` at an account.
  - A group is `{key, known_total, available_known_total, coverage}`, ordered by key, the `null` key last ([groups](accounting.md#valuation-and-report-currency)).
  - `holdings` lists what `GET /positions` lists for `as_of`, in the same order ([ADR-0025](decisions/0025-holdings-in-the-portfolio-summary.md)). An entry is an entry of `GET /positions` with `value`, `available_value`, `reason`, `group_key` and `statement`.
    - `value` and `available_value` are the holding's value and that of its `available` part, in `currency`. Both are `null` when it has none, and `reason` then says why, as in `unvalued`. Otherwise `reason` is `null`.
    - `group_key` is the holding's key in `group_by`. It is `null` where the group's key is, and always without `group_by`.
    - `statement` is the latest active statement dated on or before `as_of`, `{id, observed_on, document_date, source, reconciliation}`, with the `reconciliation` that `GET /balance-snapshots` gives it. It compares on `observed_on`, not on `as_of`. `statement` is `null` without one, in transit, and at a snapshot-mode account, whose balance is its `observation`.
    - Each value is rounded on its own, so the rounded values may not add up to a total.
    - A holding of nothing is listed with the value `0` and its key, but joins no group, so its key may be missing from `groups`.
    - The list isn't paginated: it is as long as that of `GET /positions`.
  - The positions, the catalog and the quotes are read in one `REPEATABLE READ` transaction, so they see one committed state.

### Documents and review

| Method and path | Auth | Notes |
|---|---|---|
| `POST /imports` | B, Idem. | Multipart: `file`, plus optional `account_id` and `language` (ISO 639-1, two lowercase letters). Returns `202 {import_id, stage: "queued"}` with `Location: /api/v1/imports/{id}`, under the path prefix of `PORTLED_PUBLIC_URL` if it has one, once the original is in the object store and the job is in PostgreSQL. Uploading only the file is enough. `413 file_too_large`, while the file arrives; `422 empty_file`; `404` for another owner's `account_id`; `400 bad_request` for a malformed body; `503 object_store_unavailable`. It works the same whether the extraction service is running or not ([import-pipeline.md](import-pipeline.md#intake-and-object-storage)). |
| `GET /imports` | B | Filters: `account_id`, `stage`, which matches the stage each import shows. [Paginated](#pagination), by `queued_at`, then ID: oldest first, or newest first with `order=desc`. |
| `GET /imports/{id}` | B | Stage, revision, `progress.chunks_saved`, inferred accounts and period, page/sheet coverage, checks, errors (`failure_reason`, `failure_detail`), and `file_url`. A job that no extractor holds shows the stage `queued` ([import-pipeline.md](import-pipeline.md#stages)), from step 3.4, unless its attempt has completed and it waits for the API's checks. Step 3.2 returns `id`, `stage`, `account_id`, `language`, `original_filename`, `size_bytes`, `duplicate_of_id`, `failure_reason`, `failure_detail`, `queued_at` and `file_url`, step 3.5 `progress.chunks_saved`, the saved chunks of the job's current attempt, step 3.8 `revision`, which starts at 1, and step 3.9 `committed_at` and `commit_result` (`{created, linked, skipped}`), `null` until the import is committed. Later steps add the rest. |
| `GET /imports/{id}/items` | B | The items of the import's current extraction, in the document's order. Filters: `kind`, as the owner has edited it, and `status`: `pending`, `decided`, or `withdrawn`, which lists instead the items of the extraction before that the current one no longer has. Paginated, by `seq`, then ID. Each item has its extracted `fields` and, apart from them, the owner's `edits`, its `account` and `counter_account` with the account each is mapped to, its evidence with excerpt and locator, its issues, matching candidates and `proposal`, and its `decision`: the owner's, or, once the import is committed, the proposal the commit accepted. From step 3.10, `changed_since_revision` is set on an item that a [re-extraction](import-pipeline.md#re-extraction) changed, or may have brought back after it was withdrawn: the commit takes no proposal for it. An import with no extraction yet has none, nor has one that waits to be extracted again. |
| `PATCH /imports/{id}/items/{item_id}` | B | Body `{expected_revision?, edits?, account_id?, decision?: "create" \| "link" \| "skip", target_id?, with_item_id?, reason?, adopt_as_opening?}`. `with_item_id`, with `create`, joins two legs of one transfer or exchange ([import-pipeline.md](import-pipeline.md#joining-two-legs)), and `null` decides the item alone. Any of `edits`, `account_id` and `decision` can come together, and one of them must. Returns `200 {revision, item, affected[]}`: the import's new revision, the item, and every other item the change affected. Increments the import revision by one and re-runs the affected checks. `404` for another owner's import, item, account, target or `with_item_id`; `409 import_not_in_review`, `409 stale_revision`, `409 candidate_already_linked`. A field that doesn't go with the decision gets `422 not_applicable`, and one it needs `422 missing` ([import-pipeline.md](import-pipeline.md#review)). |
| `POST /imports/{id}/commit` | B, Idem. | Body `{expected_revision}`. Returns `200 {created, linked, skipped, operation_ids[], snapshot_ids[], terms_ids[]}` in one atomic step, and leaves every item `decided`. `409 unresolved_items`, `409 import_already_committed`, `409 import_not_in_review`, `409 stale_revision`, and the ledger's own refusals, such as `409 insufficient_quantity`. A field at fault is named as `items.<item_id>.<field>` ([import-pipeline.md](import-pipeline.md#commit)). |
| `GET /imports/{id}/file` | B | The original bytes, streamed from the object store, with the content type of the format extraction detected (`text/csv`, `application/vnd.ms-excel`, `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` or `application/pdf`, with no charset; `application/octet-stream` until extraction has detected it), `Content-Disposition: attachment` and `Cache-Control: private, no-store`. The whole object is checked against the file's SHA-256 before the response starts: no byte of a different one is ever sent ([import-pipeline.md](import-pipeline.md#intake-and-object-storage)). `409 original_unavailable`, `503 object_store_unavailable`. |
| `POST /imports/{id}/reextract` | B | **Addition.** Body `{expected_revision}`. Runs extraction again and keeps the earlier decisions of the items that didn't change ([import-pipeline.md](import-pipeline.md#re-extraction)). Returns `202 {import_id, stage: "queued"}`. The import has no items until the new extraction completes, which raises its revision by one. `404` for another owner's import; `409 import_not_in_review`, also once it is committed; `409 stale_revision`; `409 original_unavailable`. |

## Internal job API

`/internal/v1` serves only the extraction service, portled-doc-extractor ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)). Its contract is [`contracts/document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml), which this repository owns. The contract is the authority for its schemas, reason codes, limits and compatibility rules. This section only places it beside the public API.

| Method and path | Auth | Notes |
|---|---|---|
| `POST /internal/v1/jobs/claim` | S | `200` with the job, its lease token, a presigned URL and the checkpoint, or `204` when no job is available |
| `POST /internal/v1/jobs/{id}/heartbeat` | S, L | Renews the lease, records the phase, returns whether external inference is allowed |
| `POST /internal/v1/jobs/{id}/download-url` | S, L | A new presigned URL, valid no longer than the lease |
| `GET /internal/v1/jobs/{id}/context` | S, L | The owner's catalog snapshot and the upload's hints |
| `PUT /internal/v1/jobs/{id}/chunks/{n}` | S, L | Saves chunk `n`: `201`, or `200` with `Idempotent-Replayed: true` for the same body |
| `POST /internal/v1/jobs/{id}/complete` | S, L | Ends the attempt, merges its chunks into draft items and evidence, and checks them; the job goes to `review` |
| `POST /internal/v1/jobs/{id}/fail` | S, L | Reports a failure by code; the API decides on a retry |
| `POST /internal/v1/jobs/{id}/release` | S, L | Gives the job back on a graceful stop |

- **Auth.** **S** is a Bearer access token of an extractor client with the `portled-extractor` role ([security.md](security.md#service-access)). **L** is the `Lease-Token` header with the token the claim returned. A person's token gets `403 access_denied` on every one of these routes.
- **Versions.** Every request and response carries `Portled-Contract-Version`. A request with a newer minor version than the API's gets `400 unsupported_contract_version`.
- **Errors** use the same envelope as the public API. The internal reasons are `lease_lost` (with `lease_status`), `attempt_mismatch`, `chunk_out_of_order` and `chunks_missing` (with `next_chunk_no`), `chunk_conflict`, `cloud_processing_disabled`, `payload_too_large` and `unsupported_contract_version`.
- **Owner.** No internal request takes an owner. An `owner_id` key gets `422 owner_override_forbidden`, as everywhere ([security.md](security.md#owner-override)).
- **OpenAPI.** The internal routes are left out of `/openapi.json`, which documents the public API. The contract tests check them against the YAML file instead ([testing.md](testing.md#contract-tests)).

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
    {"leg_no": 1, "holder": {"kind": "account", "account_id": "…-broker-c"}, "asset_id": "…-share", "bucket": "available", "quantity": "-4", "effective_on": "2024-06-11", "role": "transfer_out", "components": [], "lots": [{"lot_id": "…-lot1", "quantity": "-4", "basis": "explicit"}], "lot_status": null},
    {"leg_no": 2, "holder": {"kind": "transit", "operation_id": "0193a6d0-…"}, "asset_id": "…-share", "bucket": "in_transit", "quantity": "4", "effective_on": "2024-06-11", "role": "transit_in", "components": [], "lots": [{"lot_id": "…-lot1", "quantity": "4", "basis": "explicit"}], "lot_status": null},
    {"leg_no": 3, "holder": {"kind": "transit", "operation_id": "0193a6d0-…"}, "asset_id": "…-share", "bucket": "in_transit", "quantity": "-4", "effective_on": "2024-06-13", "role": "transit_out", "components": [], "lots": [{"lot_id": "…-lot1", "quantity": "-4", "basis": "explicit"}], "lot_status": null},
    {"leg_no": 4, "holder": {"kind": "account", "account_id": "…-broker-d"}, "asset_id": "…-share", "bucket": "available", "quantity": "4", "effective_on": "2024-06-13", "role": "transfer_in", "components": [], "lots": [{"lot_id": "…-lot1", "quantity": "4", "basis": "explicit"}], "lot_status": null}
  ]
}
```

### Positions

`GET /api/v1/positions?as_of=2024-06-14&asset_id=…-share` (A02, quantities shortened)

```json
{
  "as_of": "2024-06-14",
  "positions": [
    {
      "holder": {"kind": "account", "account_id": "…-broker-b"},
      "asset_id": "…-share",
      "quantity": "0",
      "availability": {"available": "0", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
      "history_status": "anchored",
      "observation": null
    },
    {
      "holder": {"kind": "account", "account_id": "…-broker-c"},
      "asset_id": "…-share",
      "quantity": "6",
      "availability": {"available": "4", "blocked": "2", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
      "history_status": "anchored",
      "observation": null
    },
    {
      "holder": {"kind": "account", "account_id": "…-broker-d"},
      "asset_id": "…-share",
      "quantity": "4",
      "availability": {"available": "4", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
      "history_status": "anchored",
      "observation": null
    }
  ]
}
```

At the end of 2024-06-12, T2's 4 shares are in transit:

```json
{
  "holder": {"kind": "transit", "operation_id": "…-t2", "from_account_id": "…-broker-c", "to_account_id": "…-broker-d", "sent_on": "2024-06-11"},
  "asset_id": "…-share",
  "quantity": "4",
  "availability": {"available": "0", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "4"},
  "history_status": "anchored",
  "observation": null
}
```

### Lots

`GET /api/v1/lots?as_of=2024-06-14&asset_id=…-share` (A02, quantities shortened)

```json
{
  "items": [
    {
      "holder": {"kind": "account", "account_id": "…-broker-c"},
      "lot": {"id": "…-lot1", "origin_operation_id": "…-buy", "acquired_on": "2024-06-03", "original_quantity": "10", "cost_amount": "1000", "cost_currency": "RUB", "fee_amount": "0", "cost_status": "known"},
      "quantity": "6",
      "attributable_cost": "600",
      "reason": null
    },
    {
      "holder": {"kind": "account", "account_id": "…-broker-d"},
      "lot": {"id": "…-lot1", "origin_operation_id": "…-buy", "acquired_on": "2024-06-03", "original_quantity": "10", "cost_amount": "1000", "cost_currency": "RUB", "fee_amount": "0", "cost_status": "known"},
      "quantity": "4",
      "attributable_cost": "400",
      "reason": null
    }
  ],
  "next_cursor": null
}
```

Units no lot accounts for appear as `{"holder": …, "lot": null, "quantity": "4", "attributable_cost": null, "reason": "unresolved_attribution"}`.

### Balance snapshot

`GET /api/v1/balance-snapshots?account_id=…-current&date=2026-10-01` (A05, after the earlier opening was adopted and a statement of 125 GEL recorded, quantities shortened)

```json
[
  {
    "id": "…-statement",
    "account_id": "…-current",
    "asset_id": "…-gel",
    "observed_on": "2026-10-01",
    "quantity": "125",
    "available": null,
    "blocked": null,
    "restricted": null,
    "in_transit": null,
    "purpose": "statement",
    "document_date": "2026-10-03",
    "source": "Bank A statement for October",
    "supersedes_id": null,
    "reason": null,
    "active": true,
    "reconciliation": {"calculated": "120", "stated": "125", "difference": "5", "history_status": "anchored"},
    "evidence": []
  }
]
```

### Portfolio summary (A06, `currency=USD`)

The response matches the [spec's example](../portfolio-ledger-spec-en.md#8-acceptance-criteria) (the price shortened). Each entry in `unvalued` adds `operation_id` and `asset_id`, and each entry in `quotes_used` adds `source`:

```json
{
  "as_of": "2026-10-31",
  "currency": "USD",
  "known_total": "200.00",
  "available_known_total": "200.00",
  "coverage": "partial",
  "unvalued": [{"account_id": "…-pension", "operation_id": null, "asset_id": "…-rub", "reason": "unknown_quantity"}],
  "quotes_used": [{"asset_id": "…-usd", "quote_currency": "GEL", "price": "2.70", "date": "2026-10-31", "source": "manual"}]
}
```

With `group_by`, the response also contains `groups: [{"key": …, "known_total": …, "available_known_total": …, "coverage": …}]`.

With `holdings=true`, it also contains `holdings`. With `group_by=currency`, and once a statement of 275 GEL is recorded, the entry of the 270 GEL is (quantities shortened):

```json
{
  "holder": {"kind": "account", "account_id": "…-current"},
  "asset_id": "…-gel",
  "quantity": "270",
  "availability": {"available": "270", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "0"},
  "history_status": "anchored",
  "observation": null,
  "value": "100.00",
  "available_value": "100.00",
  "reason": null,
  "group_key": "GEL",
  "statement": {
    "id": "…-statement",
    "observed_on": "2026-10-31",
    "document_date": "2026-11-02",
    "source": "Bank A statement for October",
    "reconciliation": {"calculated": "270", "stated": "275", "difference": "5", "history_status": "anchored"}
  }
}
```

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
| `Idempotency-Key` on `POST /imports` | An upload whose commit outcome is unknown can be retried without making a second import ([import-pipeline.md](import-pipeline.md#storage-recovery)). |
| `progress` on `GET /imports/{id}`, and the public stage `queued` for a job no extractor holds | The owner can see that a job waits for the extraction service. |
| `adopt_as_opening` on `POST /balance-snapshots` and on review `PATCH` | The owner needs an explicit way to adopt an earlier anchor (A05). |
| `holdings` on `GET /portfolio/summary` | A client can show each holding with its value, its group and its latest statement from the reading the totals come from, and repeats no accounting rule ([ADR-0025](decisions/0025-holdings-in-the-portfolio-summary.md)). |
| `order` on `GET /operations` and `GET /imports` | A client can page from the newest record on. The spec's chronological order stays the default. |
| `include_voided` on `GET /operations` | The history of an account, an asset or a lot can show what was voided in it. |
| `facts` on `GET /operations/{id}` | A client can correct one field and send the others back as it got them, without translating a recorded payload ([ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md)). |
| `currency` beside `asset_id` in an `fx` leg, income and its components, a `fee`, a `tax_withheld`, an itemised fee, a balance snapshot and a quote | A person can record cash in a currency they have never used, in one request, and a refused one leaves no asset behind ([ADR-0028](decisions/0028-a-currency-beside-the-asset-id.md)). |
| `GET /currencies` and `GET /countries` | A client can offer exactly the currencies and countries that the API takes, by name, and keeps no list of its own. |
| `allow_cloud_processing` in settings | Spec §6 makes external inference depend on the owner's choice. |
| `allow_negative` on accounts | Overdraft and margin accounts. All other accounts reject negative balances (A09). |
| `issuer` and `subject` in `GET /auth/me` | A client can see which identity it is signed in as, and an administrator can find the subject to disable or link ([operations.md](operations.md#managing-users)). |
| The `Idempotent-Replayed: true` response header | Tells a client that a response was replayed. |

## OpenAPI

- Generated by FastAPI and post-processed in `api/openapi.py`.
- **Version.** `info.version` is the version of the [public contract](#the-public-contract), not of the package, which `portfolio-ledger --version` prints.
- **Security schemes:**
  - `oidc`: `openIdConnect`, with `openIdConnectUrl` set to the discovery document of `PORTLED_OIDC__ISSUER`. Swagger UI reads it in the browser, which Keycloak's CORS allows for the documentation client's origin.
  - `bearerToken`: HTTP bearer, `bearerFormat: JWT`, for a token obtained elsewhere, such as with the device grant.
- **Servers.** When `PORTLED_PUBLIC_URL` has a path, such as `https://ledger.example/ledger`, the document names it as its one server, `{"url": "/ledger"}`, so **Try it out** sends each request, and its token, under the prefix. At the root it names no server.
- **Security requirements per endpoint:** every `/api/v1` endpoint declares `[{oidc: []}, {bearerToken: []}]`, `ACCESS_TOKEN` in `api/openapi.py`. Both send the same access token. Each route states it through `openapi_extra`.
- **Signing in from `/docs`.** Swagger UI's Authorize dialog lists one entry per grant type in the provider's discovery document. Use **authorization_code with PKCE**: the client ID `portled-swagger` (`PORTLED_OIDC__SWAGGER_CLIENT_ID`) is filled in, and no secret is needed. The page asks for the code in the fragment (`response_mode=fragment`), which never reaches the server. The provider sends the browser back to `<PORTLED_PUBLIC_URL>/docs/oauth2-redirect`, path prefix included, which must be registered for that client; a proxy that serves the API under a prefix strips it before the API. The other entries are refused by the client's settings in Keycloak.
- **Errors.** Each route lists the error statuses it answers with, through `error_responses(...)` in `api/openapi.py`. A `409` is described by the reasons that route can give, through `conflict_responses(...)`.
- **Replays.** The `201` of `POST /operations` declares the `Idempotent-Replayed` header. Every `/api/v1` route lists `422`, because the owner guard can refuse its query string (`api_v1_router` in `api/app.py`). FastAPI adds a `422` to any route that takes parameters, with a schema of its own. `publish_validation_errors_as_envelopes` points those at `ErrorEnvelope` too, and removes FastAPI's `HTTPValidationError` and `ValidationError` schemas.
- **Caching.** The `200` of `GET /currencies` and of `GET /countries` declares its `Cache-Control` header.
- Operation variants are published as a `oneOf` with `discriminator.propertyName = "type"`. An operation's `facts` refer to the same schemas, and `publish_facts_as_optional` takes the field out of the required ones.
- **Reason codes.** `publish_reason_codes` adds the [lists of codes](#the-public-contract), to the running document too, and opens each field that holds a code.
- The `/internal/v1` routes are left out (`include_in_schema=False`). Their contract is [`contracts/document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml).
- Every error response references the shared `ErrorEnvelope` schema.
- `tests/integration/api/test_openapi.py` checks that every route declares its security, its request and response types, and its error responses. So far it checks the security schemes, and each `/api/v1` route's security and error statuses.

### The public contract

[`contracts/portled-api-v1.json`](contracts/portled-api-v1.json) is the OpenAPI document as a file, so a client can be built and tested without a running API, and every change to `/api/v1` shows as a diff. `tests/support/public_contract.py` writes it from the code, with no environment variable, database, store or network. Don't edit it by hand: `tests/contract/test_public_contract.py` fails when file and code differ.

- **Left out,** because it depends on the deployment: `servers`, which names the path prefix, and the scheme `oidc`, whose URL holds the issuer, with its entry in each operation's security. `bearerToken` stays, so each operation still says that it needs an access token. The running `/openapi.json` has both.
- **Format.** UTF-8 JSON, two spaces, keys sorted, non-ASCII characters as they are, one newline at the end. Lists keep the app's order.
- **Schema names** are part of the contract, because a client's types are named after them. None may be a generated one, such as `DepositTerms-Input`. FastAPI and Pydantic make those when a model serves a request and an answer with schemas that differ, so split it, or when two published models share a name, so rename one.
- **Reason codes.** Seven string schemas list the codes a program can meet at `/api/v1`, each as an `enum`. Each list comes from the code that raises its codes:

  | Schema | Where it stands | Source |
  |---|---|---|
  | `ErrorReason` | `error.reason` | `ERROR_REASONS` in `common/errors.py` |
  | `FieldReason` | `error.fields[].reason` | `FIELD_REASONS` in `common/errors.py` |
  | `ImportFailureReason` | `failure_reason` of an import | `imports/core/retries.py` ([Stages](import-pipeline.md#stages)) |
  | `IssueCode` | `code` of an item's issue | `imports/core/checks.py` ([Validation checks](import-pipeline.md#validation-checks)) |
  | `InvalidValueReason` | `detail.reason` of `invalid_value` | `imports/core/checks.py` |
  | `UncountedReason` | `detail.uncounted` of `reconciliation_insufficient_data` | `imports/core/reconciliation.py` |
  | `StatedBalances` | `detail.unstated` of `reconciliation_insufficient_data`, `detail.conflicting` of `reconciliation_discrepancy` | `imports/core/reconciliation.py` |

  - **The lists are open.** A field that holds a code is `anyOf` its list and any other string, and `null` where it can be null. A client must accept a code it doesn't know, because a later minor version may add one.
  - **Without a list.** The other keys of an issue's `detail` hold a reference, a currency, a number or a date. `detail_code` is the extractor's own diagnostic, not meant for a person.
  - **Left out:** the codes that only `/internal/v1` gives. `cloud_processing_disabled` is one of them as an error, but a failed import has it, so it stands in `ImportFailureReason`.
- **Raising the version.** It is `PUBLIC_CONTRACT_VERSION` in `api/openapi.py`.

  | Change | Version |
  |---|---|
  | An addition: a route, an optional parameter whose default keeps today's answer, a response field, a reason code or another new value | Minor |
  | A change of wording, or of what the generator writes for the same API | Patch |
  | Anything that breaks a client which ignores unknown response fields | Not made in v1. It needs `/api/v2` and a new ADR. |

To change the contract, change the API, raise the constant, run the command, and read the diff:

```bash
uv run --locked python tests/support/public_contract.py
git diff docs/contracts
```
