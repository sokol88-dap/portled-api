# ADR-0013: Idempotency keys inside the write transaction

- **Status:** Accepted, 2026-11-30
- **Spec:** [§5 Example command and errors](../../portfolio-ledger-spec-en.md#example-command-and-errors); A09; A12

## Context
The spec requires the body fingerprint and the response to be persisted in the same transaction as the write. It also sets these rules:
- A retry with the same key and payload returns the original result.
- A different body returns `409`.
- Concurrent identical requests produce one record.
- Keys are scoped to the owner, the method and the resource.

## Decision
1. The write transaction begins with:

   `INSERT INTO idempotency_keys (owner_id, method, resource, key, fingerprint) … ON CONFLICT DO NOTHING`
2. If the row was inserted, the command runs. The status and response are stored in the same row before `COMMIT`.
3. If the row already existed, the fingerprints are compared:
   - equal: replay the stored response, with `Idempotent-Replayed: true`
   - different: return `409 idempotency_key_reused`
4. Under concurrency, the second insert blocks on the unique index until the first transaction ends, then follows step 3. If the first transaction rolled back, its row is gone and the retry runs normally.

Import commit also checks the import's stage, so a successful commit can never post twice, even under a new key.

## Consequences
- The key and the write are always atomic. There is no window where one exists without the other.
- `owner_id` is part of the primary key, so the same key used by two owners never collides (A12).
- Keys are kept indefinitely in v1. A purge policy is listed under the plan's open decisions.
