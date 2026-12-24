# ADR-0029: An operation shows its facts in the form a command takes

- **Status:** Accepted, 2026-12-24
- **Impact:** routine
- **Decided by:** architect

## Context

A correction's `replace` is the whole operation as it should be. A client that lets a person change one field has to send all the others back unchanged. Today it can only take them from a revision's `payload`, which is a record of the core command and not a request:
- a `buy` holds `trade_currency` as an object, and a `sell` holds `cash_asset_id` where a request takes `currency`
- a small number is written with an exponent, such as `1E-7`, which the API refuses
- a voided operation's payload is `{}`
- the contract publishes it as a free-form object

Each client would translate twelve kinds of operation, and a mistake would change a recorded fact.

## Decision

**`GET /operations/{id}` gets `facts`:** the operation in the schema that `POST /operations` takes, with its `type`.

- **It comes from the current revision's payload**, read back into its core command and from there into the request model. Assets are named by `asset_id`, except where the request has only a currency.
- **A voided operation shows the facts it stated last**, before the void. `status` says that they no longer count. So the person can record it again: as `replace`, which makes the operation active again, or as a new operation.
- **One schema.** The contract refers to the schemas of the request body. It gets no second set of them for the answer.
- **`payload` stays as it is.** It is the history, and today's clients may read it.

**Sending `facts` back as `replace` states the same facts.** The payload, the legs, the dates and the balances stay as they were. Two things follow from how corrections work, and don't change here:
- A `buy` opens a new lot with every correction ([accounting.md](../accounting.md#corrections)), so its lot gets a new ID. If a later operation draws on the old lot, the correction gets `409 lot_allocation_conflict`, whatever it changes.
- Lots that no one named are attributed again, from what the ledger holds now.

## Consequences

- A client opens an operation for correction without knowing what a payload is.
- A new operation type, or a new optional field, has to be added to the way back too. The round-trip test fails until it is.
- The answer holds the current facts twice, in two forms.

## Alternatives considered

- **Give `payload` the request's form.** Recorded history would need rewriting, or every reader would face two forms.
- **Store the request as it was sent.** Operations of before, and those an import posted, have none.
- **`null` for a voided operation.** The client would look for the last revision with a payload and translate that, which is the work this takes away.
- **A route of its own for a correction's template.** It would be a second request for what one answer can hold.
