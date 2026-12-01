# portled-api

This repo is the Portfolio Ledger service: a FastAPI API, a document-import worker and PostgreSQL 18 with row-level security.

- **Requirements:** `portfolio-ledger-spec-en.md` (the spec).
- **Design:** `docs/`. Start with `docs/README.md`.
- **Build order:** `docs/development-plan.md`. The work is done one step at a time.
- **Prompts for each step:** `docs/build-prompts.md`.

## Sources of truth

- The spec decides over the docs, and the docs decide over your own preferences. If two of them contradict each other, stop and ask. Don't pick one silently.
- When the docs don't cover a detail, choose the simplest option that fits them. List it under "Decisions I made" in your report.
- Use the defaults in the plan's "Open decisions" table unless the prompt overrides one.
- Never edit an accepted ADR in `docs/decisions/`. A new decision gets a new ADR, and a reversal gets one that supersedes the old ADR.

## How to do a plan step

When asked to implement step N.M:

1. From step 0.2 on, run the checks below before changing anything. If they fail, stop and report.
2. Read the step in `docs/development-plan.md`, then the doc sections it links to and the sections the prompt names. Read only the relevant sections of the long docs.
3. Write the tests from the step's **Done when** first and see them fail. Then implement until they pass.
4. Build only what this step lists. If a later step's work seems necessary, say so instead of building it.
5. Run every check, plus any manual **Done when** command (Compose, curl, hadolint).
6. If the design changed while you implemented it, update the affected doc in the same change.
7. Stop. Don't start the next step. Report:
   - the files changed
   - each **Done when** item and the command that proved it
   - "Decisions I made"
   - deviations from the docs
   - follow-ups

Don't commit, push or open pull requests unless asked.

## Checks

```bash
uv lock --check
uv sync --locked --group dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src
uv run --locked pytest            # integration tests need Docker or PORTLED_TEST_DATABASE_URL
```

From step 0.6 on, also run `hadolint Dockerfile`. From step 0.7 on, also run `actionlint`.

## Code rules

- **Layout.** Follow `docs/architecture.md#source-layout`. Routes parse the request, call one service function and build the response.
- **Pure core.** Code in `core/` packages imports nothing but `common`, the stdlib and pydantic. `tests/unit/test_architecture.py` enforces this.
- **Numbers.**
  - Money, quantities, prices and rates are `Decimal`, computed in `common.decimals.LEDGER_CONTEXT`.
  - The database type is `NUMERIC(38,18)`. The API uses decimal strings.
  - Never use `float`.
- **Owner context.** Every database session comes from `owner_transaction(owner_id)` or `system_transaction()`.
  - Never set `app.owner_id` any other way.
  - Never take an owner ID from the client.
- **Private tables.** Each one has `owner_id`, `UNIQUE (owner_id, id)` and composite foreign keys. Its migration calls `enable_owner_rls()` and `grant_runtime()`.
- **Postings.** Every ledger posting goes through `ledger/posting_handler.py`.
- **IDs.** Use UUIDv7 (`common.ids.new_id`).
- **Migrations.** Each schema change is one Alembic revision with a working downgrade. RLS, grants and functions are hand-written DDL.
- **Tests.**
  - Routes, RLS and concurrency are tested against real PostgreSQL under the runtime roles. Never use SQLite or mocks for them.
  - Write each acceptance test, `tests/acceptance/test_aNN_*.py`, at the step that first delivers its behaviour.
  - Tests never call a real model. Use the controlled model or `TestModel`.
- **Privacy.**
  - Never log secrets, document text or model output.
  - Never commit real statements. `tests/fixtures/private/` is git-ignored.
- **Versions.** Never write an action SHA or a version number from memory. Look it up, then record it in `docs/operations.md#pinned-tool-versions`.

## Status

When every step in a stage passes its **Done when** in CI, update the stage's row in the status table in `docs/README.md`.
