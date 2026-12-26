# Accounting design

This document turns [spec §4](../portfolio-ledger-spec-en.md#4-accounting-rules) into a concrete ledger model. Everything in it is implemented as pure functions under `ledger/core/` and `portfolio/core/`. Those functions are tested with `Decimal` values alone, with no database ([architecture.md](architecture.md#layering-and-the-purity-rule)).

## Model

```mermaid
flowchart LR
    OP["Operation<br/>(type, status, current_revision)"] --> REV["Revision<br/>(original, replace or void,<br/>reason, payload, source)"]
    REV --> MV["Movements<br/>(holder, asset, bucket,<br/>signed quantity, effective_on)"]
    MV --> LA["Lot allocations<br/>(lot, signed quantity)"]
    REV --> CMP["Components<br/>(gross, withholding, fee)"]
```

- **Operation.** One real-world event, such as a transfer, an FX conversion or an interest credit. It has a stable ID and an ordered list of revisions.
- **Revision.** An immutable version of the operation's facts. Corrections add revisions and never overwrite one ([Corrections](#corrections)).
- **Movement.** One signed leg on a cell made of *(holder, asset, bucket)*, booked on its own `effective_on` date.
  - A **holder** is either an account or the **transit holder** of a specific transfer.
  - A **bucket** is one of `available`, `blocked` or `in_transit`.
- **Component.** A disclosed part of an amount that is not booked as its own movement: gross income, withholding, fees inside an income credit.
- **Lot allocation.** The portion of an acquisition lot carried by a movement ([Lots and cost lineage](#lots-and-cost-lineage)).

Balances and positions are **calculated** from the anchor and the movements. They are never stored ([ADR-0005](decisions/0005-derived-balances.md)).

## Operation variants

The `type` in `POST /operations` selects one of twelve variants ([spec: operation types](../portfolio-ledger-spec-en.md#operation-types)). Each variant maps to exactly one plan function, `ledger/core/posting.py::plan_<type>`. In the table, `q` is the quantity and all legs use the `available` bucket unless another bucket is stated. **Asset or currency** means exactly one of `asset_id` and `currency`, which names cash by the owner's fiat asset of that currency ([api.md](api.md#ledger-and-portfolio)).

| `type` | Required inputs | Movements produced |
|---|---|---|
| `cash_in` | `account_id`, asset or currency, `quantity`, `booked_on` | `+q` at the account |
| `cash_out` | same as `cash_in` | `−q` at the account |
| `transfer` | `from_account_id`, `to_account_id`, `asset_id`, `quantity`, `sent_on`, `received_on` (optional), `lots[]` (optional), `fees[]` (optional) | **Same day** (`received_on == sent_on`): `−q` at `from` and `+q` at `to`.<br/>**Different day, or receipt unknown:** on `sent_on`, `−q` at `from` and `+q` at transit (bucket `in_transit`). On `received_on`, `−q` at transit and `+q` at `to`. Until the transfer is received, the last two legs do not exist.<br/>**Fees:** each fee is a `−fee` leg at its own account in its own asset, booked on `sent_on` by default. The fee asset may be a third asset. |
| `fx` | `debit` and `credit`, each `{account_id, asset or currency, amount, booked_on}`, `fees[]` | `−amount` debit leg and `+amount` credit leg. Each leg keeps its own account, currency, amount and date. This holds for a multicurrency account too. Reference quotes are not used. Fees are booked on the debit's `booked_on` by default. |
| `buy` | `custody_account_id`, `asset_id`, `units`, `cash_account_id`, `trade_amount`, `trade_currency`, `trade_on`, `settle_on` (optional), `fees[]` | `+units` at custody on `trade_on`, which **opens a lot**. `−trade_amount` at the cash account, and by default `−fee` for each itemised fee, on `settle_on`, or on `trade_on` when there is none. |
| `sell` | `custody_account_id`, `asset_id`, `units`, `cash_account_id`, `proceeds`, `currency`, `trade_on`, `settle_on` (optional), `lots[]` (optional), `fees[]` | `−units` at custody on `trade_on`, with negative lot allocations. `+proceeds` at the cash account, and by default `−fee` legs, on `settle_on`, or on `trade_on` when there is none. |
| `interest`, `dividend` | `account_id`, asset or currency of the credit, `net_amount`, `booked_on`, `related_asset_id` (optional), `components {gross, withholding[], fees[]}`, each part `{asset or currency, amount, account_id (optional)}` | One `+net` leg. Components are stored and linked to the leg. The net amount is posted **once**. |
| `fee`, `tax_withheld` | `account_id`, asset or currency, `amount`, `booked_on`, `related_operation_id` (optional) | One `−amount` leg. If `related_operation_id` is given, an `operation_links` row is written. Its `component_id` names the related operation's matching component, which stays as it was written ([related operations](#related-operations)). |
| `restrict` | `account_id`, `asset_id`, `quantity`, `on`, `evidence` | `−q` available and `+q` blocked at the same account. Total units do not change. `evidence` is the owner's text of what blocks the units, such as the statement that reports it. The revision keeps it in its payload. |
| `release` | same as `restrict` | `−q` blocked and `+q` available |

**Posting plans.** A plan function takes one command and returns a `PostingPlan`, without touching the database:
- **Commands** are frozen dataclasses in `ledger/core/commands.py`, one per type. They carry resolved IDs: the service turns each `currency` into the owner's fiat asset first, so the core and the payload never see which of the two was sent. A `buy`'s `trade_currency` is a `FiatAsset`, the asset's ID and its `fiat_code` taken from one catalog row: the payment leg uses the ID, and the lot's `cost_currency` uses the code.
- **`movements`** are the legs in order. A leg's `leg_no` is its position plus one. A leg's quantity is signed by the plan, with `copy_negate`, which is exact.
- **What a leg carries.** Its lot allocations (`lots`). A `buy`'s new lot travels inside its allocation, because it has no ID until the handler stores it, and its cost is known (`cost_status = known`). The credit leg of an `interest` or `dividend` carries the disclosed `components` it nets, and the handler links each one to that leg (`booked_movement_id`).
- `plan_operation(command)` finds the function in `PLANS`, a dict keyed by command class.
- A plan refuses these commands with `InvalidFields`, so manual entry and import commit share the checks. It names every field at fault at once:

  | Refused | Field | Reason |
  |---|---|---|
  | A `transfer` received before it was sent | `received_on` | `received_before_sent` |
  | A `buy` or `sell` settled before its trade date | `settle_on` | `settled_before_traded` |
  | A `buy` whose fees in the trade currency add up to more digits than `NUMERIC(38,18)` holds, so the lot's `fee_amount` can't be stored | `fees` | `scale_exceeded` |
  | An amount that a leg posts, when it is zero or negative: a `quantity`, `units`, `trade_amount`, `proceeds`, `net_amount` or `amount`, an FX leg's `amount`, a fee's `quantity`, or a lot portion's `quantity`. The plan gives each leg its sign. | that field, such as `quantity`, `debit.amount`, `fees.N.quantity` or `lots.N.quantity` | `not_positive` |
  | A lot named twice in `lots[]` | `lots.N.lot_id`, for each repeat | `duplicate_lot` |
  | `lots[]` that name more units than the `transfer` or `sell` moves. This is checked only when the quantity and every portion are positive, so a negative quantity is never blamed on `lots`. | `lots` | `lots_exceed_quantity` |
  | A `transfer` to the account it is sent from: its receipt would cover its own draw there, even of a lot the account never held | `to_account_id` | `same_account` |

  Disclosed components aren't legs, so a plan doesn't check them.

### Opening day

A leg at an account is dated on or after the account's `opened_on`, when that day is known. The account held nothing the day before it opened, and a balance counts only the legs after that implicit anchor ([ledger mode](#ledger-mode)), so no balance would ever count an earlier leg.
- `posting.py::refuse_outside_open_days` refuses each such leg with `account_not_opened`. It names the field that dates the leg, which the plan records as the leg's `dated_by`: `sent_on` for a transfer's sending leg, `received_on` for its receiving leg, `fees.N.booked_on` for a fee with its own date.
- A field that dates several legs, such as `sent_on` for a transfer and its fees, is named once.
- `posting_handler.post_operation` reads the opening days of the plan's accounts under the owner's row policy and runs the check before it writes anything. Another owner's account has no opening day there, so its foreign key refuses it later (`404`).
- Before that read, `ledger/locking.py::lock_for_posting` locks those accounts `FOR NO KEY UPDATE` until the posting commits, whether their day is known or not ([lock order](#concurrency-and-locking)). A change of an opening day locks its account `FOR UPDATE`, which conflicts with it, so a posting and that change take turns. The one that waits sees what the other committed: the posting checks the new day, or the change sees the new leg. Two postings at one account take turns too.
- A balance snapshot is dated no earlier than the day before `opened_on`. The end of that day is the account's starting point, the implicit zero's own day, where a statement's balance at the start of its first day is dated ([statement checkpoints](#statement-checkpoints)). An earlier one gets `account_not_opened` at `observed_on` (`balances.py::admit_snapshot`).
- A mistaken opening day is corrected with `PATCH /accounts/{id}` ([api.md](api.md#catalog-and-settings)). It can move earlier at any time. It can move later only up to the account's earliest current leg (`legs_before_opening`), and to the day after its earliest active balance snapshot (`snapshots_before_opening`), so no posted leg or observation ever falls before it (`catalog/core/accounts.py::opening_day_refusal`). A superseded snapshot is no longer a fact of the account, so it doesn't count.

### Closing day

A leg at a closed account is dated on or before the account's `closed_on`. The account's history up to and including that day can still be added at any time, older statements and [backfill](#adopting-an-earlier-opening-backfill) included, but nothing happens at the account after it closed ([spec §1](../portfolio-ledger-spec-en.md#1-assignment-for-the-coding-agent)).
- `posting.py::refuse_outside_open_days` refuses each later leg with `account_closed`, at the field that dates it, in the same pass as the [opening day](#opening-day). A command with a leg before one account opened and another after one closed gets both refusals.
- The check reads `closed_on` with the opening day, under the same `FOR NO KEY UPDATE` lock. Closing an account locks it `FOR UPDATE`, so a posting and a closing take turns: the posting checks the new day, or the closing sees the new leg.
- A correction's replacement is checked the same way ([corrections](#corrections)). A void adds no leg, so an operation at a closed account can always be voided.
- A balance snapshot is dated no later than `closed_on`, the end of the account's last day. A later one gets `account_closed` at `observed_on` (`balances.py::admit_snapshot`).
- A closing day is corrected with `PATCH /accounts/{id}` ([api.md](api.md#catalog-and-settings)). It can move later at any time. It can move earlier only down to the account's latest current leg (`legs_after_closing`) and its latest active balance snapshot (`snapshots_after_closing`), so no posted leg or observation ever falls after it (`catalog/core/accounts.py::closing_day_refusal`). A superseded snapshot doesn't count. A closing before the opening day is refused first, as `closed_before_opened`, by the table's CHECK: every leg falls on or after the opening day.
- Every query reads a closed account as any other: `GET /operations`, `GET /operations/{id}`, `GET /balance-snapshots`, `GET /positions`, `GET /lots`, `GET /portfolio/summary` and `GET /accounts/{id}` with `as_of`.

**Itemised fees.** Each entry of `fees[]` has `account_id`, an asset or currency, `quantity`, an optional `booked_on`, the date its statement books it, and an optional `lots[]`, the lots a fee in a security or a coin is paid from. A fee's `lots[]` is refused as a transfer's is, at `fees.N.lots`. A fee without one is booked on its row's default date above. The spec preserves each leg's own booking date, fees included ([spec §3](../portfolio-ledger-spec-en.md#3-data-model)).

Every leg records three dates:
- the `document_date` of the source, on the revision
- its own `effective_on`
- the revision's `recorded_at` (`timestamptz`)

### Leg roles

Every leg has a `role`, which says what it does in its operation:

| `type` | Roles, in leg order |
|---|---|
| `cash_in`, `cash_out`, `interest`, `dividend`, `tax_withheld` | the type itself |
| `transfer` | `transfer_out`, then `transfer_in` on the same day. Through transit: `transfer_out`, `transit_in`, `transit_out`, `transfer_in`. |
| `fx` | `fx_debit`, `fx_credit` |
| `buy` | `purchase` (the units), `payment` (the cash) |
| `sell` | `sale` (the units), `proceeds` (the cash) |
| `restrict`, `release` | the type itself, on both legs |
| `fee`, and each itemised fee of a `transfer`, `fx`, `buy` or `sell` | `fee`, after the other legs |

### Related operations

Income can name the asset it is paid on, and a charge booked on its own can name the operation it belongs to ([spec §4](../portfolio-ledger-spec-en.md#operation-types)). Neither posts a leg.
- **`related_asset_id`** on an `interest` or `dividend`, such as a dividend's share. The revision's payload keeps it. No foreign key checks it there, so `posting_handler` reads it under the owner's row policy first: an asset the owner doesn't have gets `404`, as a missing one does.
- **`related_operation_id`** on a `fee` or `tax_withheld`: the operation that disclosed it, such as the dividend whose withholding the broker books on a later line. The revision's payload keeps it, and `posting_handler` writes an `operation_links` row for that revision, with `relation` `booked_separately`.
  - Its `component_id` is the component the charge books (`links.py::booked_component`): of the related operation's current revision, the first written of the charge's kind (a `fee` books a `fee`, a `tax_withheld` a `withholding`), in its asset and of its amount, that no other charge's current revision books. When none matches, `component_id` is `NULL` and the charge is still linked to the operation. The component itself is never rewritten ([data-model.md](data-model.md#ledger)).
  - Each revision that names a related operation has its own link. A link counts while its revision is its charge's current one, as a leg does. A replacement links its new revision again, and a void links nothing, so a voided charge's component can be booked by another charge.
  - A correction of the related operation writes new components. An earlier link keeps naming the component it booked, of the revision it read.
  - An operation of another owner breaks the link's foreign key, so the command gets `404`, as for a missing one.
  - The related operation is locked before the accounts, in [lock order](#concurrency-and-locking) (`locking.py::lock_operations`). Two charges that match one component take turns, and the second sees the first's link. A correction of the related operation waits too, so a charge books a component of the current revision.

## Transfers and transit

- One transfer is **one operation**, even when two different statements document its two legs ([spec](../portfolio-ledger-spec-en.md#operation-types)).
- While units are in transit, they are counted **once**, under the transfer's own transit holder. Positions list them under the owner's in-transit holdings, one entry per transfer and asset, together with `from_account_id`, `to_account_id` and `sent_on`. These come from the transfer's current revision, because a pending transfer has no leg at its receiver yet ([api.md](api.md#ledger-and-portfolio)).
- **Completing a pending transfer.** A pending transfer is completed by a correction that adds `received_on`. The correction can come from a receiving statement during import review. It is checked against the transfer's revision ([import-pipeline.md](import-pipeline.md#ledger-matching)).

## Lots and cost lineage

- A `buy` creates a lot with these fields:
  - `acquired_on`
  - `original_quantity`
  - `cost_amount` and `cost_currency`, equal to the actual trade amount
  - `fee_amount`, kept separately: the sum of the itemised fees when all of them are in the trade currency, and `0` when there are none. When a fee is in another asset, the sum has no single currency, so `fee_amount` is unknown (`NULL`).
  - `cost_status = known`

  An opening balance of a security creates no lot, so the cost status of those units is `unknown`.
- **What an opening holds.** An opening states the whole holding at the end of its day, whatever the legs up to that day say. Wherever lots are counted, it adds a leg on its day for the difference, carrying no lot (`lots.py::anchor_leg`): attribution, the lot checks and `GET /lots`. The difference is taken from the legs dated through the opening's day, a posting's own legs included: a draw on that day leaves the opening holding units that came in that day with no lot, so the draw has no single candidate. More units than the legs bring are in no lot, as a `cash_in`'s are. Fewer left with their lots unnamed, so the difference is `unresolved`. A snapshot-mode account's legs never say what it holds, so its opening adds nothing.
- **Which assets have lots.** Every asset except fiat: securities and crypto. Cash is in no lot, so a leg of fiat carries no allocations and is never unresolved. A `buy` or `sell` of a fiat asset is an exchange of currencies, which is an `fx`, so `posting_handler.post_operation` refuses it with `422 fiat_asset` at `asset_id` (`posting.py::refuse_fiat_trade`).
- **Lots are never split** ([ADR-0007](decisions/0007-unsplit-lots-with-allocations.md)). Every security movement carries lot allocations, which move portions of the **same lot** between holders. For any lot L, holder H and date D, the portion of L at H on D is the sum of the allocation quantities on L across current movements at H with `effective_on ≤ D` (`lots.py::lot_portions_as_of`).
- **Attributable cost** of a portion is `cost_amount × portion / original_quantity`. It is computed at precision 50 and rounded only for display. A partial transfer keeps the lineage of both portions: both still point to the same original lot and the same purchase.
- **Attribution order** when a transfer or sale needs lots:
  1. `lots[]` given explicitly in the command: basis `explicit`. Each portion is positive and names a different lot. Together they may leave part of the units unattributed, but never name more units than move.
  2. Exactly one candidate lot with enough units at the source holder: basis `single_candidate`. Not for a draw dated on or before an opening that holds units its legs up to then don't say ([what an opening holds](#lots-and-cost-lineage)): those units may have been there any day before it, so the draw takes only the lots it names. A candidate is a lot with a positive portion there. With two candidates, several allocations are possible, so even one large enough to cover the units is not chosen. Nor may units that no lot accounts for have passed through the source, in or out, by the end of that day. Units with no lot, such as an opening's, could be the ones that move. Units that left unresolved could have been the lot's, so the lot may now hold units of none, even where those that came and went cancel in the holding. From then on no lot there is the single candidate, until a correction names the lots of those units.
  3. Anything else: the movement is still posted, with `lot_status = unresolved`. `GET /lots` reports the unattributed quantity along with a reason. A later correction that supplies `lots[]` resolves it.

  The service never guesses the order (there is no FIFO), because the choice matters for future tax calculations.
- **Attributing a posting.** Every leg that takes units out of an account draws on the lots there (`PostingPlan.draws`): a `transfer_out`, a `sale`, a `payment`, an `fx_debit`, a `cash_out`, a `fee`, a `tax_withheld`, and each itemised fee. A move between buckets takes nothing out. A draw records the account, the asset, the units and the day they leave, the lots its command named (a transfer's or sale's `lots[]`), and the legs that carry the units: a transfer's sending leg draws for `transit_in`, `transit_out` and `transfer_in` too.
  - Under the accounts' locks, `posting_handler.post_operation` reads each source's current legs of the asset once, up to its latest draw's day, before it writes its own (`repository.lot_legs`), led by what its opening holds that they and the posting's own legs don't say ([what an opening holds](#lots-and-cost-lineage)). In an import commit, the whole batch says what that is ([deferred checks](#deferred-checks)). A draw that names its lots reads none. Moves between buckets are left out: they take nothing out and change nothing a lot accounts for.
  - `lots.py::attribute_lots` applies rule 2 to those legs. Any leg that moved units no lot accounts for blocks the single candidate, even where such units came and went and cancel in the holding. Otherwise the candidates are the lots with a positive portion there (`lot_portions_as_of`).
  - A day that ends with nothing held at the source clears what came before it: every unit held since came after it, so neither units of no lot nor a lot's leftover portion from before that day can be the ones that move.
  - A single candidate is chosen against the history known when the draw is posted. A later posting dated on or before it at the same account and asset can make that lot no longer the only candidate, as a backfilled `cash_in` or a second buy can. Such a posting is refused with `409 lot_allocation_conflict`, naming the operations whose draws it would unsettle ([invariants](#invariants)). So is an opening, or a posting, that leaves an opening holding units its legs don't say while a single-candidate draw is dated on or before it.
  - `posting.py::attribute_draws` puts each draw's attribution on its legs, signed like each leg. Units left unattributed set `lot_status = unresolved` on them. The draws are attributed by day, then in leg order, so a fee booked before its transfer draws first. Each one counts the posting's own legs at its source up to its day too: what its earlier draws took, and what the posting brings in. So a fee in the units a transfer moves draws on their lot, a fee charged at the receiver counts the units the transfer delivers, and a buy's fee in the units bought draws on the lot the buy opens. A draw of fiat names no lot.
  - A `buy`'s `purchase` leg carries its new lot, basis `explicit`. The handler names the lot before it attributes the draws (`posting.py::name_new_lots`), then writes it, with the buy as its `origin_operation_id`, before the legs.
  - A snapshot-mode account's legs never say what it holds ([snapshot mode](#snapshot-mode), `lots.py::measures_holdings`). So a draw from one reads nothing there and takes only the lots its command names: no lot there is ever the single candidate. The lot check still counts the allocations there, so `lots[]` can't name more of a lot than it holds.
- **What `GET /lots` reports.** For each holder, accounts and transit holders alike, each lot's portion, then the units no lot accounts for, one entry per reason ([api.md](api.md#ledger-and-portfolio)). At a snapshot-mode account no units with no lot are inferred, because its legs never say what it holds. Its lots' portions are listed, and so are the units that moved in or out of it without their lots named, as `unresolved_attribution`. Those that left it are owed, or its lots would count them a second time beside the receiver's. Those that came in are listed, or they would count nowhere while their sender owes them.
  - `unresolved_attribution`: units moved by a leg whose `lot_status` is `unresolved`.
  - `no_lot`: units that came by a leg that opens no lot, such as a `cash_in`, an `fx_credit` or an opening.

  A holder's entries add up to its holding. Units that left without their lots named stay in the lots' portions at the source, so the source's `unresolved_attribution` entry is below zero until a correction names them.

## Availability

| Reported field | Source |
|---|---|
| `available` | The stored `available` bucket, minus the contractual and pension portions below |
| `blocked` | The stored `blocked` bucket, changed only by `restrict` and `release` |
| `contractually_restricted` | Derived from the stored `available` quantity in a `term_deposit` account, when the deposit terms in effect on the date say early withdrawal is not allowed before maturity (`early_withdrawal = not_allowed`, [api.md](api.md#deposit-terms)) |
| `pension_restricted` | Derived from the whole quantity of a `pension` account that is not blocked: its stored `available` quantity |
| `in_transit` | The stored `in_transit` bucket, held by transit holders |

Contractual and pension restrictions come from catalog facts, so they are derived instead of stored. A priced blocked asset counts **once** in `known_total`. Its restriction lowers only `available_known_total` ([spec: valuation](../portfolio-ledger-spec-en.md#4-accounting-rules)).

`portfolio/core/availability.py` holds the rules:
- `derived_restriction(account_kind, terms, on)` names what restricts an account's units at the end of `on`.
  - A `pension` account's units are always restricted.
  - A `term_deposit` account's units are restricted while the terms in effect that day say `early_withdrawal = not_allowed` and the deposit hasn't matured. It has matured on and after its `maturity_on`. With no `maturity_on` stated, it never matures. Before its first terms version, and with any other `early_withdrawal`, nothing restricts it.
  - Any other kind of account, and a transit holder, has no derived restriction.
- `availability_breakdown(stored, restriction)` splits a holding's stored buckets into the reported fields.
  - A restriction takes the available units. Blocked units stay `blocked`, so each unit is counted once, and the fields add up to the holding's quantity.
  - A shortfall, such as the overdrawn fiat of an `allow_negative` account, is never restricted: it stays in `available`.
- The stored buckets of an account are its balances per bucket (`ledger/core/balances.py::bucket_balances_as_of`). Each bucket starts from its part of the anchor (`bucket_anchor`).

## Balances

Every account has a tracking mode: `ledger` or `snapshot`.

### Ledger mode

1. **Choose the anchor** for each (account, asset), in this order (`select_anchor`):
   1. The **active `opening` snapshot**, if there is one. There can be at most one ([recording snapshots](#recording-snapshots)).
   2. Otherwise, if `opened_on` is known, an implicit zero at the end of `opened_on − 1 day`. An account opened on 0001-01-01, the calendar's first day, has no day before it: its zero comes before every day, so every leg counts and the balance is still anchored.
   3. Otherwise there is no anchor. Balances start from zero over all movements and carry `history_status: "unanchored"`, which signals incomplete history.

   The anchor is the whole holding. Each bucket starts from its part of it (`bucket_anchor`). An opening that states its `blocked` part sets it, and the rest is available: the spec reports the known availability breakdown. A breakdown that leaves out only one part states that one too, as the rest of the quantity (`StatedParts.completed`), so an opening of 100 with 60 available and nothing restricted or in transit has 40 blocked. An opening that doesn't state it leaves the ledger's restrictions up to its date to say: those units stay blocked, and the rest is available. When the legs up to its day add up to the opening, the history there is whole and their split stands: at an `allow_negative` account more can be blocked than the holding nets. Otherwise history before the opening is incomplete, so the restrictions never block more than the opening holds, or less than nothing. An account's units in transit are held by their transfer's transit holder, so a ledger-mode account's buckets have none to start from: an opening there that states units in transit, or whose breakdown leaves them as its one missing part, gets `in_transit_at_account` (`balances.py::refuse_transit_opening`). Counted at the account, they would be counted twice, or spent. Its stated `restricted` part changes no bucket: what restricts a ledger account's units is derived from its kind and terms ([availability](#availability)).
2. **Compute the balance at `as_of`** (`balance_as_of`). It is the anchor quantity plus the sum of current movements with `anchor_date < effective_on ≤ as_of`, computed separately for each bucket. `as_of` includes the whole business day.
3. **Before the anchor date**, the balance is `quantity: null` with `history_status: "before_first_anchor"`.
4. **Movements on or before the anchor date** are kept and appear in history, but they do not change the balance. The anchor already includes them. They count again if an earlier anchor is adopted.

### Statement checkpoints

Each active `statement` snapshot is a reconciliation checkpoint (`reconcile_checkpoint`). It reports three values:

```json
{"observed_on": "2026-10-01", "calculated": "120", "stated": "125", "difference": "5"}
```

- `difference = stated − calculated`.
- A statement's `quantity` is the whole holding, so it is reconciled against the balance of every bucket together.
- A statement's bucket breakdown is stored and returned as stated, but only the whole holding is reconciled. Reconciling each bucket needs the reported [availability](#availability), which depends on the account's kind and deposit terms.
- Only an active statement at a ledger-mode account is a checkpoint (`statement_checkpoints`). A snapshot-mode statement is the balance itself ([snapshot mode](#snapshot-mode)).
- `GET /balance-snapshots` reconciles every checkpoint it lists. `GET /portfolio/summary` with `holdings=true` reconciles one for each holding, the latest dated on or before `as_of` (`latest_checkpoint`), with the anchor and the legs that its position is worked out from. Of two on one day, the later recorded counts, then the greater ID, as for a snapshot-mode observation.
- A discrepancy is reported, not enforced.
- A stated blocked balance **does not** create a `restrict` operation, because the statement does not say when the units became blocked. An opening's stated blocked part does set where the blocked bucket starts ([ledger mode](#ledger-mode)), with no operation either.

A statement says "opening balance at the start of period S". The import maps this to a snapshot dated **S − 1 day**, end of day, so it lines up with the end-of-day convention.

### Adopting an earlier opening (backfill)

When older history is added, the owner can adopt an earlier opening. They do this with `POST /balance-snapshots`, passing `purpose: "opening"` and `adopt_as_opening: true` with a date earlier than the current opening. In one transaction, the service:
1. inserts the new opening, and
2. inserts a `statement` snapshot that repeats the old opening in full (its quantity, date, bucket breakdown, document date, source and `recorded_at`), with `supersedes_id` pointing at the old opening and `reason: "demoted_by_backfill"`. It is no new observation, so it keeps the opening's place among the observations of its day, the import it came from, and its evidence, whose links are copied to it (`repository.copy_evidence`). So a re-upload of the opening's file still finds the balance.

After this the old opening is a checkpoint and the new one is the anchor. If `adopt_as_opening` is not set, a second opening is rejected with `409 opening_exists`. An opening dated on or after the current one is not adopted: `observed_on` gets `not_before_opening`. A corrected opening supersedes the old one instead, whatever its date. `adopt_as_opening` on a statement changes nothing: a statement is never an anchor.

### Recording snapshots

`posting_handler.record_snapshot` records every snapshot, for manual entry and import commit alike:
1. Lock the account `FOR NO KEY UPDATE`, as a posting does (`lock_for_posting`). The writers of an account's snapshots and of its legs then take turns, and each one reads what the one before committed. That keeps at most one opening active per account and asset. A partial unique index can't, because a row is active only while no other row supersedes it.
2. Read the account's snapshots of the asset, and check the new one against its account's opening and closing days and them (`admit_snapshot`):
   - A correction names one of them in `supersedes_id`, with a `reason`. Either one without the other gets `missing` at the absent field. A snapshot of another account or asset gets `404`, and one already superseded gets `already_superseded`.
   - The breakdown fits the holding. Parts blocked, restricted or in transit are never below zero (`below_zero`). Once `available` is stated, the parts stated add up to no more than `quantity`, and with every part stated, to exactly `quantity` (`breakdown_mismatch`). Until then, `available` may take any remainder, as an overdraft's may be below zero.
   - It is dated no earlier than the day before the account's `opened_on` (`account_not_opened`), and no later than its `closed_on` (`account_closed`).
   - An opening corrects the active opening, or adopts an earlier date, or gets `opening_exists`.
3. Insert the snapshot, and, when it adopts an earlier date, the statement that repeats the displaced opening.
4. If the anchor moved, check the holding's balances from the new anchor on (`refuse_anchor_shortfall`), and its lots from the earlier of the two anchors' days (`anchor_lot_conflicts`, [invariants](#invariants)). The anchor moves when an opening is recorded, corrected or adopted, or when a statement supersedes the opening.

### Snapshot mode

Pension savings use snapshot mode (`snapshot_mode_balance`):
- The balance is the latest active observation with `observed_on ≤ as_of`. It carries `observed_on`, `document_date` and its source. When two active observations share that day, the one recorded later counts. `recorded_at` is read from the clock as the row is written, under its account's lock (`clock_timestamp()`, not the transaction's `now()`), so it follows the order the rows were written in, whichever transaction began first. When two rows share `recorded_at`, as a demoted opening's copy shares the opening's, the greater ID counts, so the result never depends on the order they are read in.
- Before the first observation, the balance is `quantity: null`, with `history_status: "before_first_anchor"`. A valuation lists it with reason `unknown_quantity` ([valuation](#valuation-and-report-currency)).
- No operation is ever created from the difference between two statements ([spec](../portfolio-ledger-spec-en.md#4-accounting-rules)).
- Operations can still be posted to a snapshot-mode account for record keeping, but they do not affect its balance.
- Its availability is the observation's (`portfolio/core/availability.py::observed_availability`). A breakdown that leaves out only one part states that one too (`StatedParts.completed`). The units it states are blocked or in transit stay so. An observation that says what is available or restricted says the rest too: the units it doesn't call available are restricted, `pension_restricted` at a pension account and `contractually_restricted` at any other. One that says both keeps each as stated, and units it calls neither, nor places elsewhere, count as blocked: they can't be used. One that says neither leaves the rest available, unless the account's kind restricts it ([availability](#availability)), so a pension's unblocked units are then `pension_restricted`. The observation's split was true on its day: when what the account's kind and terms restrict differs on the day asked about, as when a deposit's terms rule out withdrawal from a later day, they decide the rest instead.
- A transfer it sends is a record, as its other legs are, and its observations may already count those units. Its latest observation counts them when it was taken before they left, or when it was taken since and states units in transit. Then `GET /positions` lists no transit holder for the transfer, so the units are counted once. Otherwise they are counted under the transfer, as any units in transit are.

## Corrections

`POST /operations/{id}/corrections` takes `expected_revision`, `reason`, and either `replace` (the full replacement payload) or `void`. `posting_handler.correct_operation` takes these steps, in order:

1. Lock the operation row, and the operation its replacement relates to, if any, in ID order (`locking.py::lock_operations`). If `expected_revision ≠ current_revision`, return `409 stale_revision` with the current revision (`corrections.py::refuse_stale_revision`). A revision ahead of the current one is as stale as one behind it.
2. Plan the new movements from the replacement. The type may change. A `void` plans none.
3. Lock the accounts and lots that the old and new revisions touch, in [lock order](#concurrency-and-locking): the accounts of both revisions' legs, then the lots the old legs carry and those the replacement names. A lot the replacement opens has no ID yet, so no other writer can hold it. The replacement is then checked as a posting is: its legs against their accounts' [opening](#opening-day) and [closing](#closing-day) days, and no trade of cash.
4. Set `is_current = false` on the old revision's movements. Insert the new revision, with its `reason`, and its movements.
   - The replacement's draws are [attributed](#lots-and-cost-lineage) after the old movements are retired, so it never draws on units the operation itself moved before.
   - The operation row follows the new revision ([data-model.md](data-model.md#ledger)). A void has no movement, so the operation keeps its `type` and `occurred_on`, and its place in history. A void's payload is empty.
   - A replaced `buy` opens a new lot. The old lot stays, carried by no current leg. So a correction of a buy whose lot a later operation draws on gets `409 lot_allocation_conflict`, even when it changes only the cost.
5. Find the earliest changed date, the minimum of the old and new effective dates (`earliest_changed_date`). Re-run the [invariants](#invariants) from that date onwards. When neither revision has a movement, as in voiding a voided operation, no balance changes and nothing is checked again.
   - Balances: each checked bucket the old or new legs are at is compared with what it was before the correction (`refuse_shortfall`, with the old legs as `removed`). A day that ends below zero and lower than it did gets `409 insufficient_quantity`.
   - Lots: from each account and asset's earliest old or new leg on, as for a posting (`lot_overdrafts`, `unsettled_inferences`). A draw of the replacement beyond what its lot could still hold gets `409 lot_not_available`. A later operation's draw that the correction leaves short, or whose single candidate it unsettles, gets `409 lot_allocation_conflict`, naming those operations.
6. Respond with the operation as `GET /operations/{id}` reads it, which holds the new revision and the revision history, and the affected balances, before and after. An affected balance is each account and asset in ledger mode that the old or new revision has a leg at: its whole holding once every leg is counted. A snapshot-mode balance never comes from its legs, so no correction changes it.

**The way back.** `GET /operations/{id}` shows what an operation states as the request that states it, its `facts` ([api.md](api.md#ledger-and-portfolio), [ADR-0029](decisions/0029-an-operations-facts-in-the-form-of-a-command.md)). The payload of the last revision that isn't a void is read back into its command, whose defaults stand for fields added since, and `schemas.py::facts_of` turns the command into its request. A new operation type or a new optional field needs its way back there. Sent as `replace`, the facts take the steps above like any others. So the payload, the legs and the balances come out the same, a `buy` still opens a new lot, and lots that no one named are attributed again.

Since balances are derived, **restating** a balance just means checking it again. The original revision and its reason stay attached and visible, as does any `evidence` in its payload. Each revision records its source, its owner or an import, and an import's evidence links to the operation ([data-model.md](data-model.md#ledger)).

## Invariants

The invariants are checked after the writes, inside the same transaction, from the earliest affected date onwards (`ledger/core/invariants.py`):

| Invariant | Violation |
|---|---|
| The end-of-day quantity is ≥ 0 for every (holder, asset, bucket). Available fiat is exempt when the account has `allow_negative`. | `409 insufficient_quantity`, with holder, asset, bucket, date and shortfall |
| The end-of-day portion of every (lot, holder) is ≥ 0 | `409 lot_not_available` |
| A correction or void must not remove units that later lot allocations depend on | `409 lot_allocation_conflict`, listing the dependent operation IDs |

A posting checks each (account, asset, bucket) its legs are at, after it has written them (`refuse_shortfall`). It reads each bucket's net per day from its earliest day on, and the earlier legs as two totals per bucket: those the anchor holds, and the rest (`repository.daily_nets`). For a posting on 0001-01-01 nothing is earlier. It refuses a day that ends below zero and lower than it would without the posting. So days before its first leg are never refused, and a holding that is already short, such as one written before this check existed, can still take a credit. A debit that deepens a later shortfall is refused, with that day's whole lack. A `restrict` or `release` dated on or before the anchor changes how the anchor splits among the buckets ([ledger mode](#ledger-mode)), so it is compared with that split undone too: blocking units of an opening that a later debit spent is refused on the debit's day. Some buckets are never checked (`checked_buckets`):
- every bucket of a snapshot-mode account's holding, because its balance never comes from its legs ([snapshot mode](#snapshot-mode)). So a `restrict` or `release` there is never refused either.
- the `available` fiat at an account with `allow_negative`, such as an overdraft or margin account. Its `blocked` fiat is still checked, so it can't release more than it has blocked, and any other asset there is checked in full.
- a transit holder's, because it holds only what its own transfer sent

A refused posting rolls back, and the error names the first short (account, asset, bucket) by ID, with the day and the missing quantity ([api.md](api.md#errors)).

A posting's balances start from the holding's anchor: its active opening, or its opening day (`select_anchor`). A posting never moves an anchor, so it reads each holding's active opening once (`repository.active_openings`), for attribution and every check after its writes alike.

Only end-of-day values are checked, so the order of movements within a day never matters. Days before the earliest affected date are not checked again, because the change leaves them as they were. A posting never moves an anchor, so the anchor's own day isn't checked with it.

A snapshot that moves the anchor changes every balance after it ([recording snapshots](#recording-snapshots)). `refuse_anchor_shortfall` checks each checked bucket of the holding on the anchor's own day (`anchor_shortfall`) and on each later day a movement is booked, the only days a shortfall can begin. As for a posting, a day is refused when it ends below zero and lower than it did under the previous anchor. So a holding that was already short, such as one written before postings were checked, can still take a correction that leaves it as short or less. A day before the previous anchor had no balance, so any shortfall there is new. The first short bucket by name gets `409 insufficient_quantity`, with all its day lacks, and nothing is recorded. The buckets are those `checked_buckets` names, so a snapshot-mode account is never checked, and an `allow_negative` account may open its available fiat below zero.

A moved anchor also changes what the lots there may hold, because an opening counts as a leg of no lot on its day ([what an opening holds](#lots-and-cost-lineage)). `anchor_lot_conflicts` runs `lot_overdrafts` and `unsettled_inferences` again from the earlier of the old and new anchors' days, where the history first differs. A draw now beyond what its lot could still hold, or a single candidate that the opening's units of no lot now rule out, gets `409 lot_allocation_conflict`, naming those operations, and nothing is recorded. Cash is in no lot, and a snapshot-mode account's legs never say what it holds, so neither is checked.

A posting also checks the lots at each account and asset it has a leg at, after it has written them, from its earliest leg there on (`posting_handler`, with `lot_overdrafts` and `unsettled_inferences`):
- **Lot bound.** A lot's bound at an account is its allocations to date. At the end of a day units left the account with no lot named, if its lots' bounds then add up to more than it holds, those lots together are capped at what it holds: the units that left may have been any of theirs (`SharedCaps`). The account's legs must say what it holds. Named allocations afterwards keep the cap up to date, so two lots can't both claim the same surviving units, and only another day units leave unnamed adds a cap. A day a draw leaves a lot's bound, or a cap it is in, below zero is refused. If the posting itself draws, it gets `409 lot_not_available`, so `lots[]` can't name more of a lot than the source could still hold. If a later operation draws, the posting gets `409 lot_allocation_conflict`, naming it.
- **Single candidates.** Each day's `single_candidate` draws at that account, dated on or after the posting's leg, are attributed again together, against the history with the posting in it and their own lots set aside: one draw's inference can't vouch for another's, as both may have taken either lot. If their lot is no longer the only one they could be, the posting gets `409 lot_allocation_conflict`, naming the other operations among them.

Moves between buckets are left out of both checks. Each check returns at once when the posting has nothing it could fail: no named draw from the posting's day on, or no single-candidate draw.

A transit holder's portion comes only from its own transfer, so it isn't checked.

An overdraft names the operations that draw on the lot (a negative allocation) on a day its bound or a cap it is in ends below zero, each once (`LotOverdraft`). A day that stays below zero with no draw adds none: the overdraft began on an earlier day, one that had a draw. `lot_allocation_conflict` lists them as the dependent operations.

### Deferred checks

An import commit posts a statement one item at a time, and only the end of the batch has to hold. A statement may list a payment above the credit that covers it, and an adopted opening may need credits that come later in the same statement. An older statement's purchase may leave a recorded sale two lots it could be of, until the same statement's sale takes its own lot away again. So `post_operation`, `correct_operation` and `record_snapshot` take an optional `DeferredChecks`, and `posting_handler.refuse_deferred` runs all they put off, once, after the last item. It checks the balances first and then the lots, as a posting by hand does.
- **Balances.** Each posting adds its legs, and the anchor its holdings had before the batch. The check compares each touched holding with what it was before the whole batch: its earlier anchor and its earlier legs. A day that ends below zero, and lower than it did, gets `409 insufficient_quantity`. If the batch moved the anchor, every checked bucket is compared, on every day.
- **Lots.** `lot_conflicts` checks every draw of each touched holding, the recorded ones and the batch's own, from the first day the batch changed there: that of its earliest leg, or of either anchor if it moved the anchor. A draw beyond what its lot could still hold, or a single candidate that isn't the only lot any more, gets `409 lot_allocation_conflict`.
- **The lots of a draw** are still named as it is posted, so the batch is posted in an order where a draw follows what its lots may come from ([posting order](import-pipeline.md#posting-order)).
- **An opening is judged by the whole batch**, adopted by it or recorded before it. Whether the legs explain what it holds decides which draws up to its day have a single candidate. The commit works that out before it posts anything, for the opening that will anchor each holding after the batch ([posting order](import-pipeline.md#posting-order)). `DeferredChecks.unexplained` carries what the legs don't explain to each posting, which never judges an opening by the legs that are in by then.

Without `DeferredChecks`, as in manual entry, each posting is checked as it is written, and an opening is judged by the legs recorded so far.

## Concurrency and locking

- A read that takes several statements runs in a **REPEATABLE READ** transaction, `owner_transaction(owner, isolation="REPEATABLE READ")`, so every statement sees the state its first one saw: `GET /positions` and `GET /lots`, which read legs and snapshots, `GET /balance-snapshots`, which reads snapshots and legs, and `GET /imports/{id}/items`, which reads the items, their evidence and the accounts they name. Such a transaction only reads. A posting or a snapshot reads under its accounts' locks instead, so the rows it reads stay as they are.
- Isolation level is otherwise **READ COMMITTED**, set on the engine (`db/engine.py`) whatever the server's default, with explicit row locks taken in one **global order**:

  `import_jobs → operations (by id) → accounts (by id) → lots (by id)`

- Locks use `SELECT … ORDER BY id FOR NO KEY UPDATE`. This does not conflict with the `KEY SHARE` locks that foreign-key checks take.
- `ledger/locking.py` owns the order. `post_operation` calls `lock_for_posting` with the plan's accounts as soon as it has planned the command, before it reads them or writes anything. A charge that names a [related operation](#related-operations) locks that operation first, with `lock_operations`. `correct_operation` first locks the operation, and the one its replacement relates to, with `lock_operations`, then calls `lock_for_posting` with the accounts and lots both revisions touch ([corrections](#corrections)).
- Two corrections of one operation take turns on its lock. The second then reads the revision the first committed, so it gets `409 stale_revision`.
- An `Idempotency-Key` is claimed before any lock is taken ([idempotency](#idempotency)). A duplicate request waits on the key and holds no lock meanwhile.
- The missing fiat assets of a command come next, before any row is locked. All its currencies go to `ensure_fiat_assets` in **one call** (`ledger/service.py::_fiat_assets`), which creates them in the order of their codes. A second command that needs one of them waits at the unique index until the first ends. With a call for each currency, an exchange of USD to GEL and one of GEL to USD could each wait for the other.
- Two writers that touch the same account are serialised on that account's lock. The second writer re-reads the committed state before it checks invariants. Of two debits that together exceed the available units, one succeeds and the other gets `409` (A09).
- An import commit computes up front the union of everything it will touch, and locks it all in the same order. That rules out deadlocks between an import commit and manual posting. It creates its missing fiat assets before it locks an account, as manual posting does.

## Idempotency

`Idempotency-Key` is supported on `POST /operations`, `POST /operations/{id}/corrections` and `POST /imports/{id}/commit` ([ADR-0013](decisions/0013-idempotency-in-write-transaction.md)).

1. At the start of the write transaction:

   `INSERT INTO idempotency_keys (owner_id, method, resource, key, fingerprint) … ON CONFLICT DO NOTHING`

   The resource is the method plus the concrete path, for example `POST /operations/0193…/corrections`. The fingerprint is the SHA-256 of the body as the API validated it, written as JSON with sorted keys and no whitespace (`ledger/idempotency.py::fingerprint`). So key order and whitespace never change it, and leaving out an optional field is the same body as sending its default. A field a request gained later is left out of that body while it is empty, so a key stored before it existed still matches: a transfer's `lots` (`TransferRequest`), and the `currency` beside an `asset_id` (`CashCurrency` in `api/schemas.py`). `cash_in` and `cash_out` always had both, so theirs stay in it, `null` included. `tests/unit/ledger/test_request_fingerprint.py` holds the fingerprint of a full body of each type as it was before `currency` came.
2. **If the row was inserted**, the command runs. Its status and response body are written to the same row before `COMMIT`.
3. **If the row already existed**, compare fingerprints:
   - Same body: replay the stored status and body, with the header `Idempotent-Replayed: true`.
   - Different body: return `409 idempotency_key_reused`.
4. **Concurrent identical requests.** The second insert waits on the unique index until the first transaction finishes. It then sees the conflict and replays the stored response. The two requests produce one record.
5. **Rollback.** If the first transaction rolls back, its key row disappears with it. A refused command rolls back too, whether it got `404`, `409` or `422`, so only a command that succeeded leaves a key. A retry then runs the command normally.

Keys are scoped by owner, because `owner_id` is part of the primary key. Alice and Boris can use the same key without affecting each other (A12).

## Valuation and report currency

The valuation logic lives in `portfolio/core/valuation.py`. The quotes are indexed once per report (`index_market`): each asset's latest quote on or before `as_of`, and each currency's latest FX quote into `R` then, read in one pass. For each position `(holder, asset, quantity)` and a report currency `R`, `value_holding` takes these steps in order:

1. If the quantity is `null`, add the position to `unvalued` with `unknown_quantity`.
2. If the quantity is `0`, and so is its available part (`holds_nothing`), its value is `0`. No price is needed. An `allow_negative` account can net a quantity of `0` from available units below zero and blocked ones above it: those still need a price.
3. If the asset is the fiat currency `R`, the factor is `1`.
4. A fiat asset in another currency `C` is its own price: one unit of `C`. Any other asset takes its latest quote with `quoted_on ≤ as_of`. Of the quotes of that day, one in `R` is preferred, then the latest `recorded_at`, then the greatest ID. If no quote exists, add the position to `unvalued` with `missing_price`.
5. If that price is in currency `C ≠ R`, convert `C → R` using the latest dated FX quote on or before `as_of`. Either a direct quote (fiat `C` priced in `R`) or an inverse one (fiat `R` priced in `C`) works. Of two on one day, the later `recorded_at` wins, then the greater ID. If neither exists, add the position to `unvalued` with `missing_fx_rate`. The latest quote stands: an earlier one in a currency that converts never replaces it.

   v1 has one FX step at most and no multi-hop triangulation. Cash in `C` is never converted through a third currency, so a quote of GEL in EUR never values GEL in USD.

A value stays exact until the response is built: each position's value, and the totals (`total_valuations`), are `fractions.Fraction`s, which the stored `Decimal` quantities and prices convert to exactly. An inverse rate divides, and no decimal precision holds every quotient: rounding each one would make a total depend on how its holdings are split between accounts, and the quotients of several rates could sum past a half-cent that their exact values reach.

A later quote never changes an earlier report: a quote dated after `as_of` is never read. `portfolio/repository.py::latest_quotes` reads the latest quote on or before `as_of` of each asset in each currency, which is all a valuation on that day can choose from.

The response contains:
- `known_total`: the sum of every valued position, including blocked, restricted and in-transit value (`total_valuations`).
- `available_known_total`: the value of the `available` portion only.
- `coverage`: `complete` when `unvalued` is empty, otherwise `partial`.
- `unvalued`: each position with no value, `{account_id, operation_id, asset_id, reason}`. Units in transit have no account: `account_id` is `null` and `operation_id` names their transfer.
- `quotes_used`: each quote applied, deduplicated, as `{asset_id, quote_currency, price, date, source}`, by asset, currency and date (`quotes_used`). This includes any FX step from a security's quote currency.
- `holdings`, only when asked for: every position with its own value and that of its `available` part, or the reason it has none, its group's key, and its [latest statement](#statement-checkpoints) ([api.md](api.md#ledger-and-portfolio)).
- Rounding to the minor units of `R` (`ROUND_HALF_EVEN`) happens only when the response is built (`round_to_minor_units`), for the totals, for each group's, and for each holding's value on its own. A total is rounded once, from the exact sum, so the rounded values may not add up to it: three holdings worth a third of a dollar each show 0.33, and their total is 1.00. A currency whose minor units ISO 4217 doesn't state, such as gold (`XAU`), is rounded to 18 places, the scale a quantity is stored at. The exact total is rounded to a whole number of minor units, so a total of any size rounds, and one that rounds to zero is `0`, never `-0`.

**Groups.** `group_by` adds the totals of each group (`portfolio/core/grouping.py`). `group_key` places each position:

| `group_by` | Key |
|---|---|
| `account_kind` | The account's `kind` |
| `institution` | The account's `institution_id` |
| `country` | The account's `custody_country`, or else its institution's `country` |
| `currency` | The currency the position is priced in before any FX step: a fiat asset's own, or its latest quote's, whether its quantity is known or not. A position of unknown quantity then makes its currency's group `partial`. `null` for any other asset that no quote prices. |

Units in transit are at no account, so every key but `currency` is `null` for them. An account without an institution has the `null` institution key, and the `null` country key unless it states a `custody_country`, as a self-custody wallet may. A position of nothing, with nothing available (`holds_nothing`, step 2), joins no group: it adds nothing to a total, and needs no price to have a currency. In `holdings` it still has its key, which `groups` may not have. `group_valuations` totals each key's positions as above, with its own `coverage`, ordered by key, `null` last.

**Report currency.**
- `?currency=XXX` overrides the default for one request. Otherwise the owner's saved `display_currency` is used.
- An unknown code returns `422 unknown_currency`.
- `PATCH /settings {"display_currency": …}` changes the default for every later request, including reports on past dates. Those are valued with quotes as of the requested date.
- Original quantities and currencies, `spending_currency` and `goal_currency` never change because of a report.

## Worked examples

All amounts and dates are synthetic fixtures from [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria).

### A01 — Bank A

**Setup.**
- Institution: Bank A (GE).
- Accounts:
  - *Current*: kind `bank`, currencies USD and GEL.
  - *Deposit 41*: kind `term_deposit`, GEL, `opened_on` 2026-10-02.
- Openings on 2026-09-30: Current/USD 1000 and Current/GEL 0.
- Deposit terms version effective 2026-10-02, with an expected payment of **80 GEL** in `deposit_expected_payments`.

| Operation | Holder | Asset | Quantity | `effective_on` |
|---|---|---|---|---|
| `fx` | Current | USD | −1000 | 2026-10-01 |
| `fx` | Current | GEL | +2700 | 2026-10-01 |
| `transfer` (same day) | Current | GEL | −2000 | 2026-10-02 |
| `transfer` | Deposit 41 | GEL | +2000 | 2026-10-02 |
| `interest` | Deposit 41 | GEL | +20 | 2026-10-31 |

The deposit's anchor is an implicit zero at the end of 2026-10-01.

**Result as of 2026-10-31.**
- Current/USD: 1000 − 1000 = **0**
- Current/GEL: 0 + 2700 − 2000 = **700**
- Deposit/GEL: 0 + 2000 + 20 = **2020**

`GET /portfolio/summary?as_of=2026-10-31&currency=GEL` returns `known_total: "2720.00"`:
- USD has quantity zero, so no quote is needed.
- GEL has a factor of 1.

The ledger holds exactly one FX conversion, one internal transfer and 20 GEL of income. The 80 GEL is stored only with the terms.

### A02 — Broker B → Broker C → Broker D

**Setup.**
- A `cash_in` of RUB at Broker B.
- A `buy` of 10 shares X at Broker B on 2024-06-03 for 1000 RUB, with no fees. This creates lot **L1** (10 units, cost 1000 RUB).
- A transfer Broker B → Broker C, sent 2024-06-05 and received 2024-06-10. L1 is attributed as the only candidate.
- **T2**: a transfer of 4 units Broker C → Broker D, `sent_on` 2024-06-11, `received_on` 2024-06-13, `lots: [{L1, 4}]`.
- A `restrict` of 2 units at Broker C on 2024-06-14.

| Movement | Date | Broker C available | Broker C blocked | Transit (T2) | Broker D |
|---|---|---|---|---|---|
| state after 06-10 | | 10 | 0 | 0 | 0 |
| T2: −4 Broker C, +4 transit | 06-11 | 6 | 0 | 4 | 0 |
| **end of 06-12** | | **6** | 0 | **4** | **0** |
| T2: −4 transit, +4 Broker D | 06-13 | 6 | 0 | 0 | 4 |
| restrict: −2 available, +2 blocked | 06-14 | **4** | **2** | 0 | **4** |

**Result.**
- The total is 10 on every date.
- `GET /lots?as_of=2024-06-14&asset_id=X` returns L1 twice:
  - at Broker C: 6 units, attributable cost 600 RUB
  - at Broker D: 4 units, attributable cost **1000 × 4 / 10 = 400 RUB**

  Both portions point to the original `buy` operation on 2024-06-03.

### A03 — Pension (snapshot mode)

**Setup.**
- A `pension` account with no institution and no balance, `tracking_mode: snapshot`.
- Statements: **75,000 RUB** on 2026-03-31 and **78,000 RUB** on 2026-09-30.

| `as_of` | Result |
|---|---|
| 2026-02-28 | `quantity: null` and `reason: unknown_quantity`. The summary shows `coverage: partial`. |
| 2026-06-30 | 75,000 RUB, `observed_on` 2026-03-31, with its source |
| 2026-10-31 | 78,000 RUB, `observed_on` 2026-09-30, with its source |

`GET /operations?account_id=<pension>` returns nothing. The difference of 3,000 RUB does not create income.

### A04 — Crypto transfer with network fee

**Setup.**
- Wallet A has an opening of 1 ETH.
- A same-day `transfer` sends 0.400 ETH from A to B, with `fees: [{account_id: A, asset_id: ETH, quantity: "0.005"}]`.

| Holder | Legs | Balance |
|---|---|---|
| A | +1 (opening), −0.400, −0.005 (fee) | **0.595** |
| B | +0.400 | **0.400** |

**Result.**
- The total is **0.995 ETH**.
- `PATCH /accounts/B {"label": "Cold wallet"}` changes only the label. B keeps its ID.
- `GET /operations?account_id=B` still returns the transfer, with its fee leg.

### A05 — Backfill and adopting an earlier anchor

1. Record an opening **S1** of 100 GEL at 2026-09-30, then a `cash_in` of +20 GEL on 2026-10-01. The balance at 10-01 is 100 + 20 = **120**.
2. Bring in the older history: a zero balance at 2026-08-31, and the original +100 GEL credit on 2026-09-15.
   - The +100 credit is posted first. It falls on or before S1's date, so it does not change the balance: S1 already includes it.
   - The zero balance is recorded with `adopt_as_opening: true`. This creates the new opening **S2** (0 at 08-31) and a checkpoint **S1′** (100 at 09-30, superseding S1, reason `demoted_by_backfill`).
3. After adoption, the balance at 10-01 is 0 + 100 + 20 = **120**. S1′ reconciles: calculated 100, stated 100, difference 0.
4. A statement of **125** dated 2026-10-01 reports calculated **120**, stated 125, difference **+5**.

### A06 — Changing the display currency

**Setup.**
- Alice holds 100 USD and 270 GEL, plus a pension account whose balance is unknown.
- There is a quote for USD priced in GEL at **2.70**, dated 2026-10-31. A later quote of 2.75, dated 2026-11-01, is also present and must be excluded.
- Alice's settings: display USD, goal USD, spending RUB.
- Boris displays CAD.

| Request on 2026-10-31 | Calculation | `known_total` |
|---|---|---|
| Default, before the change (USD) | 100 + 270 / 2.70 (inverse of the USD→GEL quote) | **200.00 USD** |
| `PATCH /settings {"display_currency":"GEL"}`, then sign in again, then the default request (GEL) | 100 × 2.70 + 270 | **540.00 GEL** |
| `?currency=USD` | same as the first row | **200.00 USD** |
| Default request again | still GEL | **540.00 GEL** |

**Result.**
- Every report has `coverage: partial` and lists the pension account in `unvalued` with `unknown_quantity`.
- `available_known_total` equals `known_total`.
- These stay unchanged: the native balances (100 USD and 270 GEL), the goal currency USD, the spending currency RUB, and Boris's CAD preference.

## Pure core functions

| Module | Function | Used by |
|---|---|---|
| `ledger/core/posting.py` | `plan_cash_in`, `plan_cash_out`, `plan_transfer`, `plan_fx`, `plan_buy`, `plan_sell`, `plan_interest`, `plan_dividend`, `plan_fee`, `plan_tax_withheld`, `plan_restrict`, `plan_release`, `refuse_outside_open_days`, `refuse_fiat_trade`, `name_new_lots`, `attribute_draws` | `posting_handler.post_operation` |
| `ledger/core/balances.py` | `select_anchor`, `bucket_anchor`, `balance_as_of`, `balances_on`, `bucket_balances_as_of`, `end_of_day_balances`, `reconcile_checkpoint`, `reconcile_checkpoints`, `snapshot_mode_balance`, `statement_checkpoints`, `latest_checkpoint`, `admit_snapshot`, `adopt_earlier_opening`, `active_snapshots` | positions, summary, snapshots, import checks, invariants |
| `ledger/core/lots.py` | `attribute_lots`, `attributable_cost`, `lot_portions_as_of`, `anchor_leg`, `measures_holdings` | posting, `GET /lots` |
| `ledger/core/invariants.py` | `refuse_shortfall`, `checked_buckets`, `lot_overdrafts`, `unsettled_inferences` | posting, corrections |
| `ledger/core/invariants.py` | `refuse_anchor_shortfall`, `anchor_lot_conflicts`, `first_negative_end_of_day`, `anchor_shortfall`, `lot_overdrafts`, `unsettled_inferences` | snapshots |
| `ledger/core/invariants.py` | `refuse_shortfall`, `lot_conflicts` | [deferred checks](#deferred-checks) |
| `ledger/core/corrections.py` | `refuse_stale_revision`, `earliest_changed_date` | corrections |
| `ledger/core/links.py` | `booked_component` | posting, corrections |
| `portfolio/core/availability.py` | `derived_restriction`, `availability_breakdown` | `GET /positions`, summary |
| `portfolio/core/valuation.py` | `index_market`, `value_holding`, `holds_nothing`, `total_valuations`, `quotes_used`, `round_to_minor_units` | `GET /portfolio/summary` |
| `portfolio/core/grouping.py` | `group_key`, `group_valuations` | `group_by` |
