---
name: writing-tests
description: How to write tests in portfolio-ledger. Tests are written first (red, green, refactor) in the right layer, using this repo's markers, fixtures and naming. The layers are unit, integration against real PostgreSQL under the runtime roles, acceptance and smoke. Use before writing implementation code, when a step's Done when names a test, when fixing a bug, or when adding or changing any test.
---

# Writing tests

`docs/testing.md` defines the layers, fixtures, markers and the acceptance matrix. This skill turns them into a procedure.

## The loop: red, green, refactor

1. **Red.** Write one test for one behaviour. Run it and watch it fail. Read the failure: the test must fail because the behaviour is missing (a failing assertion, or a missing function or route). It must not fail because of a typo, an import error in the test or a broken fixture.
2. **Green.** Write the least code that makes it pass, then run it again.
3. **Refactor.** Clean up names and duplication while the test stays green. Run the whole suite, not only the file you changed.
4. Repeat for the next behaviour.

A test that passes on its first run proves nothing. Make it fail first. If the code came before the test, revert the code, watch the test fail, then restore it.

## Pick the layer

| What you test | Layer | Where |
|---|---|---|
| Accounting rules, parsing, checks and matching, on plain values | Unit | `tests/unit/` |
| Routes, RLS, grants, definer functions, leases, idempotency and concurrency | Integration, on real PostgreSQL under the runtime roles | `tests/integration/` |
| A spec scenario A01–A15, over HTTP | Acceptance | `tests/acceptance/test_aNN_*.py` |
| The built image, and OCR inside it | Smoke (`-m smoke`) | `tests/smoke/` |

- Never use SQLite or mocks for routes, RLS or concurrency.
- Replace only what can't run in a test: the model provider (use the controlled model or `TestModel`) and the clock (use `FixedClock`).
- Write each acceptance test at the step that first delivers its behaviour, and extend it in later steps.

## Write it well

- **Name** the test after the behaviour, for example `test_boris_gets_404_for_alices_account`.
- **One behaviour per test.** Separate arrange, act and assert with blank lines.
- **Repeated cases** use `pytest.mark.parametrize`, with readable `ids`.
- **Properties over `Decimal` values** use Hypothesis, with at most 18 decimal places.
- **Isolation** is by owner, not by truncating tables. Create fresh users with `make_user` (added in step 1.1).
- **Concurrency tests** use real threads, a `threading.Barrier` and 20 repetitions, and assert on the end state. Never `sleep`.
- **Fixtures** are synthetic or anonymised. Never commit real statements. `tests/fixtures/private/` is git-ignored. Institutions have fictional names such as `Bank A` and `Broker B`, never a real bank, broker or exchange.
- **Markers:** `ocr` for tests that need Tesseract and Docling, `smoke` for tests that need a running stack. pytest runs in strict mode, so an unknown marker fails.
- **Annotations:** annotate test functions and fixtures, including `-> None`.

## Bugs

Before fixing a bug, write a test that reproduces it and fails. Keep the test after the fix.
