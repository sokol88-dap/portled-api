# ADR-0008: Login rate limiting stored in PostgreSQL

- **Status:** Accepted, 2026-11-30
- **Spec:** [Owner accounts and access](../../portfolio-ledger-spec-en.md#owner-accounts-and-access), which requires rate-limiting sign-in attempts, and A13

## Context
The API may run several uvicorn worker processes. A counter kept in memory would be per process and would reset on every restart. Adding Redis only for this would mean another service to run and secure.

## Decision
Failed logins are counted in the table `login_throttle`:
- Its primary key is `(scope, key_digest)`, where `scope` is a normalised login or a client IP. Both keys are stored as digests.
- It uses fixed 15-minute windows, with limits of 5 failures per login and 30 per IP.
- Once a limit is reached, every attempt gets `429` with `Retry-After`, even if the password is correct.
- A successful login resets that login's counter.

## Consequences
- The limits are the same for every process and survive restarts. No extra infrastructure is needed.
- Each failed login costs one small upsert, which is negligible at this scale.
- The table holds no owner data, so it has no RLS. Only the API role can change it.
