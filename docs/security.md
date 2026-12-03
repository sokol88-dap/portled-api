# Security

This document describes how the service implements [Owner accounts and access](../portfolio-ledger-spec-en.md#owner-accounts-and-access) and the owner isolation required throughout the spec. The database side of isolation is covered in [data-model.md](data-model.md#row-level-security).

## Threat model

| Asset | Threat | Main controls |
|---|---|---|
| One owner's financial data | Another signed-in owner reads or changes it | Owner context taken only from credentials; RLS with `FORCE`; composite FKs; `404` for foreign IDs; `422` for an `owner_id` override |
| Credentials (passwords, sessions, tokens) | Theft, guessing, leaking into logs | Argon2id; only digests of secrets stored; rate limiting; `HttpOnly`/`Secure` cookies; log redaction; secrets never in URLs |
| Browser session | CSRF, session fixation | CSRF token on the login form and on every cookie-authenticated write; a fresh session ID at every sign-in; `SameSite=Lax` |
| Original statements | Downloaded by someone else; reached through a path trick | Storage namespaced by owner; RLS checked before any bytes are served; file IDs instead of client-supplied paths |
| The extraction model | Prompt injection in document text, or leaking data to the provider | Read-only tools that cannot leave the job; the application owns every write; Python validation; cloud processing only if the owner opts in |
| Database roles | Compromise of a runtime role | No superuser, no `BYPASSRLS`, no table ownership; narrow definer functions; separate migration role |

## Passwords

- Users are provisioned only through the CLI. `portfolio-ledger users create <login>` prompts twice for the password, with hidden input (`getpass`). When stdin is not a terminal, it reads the first line of stdin instead. The password never goes in argv ([operations.md](operations.md#managing-users)).
- The login is normalised with NFKC, case folding and trimming, and must match `[a-z0-9._-]{3,64}`. `login_normalized` is unique.
- Passwords are hashed with **Argon2id** through `argon2-cffi` `PasswordHasher()` using the library's maintained defaults. Each hash has its own salt. If `check_needs_rehash` reports an outdated hash after a successful login, the password is re-hashed.
- An unknown login is still checked against a fixed dummy hash, so the response time does not reveal whether the user exists. An unknown login and a wrong password both get the same `401 invalid_credentials` body.
- `users create` refuses a password longer than 1024 characters (`MAX_PASSWORD_LENGTH`). The sign-in form takes any password up to that length in full, even when every character is percent-encoded from four UTF-8 bytes.
- With the library's defaults, each check takes 64 MiB, so one API process runs at most 4 sign-ins at once (`MAX_CONCURRENT_SIGN_INS` in `auth/routes.py`). A sign-in waits for a slot in the event loop, not on a worker thread, so waiting sign-ins never take the threads that other requests need.
- References: [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html).

## Sessions and cookies

| Property | Value |
|---|---|
| Identifier | 32 bytes from `secrets.token_bytes`, base64url-encoded in the cookie. The database stores only its SHA-256. |
| Cookie name | `__Host-portled_session` over HTTPS. In local HTTP mode it is `portled_session`. |
| Flags | Over HTTPS: `HttpOnly; Secure; SameSite=Lax; Path=/`. `Max-Age` equals the absolute lifetime. |
| Lifetime | Absolute 8 h (`PORTLED_SESSION__TTL_SECONDS`) and idle 30 min (`PORTLED_SESSION__IDLE_SECONDS`). `last_seen_at` is written at most once every 5 minutes, or every half idle timeout when that is shorter, so activity always keeps a session alive. The write checks the stored value, so a slower request never moves it back. |
| Rotation | Every successful sign-in creates a **new** session and revokes any session the request already carried, which prevents session fixation. The new session is made first, so a sign-in that fails part-way leaves the carried session as it was. |
| Sign-out | `POST /auth/logout` sets `revoked_at` on the server and expires the cookie with `Max-Age=0`. The signed-in page sends its sign-out form with `static/login.js` and then reloads, because a browser shows nothing new after a plain form post that gets `204`. If the server refuses, such as with a `403` after the key changed, or can't be reached, the page says that signing out failed and the user is still signed in. Without JavaScript the form still ends the session. |
| Disabled user | `auth_resolve_session` checks `users.status`, so every session stops working immediately. |
| Time | Every session time comes from the API's `Clock`, which passes it to `auth_resolve_session` ([data-model.md](data-model.md#security-definer-functions)). Tests move time with `FixedClock` instead of sleeping. |

**Local HTTP mode.** Plain HTTP is allowed only when `PORTLED_PUBLIC_URL` is an `http://` loopback URL (`localhost`, `127.0.0.1` or `[::1]`). In that mode:
- Cookies drop `Secure` and the `__Host-` prefix.
- Requests whose whole `Host` header is not a loopback name, with an optional numeric port, get `400 invalid_host`. Userinfo, a path or a port that isn't a number is refused too.
- Compose publishes the port only on `127.0.0.1`.

The client IP cannot be checked behind Docker's NAT, so the guard relies on the `Host` header plus the bind address. If the public URL is not loopback and not `https`, startup fails.

References: [OWASP Session Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html).

## CSRF

The project uses stateless synchronizer tokens derived with HMAC ([ADR-0009](decisions/0009-hmac-csrf-tokens.md)):

| Context | Token | Where the client sends it |
|---|---|---|
| Login form, before a session exists | `HMAC-SHA256(PORTLED_SECRET_KEY, "login|" + presession)`. `presession` is a random value in the cookie `__Host-portled_presession` (`HttpOnly`, `SameSite=Strict`, 1 h). A browser keeps its pre-session while the cookie lasts, and each visit renews the hour, so sign-in forms open in several tabs all stay valid. | The `_csrf` hidden field |
| Signed-in session | `HMAC-SHA256(PORTLED_SECRET_KEY, "csrf|" + session_id)` | The `X-CSRF-Token` header or the `_csrf` form field |

- Every unsafe method (`POST`, `PATCH`, `PUT`, `DELETE`) authenticated **by cookie** must carry a valid token. Otherwise the response is `403 csrf_invalid`. On the login form, the CSRF check runs before the credential check.
- Requests authenticated by **Bearer** token need no CSRF token. A browser never attaches one automatically.
- The signed-in page puts the token in the sign-out form's `_csrf` field, and in a `<meta name="csrf-token">` tag, from which its script sends it in `X-CSRF-Token` with each token request. `GET /auth/me` also returns `csrf_token` to session callers ([api.md](api.md#spec-additions)).
- `GET /login`, `GET /auth/me` and `GET /auth/tokens` answer with `Cache-Control: no-store`. The page holds a token, and all three depend on who is signed in, so no shared cache may hand them to someone else.

References: [OWASP CSRF Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html).

## Personal API tokens

- Tokens can only be issued from a browser session: `POST /auth/tokens` is session-only and needs CSRF.
- Format: `plt_` + base64url of 32 random bytes, without padding (`secrets.token_urlsafe(32)`, which reads `secrets.token_bytes(32)`). The prefix makes leaked tokens easy for secret scanners to find.
- The database stores the SHA-256 digest of the whole token, the owner, the name, `created_at`, `expires_at`, `revoked_at` and `last_used_at`. The secret appears **once**, in the `201` response, which carries `Cache-Control: no-store`. Listings never include the secret or any part of it, and nothing logs it.
- The name is trimmed and must then have 1 to 100 characters, none of them NUL, which PostgreSQL `text` can't hold. Names need not be unique.
- `last_used_at` is written at most once every 5 minutes, as `last_seen_at` is for sessions, so most requests write nothing.
- **Expiry.**
  - If `expires_at` is omitted, the default is 90 days (`PORTLED_TOKEN__DEFAULT_TTL_DAYS`).
  - The maximum is 365 days (`PORTLED_TOKEN__MAX_TTL_DAYS`).
  - `expires_at` is RFC 3339 text, such as `2027-01-01T00:00:00Z`. Anything else, including a number or a string of digits that Pydantic would read as seconds since 1970, gets `422` with the field reason `invalid_timestamp`.
  - `expires_at` needs a time zone offset. Without one it gets `422` with the field reason `timezone_aware`.
  - An `expires_at` that is not after now, or that is beyond the maximum, returns `422 expires_at_out_of_range`. Exactly the maximum is allowed. The rule judges the timestamp with the client's offset, before it is moved to UTC, so a date at either end of the calendar gets this reason too.
  - Expiry is measured with the API's `Clock`, which passes the time to `auth_resolve_token` ([data-model.md](data-model.md#security-definer-functions)).
- After `DELETE /auth/tokens/{id}`, the very next request with that token gets `401`. Revoking someone else's token ID returns `404`. Revoking a token twice returns `204` and keeps the first `revoked_at`.
- Disabling a user cuts off all of their tokens at once: `auth_resolve_token` checks `users.status`.

## Identity resolution

```mermaid
flowchart TD
    A["Request"] --> B{"Authorization header present?"}
    B -- "yes" --> C{"Valid Bearer token?"}
    C -- "no" --> X401["401 invalid_token<br/>(even if a valid cookie is present)"]
    C -- "yes" --> D{"Endpoint is session-only?"}
    D -- "yes" --> X403["403 session_required"]
    D -- "no" --> OK["TokenIdentity(owner)"]
    B -- "no" --> E{"Valid session cookie?"}
    E -- "no" --> X401b["401 not_authenticated"]
    E -- "yes" --> F{"Unsafe method?"}
    F -- "yes" --> G{"Valid CSRF token?"}
    G -- "no" --> X403b["403 csrf_invalid"]
    G -- "yes" --> OK2["SessionIdentity(owner, session)"]
    F -- "no" --> OK2
```

These endpoints are session-only: `POST /auth/logout`, `GET /auth/tokens`, `POST /auth/tokens` and `DELETE /auth/tokens/{id}`. Every financial endpoint accepts either a session or a Bearer token.

- Any `Authorization` header counts as "present", even an empty one or one with another scheme such as `Basic`. Only `Bearer <token>` can be valid. The scheme is matched without regard to case.
- On a session-only endpoint the token is still checked: an invalid one gets `401 invalid_token`, and only a valid one gets `403 session_required`.
- Credentials are judged before the body is read. FastAPI decodes a body it is told about before any dependency runs, so an endpoint that takes JSON reads it through `api/json_body.py::json_body`, which runs after the identity dependency. A body that isn't JSON then gets `422` only from a caller who passed.
- A `401` names the scheme that could succeed (RFC 7235). An invalid Bearer token gets `WWW-Authenticate: Bearer error="invalid_token"`. On an endpoint that takes a Bearer token, a missing or ended session gets `WWW-Authenticate: Bearer`. A session-only endpoint's `401` has no challenge, because no HTTP scheme opens it.
- `auth/dependencies.py` holds both dependencies: `session_or_token`, which returns an `Identity`, and `session_only`, which returns a `SessionIdentity`.

## Rate limiting

Failed logins are counted in the `login_throttle` table, not in memory ([ADR-0008](decisions/0008-db-backed-login-throttle.md)). The counts are shared by every API worker process and survive a restart.

| Key | Limit | Window |
|---|---|---|
| Normalised login (stored as a digest) | 5 failures | 15 minutes (fixed window) |
| Client IP (stored as a digest) | 30 failures | 15 minutes |

- Each key is stored as an HMAC-SHA256 digest keyed with `PORTLED_SECRET_KEY`, over `throttle|<scope>|<value>`. A plain hash of an IPv4 address could be reversed by trying all 2³² addresses. The `throttle|` label keeps the digest apart from the sign-in form's token, which the page computes as `login|<pre-session>` from any pre-session a browser sends.
- A login that fails normalisation can't belong to a user, so only its address is counted.
- Windows are measured with the API's `Clock`. A window starts at a key's first attempt and ends 15 minutes later. The key's next attempt starts a new window, counted from zero.
- Every attempt is counted before the password is checked: first for its address, then for its login, in one statement per key and one transaction. The statement locks the key's row, so attempts sent at the same moment each get a count of their own, and only those within the limit check a password.
- A refused attempt is taken back from each count it reached, in the same transaction, so a refusal never brings a key nearer its limit. A blocked address can't use up anyone's login, and two sign-ins that overlap can't leave their address blocked.
- A successful sign-in resets its login and takes its attempt back from the address's window that counted it. If that window has ended meanwhile, the new window never counted the attempt, so nothing is taken back.
- With each attempt, up to 100 keys whose window has ended are deleted, oldest first. They would start a new window at their next attempt anyway.

- Once a limit is reached, the response is `429 rate_limited` with `Retry-After`, **even if the password is correct**. That way the response does not confirm whether a guess was right. `Retry-After` is the number of seconds left in the window, rounded up.
- A successful sign-in resets the counter for that login.
- The IP is taken from the socket. `X-Forwarded-For` is trusted only when `PORTLED_TRUSTED_PROXIES` lists the proxy, as comma-separated addresses or networks. The image runs uvicorn with `--no-proxy-headers`, because uvicorn otherwise trusts the header from any loopback peer.
- The `/api/v1/auth` routes read at most 16 KiB of request body, before anything parses it, and answer `413 content_too_large` for more. That fits the longest password `users create` accepts. A chunk that would pass the limit is refused before it is copied. Starlette would otherwise spool a multipart file part of any size to disk (`api/small_body.py`).

## Owner override

The owner is always taken from the credentials. A client that tries to supply one is rejected:
- Request models use `extra="forbid"`. On top of that, a validator turns any `owner_id` key into the reason `owner_override_forbidden` instead of the generic `extra_forbidden`. The check covers nested objects too.
- A router-level dependency checks query parameters and form or multipart fields for `owner_id`.
- Either way the response is `422`, with `fields: [{"path": "owner_id", "reason": "owner_override_forbidden"}]`.

## Status-code semantics

| Status | When |
|---|---|
| `401` | Credentials are missing or invalid: a wrong login, an ended or expired session, or an expired, revoked or unknown token. |
| `403` | The CSRF token is invalid, or a valid Bearer token was used on a session-only endpoint. |
| `404` | The resource is missing **or belongs to another owner**. This includes a reference inside an otherwise valid command, such as Alice's account used in Boris's transfer. The two cases cannot be told apart. |
| `422` | A field or value is invalid, including an `owner_id` override. |
| `429` | Too many failed logins. |

Error bodies contain only details about objects the current owner can see.

## Logging and secrets

- Logs are JSON, one line per event. They contain the request ID, the route template (never the raw query string), the status, the duration, `owner_id` once authenticated, and reason codes.
- A redaction filter (`redact` in `logging.py`) writes `[redacted]` in place of:
  - the `Authorization`, `Cookie`, `Set-Cookie` and `X-CSRF-Token` headers
  - fields named `password`, `token`, `secret`, `_csrf` or `api_key`
  - any value wrapped in `DocumentContent`, also when it is formatted into the message
- Names match whole and without regard to case, at any depth of nested dicts and lists, including fields passed through `extra=`. They are not matched as substrings, because that would also hide `usage.input_tokens`. `tests/unit/test_logging_redaction.py` checks each one ([development-plan.md](development-plan.md#02-configuration-and-redacting-logs)).
- Secrets never appear in URLs. Tokens travel only in headers, and passwords only in form bodies.
- The CLI's tracebacks never show local variables (`pretty_exceptions_show_locals=False` in `cli/main.py`), so a crash can't print a password. `tests/unit/test_cli.py` runs a failing `users create` and checks that its output doesn't contain the password.
- The worker logs import IDs, stages, timings, reason codes and token usage. It **never** logs document text or model outputs ([spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy)).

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
- `Content-Security-Policy: default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`. `connect-src 'self'` lets the sign-in page's own script call this origin's API with `fetch()`. Without it, `default-src 'none'` blocks the call.
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: no-referrer`

The one exception is the API documentation at `/docs` (`api/documentation.py`). Swagger UI loads its script and style sheet from `https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/` and starts with an inline script, so the page has a policy of its own:
- `script-src` names that CDN path and the SHA-256 hash of the inline script, computed from the page the API serves. `style-src` names the CDN path, and `img-src` adds `data:` and the favicon.
- Every other directive is the same: `default-src 'none'`, `connect-src 'self'`, `form-action 'self'`, `frame-ancestors 'none'` and `base-uri 'none'`.

FastAPI's `/redoc` and `/docs/oauth2-redirect` are turned off. The API has no OAuth2 flow, and ReDoc would need a looser policy.

The `/docs` page names the schema `openapi.json`, relative to itself, so under a path prefix it loads the schema from beside it.

Paths match exactly. A path with an extra trailing slash gets `404`, never a redirect: behind a proxy that ends TLS, the redirect would name `http://`, and a client that follows a `307` sends the sign-in form again, password included, unencrypted.

Over HTTPS, responses also carry `Strict-Transport-Security: max-age=31536000`. It leaves out `includeSubDomains`, which would bind every other site under the owner's domain to HTTPS too. CORS is disabled. The API is same-origin or Bearer-only.

`api/security_headers.py` adds the headers. `tests/integration/api/test_security_headers.py` checks them.

## Security test map

| Concern | Tests |
|---|---|
| Sign-in, CSRF, rate limiting, tokens, sign-out, expiry | A13: `tests/acceptance/test_a13_access_lifecycle.py`, plus `tests/integration/auth/*` |
| Cross-owner access through the API and the worker | A12: `tests/acceptance/test_a12_api_worker_isolation.py` |
| Closed accounts and access to original files | A11: `tests/acceptance/test_a11_closed_account_access.py` |
| RLS, composite FKs, pooled connections, worker role | A14: `tests/acceptance/test_a14_postgres_isolation.py`, plus `tests/integration/db/*` |
| Log redaction | `tests/unit/test_logging_redaction.py` |
