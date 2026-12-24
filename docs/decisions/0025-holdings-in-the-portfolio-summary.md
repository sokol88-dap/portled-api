# ADR-0025: The portfolio summary returns each holding with its value, when asked

- **Status:** Accepted, 2026-12-24
- **Impact:** routine
- **Decided by:** architect

## Context

`GET /portfolio/summary` returns totals, group totals and the holdings with no value. It never says what one holding is worth. `GET /positions` lists every holding, without a value.

The web interface shows every holding in its group, with its own units, its value in the report currency, what is blocked or restricted, and the statement it comes from. It also shows whether the latest statement agrees. To do that from today's answers, a client would have to repeat the valuation and the grouping rules, pick each holding's statement out of a list of all of them, and join three reads that may see three states of the ledger. System rule: what two clients would have to agree on belongs to this service.

The summary already values every position in one `REPEATABLE READ` transaction, and throws the single values away once they are added up.

## Decision

**`GET /portfolio/summary` takes `holdings`, a boolean, `false` by default.** Without it the answer is byte for byte today's. With `holdings=true` the answer also has `holdings`, a list.

**An entry is an entry of `GET /positions`, with five more fields:**

| Field | Value |
|---|---|
| `holder`, `asset_id`, `quantity`, `availability`, `history_status`, `observation` | As in `GET /positions` |
| `value` | The holding's value in the report currency, or `null` |
| `available_value` | The value of its `available` part, or `null` |
| `reason` | `null`, or why it has no value: `unknown_quantity`, `missing_price` or `missing_fx_rate`, as in `unvalued` |
| `group_key` | Its key in the chosen `group_by`. `null` where the group's key is `null`, and always without `group_by`. |
| `statement` | The latest active statement dated on or before `as_of`: `{id, observed_on, document_date, source, reconciliation}`, with the API's own `reconciliation` `{calculated, stated, difference, history_status}`. `null` without one, in transit, and at a snapshot-mode account, whose balance is a statement and stands in `observation`. |

- **All positions, in their order.** The list holds exactly what `GET /positions` lists for `as_of`, by holder, then asset. The client orders and folds them for its screen.
- **A holding of nothing is listed**, with the value `0` and its `group_key`. A statement may contradict that zero, and the owner must see it. It still joins no group ([accounting.md](../accounting.md#valuation-and-report-currency)), so its key may be one that `groups` doesn't have. `group_key` is `null` by `currency` for an asset that no quote prices.
- **One reading.** The entries come from the same transaction, positions, quotes and exact values as the totals. `group_key` is the function that makes `groups`. A statement is reconciled with the legs and the anchor that its position is worked out from, by the function that `GET /balance-snapshots` uses.
- **Only the statement shown is reconciled,** one for each holding, and only when holdings are asked for. The positions need every snapshot and every leg up to `as_of` already, so no statement is sent to the database for it.
- **Rounding.** Each value is rounded on its own, half to even, to the minor units of the report currency. A total is still rounded once, from the exact sum. So the rounded values may not add up to a rounded total, and `docs/api.md` says so.
- **No pagination and no limit**, as for `GET /positions`. The totals need every position read and valued anyway, so asking for the list adds only its writing. An entry is under a kilobyte, so a few hundred holdings make some hundred kilobytes.

## Consequences

- The interface gets its main screen from one request, and holds no accounting rule.
- A sum that a person checks by hand can differ from the total by a few minor units. The interface has to say that too.
- Every asset ever held at an account stays in the list at zero, as in `GET /positions`. A client that hides them does so itself.
- `reconciliation` compares on the statement's own day, not on `as_of`. A client has to show that day beside the difference.
- `unvalued` repeats what the entries with a `reason` say. It stays, because clients that don't ask for holdings need it.

## Alternatives considered

- **A route of its own, such as `GET /portfolio/holdings`.** Its values and the summary's totals would come from two readings, and could disagree on one screen.
- **`currency` and `group_by` on `GET /positions`.** That route answers without quotes, and says nothing about money. It would need the totals too, to be of use, and become a second summary.
- **Only the identifying fields and the value in an entry.** The client would join `GET /positions` to show what is blocked and which statement a balance is from, from another reading.
- **Leave the statement to `GET /balance-snapshots`.** That route lists every statement ever recorded and reconciles each one. The client would pick the latest itself, and its difference could be of another state than the balance beside it.
- **`statement` on `GET /positions` too.** Nobody has asked for it, and it would change today's answer.
- **Always return the holdings.** Today's answer would change for every client that wants only a total.
- **Leave out holdings of nothing.** The list would be shorter, but an account whose statement contradicts a zero would vanish from the overview.
- **Adjust the rounded values until they add up.** One holding would then show an amount that isn't its value.
