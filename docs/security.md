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
- References: [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html).

## Sessions and cookies

| Property | Value |
|---|---|
| Identifier | 32 bytes from `secrets.token_bytes`, base64url-encoded in the cookie. The database stores only its SHA-256. |
| Cookie name | `__Host-portled_session` over HTTPS. In local HTTP mode it is `portled_session`. |
| Flags | Over HTTPS: `HttpOnly; Secure; SameSite=Lax; Path=/`. `Max-Age` equals the absolute lifetime. |
| Lifetime | Absolute 8 h (`PORTLED_SESSION_TTL_SECONDS`) and idle 30 min (`PORTLED_SESSION_IDLE_SECONDS`). `last_seen_at` is written at most once every 5 minutes. |
| Rotation | Every successful sign-in creates a **new** session and revokes any session the request already carried, which prevents session fixation. |
| Sign-out | `POST /auth/logout` sets `revoked_at` on the server and expires the cookie with `Max-Age=0`. |
| Disabled user | `auth_resolve_session` checks `users.status`, so every session stops working immediately. |

**Local HTTP mode.** Plain HTTP is allowed only when `PORTLED_PUBLIC_URL` is an `http://` loopback URL (`localhost`, `127.0.0.1` or `[::1]`). In that mode:
- Cookies drop `Secure` and the `__Host-` prefix.
- Requests whose `Host` header is not a loopback name are rejected.
- Compose publishes the port only on `127.0.0.1`.

The client IP cannot be checked behind Docker's NAT, so the guard relies on the `Host` header plus the bind address. If the public URL is not loopback and not `https`, startup fails.

References: [OWASP Session Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html).

## CSRF

The project uses stateless synchronizer tokens derived with HMAC ([ADR-0009](decisions/0009-hmac-csrf-tokens.md)):

| Context | Token | Where the client sends it |
|---|---|---|
| Login form, before a session exists | `HMAC-SHA256(PORTLED_SECRET_KEY, "login|" + presession)`. `presession` is a random value in the cookie `__Host-portled_presession` (`HttpOnly`, `SameSite=Strict`, 1 h). | The `_csrf` hidden field |
| Signed-in session | `HMAC-SHA256(PORTLED_SECRET_KEY, "csrf|" + session_id)` | The `X-CSRF-Token` header or the `_csrf` form field |

- Every unsafe method (`POST`, `PATCH`, `PUT`, `DELETE`) authenticated **by cookie** must carry a valid token. Otherwise the response is `403 csrf_invalid`. On the login form, the CSRF check runs before the credential check.
- Requests authenticated by **Bearer** token need no CSRF token. A browser never attaches one automatically.
- The signed-in page puts the token in a `<meta name="csrf-token">` tag. `GET /auth/me` also returns `csrf_token` to session callers ([api.md](api.md#spec-additions)).

References: [OWASP CSRF Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html).

## Personal API tokens

- Tokens can only be issued from a browser session: `POST /auth/tokens` is session-only and needs CSRF.
- Format: `plt_` + base64url of 32 random bytes from `secrets.token_bytes(32)`. The prefix makes leaked tokens easy for secret scanners to find.
- The database stores the SHA-256 digest, the owner, the name, `created_at`, `expires_at`, `revoked_at` and `last_used_at`. The secret appears **once**, in the `201` response. Listings never include the secret or any part of it.
- **Expiry.**
  - If `expires_at` is omitted, the default is 90 days (`PORTLED_TOKEN_DEFAULT_TTL_DAYS`).
  - The maximum is 365 days (`PORTLED_TOKEN_MAX_TTL_DAYS`).
  - An `expires_at` in the past, or beyond the maximum, returns `422 expires_at_out_of_range`.
- After `DELETE /auth/tokens/{id}`, the very next request with that token gets `401`. Revoking someone else's token ID returns `404`.

## Identity resolution

```mermaid
flowchart TD
    A["Request"] --> B{"Authorization header present?"}
    B -- "yes" --> C{"Valid Bearer token?"}
    C -- "no" --> X401["401 invalid_token<br/>(even if a valid cookie is present)"]
    C -- "yes" --> D{"Endpoint is session-only?"}
    D -- "yes" --> X403["403 session_required"]
    D -- "no" --> OK["Identity(owner, auth_kind=token)"]
    B -- "no" --> E{"Valid session cookie?"}
    E -- "no" --> X401b["401 not_authenticated"]
    E -- "yes" --> F{"Unsafe method?"}
    F -- "yes" --> G{"Valid CSRF token?"}
    G -- "no" --> X403b["403 csrf_invalid"]
    G -- "yes" --> OK2["Identity(owner, auth_kind=session)"]
    F -- "no" --> OK2
```

These endpoints are session-only: `POST /auth/logout`, `GET /auth/tokens`, `POST /auth/tokens` and `DELETE /auth/tokens/{id}`. Every financial endpoint accepts either a session or a Bearer token.

## Rate limiting

Failed logins are counted in the `login_throttle` table, not in memory ([ADR-0008](decisions/0008-db-backed-login-throttle.md)). The counts are shared by every API worker process and survive a restart.

| Key | Limit | Window |
|---|---|---|
| Normalised login (stored as a digest) | 5 failures | 15 minutes (fixed window) |
| Client IP (stored as a digest) | 30 failures | 15 minutes |

- Once a limit is reached, the response is `429 rate_limited` with `Retry-After`, **even if the password is correct**. That way the response does not confirm whether a guess was right.
- A successful sign-in resets the counter for that login.
- The IP is taken from the socket. `X-Forwarded-For` is trusted only when `PORTLED_TRUSTED_PROXIES` lists the proxy.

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

Every HTML response carries:
- `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: no-referrer`

Over HTTPS, responses also carry `Strict-Transport-Security`. CORS is disabled. The API is same-origin or Bearer-only.

## Security test map

| Concern | Tests |
|---|---|
| Sign-in, CSRF, rate limiting, tokens, sign-out, expiry | A13: `tests/acceptance/test_a13_access_lifecycle.py`, plus `tests/integration/auth/*` |
| Cross-owner access through the API and the worker | A12: `tests/acceptance/test_a12_api_worker_isolation.py` |
| Closed accounts and access to original files | A11: `tests/acceptance/test_a11_closed_account_access.py` |
| RLS, composite FKs, pooled connections, worker role | A14: `tests/acceptance/test_a14_postgres_isolation.py`, plus `tests/integration/db/*` |
| Log redaction | `tests/unit/test_logging_redaction.py` |
