# HTTP API

This document adds the conventions and design decisions behind the [HTTP API contract in spec §5](../portfolio-ledger-spec-en.md#5-http-api-contract). The live, authoritative schema is the generated OpenAPI document at `GET /openapi.json`, which can be browsed at `/docs`.

## Conventions

| Topic | Rule |
|---|---|
| Base path | `/api/v1`. `GET /health/ready`, `/openapi.json`, `/docs` and `/docs/oauth2-redirect` live outside it. Paths match exactly: one with an extra trailing slash gets `404`, never a redirect ([security.md](security.md#http-security-headers)). |
| Media types | Requests and responses use `application/json`. Uploads use `multipart/form-data`. |
| Money, quantities, prices, rates | **Decimal strings** such as `"2700.00"` or `"0.005"`: an optional `-`, ASCII digits, and optionally a point and more digits. A JSON number in one of these fields is rejected with `422 invalid_decimal`. So are an exponent, `NaN`, `Infinity`, a `+` sign, whitespace and a bare point such as `".5"`. More digits than `NUMERIC(38,18)` holds, which is more than 18 decimal places or more than 20 digits before the point, gives `422 scale_exceeded`. A rate is held in `NUMERIC(12,8)`, so for a rate the limits are 8 decimal places and 4 digits before the point (`RateStr`, pattern `^-?0*[0-9]{1,4}(\.[0-9]{1,8})?$`). Leading zeros don't count as digits; trailing zeros after the point do, because they are kept. Responses never use an exponent. They keep the stored precision, and only valuation totals are rounded to minor units. OpenAPI publishes the same limits as the pattern `^-?0*[0-9]{1,20}(\.[0-9]{1,18})?$`. `DecimalStr` in `api/schemas.py`. A total the API derives, such as a position's `quantity` or a shortfall, can need more digits than one stored value. It is written out in full, never refused, and published as `^-?[0-9]+(\.[0-9]+)?$` (`TotalStr`). |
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
- The response has the shape `{"items": [...], "next_cursor": "…" | null}`. The last page has `next_cursor: null`.
- `api/pagination.py` provides `Page[T]`, the `Limit` parameter and `CursorPagination`. A repository fetches one row more than `limit` after the cursor's key. `CursorPagination.page` keeps `limit` rows, and the extra row, if there is one, means there is a next page. Lot holdings are derived from the legs, so `portfolio/service.py::lots` derives them all, keeps the `limit + 1` after the cursor's key, and only then reads their lots.

### Idempotency

`POST /operations`, `POST /operations/{id}/corrections` and `POST /imports/{id}/commit` accept `Idempotency-Key`, a string of 1–255 printable ASCII characters. Any other value gets `422` with the path `Idempotency-Key`.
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
- `fields[].reason` is a field-level reason from the [table below](#reason-codes), or else Pydantic's error type, such as `string_type`. A body that is not valid JSON gives one field with an empty path and the reason `json_invalid`.
- Errors that the framework raises, and exceptions that nothing handles, are named after their HTTP status: `not_found`, `method_not_allowed` or `internal_server_error`. A `405` keeps its `Allow` header.
- An unhandled exception gets `500 internal_server_error` with a generic message. Its log line names the route and the exception's class, never its message or the request body ([operations.md](operations.md#observability)).
- An error body never echoes a submitted value, which can be a token or document text.
- A service raises `NotFound`, `InvalidFields` (or `InvalidField` for one field) or `AssetIdentifierExists` from `common/errors.py`. The app answers `NotFound` with `404 not_found`, the same answer as an unknown route, `InvalidFields` with `422 validation_error`, naming each field and its reason, and `AssetIdentifierExists` with `409 asset_identifier_exists`. `InvalidFields` is for a value whose answer depends on what the database holds, such as a country code that `ref_countries` doesn't hold, or a change that the stored record rules out. The ledger core raises it too, for a rule on a command that every entry point shares, such as `received_before_sent` ([accounting.md](accounting.md#operation-variants)).
- `409 asset_identifier_exists` adds `asset_id` to the error: the owner's asset that has the identifier. No other error has it.
- `409 insufficient_quantity` adds `shortfall` to the error: `{holder, asset_id, bucket, on, quantity}`. The holder's bucket of that asset would end the day `on` with `quantity` units too few ([accounting.md](accounting.md#invariants)). `holder` has a leg's shape, `{"kind": "account", "account_id"}`, and `bucket` a leg's values. No other error has it. The ledger core raises it as `InsufficientQuantity` (`ledger/core/invariants.py`).
- `409 lot_allocation_conflict` adds `operation_ids` to the error: the later operations whose lot allocations the change would break ([accounting.md](accounting.md#invariants)). No other error has it.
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
| 409 | `lot_not_available` | A lot allocation is more than the lot's portion at that holder, or than the holder could still hold of it after units left with no lot named. |
| 409 | `lot_allocation_conflict` | A change would break later allocations: a correction or void, or a posting dated on or before a later draw that it would leave short of its lot, or whose single candidate it would unsettle. `operation_ids` names them. |
| 409 | `opening_exists` | A second opening was sent without `adopt_as_opening`. |
| 409 | `asset_identifier_exists` | An identifier sent is already another asset's. The error's `asset_id` names that asset. |
| 409 | `import_not_in_review` | A review or commit action was sent while the import is in another stage. |
| 409 | `unresolved_items` | The commit includes items that have no decision. The IDs are listed. |
| 409 | `import_already_committed` | The import was already committed. This applies even with a new idempotency key. |
| 409 | `candidate_already_linked` | Two items try to link the same target. |
| 413 | `file_too_large` | The upload is larger than `PORTLED_MAX_UPLOAD_BYTES`. |
| 422 | `validation_error` | Wraps field-level reasons: `missing`, `extra_forbidden`, `invalid_decimal`, `scale_exceeded`, `invalid_date`, `invalid_timestamp`, `invalid_cursor`, `unknown_currency`, `unknown_country`, `invalid_isin`, `closed_before_opened`, `institution_change_forbidden`, `not_a_term_deposit`, `received_before_sent`, `settled_before_traded`, `not_positive`, `duplicate_lot`, `lots_exceed_quantity`, `not_before_opening`, `owner_override_forbidden`, `account_closed`, `empty_file`, `invalid_variant`, `ambiguous_asset`, `account_not_opened`, `legs_before_opening`, `same_account`, `fiat_asset`. |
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
| `GET /accounts` | B | Filters: `institution_id`, `kind`, `status` (`open` \| `closed`), `maturity_from`, `maturity_to`. `status` compares each account's status today. The maturity range compares the `maturity_on` of the [deposit terms](#deposit-terms) in effect today, and both bounds count. An account without such terms, or whose terms state no maturity, matches no range. |
| `POST /accounts` | B | Body `{kind, label, tracking_mode, institution_id?, currencies?, custody_country?, opened_on?, allow_negative?}`. `institution_id` can be omitted only for a wallet, or for a pension account whose provider is unknown. Any other kind without one gets `422` with `missing`. Each currency gets the owner's [fiat asset](#assets), if the owner has none yet. |
| `GET /accounts/{id}` | B | Optional `as_of`, by default today. Returns the details, and the status and the [deposit terms](#deposit-terms) in effect on that date. |
| `PATCH /accounts/{id}` | B | Accepts `label`, `opened_on`, `closed_on`, `institution_id` (to record a pension provider once it is known), and, for a term deposit only, `terms`: a version of the [deposit terms](#deposit-terms) with its `effective_on`. Returns the account as it is today. |
| `GET /assets` | B | Filters: `class` (`fiat` \| `security` \| `crypto`), `q` (part of the name, in any case), `identifier` (an identifier's value of any scheme, each compared in its scheme's canonical form, or a fiat asset's currency code). |
| `POST /assets` | B | Body `{class, name, identifiers?}`, where `class` is `security` or `crypto`. Returns `201 {id, …}`. If another asset has one of the identifiers, the response is `409 asset_identifier_exists` with that asset's ID. |
| `GET /assets/{id}` | B | |
| `PATCH /assets/{id}` | B | Accepts `name`, and `identifiers`, which replaces all of the asset's identifiers. The ID and the class stay the same. An identifier of another asset gets `409 asset_identifier_exists`, and nothing changes. |
| `GET /settings` | B | `{display_currency, goal_currency, spending_currency, spending_country, allow_cloud_processing}`. A new owner has `USD`, `USD`, `null`, `null` and `false`. |
| `PATCH /settings` | B | Each field can be changed on its own, and the others keep their values. An unknown currency returns `422 unknown_currency`, and an unknown `spending_country` `422 unknown_country`, each named by its field. `allow_cloud_processing` is `true` or `false`; anything else gets `422 bool_type`. Returns the settings as they are now. |

- **Lists.** `GET /institutions`, `GET /accounts` and `GET /assets` return a JSON array, oldest first, of the records that match every filter sent. They aren't paginated: a catalog is small. An unknown query parameter gets `422 extra_forbidden`.
- **Records.** An institution is `{id, name, type, country}`. An account is `{id, institution_id, kind, label, tracking_mode, currencies, custody_country, opened_on, closed_on, allow_negative, status, terms}`, where `status` and `terms` are those of the day the account is shown for: the `as_of` of `GET /accounts/{id}`, and today for every other response. `status` is `open` before the account's `closed_on`, and `closed` from that day on, so an account closed on a later day is still open today. `terms` is the version of its [deposit terms](#deposit-terms) in effect on that day, or `null`. `currencies` are in alphabetical order, and a currency sent twice is held once. `allow_negative` is `false` unless it is sent as `true`: then the account's available fiat may go below zero ([accounting.md](accounting.md#invariants)). An asset is `{id, class, name, fiat_code, identifiers}`.
- **Codes.** `country`, `custody_country` and each currency are upper-case ISO codes, in a body and in the `country` filter. A code of the right form that the reference list doesn't hold gets `422 unknown_country` or `unknown_currency`. An unknown currency is named by its place in the list, such as `currencies.1`.
- **Changes.** A `PATCH` sets only the fields it sends. `null` is refused (`422`): no field can be cleared, and a closed account isn't reopened. Renaming an account keeps its ID.
  - `closed_on` before the account's `opened_on` gets `422 closed_before_opened`.
  - `opened_on` corrects the day the account opened. A day after its `closed_on` gets `422 closed_before_opened`, and a day after the account's earliest current leg gets `422 legs_before_opening`, both at `opened_on`. An earlier day is always accepted, so older history can then be posted ([accounting.md](accounting.md#opening-day)).
  - `institution_id` records a pension account's provider when the account has none. Any other change of institution gets `422 institution_change_forbidden`. Sending the institution the account already has changes nothing.
- **Other owners.** Another owner's institution, account or asset gets `404`, as a missing one does. So does a command that refers to one, such as an account at Alice's institution created by Boris: the composite foreign key refuses it ([data-model.md](data-model.md#conventions)).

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
- **Fiat assets.** Each owner has one fiat asset per currency, with the currency's ISO 4217 code in `fiat_code` and its ISO name. `ensure_fiat_assets` (`catalog/repository.py`) creates it the first time the owner uses the currency, which is when an account first lists it, together with the account's other currencies. Requests that need the same one at once get the same asset. A fiat asset is never registered with `POST /assets`.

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
| `GET /lots` | B | Requires `as_of` and `asset_id`. Optional `account_id`. Paginated. Returns open lot portions, the attributable cost, the currency, and the original purchase, and the units no lot accounts for, with a reason. |
| `GET /portfolio/summary` | B | Requires `as_of`. Optional `currency` and `group_by` (`account_kind` \| `institution` \| `country` \| `currency`). |
| `GET /quotes` | B | Filters: `asset_id`, `quote_currency`, `from_date`, `to_date`. |
| `POST /quotes` | B | Body `{asset_id, quote_currency, quoted_on, price, source}`. |

- **Operations.** An operation is `{id, type, status, revision, occurred_on, movements}`.
  - `status` is `active` or `voided`. `occurred_on` is the date of its earliest leg.
  - Each leg is `{leg_no, holder, asset_id, bucket, quantity, effective_on, role, components, lots, lot_status}`, in leg order ([leg roles](accounting.md#leg-roles)). A reply an `Idempotency-Key` replays from before lots existed has neither `lots` nor `lot_status`, so OpenAPI marks both optional.
  - A holder is `{"kind": "account", "account_id"}`, or `{"kind": "transit", "operation_id"}` for units in transit, where `operation_id` is the transfer's own.
  - `components` lists the parts an `interest` or `dividend` leg nets, each `{kind, asset_id, amount, account_id}`. Every other leg has none.
  - `lots` lists the lot portions a leg carries, each `{lot_id, quantity, basis}`, signed like the leg. `basis` is `explicit` for a lot the command named, and for a buy's new lot, or `single_candidate` ([accounting.md](accounting.md#lots-and-cost-lineage)).
  - `lot_status` is `unresolved` on a leg that carries non-fiat units no lot was named for: a leg taking them out of an account, and a transfer's legs carrying them on. Otherwise it is `null`.
  - `POST /operations` returns the operation as `GET /operations/{id}` reads it, quantities at their stored precision included.
- **Type.** An unknown `type` gets `422 invalid_variant` at `type`. A body without one gets `422 missing` there.
- **Cash in a currency.** `cash_in` and `cash_out` take `asset_id`, or `currency` for the owner's fiat asset of that currency. A currency the owner hasn't used yet gets its fiat asset ([assets](#assets)).
  - Neither gets `422 missing` at `asset_id`, and both get `422 ambiguous_asset` at `asset_id`.
  - A code the ISO 4217 list doesn't hold gets `422 unknown_currency` at `currency`.
- **Trades.** A `buy` takes its `trade_currency`, and a `sell` its `currency`, as an ISO 4217 code. The cash leg is in the owner's fiat asset of that currency, which a currency the owner hasn't used yet gets ([assets](#assets)). A code the list doesn't hold gets `422 unknown_currency` at that field. A `buy` or `sell` of a fiat asset gets `422 fiat_asset` at `asset_id`: cash is in no lot, and an exchange of currencies is an `fx`. A `transfer` to the account it is sent from gets `422 same_account` at `to_account_id`.
- **References.** A command that names another owner's account, asset or lot, anywhere in its body, gets `404`, as a missing one does. So does a lot of another asset than the one moved. The composite foreign key refuses it, and nothing is posted.
- **Balances.** A command that would leave a balance below zero at the end of a day gets `409 insufficient_quantity`, and nothing is posted ([accounting.md](accounting.md#invariants)).
- **Lots.** A command whose lot allocations would leave a lot's portion at an account below zero at the end of a day gets `409 lot_not_available`, and nothing is posted. So does `lots[]` that names more of a lot than the source could still hold, or a lot it doesn't hold. A command that would break a later operation's allocations, or leave its single candidate no longer the only lot it could be, gets `409 lot_allocation_conflict`.
- **Opening day.** A leg at an account whose `opened_on` is known is dated on or after it. A command with an earlier leg gets `422 account_not_opened` at the field that dates the leg, such as `booked_on`, `received_on`, `credit.booked_on` or `fees.0.booked_on`, and nothing is posted ([accounting.md](accounting.md#opening-day)).
- **The list.** `GET /operations` is [paginated](#pagination) in `(occurred_on, id)` order.
  - `account_id`, `asset_id` and `lot_id` match an operation that has one current leg meeting every one of them sent. `lot_id` matches through the leg's lot allocations.
  - So an account finds the transfers it sent and those it received, each with all its legs, fees included. With `asset_id` as well, it finds only those with a leg of that asset at that account.
  - `from_date` and `to_date` bound `occurred_on`, and both count.
  - A filter that names another owner's record matches nothing. A filter isn't a reference, so the answer is an empty list, not `404`.
- **Restrictions.** `restrict` and `release` take `{account_id, asset_id, quantity, on, evidence}` ([accounting.md](accounting.md#operation-variants)). `evidence` is required text: what blocks or releases the units, such as the statement that reports it. A `restrict` of more than is available, or a `release` of more than is blocked, gets `409 insufficient_quantity` with that `bucket` in its `shortfall`. Blocked units can't be moved out either: a debit that needs them gets the same answer for `available`. Two holdings are exempt, as [accounting.md](accounting.md#invariants) sets out: an `allow_negative` account's available fiat may go below zero, though its blocked fiat may not, and a snapshot-mode account's legs are never checked.
- **Positions.** `GET /positions` returns `{as_of, positions}`: one entry per account and asset with a leg by the end of `as_of`, and one per transfer and asset with units in transit then ([example](#positions)).
  - Only accounts in ledger mode are listed. A snapshot-mode balance comes from its observations, never from its legs ([accounting.md](accounting.md#snapshot-mode)), and `POST /balance-snapshots` records them from step 2.8 on.
  - An entry is `{holder, asset_id, quantity, availability, history_status}`. An account with nothing left is still listed, with a quantity of zero.
  - `availability` is `{available, blocked, contractually_restricted, pension_restricted, in_transit}`. The parts add up to `quantity`. Only `available`, `blocked` and `in_transit` are stored. The contractual and pension parts are derived from the account's kind and the [deposit terms](#deposit-terms) in effect on `as_of` ([accounting.md](accounting.md#availability)).
  - A transit holder is `{"kind": "transit", "operation_id", "from_account_id", "to_account_id", "sent_on"}`, where `operation_id` is the transfer's. It is listed from `sent_on` until the units are received, and while a transfer with no `received_on` stays pending. Its whole quantity is `in_transit`, and its `history_status` is `anchored`: it starts from nothing when the transfer sends the units.
  - Legs at accounts and in transit are read in one statement, so they see the same committed postings. A transfer committed between two reads would count its units twice: still at its sender, and already in transit.
  - The order is by holder, then by asset. A transit holder's place is its transfer's ID. `account_id` leaves transit holders out, as in `GET /lots`, and `asset_id` keeps those of the asset.
  - `quantity` and `availability` are `null`, with `history_status: "before_first_anchor"`, before the account's history starts ([accounting.md](accounting.md#ledger-mode)).
- **Lot holdings.** `GET /lots` returns a [page](#pagination) of the asset's units at each holder at the end of `as_of`. Cash is in no lot, so a fiat asset has none. At a snapshot-mode account, whose balance never comes from its legs, no units with no lot are listed: only its lots' portions and the units that moved in or out of it unresolved. An asset the owner doesn't have has none either: a filter isn't a reference.
  - An entry is `{holder, lot, quantity, attributable_cost, reason}`. `holder` has a leg's shape: units in transit are at their transfer's transit holder. `account_id` leaves transit holders out.
  - A lot's portion has `lot: {id, origin_operation_id, acquired_on, original_quantity, cost_amount, cost_currency, fee_amount, cost_status}`, where `origin_operation_id` is the buy. `attributable_cost` is in `cost_currency`, written out in full (`TotalStr`), and `null` when the cost is unknown. `reason` is `null`.
  - Totals and lots' portions are read in one statement, so they see the same committed postings.
  - Units no lot accounts for have `lot: null` and `attributable_cost: null`, one entry per `reason`: `unresolved_attribution` or `no_lot` ([accounting.md](accounting.md#lots-and-cost-lineage)). A holder's entries add up to its holding, so this entry is below zero where units left without their lots named.
  - The order is by holder, then by lot. Units outside every lot follow the holder's lots. A transit holder's place is its transfer's ID. A quantity of zero is left out.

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
      "history_status": "anchored"
    },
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

At the end of 2024-06-12, T2's 4 shares are in transit:

```json
{
  "holder": {"kind": "transit", "operation_id": "…-t2", "from_account_id": "…-broker-c", "to_account_id": "…-broker-d", "sent_on": "2024-06-11"},
  "asset_id": "…-share",
  "quantity": "4",
  "availability": {"available": "0", "blocked": "0", "contractually_restricted": "0", "pension_restricted": "0", "in_transit": "4"},
  "history_status": "anchored"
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
- **Errors.** Each route lists the error statuses it answers with, through `error_responses(...)` in `api/openapi.py`. A `409` is described by the reasons that route can give, through `conflict_responses(...)`.
- **Replays.** The `201` of `POST /operations` declares the `Idempotent-Replayed` header. Every `/api/v1` route lists `422`, because the owner guard can refuse its query string (`api_v1_router` in `api/app.py`). FastAPI adds a `422` to any route that takes parameters, with a schema of its own. `publish_validation_errors_as_envelopes` points those at `ErrorEnvelope` too, and removes FastAPI's `HTTPValidationError` and `ValidationError` schemas.
- Operation variants are published as a `oneOf` with `discriminator.propertyName = "type"`.
- Every error response references the shared `ErrorEnvelope` schema.
- `tests/integration/api/test_openapi.py` checks that every route declares its security, its request and response types, and its error responses. So far it checks the security schemes, and each `/api/v1` route's security and error statuses.
