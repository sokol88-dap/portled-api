# ADR-0017: Keycloak, standard OpenID Connect, and authorization inside Portled

- **Status:** Accepted, 2026-12-04
- **Spec:** [Owner accounts and access](../../portfolio-ledger-spec-en.md#owner-accounts-and-access), as revised in spec v1.3
- **Supersedes:** [ADR-0008](0008-db-backed-login-throttle.md) and [ADR-0009](0009-hmac-csrf-tokens.md)
- **Amends:** [ADR-0004](0004-rls-roles-and-definer-functions.md) and [ADR-0015](0015-user-administration-lookups.md): the pre-authentication lookups are now `auth_find_identity` and `auth_list_users`

## Context

Steps 1.2 to 1.4 built authentication inside the API: Argon2id passwords set through the CLI, a sign-in form, server-side sessions with CSRF tokens, a sign-in throttle in PostgreSQL, and personal API tokens. That is about 1,800 lines of security-critical code, tests and migrations that Portled has to keep correct, and it still lacks what people expect of an account:
- password recovery and email verification
- multi-factor authentication, TOTP, WebAuthn and passkeys
- sessions that span several applications, and sign-out everywhere
- standard tokens that other clients, such as a future web or mobile app, can obtain
- machine-to-machine access

Every one of these is security-sensitive, and none is specific to a portfolio ledger. Portled holds personal financial data, so a mistake in any of them is costly.

## Decision

**Keycloak is the identity provider.** It runs as its own service, with its own database and database role, and Portled never reads that database.
- Keycloak keeps every credential and every authentication session: passwords and their hashing, password policies and recovery, email verification, MFA (TOTP, WebAuthn, passkeys), brute-force protection, sessions, access and refresh tokens, refresh-token rotation and revocation, and service accounts.
- The realm is reproducible: `deploy/keycloak/import/portled-realm.json` defines it, and Keycloak imports it when the realm doesn't exist yet. It holds no secrets and no users.
- Keycloak runs in production mode (`start`), never in development mode.

**Portled integrates only through standard OpenID Connect and OAuth 2.0.**
- The API trusts one issuer, set in `PORTLED_OIDC__ISSUER`. It reads the issuer's discovery document, then its JWKS, and caches the public keys.
- Each request carries an access token in `Authorization: Bearer`. The API validates it locally, without calling Keycloak: an allowed asymmetric algorithm, the signature against a trusted key, `typ` `at+jwt` (RFC 9068), the exact issuer, the `portled-api` audience, the expiry, not-before and issued-at times, and the `sub` claim.
- An ID token, a refresh token, a token for another audience and a token of another issuer are all refused with `401`.
- Interactive clients use the authorization code flow with PKCE, and the API documentation asks for the code in the URL's fragment, so no server log holds it. Terminals use the device authorization grant. Services use client credentials. The resource owner password credentials grant and the implicit grant are not used.
- PyJWT, with `cryptography`, does the JWT work. Portled has no cryptography of its own.
- Nothing outside the authentication layer sees a token or a Keycloak claim. The layer hands on an `AuthenticatedIdentity`: issuer, subject and roles.

**Portled keeps a local user for each identity.**
- A user has an internal `id`, which stays the `owner_id` of every private row, and an external identity `(identity_issuer, identity_subject)`, unique across all owners.
- The identity's first request with the `portled-user` role, through a client that acts for a person, provisions its user with the default owner settings, in one transaction. A race between two first requests ends with one user, because the unique index sees every row.
- Email addresses and user names never identify a user, and never link two identities.
- The local user holds no credentials of any kind.

**Authorization stays in Portled.**
- Keycloak decides who may use Portled at all, through the realm role `portled-user` in the token's `roles` claim (RFC 9068). A token without it gets `403 access_denied`, and provisions no user.
- Only tokens issued to clients that act for a person (`PORTLED_OIDC__USER_CLIENTS`, read from `client_id` or `azp`) reach or provision a user. A service's client credentials never do, whatever roles its service account holds, so a machine identity never becomes an ordinary owner.
- Portled decides everything about data. The owner context comes only from the local user, and PostgreSQL's row policies isolate every private row by it ([ADR-0004](0004-rls-roles-and-definer-functions.md)). No role, administrative ones included, opens another owner's data.
- `portfolio-ledger users disable` disables a local user, which ends its access at the next request even with an access token that hasn't expired.

**What is removed:** the sign-in page and endpoints, sessions and their cookies, CSRF tokens, the sign-in throttle, personal API tokens, password hashing, `users create`, and their tables, functions, settings, dependencies and tests. Revision 0006 drops the tables and keeps every user, with its ID and data, for an administrator to link to an identity.

## Consequences

- Portled no longer stores or checks any credential. The credential-handling code goes, along with `argon2-cffi` and `python-multipart`.
- Normal requests never call Keycloak. While Keycloak is down, tokens issued before the outage keep working until they expire, and the cached keys are used for up to an hour past their cache lifetime. After that, or for a key the cache lacks, the API answers `503 identity_provider_unavailable`.
- **Revocation is delayed.** A token stays valid until it expires, at most five minutes with the realm's settings. Disabling a person in Keycloak stops new tokens at once. `users disable` stops the person's access to Portled at the next request.
- The stack has one more service, and Keycloak needs operating: upgrades, backups of its database, a permanent administrator, and an SMTP server for email.
- Browsers sign in at Keycloak. A future web client should use a backend that keeps the tokens on the server (a BFF) and gives the browser an `HttpOnly` cookie with CSRF protection ([security.md](../security.md#browser-clients)).
- Another OpenID Connect provider can replace Keycloak by changing the `PORTLED_OIDC__*` settings, if it issues RFC 9068 access tokens with the `portled-api` audience and a `roles` claim, and serves its discovery document and JWKS with a `Content-Length`.
- Users from before revision 0006 must be linked to identities before they can sign in ([operations.md](../operations.md#upgrading-to-keycloak)).

## Alternatives considered

- **Keep the custom authentication.** It works, but it lacks MFA, recovery, email verification and standard tokens, and adding them would mean more security-critical code to maintain.
- **Keycloak, with the API calling its token introspection endpoint on every request.** Revocation would take effect at once, but every request would wait for Keycloak, and an outage would stop the API. Local validation with short-lived tokens, plus `users disable`, covers the need.
- **Keycloak's own claims (`realm_access.roles`) and its adapters.** They would tie the API to Keycloak. A `roles` claim (RFC 9068) and plain JWT validation keep the provider replaceable.
- **An external authorization engine such as OpenFGA, OPA, SpiceDB or Casbin.** Today's rule is ownership: each owner reaches only their own rows. PostgreSQL's row policies enforce it. An engine would add a service and a second source of truth without a rule that needs it. Shared access, if it comes, would be a new decision.
- **A custom authentication service in front of the API.** It would rebuild what Keycloak already provides.
