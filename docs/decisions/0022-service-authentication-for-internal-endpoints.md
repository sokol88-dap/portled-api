# ADR-0022: Service authentication for the internal endpoints

- **Status:** Accepted, 2026-12-15
- **Spec:** [Owner accounts and access](../../portfolio-ledger-spec-en.md#owner-accounts-and-access) and A13, as revised in spec v1.4
- **Amends:** [ADR-0017](0017-keycloak-oidc-local-authorization.md). It said that an endpoint serving services would be a new decision. This is that decision. Everything ADR-0017 says about people is unchanged.

## Context

The extractor calls `/internal/v1` ([ADR-0021](0021-internal-job-api-over-postgresql-queue.md)). It is a machine, not a person, and it acts for every owner whose documents it processes. [ADR-0017](0017-keycloak-oidc-local-authorization.md) already makes sure that a service's token never reaches or creates a user. What it doesn't have is a way for a service to be let in at all.

Two refusals must hold in both directions:
- A service token must be refused by every user endpoint. That already holds: the service's client is not in `PORTLED_OIDC__USER_CLIENTS`.
- A person's token must be refused by every internal endpoint.

The extractor and the API run on one PC today, with Compose's local HTTP mode, which answers only to loopback host names. A container on a Docker network reaches the API by a service name, which that mode refuses.

## Decision

**A confidential Keycloak client for the extractor.**
- The realm import declares the client `portled-doc-extractor`. It has the client credentials grant only, a service account, the `portled-api` audience mapper, the `roles` mapper and `at+jwt` access tokens, as the other clients have.
- The import holds no secret. Keycloak generates the client secret on import, and the operator copies it to the extractor's secret store ([operations.md](../operations.md#the-extractors-client)).
- The realm role `portled-extractor` lets a service process `document_extraction` jobs. The import grants it to that client's service account, which is the import's only user entry and has no credential.
- On separate PCs, signed-JWT client authentication (`private_key_jwt`) can replace the secret, with no change to the API.

**A dedicated dependency for internal endpoints.** `auth/dependencies.py::service_caller_dependency` validates the token with the same `AccessTokenValidator`, the same issuer, audience and signing keys as for people. Then, in this order:

| Check | Refusal |
|---|---|
| A token is present and valid for this API | `401 not_authenticated` or `401 invalid_token`, as for people |
| The keys can be trusted | `503 identity_provider_unavailable` |
| The token's `client_id`, or `azp` without one, is in `PORTLED_EXTRACTOR__CLIENT_IDS` (default `["portled-doc-extractor"]`) | `403 access_denied`, logged with `not_a_service_client` |
| `roles` contains `PORTLED_EXTRACTOR__REQUIRED_ROLE` (default `portled-extractor`) | `403 access_denied`, logged with `missing_role` |

It returns a `ServiceCaller` (`client_id`, `subject` and `roles`). It never looks up or provisions a user. Every `/internal/v1` route depends on it, and no other route does.

```mermaid
sequenceDiagram
    participant X as portled-doc-extractor
    participant K as Keycloak
    participant A as portled-api
    participant PG as PostgreSQL
    X->>K: POST token endpoint, grant_type=client_credentials<br/>(client portled-doc-extractor + secret)
    K-->>X: access token (at+jwt, aud portled-api,<br/>client_id portled-doc-extractor, roles [portled-extractor])
    X->>A: POST /internal/v1/jobs/claim, Authorization: Bearer
    A->>A: service_caller_dependency: validate locally with cached keys,<br/>then client in PORTLED_EXTRACTOR__CLIENT_IDS, then role
    A->>PG: claim_extraction_job(...) [SECURITY DEFINER]
    PG-->>A: job_id, owner_id (from the job row), lease_id
    A->>PG: owner_transaction(owner_id): attempt, consent, checkpoint
    A-->>X: 200 job, Lease-Token, presigned URL
    Note over X,A: Each later call sends the Bearer token and the Lease-Token.<br/>The owner always comes from the job row.
```

**The two client lists never overlap.** `ApiSettings` refuses to start if a client is in both `PORTLED_OIDC__USER_CLIENTS` and `PORTLED_EXTRACTOR__CLIENT_IDS`. So:
- A person's token (`portled-swagger`, `portled-cli`) gets `403` at every internal endpoint, whatever roles the person holds.
- The extractor's token gets `403` at every user endpoint, as ADR-0017 already provides, even if its service account were given `portled-user`.

**The owner comes from the job record.** Internal request models derive from `RequestModel`, so an `owner_id` anywhere in a body gets `422 owner_override_forbidden`. No internal request takes an owner, an account or a user to act on. The API reads the owner from the job row that the lease names.

**Token renewal.** The extractor caches its access token and fetches a new one with client credentials shortly before it expires, or once after a `401`. Access tokens live five minutes, as for people. Client credentials issue no refresh token.

**Secrets.**
- The client secret lives only in Keycloak and in the extractor's environment or secret store. The API never holds it.
- Rotation uses Keycloak's client secret rotation: a new secret is generated while the old one stays valid for a grace period, the extractor is redeployed with the new one, and the old one expires ([operations.md](../operations.md#rotating-the-extractors-secret)).
- Disabling the client, or removing the role, stops new tokens at once. Tokens already issued run out within five minutes.

**Transport.**
- On separate PCs every hop is HTTPS: to the API, to Keycloak's token endpoint, and to the object store for presigned URLs. Startup already refuses a non-loopback `http://` issuer or public URL.
- On one PC, local HTTP mode stays, and a new setting lets containers on the shared Docker network reach the API by name. `PORTLED_LOCAL_HOST_ALIASES` (default empty, Compose sets `["portled-api"]`) lists extra host names that local HTTP mode accepts. Each one must be a single DNS label, with no dot, so no domain a browser could be sent to can be added. Traffic on a Docker network stays on the host, so tokens still never cross a network in clear.

## Consequences

- People and services share one token validator and one set of keys. Only the step after validation differs.
- A Keycloak administrator controls the extractor's access with the role. The API's configuration controls which clients count as extractors.
- A second worker service would get a client of its own and a role per job type. The claim would offer it only the job types its roles name.
- Local HTTP mode now answers to one more name inside Docker. A browser on the LAN still can't use it, because the name never resolves there.
- The realm import gains one user entry, the extractor's service account. It still holds no person and no credential.

## Alternatives considered

- **A separate audience for internal endpoints, such as `portled-internal`.** It separates tokens more strictly, but it needs a second validator and a second mapper, while the client lists already separate them.
- **mTLS between the services.** It is strong on separate PCs, but it brings a certificate authority for one client. It stays an option for the open network decision.
- **A static API key for the extractor.** It would be a credential that Portled stores and checks, which ADR-0017 rules out.
- **A separate listener or port for internal endpoints.** It allows network-level separation, but it means a second app and a second readiness check. A reverse proxy can restrict `/internal/` by network instead.
- **Accepting any non-loopback host in local HTTP mode.** A browser on the LAN could then send a token over plain HTTP.
