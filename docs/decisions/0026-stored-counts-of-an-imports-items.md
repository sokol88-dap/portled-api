# ADR-0026: Which items are clear, and an import's item counts, are stored

- **Status:** Accepted, 2026-12-24
- **Impact:** routine
- **Decided by:** architect

## Context

The list of imports has to say how many items each import has, and how many of them need a decision. A client also has to page through only the items that need one. An item needs none when it is decided or **clear**: the commit would take its proposal ([import-pipeline.md](../import-pipeline.md#review)). Whether an item is clear depends on its own proposal, its blocking issues and its re-extraction, and on the same of the leg its proposal joins it to.

A page of the list holds up to 200 imports, and one extraction attempt up to 500,000 items. The partner of a joined item may be on another page. The commit applies the rule in Python, in `imports/core/commit.py::units`.

The inputs of the rule change at few places: a completion, a review change, a refused commit that matches again, and a commit. Each holds the import's lock, and reads the items of the whole draft already.

## Decision

- **The rule is one pure function in `imports/core`.** The commit's `units` calls it, and so does the function below. Nothing else says what clear means.
- **One repository function stores its result**, at the end of each of those transactions, from the items as they are then:
  - `draft_items.is_clear`, written only where it changed. Its answer is the items that changed, which a review change reports as affected.
  - `import_attempts.item_counts`: `total`, `clear`, `needs_decision` and `decided`. The last three add up to `total`. It is `NULL` until the attempt completes.

  So both commit with the change that moved them.
- **Reading never applies the rule.** An item shows its column. An item needs a decision when it is pending and not clear, which is a condition on two columns, so the filter pages like any other. A partial index holds just those items. The list of imports reads the counts from the attempt's row, which it joins already, and reads no item.
- **The period is stored beside the counts** when the attempt completes, as `period_start` and `period_end`. Until now the document's stated period was received and dropped.
- The migration fills in the attempts completed before it, with the rule written once in SQL. That copy belongs to the revision, as reference data does, and a test compares its result with the function's.

## Consequences

- The list costs the same whatever the size of the statements in it, and a page of the items that need a decision costs the same wherever they stand in the statement.
- A new place that changes a proposal, an issue or a decision has to call the function too. A test works out every item again after every kind of change, so a forgotten place fails.
- What is stored says what the last matching found. The owner's records may have changed since, so a commit can still refuse an item that was clear, as it does today ([Outdated proposals](../import-pipeline.md#outdated-proposals)).
- This doesn't touch [ADR-0005](0005-derived-balances.md): balances stay derived. This is about a draft, and all of it can be worked out again from the draft.

## Alternatives considered

- **Work it out when it is read, in SQL.** Nothing could go stale. But the rule would live in SQL as well as in Python, with the partner's half as a join, and a page of the list would read every item of its 200 imports.
- **Work it out when it is read, in Python.** The rule would stay in one place. A page of the items that need a decision would have to read the whole draft to find them.
- **Store only the flag, and count with an index.** The count would still grow with the items.
- **Leave the counts out of the list.** The interface would ask for each import by itself, and count its pages of items.
