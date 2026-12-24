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
| Accounting rules, parsing, checks and matching, token validation, on plain values | Unit | `tests/unit/` |
| Routes, RLS, grants, definer functions, the signing keys over HTTP, provisioning, uploads and downloads, the internal job API, leases, idempotency and concurrency | Integration, on real PostgreSQL under the runtime roles and a real S3-compatible store | `tests/integration/` |
| That the internal API and its YAML contract agree, and that the public contract file is the one of the code | Contract | `tests/contract/` |
| A spec scenario A01–A16, over HTTP | Acceptance | `tests/acceptance/test_aNN_*.py` |
| The built image with Keycloak, sign-in end to end, what survives a restart, and once step 4.2 is done, extraction with the extractor's pinned image | Smoke (`-m smoke`) | `tests/smoke/` |

- Never use SQLite or mocks for routes, RLS or concurrency.
- Replace only what can't run in a test: the extraction service (use the controlled extractor, which drives the real internal API, [testing.md](../../../docs/testing.md#controlled-extractor)), the clock (use `FixedClock`), and Keycloak, outside the smoke tests (use the stand-in `identity_provider`, which signs real tokens and serves real HTTP, [testing.md](../../../docs/testing.md#identity-provider)). Never mock the object store: use the fixture's real one.
- A route test sends a token from `identity_provider.access_token(...)` or `identity_provider.bearer(...)`. Test each refusal through the API too: no token, an invalid token, a missing role, a disabled user.
- Write each acceptance test at the step that first delivers its behaviour, and extend it in later steps.

## Write it well

- **Name** the test after the behaviour, for example `test_boris_gets_404_for_alices_account`.
- **One behaviour per test.** Separate arrange, act and assert with blank lines.
- **Repeated cases** use `pytest.mark.parametrize`, with readable `ids`.
- **Properties over `Decimal` values** use Hypothesis, with at most 18 decimal places.
- **Isolation** is by owner, not by truncating tables. Create fresh users with `make_user`, which provisions a new identity, or with a token for a new subject. An endpoint that reads or writes private data has a test where Boris's token gets `404` for Alice's record.
- **Async.** A test that touches the database is `async def`, and awaits `make_user` and the services. Never share an engine with an app under `TestClient`, which runs on a loop of its own ([testing.md](../../../docs/testing.md#async-tests)).
- **Concurrency tests** race asyncio tasks released by an `asyncio.Barrier` on the role engines, or threads released by a `threading.Barrier` over HTTP. They repeat 20 times and assert on the end state. Never `sleep`.
- **Fixtures** are synthetic or anonymised. Never commit real statements. `tests/fixtures/private/` is git-ignored. Institutions have fictional names such as `Bank A` and `Broker B`, never a real bank, broker or exchange.
- **Markers:** `smoke` for tests that need a running stack. pytest runs in strict mode, so an unknown marker fails. OCR tests belong to the extractor's repository.
- **Leases** are tested by moving the `FixedClock` past `expires_at`, never by sleeping. A recovery test stops the controlled extractor, forgets its token or drops a response, then checks the end state.
- **Annotations:** annotate test functions and fixtures, including `-> None`.

## Bugs

Before fixing a bug, write a test that reproduces it and fails. Keep the test after the fix.
