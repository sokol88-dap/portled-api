# ADR-0028: A command names cash by its currency wherever it names an asset

- **Status:** Accepted, 2026-12-24
- **Impact:** routine
- **Decided by:** architect

## Context

Each owner has one fiat asset for each currency, made on first use. Only a few commands make one: an account created with `currencies`, a `cash_in` or `cash_out` with `currency`, a `buy` or `sell`, and an import's commit.

An exchange, income, a fee, a tax, an itemised fee, a balance snapshot and a quote take only `asset_id`. `POST /assets` makes no fiat asset, and an account takes no currency after it was made. So a person can't exchange into a currency they never held, or record that 1 USD was 2.70 GEL before they have used USD.

A refused command must leave nothing behind. An `Idempotency-Key` stored before a change must still replay ([ADR-0013](0013-idempotency-in-write-transaction.md)).

## Decision

**These take `currency` beside `asset_id`, exactly one of the two, as `cash_in` does:** each leg of an `fx`, `interest`, `dividend`, each disclosed component, `fee`, `tax_withheld`, an itemised fee of any operation, `POST /balance-snapshots`, and the priced asset of `POST /quotes`.

- **The currency becomes the owner's fiat asset** in the command's own transaction, made if there is none yet. A refused command rolls it back with everything else.
- **One call for the whole command.** All its currencies go to `ensure_fiat_assets` at once, before any other lock. It creates them in sorted order and meets concurrent creators at the unique index, so there is one asset per owner and currency, and no deadlock.
- **What is recorded doesn't change.** A command, a payload and an answer hold the asset's ID.
- **`currency` is left out of the dump when it isn't sent.** So the fingerprint of every body that was possible before stays the same.
- **Refusals** are those of `cash_in`: `missing` at `asset_id` for neither, `ambiguous_asset` at `asset_id` for both, and `unknown_currency` at `currency`, each under the path of its part, such as `debit.currency`.

A `transfer`, a `restrict` and a `release` keep `asset_id` only: they move units that are held already, so the asset exists.

## Consequences

- A client can name every amount of cash by its currency, and never has to look for an asset first.
- `asset_id` is no longer required in these bodies. A body that lacks it is refused by the service, after the checks of the body itself, so it is named in a second answer if another field was wrong too. `cash_in` already works that way.
- An `asset_id` and its `currency` are two ways to say one thing. The same command sent once with each, under one key, gets `409 idempotency_key_reused`.

## Alternatives considered

- **A route that returns the fiat asset of a currency and makes it if needed.** It is the smallest change to the API, and every command would stay as it is. But the asset would remain when the command that needed it is refused, and every client would make two calls where one would do.
- **Let an account take new currencies after it was made.** It would help a balance, but not a quote, and a fee or a component can be in a currency the account never holds.
- **Make a fiat asset for every currency when a user is created.** 176 assets for each person, nearly all of them never used, in every list of assets.
