# ADR-0002: Synchronous SQLAlchemy with psycopg 3

- **Status:** Accepted, 2026-11-30
- **Spec:** [§2 Architecture](../../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime), which names FastAPI, SQLAlchemy and PostgreSQL

## Context
The workload is small CRUD traffic, bound by the database, from a handful of owners. In addition:
- Every transaction must start with `set_config('app.owner_id', …, true)` (RLS).
- The worker is CPU-bound, because of Docling and OCR, and calls the model through synchronous wrappers.
- Concurrency tests (A09, A14) need real parallel transactions.

## Decision
- Use **SQLAlchemy 2.x in synchronous mode**, with `psycopg[binary]` 3 and a `QueuePool`.
- FastAPI endpoints are plain `def` functions, which FastAPI runs in its thread pool.
- The worker is a synchronous loop.

## Consequences
- The owner-context helper is a simple context manager ([data-model.md](../data-model.md#owner-context-per-transaction)).
- There are no `MissingGreenlet` lazy-load traps and no event-loop fixtures in tests. Concurrency tests use plain threads.
- How many requests can run at once is bounded by the thread pool and the connection pool sizes. Both are configurable, and both are far above what a personal portfolio service needs.
- Moving to async later would touch every repository and service signature. That is acceptable, because the service is not expected to need it.

## Alternatives considered
- **Async SQLAlchemy with asyncpg or async psycopg.** It brings more moving parts, and the workload gets nothing from them.
