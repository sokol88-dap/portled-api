# ADR-0003: UUIDv7 identifiers

- **Status:** Accepted, 2026-11-30
- **Spec:** [§3](../../portfolio-ledger-spec-en.md#3-data-model) (stable IDs) and [§5](../../portfolio-ledger-spec-en.md#5-http-api-contract) (ordering with an ID tie-breaker)

## Context
IDs need to be stable, opaque and safe to expose. They also need to be known before an insert flushes. That matters when a revision, its movements, its lot allocations and its evidence links all reference one another in the same transaction. Cursor pagination needs a deterministic tie-breaker.

## Decision
- Every primary key is a `uuid` in **UUIDv7** format.
- IDs are generated in Python with `uuid.uuid7()` (Python 3.14 stdlib). The column default is `uuidv7()` (PostgreSQL 18) as a fallback.

## Consequences
- IDs sort roughly by creation time, so B-tree indexes stay compact and the ID works as a natural cursor tie-breaker.
- A UUIDv7 reveals roughly when its record was created. That is acceptable, because the record's own dates are already visible to its owner, and other owners only ever get `404`.
- The application never relies on IDs being monotonic for correctness.
