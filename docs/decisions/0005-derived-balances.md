# ADR-0005: Balances are derived, not stored

- **Status:** Accepted, 2026-11-30
- **Spec:** [§4 Balances and incomplete history; History and corrections](../../portfolio-ledger-spec-en.md#4-accounting-rules)

## Context
The spec requires:
- as-of queries that reflect every correction confirmed up to the time of the request
- recalculation from the earliest changed date
- adopting an earlier opening anchor during a backfill
- checkpoint reconciliation that reports the difference

Stored running balances would have to be rewritten after every backdated change.

## Decision
- Positions and balances are **calculated on demand**. The calculation starts from the anchor and adds the current movements, using pure functions in `ledger/core/balances.py`.
- Balance snapshots are immutable observations, of two kinds:
  - `opening` snapshots are anchors.
  - `statement` snapshots are checkpoints.
- A correction re-runs the invariant checks from the earliest changed date. No stored balance needs to be rewritten.
- **Adopting an earlier opening** is atomic. The flow (`adopt_as_opening: true`) inserts:
  1. the new opening, and
  2. a `statement` copy of the old opening, which supersedes it.

## Consequences
- Corrections, voids, backfills and late receiving statements all show up immediately and consistently.
- Reads do more work. The partial index `(owner_id, account_id, asset_id, effective_on) WHERE is_current` keeps them fast. Materialised end-of-day balances can be added later as a cache, and they would never be the source of truth.
- Fiat holdings exist as movements in ledger mode, and as observations in snapshot mode (pensions). The difference between two pension statements never becomes income.
