# ADR-0009: Stateless HMAC CSRF tokens

- **Status:** Accepted, 2026-11-30
- **Spec:** [Owner accounts and access: browser sign-in](../../portfolio-ledger-spec-en.md#owner-accounts-and-access), and A13

## Context
CSRF protection must cover the login form, which is used before any session exists, and every state-changing request authenticated by a session cookie. The token is sent in a hidden form field or in `X-CSRF-Token`.

## Decision
- **Session token:** `HMAC-SHA256(PORTLED_SECRET_KEY, "csrf|" + session_id)`. It follows the synchronizer-token pattern, but needs no extra storage.
- **Login token:** `HMAC-SHA256(PORTLED_SECRET_KEY, "login|" + presession)`. `presession` is a random value held in a short-lived `HttpOnly`, `SameSite=Strict` cookie that `GET /login` sets.
- The token is required on every unsafe method authenticated by cookie. It is not required for Bearer requests.

## Consequences
- There is no CSRF table and no extra write per request. Revoking a session also invalidates its token.
- Rotating `PORTLED_SECRET_KEY` invalidates every outstanding CSRF token. Users simply reload the page.
- The token is bound to the session, so a token taken from one session is useless in another.
