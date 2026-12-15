---
name: writing-python
description: The coding standard for Python in portfolio-ledger. It covers Clean Code, SOLID, KISS, DRY, YAGNI, PEP 8, PEP 257 and mypy-strict annotations, applied to this repo's layers, Decimal money and owner-scoped database access. Use whenever you write, change, refactor or generate Python in src/ or tests/.
---

# Writing Python

The full standard, with its reasons, is in `docs/engineering-practices.md`. This skill is the working checklist.

## Before writing

- Find the layer for the code (`docs/architecture.md#source-layout`): route, service, repository, core or adapter. Domain rules and arithmetic go in `core/`. SQL goes in `repository.py`. Transactions open in `service.py`.
- Search for an existing function, type or reason code before adding one (`grep -rn`), and reuse it.
- Write the failing test first (`writing-tests`).

## While writing

- **Names** come from the domain glossary (`docs/README.md#glossary`). A function name says what it calculates, checks or posts.
- **Functions** are small and do one thing. Put guard clauses first. Don't take a boolean flag that switches behaviour. With more than four parameters, group them into a frozen dataclass.
- **Types.** Annotate everything:
  - `NewType` for IDs
  - `Literal` or `Enum` for closed sets
  - frozen dataclasses with `slots=True` for records
  - `Protocol` only where implementations really vary

  Avoid `Any`. Use `cast` and `# type: ignore[code]` only with a comment that gives the reason.
- **Numbers** are `Decimal`, computed in `common.decimals.LEDGER_CONTEXT`. A valuation keeps its values as exact `Fraction`s until its total is rounded. Never use `float` or `float(...)`.
- **Database.**
  - Database code is async: repositories, services and routes are `async def` ([ADR-0018](../../../docs/decisions/0018-async-sqlalchemy-with-asyncpg.md)). Run blocking work, such as a call over the network, with `run_in_threadpool` or `asyncio.to_thread`.
  - Get sessions only from `async with owner_transaction(owner_id)` or `async with system_transaction()`.
  - Never import `asyncpg` or `psycopg` outside `src/db`. Read what PostgreSQL refused with `db/errors.py`: `sqlstate(error)` and `violated_constraint(error)`.
  - The owner ID comes from the `CurrentUser` of a validated access token, or at `/internal/v1` from the job row that the request's lease names, never from the client or the extractor.
- **Identity.** An `/api/v1` endpoint gets its caller only from `current_user_dependency`, and an `/internal/v1` endpoint only from `service_caller_dependency`. Business code takes an `owner_id`, never a token or claims. Keycloak keeps every credential: never write password, session or token-issuing code ([ADR-0017](../../../docs/decisions/0017-keycloak-oidc-local-authorization.md)).
  - Use bound parameters only.
- **Postings** go only through `ledger/posting_handler.py`.
- **Object storage.** Only `imports/object_store.py` imports `boto3` or `botocore`. Never send original bytes over the internal API, and never store or log a presigned URL or a lease token.
- **The extractor** is another repository. Never import it or share a package with it. Its wire models live here, in `imports/core/results.py` and `imports/internal_schemas.py`, and follow `docs/contracts/document-extraction-v1.yaml`.
- **Settings.** Before adding a field to a settings class in `config.py`, look for its siblings. Two or more settings of one concern form a group, a `<Concern>Settings` model read from `PORTLED_<GROUP>__<FIELD>`, and the docs table names them that way. A setting with no siblings stays flat ([ADR-0016](../../../docs/decisions/0016-settings-groups.md)).
- **Errors.** Raise the project's own error types, with a reason code. Only `api/` builds HTTP responses. Never swallow an exception.
- **Comments** explain why and link to the doc section that owns the rule. Leave no commented-out code.
- **Docstrings.** Every module gets a one-line docstring. A function gets one when its name and types don't say everything. Write it in the imperative.
- **Imports** are absolute (`from src.… import …`). Inside `common/` and `core/`, import only the stdlib, `common` and other `core` packages.
- **Nothing speculative.** No empty modules, unused parameters, TODO stubs or libraries for later steps.
- **Nothing unused.** Every class, function, constant, field and setting you add is used by name in application code or in a test. A `getattr` loop over a list of names is not a use. Never delete a test, or code a test uses, without asking first ("No unused code" in `AGENTS.md`).

## After writing

Run these in order, and fix everything they report:

```bash
uv run --locked ruff format .
uv run --locked ruff check .
uv run --locked mypy src
uv run --locked mypy tests
uv run --locked pyright
uv run --locked pytest
```

Then reread the diff as a reviewer would (`reviewing-code`). Remove anything the tests don't need.

## Red flags

| If you are about to… | Do this instead |
|---|---|
| add a helper "just in case" | Wait for the third use (DRY), or for a real second implementation. |
| write a comment that separates the parts of a function | Split it into named functions. |
| catch `Exception` to make a test pass | Find the root cause (`debugging-issues`). |
| add `# type: ignore` | Fix the type, or give the error code and the reason. |
| build SQL with an f-string | Use SQLAlchemy constructs or bound parameters. |
| add a library | Check the "Dependencies" rules in `AGENTS.md` first. |
