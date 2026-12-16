---
name: debugging-issues
description: Finds the root cause of a failing test, a failing check, a CI failure or unexpected behaviour in portfolio-ledger before any fix is written. Use when something fails or behaves differently from what the docs say, and especially after a first fix didn't work.
---

# Debugging issues

Fix causes, not symptoms. A guessed fix that turns a test green usually just moves the bug.

## 1. Investigate before changing anything

- Read the whole error, the traceback and the exit code. Note the first failure, not the last one.
- Reproduce it with the smallest command you can, such as one test node or one curl call.
- Check what changed: `git diff`, `git log -5`, the lockfile and the environment.
- Trace the bad value back to where it first went wrong. If needed, add temporary logging at each layer boundary (route, service, repository, database). Remove it afterwards.

## 2. Compare with code that works

Find similar code, or a similar test, that passes. List every difference between the two, however small.

## 3. Test one hypothesis at a time

State the hypothesis, for example "the owner context is missing because the session was opened outside `owner_transaction`". Make the smallest change that tests it, and run. If the hypothesis was wrong, revert that change before trying the next one.

## 4. Fix

- Write a test that reproduces the bug and fails (`writing-tests`).
- Make one fix, at the root cause. Run the full suite.
- After three failed fixes, stop. Either the design or your understanding of it is wrong. Explain what you tried, and ask.

## Known traps in this repo

| Symptom | Check first |
|---|---|
| A query returns no rows, or an insert fails the RLS policy | The session came from `owner_transaction`, and the test uses a runtime-role engine, not the superuser. |
| Rows from another owner appear | A pooled connection reused without the transaction-local `set_config`, or a superuser or `BYPASSRLS` role in use. |
| A `Decimal` result is off in the last digits | Arithmetic outside `LEDGER_CONTEXT`, a valuation that leaves exact `Fraction`s before its total is rounded, a `float` that crept in, or rounding before the response is built. |
| A migration fails with `deadlock detected`, and one process waits for `ShareLock on transaction` | A vacuum holds a table whose grants the migration changed earlier in its transaction. The vacuum waits for the migration to update the table's `pg_class` row, and a later step of the migration waits for the vacuum. Lock the table before the `GRANT` or `REVOKE`, as revision 0016's downgrade does. |
| A concurrency test is flaky | A timing assumption or a `sleep`. Release the tasks or threads with a `Barrier` and assert on the end state instead. |
| "attached to a different loop", or "another operation is in progress" | An engine used on two event loops: a pooled connection belongs to the loop that opened it. A test engine must not reach an app under `TestClient` ([testing.md](../../../docs/testing.md#async-tests)). |
| A coroutine where a value was expected, or "was never awaited" | A call to a repository, service or `make_user` without `await`. |
| `uv` refuses to run | The installed uv isn't the version in `[tool.uv] required-version`. |
| Integration tests can't start | Docker isn't running, and no `PORTLED_TEST_DATABASE__*` variable is set. A `test_database` validation error means only some are set: give at least `__HOST` and `__PASSWORD`. |

Never weaken a test, add a broad `except`, or add a `# type: ignore` to make a failure go away.
