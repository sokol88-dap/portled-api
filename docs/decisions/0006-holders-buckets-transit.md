# ADR-0006: Holders, buckets and a transit holder per transfer

- **Status:** Accepted, 2026-11-30
- **Spec:** [§4 Operation types; Transfers and lots; Valuation](../../portfolio-ledger-spec-en.md#4-accounting-rules)

## Context
The spec requires three things:
- An availability breakdown: available, blocked, contractually or pension restricted, and in transit.
- Units in transit are counted exactly once.
- `restrict` and `release` change availability but leave total units the same.

## Decision
- A movement is posted to a cell made of **(holder, asset, bucket)**.
- A **holder** is either an account or the **transit holder of one specific transfer**. The transit holder is identified by the transfer's operation ID, so it needs no table of its own.
- The stored **buckets** are `available`, `blocked` and `in_transit`.
  - `restrict` and `release` move quantity between `available` and `blocked`.
  - A transfer whose `received_on` differs from `sent_on`, or is not yet known, routes the quantity through its transit holder.
- **Contractual** and **pension** restrictions are not stored. They are derived when the positions are queried, from the deposit terms and the account kind.

## Consequences
- In-transit units show up under the owner's in-transit holdings, together with the source and destination of the transfer. They are counted once in the totals.
- Completing a pending transfer is an ordinary correction that adds the receipt legs.
- If a restriction rule changes, for example a new deposit-terms version, the reported breakdown changes with it. No movements need to be rewritten.
