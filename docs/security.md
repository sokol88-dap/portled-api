# Security

This document describes how the service implements [Owner accounts and access](../portfolio-ledger-spec-en.md#owner-accounts-and-access) and the owner isolation required throughout the spec. The database side of isolation is covered in [data-model.md](data-model.md#row-level-security). The decision behind the design is [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md).

## Threat model

| Asset | Threat | Main controls |
|---|---|---|
| One owner's financial data | Another signed-in owner reads or changes it | Owner context taken only from the local user of a validated token; RLS with `FORCE`; composite FKs; `404` for foreign IDs; `422` for an `owner_id` override; no role opens another owner's data |
| Credentials (passwords, MFA, sessions, refresh tokens) | Theft, guessing, phishing, leaking into logs | Kept only by Keycloak: hashing, password policy, brute-force protection, MFA, refresh-token rotation. Portled stores none and never sees a password. |
| Access tokens | Forgery, replay for another API, an ID token used as an access token, leaking into logs | Asymmetric signatures checked against the provider's keys; exact issuer; `portled-api` audience; `typ` `at+jwt`; five-minute lifetime; log redaction; tokens never in URLs |
| The provider's signing keys | A forged discovery document or JWKS, a flood of unknown key IDs | Discovery and JWKS only from configured URLs; the document must name the configured issuer; at most one refresh per 30 seconds; bounded staleness |
| Original statements | Downloaded by someone else; reached through a path trick | Storage namespaced by owner; RLS checked before any bytes are served; file IDs instead of client-supplied paths |
| The extraction model | Prompt injection in document text, or leaking data to the provider | Read-only tools that cannot leave the job; the application owns every write; Python validation; cloud processing only if the owner opts in |
| Database roles | Compromise of a runtime role | No superuser, no `BYPASSRLS`, no table ownership; narrow definer functions; separate migration role; Keycloak's role reaches only its own database |

## Identity and access

```mermaid
flowchart TD
    A["Request"] --> B{"Authorization header?"}
    B -- "no" --> X401a["401 not_authenticated<br/>WWW-Authenticate: Bearer"]
    B -- "yes" --> C{"Bearer access token,<br/>valid for this API?"}
    C -- "keys can't be trusted" --> X503["503 identity_provider_unavailable<br/>Retry-After"]
    C -- "no" --> X401b["401 invalid_token"]
    C -- "yes" --> P{"Issued to a client that<br/>acts for a person?"}
    P -- "no" --> X403a["403 access_denied<br/>(no user is provisioned)"]
    P -- "yes" --> D{"roles has portled-user?"}
    D -- "no" --> X403a
    D -- "yes" --> E["Find the local user of (iss, sub),<br/>or provision it"]
    E --> F{"User active?"}
    F -- "no" --> X403b["403 account_disabled"]
    F -- "yes" --> OK["CurrentUser(owner_id, identity)"]
```

The responsibilities are split:

| Keycloak decides | Portled decides |
|---|---|
| Who a person is: passwords, MFA, recovery, email verification, brute-force protection | Which local user an identity is, and whether that user is active |
| Sessions, access and refresh tokens, rotation and revocation | The owner context of every transaction, and so every row a request reaches |
| Whether an identity may use Portled at all: the realm role `portled-user` | Which clients act for a person, `PORTLED_OIDC__USER_CLIENTS`, and so which tokens can reach a user at all |
| Service accounts and client credentials | Ownership of portfolios, accounts, assets, operations, files and settings, and anything about data, including shared access if it ever comes |

- `auth/dependencies.py::current_user_dependency` is the one way an endpoint learns its caller. It returns a `CurrentUser`: the local `owner_id` and the `AuthenticatedIdentity` (issuer, subject and roles). Nothing outside `src/auth` sees a token or a claim.
- Only `Authorization: Bearer <token>` can succeed. The scheme is matched without regard to case. An empty header, another scheme such as `Basic`, or a missing token gets `401 invalid_token`.
- A `401` names the scheme that could succeed (RFC 6750): `WWW-Authenticate: Bearer` without a header, and `Bearer error="invalid_token"` for a token that fails. A `403 access_denied` carries `Bearer error="insufficient_scope"`.
- A `401` never says why the token failed. The reason, such as `expired` or `wrong_audience`, goes to the log as `auth.token_rejected`. A `403 access_denied` logs `auth.access_denied`, with `not_a_user_client` or `missing_role`, and a `403 account_disabled` logs it with `account_disabled` ([troubleshooting](operations.md#troubleshooting-sign-in)).
- The API has no cookies and accepts no credentials from a cookie, so it needs no CSRF protection. A browser never attaches a Bearer token by itself.

## Access tokens

`auth/access_tokens.py::AccessTokenValidator` checks every token locally, with PyJWT and the provider's public keys. It never calls the provider for a token.

| Check | Rule | Rejection reason in the log |
|---|---|---|
| Format | Three base64url parts with a JSON header | `malformed` |
| Token type | Header `typ` is `at+jwt` or `application/at+jwt` (RFC 9068 §4). An ID token is `JWT` and fails here. | `not_an_access_token` |
| Algorithm | Header `alg` is in `PORTLED_OIDC__ALGORITHMS` (default `RS256`). Only asymmetric algorithms can be configured, so `none` and `HS256` never pass. | `algorithm_not_allowed` |
| Key | Header `kid` names a trusted signing key ([Signing keys](#signing-keys)). The key's own algorithm must equal the header's. | `no_key_id`, `unknown_key` |
| Signature | Verified with that key | `bad_signature` |
| Issuer | `iss` equals `PORTLED_OIDC__ISSUER` exactly | `wrong_issuer` |
| Audience | `aud` is or contains `PORTLED_OIDC__AUDIENCE` (default `portled-api`) | `wrong_audience` |
| Times | `exp` in the future, and `nbf` and `iat` not in the future, each within 30 seconds of clock skew | `expired`, `not_yet_valid` |
| Required claims | `iss`, `sub`, `aud`, `exp` and `iat` (RFC 9068 §2.2) | `missing_claim` |
| Subject | A string of 1 to 255 printable characters | `invalid_subject` |
| Roles | `roles`, if present, is a list of strings (RFC 9068 §7.2.1.1) | `invalid_roles` |
| Client | `client_id` (RFC 9068 §2.2), or else `azp`, if present, is a string. It names the client the token was issued to. | `invalid_client_id` |

- The header is read before it is verified, but only to choose a trusted key and an allowed algorithm. The issuer, the key URLs and the algorithms always come from configuration, never from the token.
- An ID token fails twice: its `typ` is `JWT`, and its audience is the client, not `portled-api`.
- Refresh tokens never reach the API. Keycloak signs them with a symmetric key, so they would fail on the algorithm too.

## Signing keys

`auth/signing_keys.py::SigningKeys` fetches and caches the provider's public keys.

- **Discovery.** It reads the discovery document at `PORTLED_OIDC__DISCOVERY_URL`, by default `<issuer>/.well-known/openid-configuration`. The document's `issuer` must equal `PORTLED_OIDC__ISSUER`, or nothing in it is used. Inside Compose the API reads it at `http://keycloak:8080`, while tokens name the public issuer ([operations.md](operations.md#identity-provider)).
- **JWKS.** It then reads the document's `jwks_uri`. An `https` discovery document may point only at `https` keys. A `jwks_uri` no request can use, such as one with a port that isn't valid or a space in its host, counts as the provider being unavailable. Only keys the provider lets verify signatures are kept: `use` absent or `sig`, `key_ops` absent or listing `verify` (RFC 7517 §4.2–4.3), a `kid`, and an allowed algorithm. So Keycloak's encryption key is left out. A key that names an algorithm that isn't allowed is left out before it is parsed, and a key that can't be parsed is left out on its own: neither costs the keys beside it.
- **Cache.** The keys are used for `PORTLED_OIDC__JWKS_CACHE_SECONDS` (default 300) and then fetched again. A request whose keys are fresh never waits for the provider and takes no lock.
- **Rotation.** A token whose `kid` the cache lacks makes the keys be fetched at once, so a new key is found on its first use. Fetches happen at most once every 30 seconds (`MIN_REFRESH_INTERVAL`), however many tokens with unknown keys arrive, so invalid tokens can't flood the provider. A key the provider has retired stops working at the next fetch, even when the provider then lists no usable key at all: a JWKS it published is its answer, not an outage (`oidc.no_signing_keys`).
- **Outages.** A failed fetch keeps the keys already cached. They stay in use for up to one hour (`MAX_STALENESS`) past their cache lifetime; after that every request gets `503`. A token with a key the cache lacks gets `503`, not `401`, while the provider can't be asked, because the key may exist unseen. The API recovers by itself: the next attempt after 30 seconds fetches again.
- **Requests.** Each request to the provider takes at most `PORTLED_OIDC__HTTP_TIMEOUT_SECONDS` (default 5) in all, from looking the host up to the last byte. A socket's timeout bounds only each step, and nothing bounds the host lookup, so requests run on one shared worker thread: the caller stops waiting at the deadline and shuts the connection down, however slowly the provider sends. A lookup can't be interrupted, so a request given up on may run until it returns; with one worker it never adds a thread, and a request still queued behind it at its own deadline is cancelled before it starts. A request follows no redirects, verifies the provider's certificate over HTTPS, and accepts only a `200` whose `Content-Length` bytes all arrived, at most 1 MiB. A body cut short counts as an outage, even if what arrived parses as JSON. So does a body without a `Content-Length`: Python's HTTP client takes a chunked body cut inside a chunk's size line or its trailer for a whole one, so chunked and unframed bodies are refused. Keycloak sends a `Content-Length`. The `current_user` dependency validates the token with `run_in_threadpool`, so a slow provider never blocks the event loop. One request fetches while the others wait for it.

## Local users

Keycloak is the source of truth for identities. Portled is the source of truth for its own users and their data.

- A user has an internal `id`, which is the `owner_id` of every private row, and an identity `(identity_issuer, identity_subject)`, unique across all owners ([data-model.md](data-model.md#users)). Keycloak's user ID is the subject. It never becomes a primary key in Portled.
- **Provisioning.** `auth/service.py::user_for` looks the identity up with `auth_find_identity`. On the identity's first request it creates the user, with the default owner settings (`USD` display and goal currency), in one transaction in the new user's own owner context. Two first requests at once race on the unique index, which sees every row; the loser uses the winner's user. So provisioning is idempotent and makes one user per identity.
- Only a token issued to a client that acts for a person is ever provisioned or reaches a user. Those clients are `PORTLED_OIDC__USER_CLIENTS`, by default `portled-swagger` and `portled-cli`, compared with the token's `client_id`, or `azp` without one. A service signs in with client credentials of its own client, so its tokens get `403 access_denied` and no user, **whatever roles its service account holds**. A machine-to-machine identity never becomes an ordinary owner by accident, for example when an administrator adds `portled-user` to the realm's default roles.
- Within those clients, only an identity with the `portled-user` role is provisioned. A person without the role gets `403` and no user.
- An email address or a user name never identifies a user, and never links two identities. Linking an identity to an existing user is an administrator's decision ([operations.md](operations.md#linking-an-identity)).
- The users table holds no password, hash, reset or verification token, refresh token, session or MFA secret.

### Account lifecycle

| Event | Where | Effect |
|---|---|---|
| Invited | Keycloak: create the person, grant `portled-user` | Nothing in Portled yet |
| First request | Portled | The local user and its settings are created |
| Role removed | Keycloak | New tokens lack the role: `403 access_denied`. The data stays. |
| Disabled | Keycloak | No new tokens and no refresh. Tokens already issued work until they expire, five minutes at most. |
| Disabled | Portled: `portfolio-ledger users disable <subject>` | The next request gets `403 account_disabled`, even with an unexpired token. |
| Deleted | Keycloak | The local user and its financial data stay. A person made again gets a new subject, and an administrator links it to the old user. |
| Linked | Portled: `portfolio-ledger users link <user-id> <subject>` | The identity signs in as that user and reaches its data. |

Financial data is never deleted with an identity. Removing an owner's data is a separate, deliberate operation that the first release doesn't offer.

## Revocation

Access tokens are validated locally, so **a token stays valid until it expires**. The realm keeps access tokens to five minutes (`accessTokenLifespan`), which bounds the delay.

- To stop a person at once, disable their local user with `portfolio-ledger users disable`. It takes effect at the next request.
- Disabling or deleting the person in Keycloak, or ending their sessions, stops new tokens and refreshes at once. The tokens already issued run out within five minutes.
- Refresh tokens rotate on every use, and a reused one is refused (`revokeRefreshToken`, `refreshTokenMaxReuse: 0`). Keycloak then ends the session.
- Operations that may later need immediate revocation, or proof of a recent sign-in, can call Keycloak's token introspection endpoint, or check the `auth_time` and `acr` claims for a step-up. No such operation exists yet; adding one is a new decision.

## Browser clients

The API serves no browser application. Its only pages are `/docs` and `/docs/oauth2-redirect`.

- The API documentation is a public client, `portled-swagger`, that signs in with the authorization code flow and PKCE. The provider sends the browser back to `<PORTLED_PUBLIC_URL>/docs/oauth2-redirect`, path prefix included, which is the address the realm registers. It asks for the code in the URL's fragment (`response_mode=fragment`): a browser never sends a fragment to a server, so the code reaches no access log and no proxy. Its access token lives in the page's memory and goes in the `Authorization` header.
- A future web client should use a backend-for-frontend (BFF): a server that completes the code flow as a confidential client, keeps the tokens on the server, and gives the browser an `HttpOnly`, `Secure`, `SameSite` session cookie with CSRF protection. The browser never holds a token. That is the current recommendation of [OAuth 2.0 for Browser-Based Applications](https://datatracker.ietf.org/doc/draft-ietf-oauth-browser-based-apps/).
- CORS stays off: the API grants no origin, and a BFF calls it from the server.

## Local HTTP mode

Plain HTTP is allowed only when `PORTLED_PUBLIC_URL` is an `http://` loopback URL (`localhost`, `127.0.0.1` or `[::1]`). In that mode:
- Responses carry no `Strict-Transport-Security`.
- Requests whose whole `Host` header is not a loopback name, with an optional numeric port, get `400 invalid_host`. Userinfo, a path or a port that isn't a number is refused too.
- Compose publishes the API and Keycloak only on `127.0.0.1`.

The same rule applies to `PORTLED_OIDC__ISSUER`: it must be `https://`, or `http://` on loopback, because browsers use it and every token names it. If either URL is not loopback and not `https`, startup fails. In production both are `https://` ([operations.md](operations.md#keycloak-in-production)).

## Owner override

The owner is always taken from the local user of the validated token. A client that tries to supply one is rejected:
- **Body, JSON or form.** A route declares its body as a model that derives from `RequestModel`, a form too (`Annotated[Upload, Form()]`). `RequestModel` sets `extra="forbid"`, so an `owner_id` key is refused at any depth of the model, and so is a form field or file named `owner_id`. The error envelope reports it with the reason `owner_override_forbidden` instead of the generic `extra_forbidden`, next to the other invalid fields (`field_reason` in `api/errors.py`). In a JSON body, the search below lists it instead, by its place in the body: inside a discriminated union, Pydantic's location also names the variant, which is no key of the body. A model validator would stop at the `owner_id` and hide them.
- **Anywhere else in the body.** Pydantic names an `owner_id` only where a model refuses it as an unknown field. It refuses an unknown field as a whole, and a value of the wrong type, such as an object where a list belongs, without looking inside. So whenever a request fails validation, the envelope searches the whole decoded JSON body for `owner_id` keys, including one inside another's value, and lists every one after the other invalid fields, with its full path, such as `metadata.tags.0.owner_id` (`owner_id_locations` in `api/errors.py`). It lists them by location, not dotted path, because a key may itself contain a dot. It walks the body without recursion, because JSON can nest deeper than Python's recursion limit. A body whose request models are all `RequestModel`s can't contain an `owner_id` and still pass validation.
- **Query string.** `reject_owner_override` in `api/owner_guard.py` checks the query parameters, which no model sees. It is a dependency of every `/api/v1` route (`api_v1_router` in `api/app.py`). It declares `owner_id` as a query parameter that OpenAPI doesn't show and that always fails validation, so FastAPI lists the refusal together with the body's invalid fields, and the envelope adds every `owner_id` in the body.
- **A body the route doesn't take** is never read, by the guard or anyone else, so nothing in it can name an owner. Reading it anyway would spool an upload to disk for nothing.
- Either way the response is `422`, with `fields: [{"path": "owner_id", "reason": "owner_override_forbidden"}]`. A nested key has its full path, such as `lots.0.owner_id`.
- **Order.** Each `/api/v1` route authenticates its caller before the guard runs and before the query string and the body are validated, so a request without a token gets `401` even when it names an owner. FastAPI reads and decodes a body before any dependency, though: a body that isn't valid JSON gets `422 json_invalid`, and a malformed form `400`, even without a token.
- A request model has no field that takes arbitrary JSON. A body that passes validation isn't searched, so such a field would need a check of its own.
- `tests/integration/api/test_owner_override.py` covers each case.

## Status-code semantics

| Status | When |
|---|---|
| `401` | The access token is missing or invalid: expired, forged, for another audience or issuer, or an ID token. |
| `403` | The token is valid, but the identity lacks the `portled-user` role (`access_denied`), or its local user is disabled (`account_disabled`). |
| `404` | The resource is missing **or belongs to another owner**. This includes a reference inside an otherwise valid command, such as Alice's account used in Boris's transfer. The two cases cannot be told apart. |
| `422` | A field or value is invalid, including an `owner_id` override. |
| `503` | No trusted signing key can decide the token (`identity_provider_unavailable`), with `Retry-After`. |

Error bodies contain only details about objects the current owner can see.

## Logging and secrets

- Logs are JSON, one line per event. They contain the request ID, the route template (never the raw query string), the status, the duration, `owner_id` once authenticated, and reason codes.
- A redaction filter (`redact` in `logging.py`) writes `[redacted]` in place of:
  - the `Authorization`, `Cookie`, `Set-Cookie` and `X-CSRF-Token` headers
  - fields named `password`, `token`, `access_token`, `refresh_token`, `id_token`, `secret`, `client_secret`, `_csrf` or `api_key`
  - any value wrapped in `DocumentContent`, also when it is formatted into the message
- Names match whole and without regard to case, at any depth of nested dicts and lists, including fields passed through `extra=`. They are not matched as substrings, because that would also hide `usage.input_tokens`. `tests/unit/test_logging_redaction.py` checks each one ([development-plan.md](development-plan.md#02-configuration-and-redacting-logs)).
- A rejected token is logged as `auth.token_rejected` with its reason only. The key cache logs `oidc.signing_keys_fetched` and `oidc.signing_keys_unavailable` with a reason. A new user is logged as `auth.user_provisioned` with its `owner_id`. None of them carries a token or a claim value.
- Tokens travel only in headers, never in URLs. The authorization code of `/docs` comes back in the URL's fragment, so the API's access log never sees it ([Browser clients](#browser-clients)).
- The CLI's tracebacks never show local variables (`pretty_exceptions_show_locals=False` in `cli/main.py`), so a crash can't print the database password. `tests/unit/test_cli.py` runs a failing command and checks that its output doesn't contain it.
- The worker logs import IDs, stages, timings, reason codes and token usage. It **never** logs document text or model outputs ([spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy)).
- Keycloak keeps its own login and admin events, for 30 days (`eventsExpiration`), without the request details of admin events.

## File privacy

- Originals are stored at `<PORTLED_FILES_DIR>/owners/<owner_id>/originals/<file_id>`. Paths are built only from server-generated UUIDs. The client's filename is stored as metadata and never becomes part of a path.
- `GET /imports/{id}/file` first loads the import under the owner's RLS context. A missing or foreign ID gets `404` before any file I/O. The response includes:
  - `Content-Type` from the format detected at intake
  - `Content-Disposition: attachment`
  - `X-Content-Type-Options: nosniff`
  - `Cache-Control: private, no-store`
- The worker reads originals only for jobs it has claimed, and only under the owner taken from the trusted job record.
- Volume permissions: the directory is owned by the container user (uid 10001) with mode `0700`.

## LLM data handling and prompt injection

- **Consent.** Document fragments are sent to an external model provider only when the owner has set `allow_cloud_processing = true`. Otherwise the job fails with `cloud_processing_disabled`. The owner can enable the setting and retry.
- **Minimum necessary content.** Each request carries only the chunk being processed and the fragments the model asks for through its tools. No other owners' data and no ledger records are sent. Catalog search results are limited to the owner's own institutions, accounts and assets.
- **Document text is data.** Instructions wrap the document content in clear delimiters and say that it is untrusted input. The model has **no write tools**. Its tools can read only fragments of the current job and the owner's catalog snapshot.
- **The application owns every write.** Model output is a `DocumentDraft`. Python validates every value against its cited source. The owner reviews the result, and only a commit by the owner posts to the ledger.
- **Credentials.** `ANTHROPIC_API_KEY`, or another provider's key, is passed in through the environment. It is never baked into the image and never logged.

## HTTP security headers

Every response, HTML or not, carries:
- `Content-Security-Policy: default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: no-referrer`

The two exceptions are the API documentation's pages (`api/documentation.py`), each with a policy of its own:
- `/docs` loads Swagger UI's script and style sheet from `https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/` and starts with an inline script. `script-src` names that CDN path and the SHA-256 hash of the inline script, computed from the page the API serves. `style-src` names the CDN path, and `img-src` adds `data:` and the favicon. `connect-src` adds the identity provider's origin, taken from `PORTLED_OIDC__ISSUER`, for its discovery document and token endpoint. Every other directive is the same.
- `/docs/oauth2-redirect` runs only its own inline script, by its hash, which hands the authorization code back to the Swagger UI window that opened the sign-in. Everything else is `'none'`.

FastAPI's `/redoc` is turned off: ReDoc would need a looser policy.

The `/docs` page names the schema `openapi.json`, relative to itself, so under a path prefix it loads the schema from beside it.

Paths match exactly. A path with an extra trailing slash gets `404`, never a redirect: behind a proxy that ends TLS, the redirect would name `http://`, and a client that follows it would send its access token unencrypted.

Over HTTPS, responses also carry `Strict-Transport-Security: max-age=31536000`. It leaves out `includeSubDomains`, which would bind every other site under the owner's domain to HTTPS too. CORS is disabled ([Browser clients](#browser-clients)).

`api/security_headers.py` adds the headers. `tests/integration/api/test_security_headers.py` checks them.

## Security test map

| Concern | Tests |
|---|---|
| Token validation: signature, algorithm, type, issuer, audience, times, claims | `tests/unit/test_access_tokens.py` |
| Signing keys: discovery, caching, rotation, unknown keys, outages | `tests/unit/test_signing_keys.py`, `tests/integration/auth/test_jwks_over_http.py` |
| One request to the provider: whole, framed bodies only, and one deadline for all of it | `tests/integration/auth/test_provider_requests.py` |
| 401, 403 and 503, provisioning only after the checks, and services never becoming users | `tests/integration/auth/test_current_user.py` |
| One user per identity, under concurrency; no linking by email | `tests/integration/auth/test_provisioning.py` |
| Access lifecycle | A13: `tests/acceptance/test_a13_access_lifecycle.py` |
| The real Keycloak: PKCE sign-in with the code in the fragment, ID tokens, other realms, roles, service accounts with and without `portled-user`, refresh rotation | `tests/smoke/test_oidc_end_to_end.py` |
| Cross-owner access through the API and the worker | A12: `tests/acceptance/test_a12_api_worker_isolation.py` |
| Closed accounts and access to original files | A11: `tests/acceptance/test_a11_closed_account_access.py` |
| RLS, composite FKs, pooled connections, worker role, the Keycloak database | A14: `tests/acceptance/test_a14_postgres_isolation.py`, plus `tests/integration/db/*` |
| Log redaction | `tests/unit/test_logging_redaction.py` |
| Owner override in a body, the query string or a form | `tests/integration/api/test_owner_override.py` |
