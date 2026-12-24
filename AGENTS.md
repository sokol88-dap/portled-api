# portled-api

These are the standing rules for every AI coding agent working in this repo: Claude Code, Codex, Cursor and any other tool that reads `AGENTS.md`. They apply to people too.

This repo is the Portfolio Ledger service, portled-api: a FastAPI API, PostgreSQL 18 with row-level security, private S3-compatible storage for original documents, and an internal job API. Keycloak, a separate service, signs people in. Document extraction runs in another separate service, **portled-doc-extractor**, with its own repository, which takes jobs through the internal job API ([ADR-0019](docs/decisions/0019-document-extraction-service.md)).

- **Requirements:** `portfolio-ledger-spec-en.md` (the spec).
- **Design:** `docs/`. Start with `docs/README.md`.
- **How code is written here:** `docs/engineering-practices.md`.
- **Build order:** `docs/development-plan.md`. The work is done one step at a time.
- **Prompts for each step:** `docs/build-prompts.md`.
- **The public contract, for clients of `/api/v1`:** `docs/contracts/portled-api-v1.json`, generated from the code ([api.md](docs/api.md#openapi)).
- **The internal contract with portled-doc-extractor:** `docs/contracts/document-extraction-v1.yaml`. What that service must do: `docs/extractor-requirements.md`.

## Sources of truth

- The spec decides over the docs, and the docs decide over your own preferences. If two of them contradict each other, stop and ask. Don't pick one silently.
- When the docs don't cover a detail, choose the simplest option that fits them. List it under "Decisions I made" in your report.
- Use the defaults in the plan's "Open decisions" table unless the prompt overrides one.
- Never edit an accepted ADR in `docs/decisions/`. A new decision gets a new ADR, and a reversal gets one that supersedes the old ADR.

## Skills

The workflows live in `.agents/skills/<name>/SKILL.md`, in the [Agent Skills](https://agentskills.io/specification) format. When a task matches a skill's description, follow that skill. If your tool hasn't loaded it, read the file.

| Skill | Use it to |
|---|---|
| `planning-work` | Plan a step or a change before writing code |
| `implementing-steps` | Implement step N.M of the plan, end to end |
| `writing-python` | Write or change Python to the standard in `docs/engineering-practices.md` |
| `writing-tests` | Write the failing test first, in the right layer |
| `debugging-issues` | Find the root cause of a failure before changing code |
| `reviewing-code` | Review a diff, or act on review feedback |
| `verifying-work` | Prove that work is done with fresh check output before saying so |
| `writing-docs` | Update `docs/` in the same change, and write ADRs |

To run one explicitly, type `/<name>` in Claude Code or Cursor, or `$<name>` in Codex.

**Adding or changing a skill:**
- Edit only `.agents/skills/`. Codex and Cursor read it directly.
- Claude Code reads `.claude/skills/`, which holds one symlink per skill. For a new skill, run `ln -s ../../.agents/skills/<name> .claude/skills/<name>`.
- The frontmatter has only `name` and `description`. `name` uses lowercase letters, digits and hyphens, and matches the folder. `description` says what the skill does and when to use it, in at most 1,024 characters. Tool-specific keys break the other tools.
- Keep a skill short and specific to this repo. Link to the docs instead of copying them.

## Implementing a plan step

When asked to implement step N.M, follow `.agents/skills/implementing-steps/SKILL.md`. In short: name the branch `s<NM>-<short-slug>`, run the checks, read the step and the docs it links to, write the **Done when** tests first, build only what the step lists, run every check, update the affected docs, then stop and report.

Don't commit, push or open pull requests unless asked.

## Branches

- A branch name says what the work is, in lowercase words joined by hyphens. A step branch starts with the step number: `s<NM>-<short-slug>`, for example `s02-config-log-redaction` for step 0.2.
- Never add a random or hash suffix, and no tool prefix. `claude/config-log-redaction-1cf18e` is wrong.
- **Fix the name before anything else.** Some tools create a branch like that before you read the task. A Claude Code worktree session, for example, starts on `claude/<slug>-<hash>`, and no app setting removes the prefix or the hash. So the first thing you do in a session is check the name, and rename the branch if it breaks these rules:
  ```bash
  git branch --show-current
  git branch -m s<NM>-<short-slug>
  ```
  Don't wait for the commit or the push, because the wrong name then shows up in reports, worktree lists and the user's view of the session.

## Pull requests

- Every pull request is merged with **Squash and merge**. The repository allows no other merge method. GitHub deletes the branch when the pull request merges.
- The pull request title becomes the commit title on `main`. A step's title is `Step N.M: <step title>`, for example `Step 0.3: Database bootstrap and baseline migration`.
- An agent never merges a pull request or turns on auto-merge. The user merges it after approving it.
- Commits and pull requests carry no AI attribution: no `Co-Authored-By` line for an AI tool and no "Generated with" footer. A co-author line puts the tool's account in the repository's Contributors list. `.claude/settings.json` turns Claude Code's attribution off.
- After the merge, remove the worktree before you delete the local branch ([operations.md](docs/operations.md#merging-and-cleaning-up)).

## Checks

```bash
uv lock --check
uv sync --locked --group dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src
uv run --locked mypy tests      # the tests too, as the editor's Mypy extension checks them
uv run --locked pyright           # strict, on src and tests: the problems Pylance shows in the editor
uv run --locked pytest            # integration tests need Docker, or PORTLED_TEST_DATABASE__* and psql (and from step 3.2 PORTLED_TEST_OBJECT_STORE__*)
```

Don't finish with a Pyright error, even in a test file. `pyproject.toml` (`[tool.pyright]`) configures both the command and Pylance, so a clean run means the editor shows no type problems either.

From step 0.6 on, also run `hadolint deploy/docker/Dockerfile`. From step 0.7 on, also run `actionlint`. A change to sign-in, Keycloak or Compose also runs the smoke tests against a stack of its own ([testing.md](docs/testing.md#end-to-end-tests-with-keycloak)). Once step 4.2 is done, so does a change to the internal API ([testing.md](docs/testing.md#end-to-end-tests-with-the-extractor)).

The pre-commit hook `.githooks/pre-commit` runs these checks before every commit, with `pytest tests/unit` in place of the full suite, so it needs no Docker.
- Turn it on once per clone: `git config core.hooksPath .githooks`.
- Never skip it with `--no-verify`. If it fails, fix the problem. `uv run --locked ruff format .` fixes formatting.
- See [operations.md](docs/operations.md#pre-commit-hook).

## Engineering practices

The full standard, with its reasons, is in `docs/engineering-practices.md`. In short:
- **Clean Code.** Names come from the domain. A function does one thing at one level of abstraction. Comments explain why, never what. No dead or commented-out code.
- **SOLID.** Routes, services, repositories and the pure core each have one job. The core depends on nothing outside it. Narrow `Protocol`s exist only where implementations really vary.
- **KISS, DRY and YAGNI.** Write the simplest code that meets the **Done when**. Each rule lives in one place. Build nothing for a later step, and write no code that nothing uses (see "No unused code" below).
- **PEP 8.** `ruff format` and `ruff check` decide layout, import order and the common bug patterns. Don't hand-format, and don't review what they already check.
- **Types.** mypy and Pyright run in strict mode, each on `src` and `tests`. Annotate every function, and every empty collection a test fills. Avoid `Any`. Every `# type: ignore[code]` carries a reason.

## Code rules

- **No unused code.**
  - Write a class, function, constant, field or setting only when this step's application code or tests use it. Code that nothing references doesn't stay.
  - A use means the name itself appears in application code or a test. A generic loop, `getattr` or a list of names doesn't count. For example, a field of a settings class such as `ApiSettings` exists only once some code reads that field by name. A docs table that lists a variable doesn't make its field needed.
  - Before you report, search for every name you added, fields included (`grep -rnw`). Application code or a test must reference it.
  - **Never delete a test on your own.** Don't remove code that a test uses either. If you think a test or the code it covers should go, stop and ask first.
- **Settings.** Two or more settings of one concern form a group: a `<Concern>Settings` model, read from `PORTLED_<GROUP>__<FIELD>`. A setting with no siblings stays flat. `tests/unit/test_config.py` fails on two flat fields that start with the same word ([ADR-0016](docs/decisions/0016-settings-groups.md), [operations.md](docs/operations.md#environment-variables)).
- **Layout.**
  - Follow `docs/architecture.md#source-layout`. Routes parse the request, call one service function and build the response.
  - Add a file or directory only when this step puts code in it. Never add empty modules, packages or directories for later steps.
- **Dependencies.**
  - Add a library only when this step's code, tests or checks use it. Leave out anything a later step will need.
  - Before you lock, check that it publishes wheels for Python 3.14 ([ADR-0001](docs/decisions/0001-python-3-14.md)).
  - Pin every direct dependency with `==`: runtime, the `dev` group and the build backend. `uv.lock` pins the transitive ones.
  - The `dev` group's `portfolio-ledger[asyncpg,psycopg]` has no pin. It is this project with both driver extras, not a dependency, and each driver's extra pins it.
- **Pure core.** Code in `common/` and in `core/` packages imports only the stdlib, `common` and other `core` packages. `imports/core` may also use pydantic. `tests/unit/test_architecture.py` enforces this ([architecture.md](docs/architecture.md#layering-and-the-purity-rule)).
- **Numbers.**
  - Money, quantities, prices and rates are `Decimal`, computed in `common.decimals.LEDGER_CONTEXT`. A valuation keeps its values exact, as `fractions.Fraction`, until its total is rounded to a `Decimal` for the response: an inverse FX rate divides, and no decimal precision holds every quotient ([accounting.md](docs/accounting.md#valuation-and-report-currency)).
  - The database type is `NUMERIC(38,18)`, except for a rate, which is `NUMERIC(12,8)` with its `rate_unit` ([data-model.md](docs/data-model.md#conventions)).
  - The API uses decimal strings: `DecimalStr`, and `RateStr` for a rate. One that needs more digits than its column holds gets `422 scale_exceeded`.
  - A total the API derives for a response, such as a balance or a shortfall, is `TotalStr`: written out in full, never refused, and never taken from a request.
  - Never use `float`.
- **Identity and access** ([ADR-0017](docs/decisions/0017-keycloak-oidc-local-authorization.md), [security.md](docs/security.md#identity-and-access)).
  - Keycloak is the identity provider. It keeps every credential: passwords, MFA, sessions, refresh tokens. Portled never stores, checks or issues one.
  - Integrate only through standard OpenID Connect and OAuth 2.0. Validate access tokens locally with the provider's public keys from discovery and its JWKS, through `auth/access_tokens.py` and `auth/signing_keys.py`. Never accept an ID token, and never call the provider per request.
  - A local user is found by its identity, the pair (issuer, subject). Never identify or link users by email or user name.
  - Every `/api/v1` endpoint gets its caller from `current_user_dependency`, as a `CurrentUser`. Every `/internal/v1` endpoint gets it from `service_caller_dependency`, as a `ServiceCaller`, and no other endpoint accepts a service token ([ADR-0022](docs/decisions/0022-service-authentication-for-internal-endpoints.md)). Code outside `src/auth` never sees a token or a claim.
  - Keycloak decides who may use Portled (the `portled-user` role). Portled decides everything about data: ownership is always enforced by the owner context and the row policies, and no role opens another owner's data. Only tokens of clients that act for a person (`PORTLED_OIDC__USER_CLIENTS`) reach a user; a service's client never does.
  - Never add a login form, password handling, sessions, personal tokens or another authentication mechanism without a new ADR that supersedes ADR-0017.
- **Database drivers** ([ADR-0018](docs/decisions/0018-async-sqlalchemy-with-asyncpg.md)).
  - SQLAlchemy is async. asyncpg and psycopg are each an extra, and asyncpg is the default. An image holds the one driver it was built with (`DATABASE_DRIVER`).
  - Only `src/db` may import a driver. Read what PostgreSQL refused through `db/errors.py`, never through a driver's exception classes.
- **Owner context.** Every database session comes from `owner_transaction(owner_id)` or `system_transaction()`.
  - Never set `app.owner_id` any other way.
  - Never take an owner ID from the client, including the extractor. It comes from the `CurrentUser` of a validated access token, or at `/internal/v1` from the job row that the request's lease names.
- **Private tables.** Each one has `owner_id`, `UNIQUE (owner_id, id)` and composite foreign keys. Its migration calls `enable_owner_rls()` and `grant_runtime()`.
- **Postings.** Every ledger posting goes through `ledger/posting_handler.py`. The extractor never posts, approves or decides anything financial.
- **The public contract.** From step 5.1 on, a change to `/api/v1` updates `docs/contracts/portled-api-v1.json` and raises its `info.version` in the same pull request: an addition raises the minor version ([step 5.1](docs/development-plan.md#51-the-public-contract-as-a-file)). Never make a change in v1 that breaks a client which ignores unknown response fields. That needs `/api/v2` and a new ADR.
- **The extractor** ([ADR-0019](docs/decisions/0019-document-extraction-service.md) to [ADR-0024](docs/decisions/0024-extractor-owned-source-checks.md)).
  - Share no code with portled-doc-extractor, and never import it. The contract file is the only shared artefact, and this repo owns it.
  - Change the contract only additively within v1, with its minor version bumped and the contract tests first ([build-prompts.md](docs/build-prompts.md#change-the-internal-contract)). A breaking change is v2, with a new ADR.
  - The API never interprets document text. It stores fragments, cells and excerpts and shows them to the owner. Whatever needs the document's language, words, number or date formats, column meanings, cell values or layout belongs to the extractor. The API checks only the contract's structured data, and that an excerpt occurs verbatim in a cited fragment ([ADR-0024](docs/decisions/0024-extractor-owned-source-checks.md)).
  - The API never sends original bytes over the internal API. Originals go through `imports/object_store.py` only, and a presigned URL is issued only with a valid lease.
  - Every request about a job checks its lease token. A stale lease changes nothing.
  - Readiness and every `/api/v1` endpoint work while the extractor is off. Nothing in this repo waits for it.
  - The retired `portled_worker` role keeps no privilege. Never grant it one, and never edit revisions 0001 to 0015.
- **IDs.** Use UUIDv7 (`common.ids.new_id`).
- **Migrations.** Each schema change is one Alembic revision with a working downgrade. RLS, grants and functions are hand-written DDL.
- **Tests.**
  - Routes, RLS and concurrency are tested against real PostgreSQL under the runtime roles. Never use SQLite or mocks for them.
  - Write each acceptance test, `tests/acceptance/test_aNN_*.py`, at the step that first delivers its behaviour.
  - Tests never call a real model or run the real extractor. Use the controlled extractor (`tests/support/controlled_extractor.py`), with recorded results that the contract tests validate. Originals go to a real S3-compatible store in integration tests.
  - `worker_id` and `worker_database` are pytest-xdist's fixtures. They have nothing to do with the retired document worker.
- **Privacy.**
  - Never log secrets, tokens, `Authorization` headers, lease tokens, presigned URLs, document text or model output.
  - Never commit real statements. `tests/fixtures/private/` is git-ignored.
  - Never name a real bank, broker, exchange or pension fund in code, tests, fixtures, examples or docs. Use fictional names made of a role and a letter, such as `Bank A` and `Broker B`.
- **Versions.** Never write an action SHA or a version number from memory. Look it up, then record it in `docs/operations.md#pinned-tool-versions`.

## Status

When every step in a stage passes its **Done when** in CI, update the stage's row in the status table in `docs/README.md`.
