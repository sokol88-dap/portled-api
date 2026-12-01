# ADR-0007: Lots are never split; allocations move portions

- **Status:** Accepted, 2026-11-30
- **Spec:** [§4 Transfers and lots](../../portfolio-ledger-spec-en.md#4-accounting-rules), and A02

## Context
When part of a lot is transferred, both portions must keep their acquisition lineage: the original purchase date and the proportional cost. When several lots could be the source, the attribution must not be guessed. It has to be flagged for review.

## Decision
- A `buy` creates one **lot** with the original quantity, the cost and the date. That lot is never split.
- Every security movement carries **lot allocations**. An allocation is a signed quantity of one specific lot. A partial transfer moves part of the same lot ID from one holder to another, through the transit holder when the transfer takes more than a day.
- **Attribution.**
  - The order is: explicit `lots[]` first, then a single unambiguous candidate. Otherwise the movement is marked `unresolved`.
  - There is no FIFO default.
- **Attributable cost** is `cost_amount × portion / original_quantity`.

## Consequences
- A02's transferred shares point back to the original purchase, with an attributable cost of 400 RUB.
- When the cost is unknown (for example, units that came from an opening balance), the lot has `cost_status = unknown`. Later evidence can fill it in through a correction.
- Future tax calculations can follow any portion back to its acquisition without replaying how the lot was split.
