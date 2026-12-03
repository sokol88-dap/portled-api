---
name: verifying-work
description: Requires fresh evidence before any claim that work in portfolio-ledger is done, fixed or passing. Run the checks and the Done when commands, read the full output and the exit codes, then report. Use before saying a step is complete, before committing, pushing or opening a pull request, and whenever you are about to write "should work".
---

# Verifying work

A claim without a command and its output is a guess. Run the command, read the output, then make the claim.

## The gate

For every claim:
1. Name the command that proves it.
2. Run it now, in full. A run from before your last change doesn't count.
3. Read the whole output and the exit code.
4. Only then state the result, and quote the evidence.

## What to run

- Every check in `AGENTS.md` ("Checks"), in order. From step 0.6 on, also `hadolint deploy/docker/Dockerfile`. From step 0.7 on, also `actionlint`.
- `uv run --locked pyright` covers the tests too, and reports what Pylance shows in the editor. Run it after your last edit, including edits to tests.
- Every manual Done when command in the step, such as Compose, curl or a browser flow.
- When the step touches packaging or dependencies, run the checks on a clean checkout. Copy the tracked and new files (`git ls-files -co --exclude-standard`) to a temporary directory without `.venv`, and run the checks there.
- For a bug fix, revert the fix and see the regression test fail. Then restore the fix and see the test pass.

## Read the output carefully

| Claim | Evidence that counts | Not evidence |
|---|---|---|
| Tests pass | `N passed`, with 0 failed, 0 errors and exit code 0 | "The file I changed passes" |
| Types are clean | `Success: no issues found` from `mypy src` and from `mypy tests`, and `0 errors, 0 warnings, 0 informations` from Pyright | Ruff passing, or `mypy src` alone, which skips the tests |
| Lint and format are clean | `All checks passed!` and `… already formatted` | No warnings in the editor |
| The feature works | The real output of the Done when command | "The code looks right" |
| Skipped tests are acceptable | Each skip has a known reason, such as no Tesseract or no running stack | Skips nobody looked at |

## Red flags

- Writing "should", "probably", "looks good" or "Done!" before running anything.
- Claiming success for a check you didn't run.
- Reporting a partial run as a full one.

If a check can't run here, for example without Docker or network access, say so plainly and name what remains unverified.
