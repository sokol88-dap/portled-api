# Build prompts

These are ready-to-paste prompts for running the [development plan](development-plan.md) one step at a time. They are written for Claude Code, and they work the same way in Codex and Cursor.

The standing rules live in [`AGENTS.md`](../AGENTS.md) at the repo root. Codex and Cursor read it directly, and Claude Code reads it through `CLAUDE.md`, which imports it. The rules cover how to do a step, which checks to run, the code rules and what to report. The workflows (planning, implementing, testing, reviewing, debugging, verifying and docs) are [agent skills](../AGENTS.md#skills) in `.agents/skills/`. That keeps each prompt below short: it names the step, the doc sections to read, and the places where the step is easy to get wrong.

## Before you start

Do these once:

1. **Install the tools.** Docker Desktop must be running. Then:
   ```bash
   brew install gh hadolint actionlint
   gh auth login
   ```
   Before step 3.4, you can also run `brew install tesseract tesseract-lang` so the OCR tests run locally. Without it they are skipped locally, but CI still runs them.
2. **Review the open decisions** in the [plan's table](development-plan.md#open-decisions-and-additions-to-the-spec). The step prompts name the decision due at that step and say "use the default". To override one, edit that line before you paste the prompt, or use the [Change a decision](#change-an-open-decision) prompt first.
3. **Commit the docs** with the [first commit](#first-commit-of-the-docs) prompt, so that every step branch starts from a clean `main`.
4. **After step 0.7**, protect `main` on GitHub: require pull requests and the `checks` and `image` status checks.

## The loop for each step

| # | You do | How |
|---|---|---|
| 1 | Start a fresh session | In Claude Code, type `/clear`. In Codex or Cursor, start a new chat. `AGENTS.md` reloads by itself. One step per session keeps the context focused. |
| 2 | Paste the step prompt | It is in [Step prompts](#step-prompts) below. For a **Plan first** step, Claude shows a plan and waits. Reply "OK", or correct the plan. |
| 3 | Read the report | Every *Done when* item should name the command that proved it. Do any manual check the report asks for. |
| 4 | Review | Run the `reviewing-code` skill: `/reviewing-code` in Claude Code or Cursor, `$reviewing-code` in Codex. In Claude Code, `/code-review` works too. If the review finds real problems, paste the [Fix review findings](#fix-review-findings) prompt. |
| 5 | Ship | Paste the [Ship the step](#ship-the-step) prompt, or type `/ship`, which also watches CI. |
| 6 | Merge | When CI is green, merge the pull request. Then run `git checkout main && git pull`. |
| 7 | Close the stage | After the last step of a stage, paste the [Stage gate](#stage-gate) prompt. Then ship that as well. |

Before step 0.7 there is no CI. Until then, "green" means the local checks in `AGENTS.md` pass.

## Session prompts

In each prompt below, replace `<N.M>` with the step number, `<title>` with the step title from the plan, and `<N>` with the stage number.

### First commit of the docs

```text
Commit the planning docs:
1. Create the branch docs/plan from main.
2. Stage README.md, CLAUDE.md, portfolio-ledger-spec-en.md and docs/. Show me git status before you commit.
3. Commit with the message "Add specification, design docs and build plan".
4. Push the branch and open a pull request with gh. Give me the URL. Don't merge it.
```

### Ship the step

```text
Ship step <N.M>:
1. If I'm on main, create the branch s<NM>-<short-slug>, for example s02-config-log-redaction. If I'm on a branch with another name, such as a worktree branch claude/<slug>-<hash>, rename it to that with git branch -m. No hash suffix and no prefix (see "Branches" in AGENTS.md).
2. Run the checks from AGENTS.md. Stop if any of them fails.
3. Show me git status. Commit this step's changes with the message "Step <N.M>: <title>". In the body, list each Done when item and how it was proved.
4. Push the branch and open a pull request with gh. Title: the commit subject. Body: what the step delivers, the Done when checklist with results, "Decisions I made", and follow-ups.
5. Give me the URL. Don't merge it.
```

### Fix review findings

```text
Fix these review findings for step <N.M>: <paste the findings, or say "all findings above">.
For each one, write or extend a test that fails because of it, then fix the code. If you think a finding is wrong, say why and leave that one alone. Run the checks from AGENTS.md and report what changed.
```

### Fix CI

```text
CI failed on the pull request for step <N.M>. Use gh to find the failing job and read its log. Reproduce the failure locally if you can, fix the cause, run the checks from AGENTS.md, then commit and push.
Don't skip, weaken or delete a test to make it pass. If a test itself is wrong, explain why before you change it. Tell me what failed and why.
```

### Resume an unfinished step

```text
Step <N.M> was started in an earlier session and isn't finished. Read git status and git diff, and compare the work with the step in docs/development-plan.md. Tell me what is done and what is left. Then finish the step, following AGENTS.md.
```

### Stage gate

```text
Stage <N> is finished. Check it before I close it:
1. On an up-to-date main, run the checks from AGENTS.md and every Done when test of the steps in Stage <N>. List each one as pass or fail.
2. Rebuild and restart the Compose stack with docker compose up --build -d. Run the Stage <N> demo from docs/development-plan.md#stage-demos and show me the output. Stages 0 and 4 have no demo: for those, show the readiness check instead. For Stage 3, use PORTLED_EXTRACTION__MODEL=controlled unless I say otherwise. If the demo users already exist, use new logins. Never run docker compose down -v: it deletes the database.
3. Compare the docs with what was built. Fix every doc that is now wrong, and list the fixes.
4. Set the stage's row in the docs/README.md status table to "Done", and update "Plan status" in docs/development-plan.md.
5. List anything that was pushed to a later step.
Don't commit. I will use the Ship prompt.
```

### Change an open decision

```text
I want to change open decision #<n> in docs/development-plan.md to: <new choice>.
Before any code changes:
1. Update that row, and every doc that depends on it. Search for it.
2. If the change reverses an ADR, add a new ADR that supersedes it.
3. If code already implements the old default, list what has to change and in which step. Don't change the code yet.
Show me the doc diff.
```

### Report a bug

```text
Bug: <what you did, what you expected, what happened, with the request and response if you have them>.
First write a test that reproduces it and fails. Then fix it. Check whether the docs describe the correct behaviour, and fix them if they don't. Run the checks from AGENTS.md.
```

## Step prompts

**Plan first** means the prompt asks Claude to show a plan and wait before it writes code. These are the steps where a wrong shape is expensive to undo later. **You do** lists what Claude can't do for you.

| Step | Plan first | You do |
|---|---|---|
| 0.1 | | Install the tools from [Before you start](#before-you-start) |
| 0.3 | yes | |
| 0.6 | | |
| 0.7 | | Check the first CI run, then protect `main` |
| 1.1 | yes | |
| 1.2 | yes | Make a permanent Keycloak administrator and delete the temporary one |
| 1.3 | yes | |
| 1.4 | | Sign in from `/docs` in the browser |
| 2.1, 2.2, 2.4, 2.5, 2.8, 2.9 | yes | |
| 3.1, 3.2, 3.5, 3.9 | yes | |
| 3.4 | | Optional: install Tesseract locally |
| 3.11 | | Choose the controlled or the real model for the demo |
| 4.3 | | Provide the anonymised evaluation documents, add the `ANTHROPIC_API_KEY` repository secret, and trigger the evaluation |
| 4.4 | | Read the README as a newcomer would, and fill in the TODOs in the handoff |

### Stage 0 — Foundation

#### 0.1 Project skeleton and tooling

```text
Implement step 0.1 (Project skeleton and tooling) from docs/development-plan.md.

Read: docs/architecture.md#source-layout, docs/architecture.md#layering-and-the-purity-rule, docs/decisions/0001-python-3-14.md, docs/operations.md#pinned-tool-versions.

Focus:
- Before you lock, check that every runtime dependency publishes wheels for Python 3.14. If one doesn't, stop and tell me which one and what the options are.
- Add only the dependencies that this step's code, tests and checks use, pinned with ==. Each later step adds its own.
- Create only the modules this step uses: the package, the CLI and the worker entry point. No empty modules or directories for later steps. Write no feature code.
- The architecture test must fail on a core/ module that imports sqlalchemy, contains a float literal, or calls float(...). Prove it with a test that runs the checker on modules written to tmp_path.
- Look up the current uv release. Pin it in [tool.uv] required-version, and record it in docs/operations.md#pinned-tool-versions.
```

#### 0.2 Configuration and redacting logs

```text
Implement step 0.2 (Configuration and redacting logs) from docs/development-plan.md.

Read: docs/operations.md#environment-variables, docs/operations.md#observability, docs/security.md#logging-and-secrets.

Focus:
- Settings has a field only for a variable that this step's code or tests use by name, with the name and default from the operations.md table. Secrets are SecretStr | None with no default value.
- Redaction matches keys without regard to case. It works on nested dicts and lists, and on fields passed through extra.
- Write one test for each value the step lists, plus one for a nested value.
- Log records use the field names in operations.md#observability.
```

#### 0.3 Database bootstrap and baseline migration

```text
Implement step 0.3 (Database bootstrap and baseline migration) from docs/development-plan.md.

Read: docs/data-model.md#conventions, docs/data-model.md#row-level-security, docs/data-model.md#roles-bootstrap-and-grants, docs/data-model.md#migration-conventions, docs/decisions/0004-rls-roles-and-definer-functions.md, docs/operations.md#database-roles.

Focus:
- bootstrap-roles.sql must be safe to run twice. Role passwords come in as psql variables, never as literals in the file.
- current_owner_id() is exactly as data-model.md#row-level-security shows it.
- Ship the ISO currency and country lists as package data, so that a migration never needs the network.
- The Alembic scripts live inside the package, so that the readiness check in 0.5 can read the head.
- Prove the Done when on a throwaway postgres:18 container (docker run --rm). Show me the commands and their output, then remove the container.

Plan first: before writing code, show me your plan (files, an outline of the role and grant SQL, and what the migration creates) and wait for my OK.
```

#### 0.4 Test database infrastructure

```text
Implement step 0.4 (Test database infrastructure) from docs/development-plan.md.

Read: docs/testing.md#test-layers, docs/testing.md#markers, docs/testing.md#database-fixtures, docs/testing.md#running-the-tests.

Focus:
- The fixture runs the same deploy/postgres/bootstrap-roles.sql that production uses.
- Code under test gets only the runtime-role engines. The superuser URL is used for setup and teardown only.
- Prove both server modes: once with PORTLED_TEST_DATABASE__* pointing at a container you start, and once with testcontainers. Also run with -n 2 to prove there is one database per xdist worker.
- Tables are never truncated between tests. Isolation comes from fresh users; the make_user factory arrives in step 1.1.
```

#### 0.5 App factory, error envelope, readiness

```text
Implement step 0.5 (App factory, error envelope, readiness) from docs/development-plan.md.

Read: docs/api.md#conventions, docs/api.md#errors, docs/api.md#reason-codes, docs/architecture.md#runtime-processes.

Focus:
- Every error uses the envelope: validation errors, unknown routes, wrong methods and unhandled exceptions. An unhandled exception returns 500 with a generic message, and is logged without the request body.
- Readiness connects as portled_api and compares alembic_version with the head of the packaged migrations.
- Add the live_server fixture, with a test showing that it serves /health/ready.
```

#### 0.6 Dockerfile, Compose and .env.example

```text
Implement step 0.6 (Dockerfile, Compose and .env.example) from docs/development-plan.md.

Read: docs/operations.md#environment-variables, docs/operations.md#database-roles, docs/operations.md#compose, docs/operations.md#first-run, docs/operations.md#docker-image.

Focus:
- The PostgreSQL 18 data volume mounts at /var/lib/postgresql, not at /var/lib/postgresql/data (see operations.md#compose).
- The initdb scripts pass role passwords from the environment into bootstrap-roles.sql and bootstrap-keycloak.sql.
- Look up and pin the uv image version, the Python base image and the postgres:18 digest. Record them in docs/operations.md#pinned-tool-versions.
- No Docling or Tesseract yet. They come in step 3.4.
- Create .env from .env.example with random local secrets, and confirm that git ignores .env.
- Run the Done when yourself: build, start, curl the readiness check, and run hadolint (use docker run --rm -i hadolint/hadolint < deploy/docker/Dockerfile if it isn't installed). Leave the stack running.
```

#### 0.7 CI workflow skeleton

```text
Implement step 0.7 (CI workflow skeleton) from docs/development-plan.md.

Read: docs/operations.md#ci-workflow, docs/operations.md#pinned-tool-versions, and the spec's §7 sections "Environment and checks" and "Image, Compose and GitHub Actions".

Focus:
- Resolve each action's current release tag to its full commit SHA with gh api, dereferencing annotated tags. Never write a SHA from memory. Put the tag in a trailing comment.
- Set permissions: contents: read at the workflow level.
- The checks job runs pytest against a postgres:18 service, through PORTLED_TEST_DATABASE__*.
- The image job builds the image once and runs Compose with that image. It waits for /health/ready, prints docker compose logs on failure, and writes the commit SHA and the image ID to $GITHUB_STEP_SUMMARY.
- Run actionlint locally. Record the actionlint, hadolint and action versions in docs/operations.md#pinned-tool-versions.
- The Done when needs a real CI run. Tell me when the workflow is ready, and I will ship it.
```

### Stage 1 — Identity and catalog

#### 1.1 Owner context and row-level security foundation

```text
Implement step 1.1 (Owner context and row-level security foundation) from docs/development-plan.md.

Read: docs/data-model.md#users, docs/data-model.md#row-level-security, docs/data-model.md#owner-context-per-transaction, docs/data-model.md#migration-conventions, docs/decisions/0004-rls-roles-and-definer-functions.md, and the spec's §3 section "How PostgreSQL separates portfolios".

Focus:
- Use only transaction-local set_config(..., true). No session-level SET anywhere. The unit of work is the only way to get a Session.
- Every later migration will use enable_owner_rls() and grant_runtime(), so make them hard to misuse.
- The users policy compares id, not owner_id.
- test_rls_coverage finds tables through the catalog (any table with an owner_id column), so later tables are covered without editing the test.
- test_pool_context_reuse also proves that a transaction with no owner sees zero rows and cannot write.
- Add the make_user fixture. Until step 1.2 it can insert users directly.
- Start tests/acceptance/test_a14_postgres_isolation.py with the cases this step can already prove.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

Steps 1.2 to 1.4 were first built as a sign-in form, sessions and personal tokens. [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md) replaced them with Keycloak. These prompts rebuild the current design, for example in a fork of the project.

#### 1.2 Identity provider and local users

```text
Implement step 1.2 (Identity provider and local users) from docs/development-plan.md.

Read: docs/decisions/0017-keycloak-oidc-local-authorization.md, docs/security.md#local-users, docs/operations.md#identity-provider, docs/data-model.md#users, docs/data-model.md#security-definer-functions.

Focus:
- Keycloak keeps every credential. The users table holds an identity (issuer, subject) and a status, never a password, a token or a session.
- Look up the current Keycloak release and its image digest, pin it, and record it in docs/operations.md#pinned-tool-versions. Check Keycloak's documentation for the realm import's settings before you write them.
- The realm import holds no users and no secrets. Put the audience and roles mappers on each client: a realm client-scope list replaces Keycloak's built-in scopes and drops sub from access tokens.
- Provisioning is one transaction in the new user's own owner context. Two first requests at once make one user: the unique index decides, and the loser reads the winner's user. Never link identities by email.
- Harden auth_find_identity and auth_list_users as data-model.md says, and add them to tests/integration/db/test_definer_functions.py.
- Prove the Done when inside Compose: Keycloak healthy, the realm imported. Show me docker compose ps.

Plan first: before writing code, show me your plan (files, tables, functions, realm settings, tests) and wait for my OK.
```

#### 1.3 Access-token validation

```text
Implement step 1.3 (Access-token validation) from docs/development-plan.md.

Read: docs/security.md#identity-and-access, docs/security.md#access-tokens, docs/security.md#signing-keys, docs/security.md#status-code-semantics, docs/api.md#reason-codes.

Focus:
- Validate with PyJWT and the provider's public keys only. The issuer, the key URLs and the algorithms come from settings, never from the token. Only asymmetric algorithms can be configured.
- Refuse an ID token, a token for another audience or issuer, and a token whose typ isn't at+jwt. Every refusal is 401 invalid_token, with its reason in the log only.
- The keys come from discovery, then the JWKS, and are cached. An unknown key ID refreshes them at most once per 30 seconds. While the provider is down, cached keys work for a bounded time, then the API answers 503 with Retry-After.
- Normal requests never call the provider. Tests use the stand-in provider over real HTTP, and FixedClock to move the cache, never sleep.

Plan first: before writing code, show me your plan (modules, settings, the order of the checks, tests) and wait for my OK.
```

#### 1.4 Sign-in from the API documentation, and the access lifecycle

```text
Implement step 1.4 (Sign-in from the API documentation, and the access lifecycle) from docs/development-plan.md.

Read: docs/api.md#openapi, docs/security.md#browser-clients, docs/security.md#http-security-headers, docs/testing.md#end-to-end-tests-with-keycloak, A13 in spec §8.

Focus:
- /docs signs in as the public client with the authorization code flow and PKCE. No secret is ever in the page. Each of the two pages has its own content policy, computed from the page.
- Write tests/acceptance/test_a13_access_lifecycle.py, with GET /auth/me as the protected resource.
- Write tests/smoke/test_oidc_end_to_end.py against the Compose stack. It signs in at Keycloak's own login page. Run it locally against a stack of its own (docker compose -p <name>), and never touch my stack.
- When you are done, give me the exact steps to sign in from /docs in the browser.
```

#### 1.5 API conventions

```text
Implement step 1.5 (API conventions) from docs/development-plan.md.

Read: docs/api.md#conventions, docs/api.md#pagination, docs/api.md#errors, docs/api.md#reason-codes, docs/security.md#owner-override, docs/data-model.md#conventions.

Focus:
- DecimalStr follows the money row of api.md#conventions. A JSON number, an exponent, NaN or Infinity gets invalid_decimal. Too many digits or decimal places gets scale_exceeded. Output never uses exponent notation. Add a Hypothesis round-trip test.
- owner_id is rejected wherever it appears: at the top level of a JSON body or nested inside it, in the query string, and in form fields.
- A malformed cursor gets 422 validation_error, not 500.
- Keep the reason codes in one place in common/errors.py, matching api.md#reason-codes.
```

#### 1.6 Institutions and accounts

```text
Implement step 1.6 (Institutions and accounts) from docs/development-plan.md.

Read: docs/data-model.md#catalog, docs/api.md#catalog-and-settings, and spec §3 and §5 "Catalog and settings".

Focus:
- This is the first full feature: tables, repository, service, schemas and routes. Later features copy it, so follow docs/architecture.md#source-layout exactly and keep it plain.
- Use composite foreign keys on (owner_id, id). The migration calls enable_owner_rls and grant_runtime.
- Another owner's ID gets 404, never 403. Let RLS hide the row; don't add an ownership check in Python.
- Renaming an account keeps its ID. A04 relies on this.
- Start tests/acceptance/test_a12_api_worker_isolation.py with the catalog cases.
```

#### 1.7 Assets

```text
Implement step 1.7 (Assets) from docs/development-plan.md.

Read: docs/data-model.md#catalog, docs/api.md#catalog-and-settings, spec §3.

Focus:
- Identifiers are unique per owner, so Boris can register the same ISIN as Alice.
- 409 asset_identifier_exists includes the existing asset's ID.
- ensure_fiat_asset is idempotent, even when two requests create the same fiat asset at the same time. Test that race.
- Never merge two assets because their display names match.
```

#### 1.8 Deposit terms, settings and the Stage 1 demo

```text
Implement step 1.8 (Deposit terms, settings and the Stage 1 demo) from docs/development-plan.md.

Read: docs/data-model.md#catalog, docs/api.md#catalog-and-settings, docs/development-plan.md#stage-1-demo, and the deposit rules in spec §3 and §4.

Decision: open decision #3 (allow_cloud_processing in settings, default false). Use the default.

Focus:
- Terms are versioned by effective_on. Picking the terms in effect on a date is a pure function in catalog/core/deposit_terms.py, with unit tests at the boundaries: the effective date and the day before it.
- Expected payments, such as the 80 GEL in A01, are stored with the terms only. They never create ledger movements.
- An unknown currency code gets 422 unknown_currency, checked against ref_currencies.
- Write tests/acceptance/test_stage1_identity_catalog.py.
- Then run the Stage 1 demo against Compose with curl. Get the access token with the device grant (docs/operations.md#getting-an-access-token). Show me the output.
```

### Stage 2 — Manual accounting

#### 2.1 Ledger schema

```text
Implement step 2.1 (Ledger schema) from docs/development-plan.md.

Read: docs/data-model.md#conventions, docs/data-model.md#ledger, docs/data-model.md#core-relationships, docs/data-model.md#roles-bootstrap-and-grants, docs/accounting.md#model, and ADRs 0005, 0006 and 0007.

Decision: open decision #8 (business dates are calendar dates as stated in the statement; recorded_at is a UTC timestamptz). Use the default.

Focus:
- Every foreign key between owned tables is composite on owner_id. That includes both sides of a transfer, lot allocations and evidence.
- UPDATE grants are column-level: operations.type, current_revision, status and occurred_on, movements.is_current, and the cost columns of lots. Extend test_role_privileges so it compares the whole grant matrix.
- Quantities are NUMERIC(38,18).
- Add the database cases to test_a14_postgres_isolation.py.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 2.2 Posting plans (pure)

```text
Implement step 2.2 (Posting plans, pure) from docs/development-plan.md.

Read: docs/accounting.md#model, docs/accounting.md#operation-variants, docs/accounting.md#transfers-and-transit, docs/accounting.md#lots-and-cost-lineage, the A01 and A04 worked examples in docs/accounting.md, docs/accounting.md#pure-core-functions, and the spec's §4 section "Operation types".

Focus:
- Pure code only. The architecture test must stay green.
- One frozen dataclass and one plan_<type> function per operation type, looked up through a dict. No long if/elif chain on the type.
- Turn the leg tables of the A01 and A04 worked examples into unit tests before you write the plan functions.
- Hypothesis properties: transfers and restrict/release conserve units per asset, not counting fees, and fx keeps both amounts. Generate Decimals with at most 18 decimal places.

Plan first: before writing code, show me the command dataclasses and the shape of PostingPlan, and wait for my OK.
```

#### 2.3 Balances, lots and invariants (pure)

```text
Implement step 2.3 (Balances, lots and invariants, pure) from docs/development-plan.md.

Read: docs/accounting.md#lots-and-cost-lineage, docs/accounting.md#availability, docs/accounting.md#balances with all its subsections, docs/accounting.md#corrections, docs/accounting.md#invariants, the A02, A03 and A05 worked examples, and docs/accounting.md#pure-core-functions.

Focus:
- Choose the anchor exactly as accounting.md#ledger-mode says: the active opening, otherwise an implicit zero on opened_on − 1, otherwise unanchored. Comment the rule and link to that section.
- Only movements dated strictly after the anchor date count.
- Lot attribution goes explicit, then single candidate, then unresolved. Never FIFO.
- Invariants look at end-of-day values only.
- Unit tests reproduce the A03 results, the A05 numbers (120, a calculated 120, a difference of +5) and the A02 lot cost of 400 RUB.
```

#### 2.4 Posting service and operations API

```text
Implement step 2.4 (Posting service and operations API) from docs/development-plan.md.

Read: docs/architecture.md#request-lifecycle, docs/architecture.md#the-shared-posting-path, docs/architecture.md#tracing-one-transfer, docs/accounting.md#operation-variants, docs/accounting.md#invariants, docs/api.md#ledger-and-portfolio, docs/api.md#examples, and the spec's §5 sections "Ledger and portfolio" and "Example command and errors".

Focus:
- posting_handler.post_operation receives an open session and never commits. The service opens owner_transaction. The import commit in step 3.9 will call the same function many times in one transaction.
- The request body is a discriminated union on type. Each variant maps to one core command dataclass.
- An account, asset or lot the caller can't see gets 404. RLS already hides it, so don't special-case it.
- GET /operations?account_id= includes transfers that the account sent or received.
- Write test_a04_crypto_transfer_fee.py in full, and the balance assertions of test_a01_fx_deposit_interest.py.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 2.5 Idempotency and concurrency

```text
Implement step 2.5 (Idempotency and concurrency) from docs/development-plan.md.

Read: docs/accounting.md#concurrency-and-locking, docs/accounting.md#idempotency, docs/accounting.md#invariants, docs/api.md#idempotency, docs/decisions/0013-idempotency-in-write-transaction.md, docs/testing.md#concurrency-tests.

Decisions: open decision #4 (allow_negative on accounts, default false) and #7 (idempotency keys are kept indefinitely). Use the defaults.

Focus:
- The idempotency row is inserted inside the write transaction. A concurrent duplicate waits on the unique index, then replays the stored response.
- One function owns the lock order: import_jobs, then operations, accounts and lots, each sorted by ID, using FOR NO KEY UPDATE.
- Invariants run after the writes, in the same transaction. A violation rolls back and returns 409 insufficient_quantity.
- Concurrency tests use live_server, a threading.Barrier and 20 repetitions, and assert only the end state.
- Write the ledger parts of test_a09_concurrency_rollback.py.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 2.6 Transit, buy and sell, lots

```text
Implement step 2.6 (Transit, buy and sell, lots) from docs/development-plan.md.

Read: docs/accounting.md#transfers-and-transit, docs/accounting.md#lots-and-cost-lineage, the A02 worked example, docs/decisions/0006-holders-buckets-transit.md, docs/decisions/0007-unsplit-lots-with-allocations.md, docs/api.md#ledger-and-portfolio.

Focus:
- Each transfer that isn't same-day gets its own transit holder. Units in transit are counted once.
- Completing a pending transfer belongs to step 2.9, not this one.
- A buy creates a lot whose cost is the trade amount. Fees are itemised and kept separately.
- Lots are never split. A partial transfer moves a portion through lot allocations, and both portions still point to the original buy.
- GET /lots reports unresolved quantity together with its reason.
- Write test_a02_securities_transit_lots.py up to the 12 June assertions and the 400 RUB lot cost.
```

#### 2.7 Restrictions and the full positions view

```text
Implement step 2.7 (Restrictions and the full positions view) from docs/development-plan.md.

Read: docs/accounting.md#availability, the restrict and release rows in docs/accounting.md#operation-variants, docs/api.md#positions, spec §4.

Focus:
- Only available, blocked and in_transit are stored. contractually_restricted and pension_restricted are derived, as accounting.md#availability describes.
- In-transit holdings are listed per transfer, with from_account_id, to_account_id and sent_on.
- The availability rules live in portfolio/core/availability.py and have unit tests.
- Finish test_a02_securities_transit_lots.py.
```

#### 2.8 Balance snapshots and backfill

```text
Implement step 2.8 (Balance snapshots and backfill) from docs/development-plan.md.

Read: docs/accounting.md#balances with all its subsections, the A03 and A05 worked examples, docs/decisions/0005-derived-balances.md, docs/api.md#ledger-and-portfolio, docs/api.md#spec-additions.

Decision: open decision #2 (an adopt_as_opening flag on POST /balance-snapshots). Use the default.

Focus:
- A second opening sent without adopt_as_opening gets 409 opening_exists.
- Adopting an earlier opening turns the old opening into a checkpoint, in the same transaction.
- A checkpoint reports calculated, stated, and difference = stated − calculated.
- Snapshot-mode accounts, such as pensions, report the latest observation on or before the date, and never create income.
- Every balance carries a history_status.
- Write test_a03_pension_snapshots.py (the quantity and source assertions) and the manual variant of test_a05_backfill_adoption.py.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 2.9 Corrections

```text
Implement step 2.9 (Corrections) from docs/development-plan.md.

Read: docs/accounting.md#corrections, docs/accounting.md#invariants, docs/accounting.md#transfers-and-transit, docs/accounting.md#concurrency-and-locking, docs/api.md#ledger-and-portfolio.

Focus:
- Follow the six steps in accounting.md#corrections in order. Lock every row the old and new revisions touch, in the global lock order.
- Re-check invariants from earliest_changed_date. A correction that breaks later lot allocations gets 409 lot_allocation_conflict, listing the dependent operations.
- The original revision, with its reason, source and evidence, stays visible in GET /operations/{id}.
- Corrections support Idempotency-Key through the same mechanism as step 2.5.
- Complete a pending transfer with a correction that adds received_on.
- A correction re-checks the later lot bounds and single_candidate draws it touches, with lot_overdrafts and unsettled_inferences, as a posting does since step 2.6.
- Write the correction part of test_a10_corrections_recovery.py.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 2.10 Quotes, valuation and portfolio summary

```text
Implement step 2.10 (Quotes, valuation and portfolio summary) from docs/development-plan.md.

Read: docs/accounting.md#valuation-and-report-currency, the A01, A03 and A06 worked examples, the "Portfolio summary" example in docs/api.md#examples, and spec §4 and the §5 section "Ledger and portfolio".

Focus:
- Follow the five valuation steps in order. At most one FX step, and no triangulation.
- The latest quote with quoted_on ≤ as_of wins. A later quote never affects an earlier date.
- Round to minor units only when the response is built.
- A missing input goes to unvalued with its reason, and coverage becomes partial.
- known_total and available_known_total are reported separately. quotes_used is deduplicated.
- Finish test_a01_fx_deposit_interest.py (a known total of 2720.00 GEL), add the coverage assertions to test_a03, and write test_a06_display_currency.py.
```

#### 2.11 Closed accounts, cross-owner checks and the Stage 2 demo

```text
Implement step 2.11 (Closed accounts, cross-owner checks and the Stage 2 demo) from docs/development-plan.md.

Read: docs/api.md#reason-codes, docs/security.md#status-code-semantics, docs/development-plan.md#stage-2-demo, and A11–A13 in spec §8.

Focus:
- A posting dated after closed_on gets 422 account_closed. History up to and including closed_on can still be added, including backfilled history.
- Every history query works on closed accounts.
- A reference to another owner's record anywhere inside a command (an account, asset, lot, or the other side of a transfer) gets 404.
- Write the ledger parts of test_a11 and test_a12, add the GET /positions part to test_a13, and write tests/acceptance/test_stage2_manual_accounting.py.
- Then run the Stage 2 demo against Compose, and show me the positions and summary output.
```

### Stage 3 — Documents

#### 3.1 Intake and private download

```text
Implement step 3.1 (Intake and private download) from docs/development-plan.md.

Read: docs/import-pipeline.md#overview, docs/import-pipeline.md#intake-and-the-file-store, docs/security.md#file-privacy, docs/decisions/0011-file-then-row-intake.md, docs/api.md#documents-and-review, and the "Upload" example in docs/api.md#examples.

Focus:
- Follow the intake sequence in import-pipeline.md exactly. The job row exists only after the bytes are durable, and a crash leaves at most an orphan file, which sweep-orphans removes.
- Storage paths are built from owner_id and file_id only, never from the client's filename.
- Enforce PORTLED_MAX_UPLOAD_BYTES while streaming (413 file_too_large). Don't read the whole body into memory first.
- Duplicates are detected on (owner_id, sha256), so identical files from Alice and Boris stay independent.
- Downloads go through the API under RLS. Another owner gets 404.
- Write the file parts of test_a11 and test_a12.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 3.2 Worker runtime and leases

```text
Implement step 3.2 (Worker runtime and leases) from docs/development-plan.md.

Read: docs/import-pipeline.md#stages, docs/import-pipeline.md#jobs-leases-and-retries, docs/data-model.md#security-definer-functions, docs/architecture.md#runtime-processes.

Focus:
- claim_import_job is the worker's only lookup made before an owner context exists, and only imports/jobs.py calls it. Extend the architecture test.
- After the claim, all work runs in owner_transaction with the job's owner_id.
- Lease renewal and every stage change check the lease token, so a worker that has lost its lease cannot write.
- Stage transitions are a pure function in imports/core/stages.py, with unit tests for every allowed and every forbidden transition.
- On SIGTERM the worker finishes its current unit of work and exits cleanly.
- From this step on, the Compose worker service runs the real worker.
- Write the worker part of test_a14.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 3.3 CSV, XLSX and XLS readers

```text
Implement step 3.3 (CSV, XLSX and XLS readers) from docs/development-plan.md.

Read: docs/import-pipeline.md#readers-and-fragments, the failure reasons in docs/import-pipeline.md#stages, docs/testing.md#fixtures, and the spec's §6 section "From original file to draft".

Decision: open decision #6 (HTML or SpreadsheetML saved as .xls is rejected with unsupported_format and the detail xls_is_html). Use the default.

Focus:
- Detect the format from magic bytes, never from the extension.
- openpyxl and xlrd return numbers as float. Convert them at the reader boundary with Decimal(repr(value)), and keep the number format, so that no float leaves the reader. Document this in import-pipeline.md#readers-and-fragments.
- Each failure reason in the step gets a fixture and a test. Its message tells the owner what to do.
- Generate the fixtures with tests/fixtures/statements/generate.py. If you can't produce a real BIFF .xls file here, tell me and I'll make one in Excel or LibreOffice.
```

#### 3.4 PDF reader with OCR

```text
Implement step 3.4 (PDF reader with OCR) from docs/development-plan.md.

Read: docs/import-pipeline.md#readers-and-fragments, docs/decisions/0010-docling-tesseract-cpu-torch.md, docs/operations.md#docker-image, docs/operations.md#ci-workflow, docs/testing.md#markers.

Focus:
- Install CPU-only torch through a uv index, and check that the lockfile resolves for macOS (local) and Linux (the image and CI).
- OCR runs only on pages without a text layer. Each fragment records its page, bbox, ocr flag and confidence.
- Download the Docling models when the image is built. At runtime the image works offline.
- The ocr marker skips locally when Tesseract is missing. PORTLED_REQUIRE_OCR_TESTS=1 turns that skip into a failure. Add the Tesseract install and the Docling model cache to the CI checks job.
- Report the image size before and after this step.
- Write tests/smoke/test_pdf_ocr_in_image.py, and run it against the built image.
```

#### 3.5 Extraction agent and chunk persistence

```text
Implement step 3.5 (Extraction agent and chunk persistence) from docs/development-plan.md.

Read: docs/import-pipeline.md#chunking-and-carry-context, docs/import-pipeline.md#extraction with all its subsections, docs/import-pipeline.md#privacy-and-diagnostics, docs/security.md#llm-data-handling-and-prompt-injection, docs/decisions/0012-controlled-model-in-ci.md, docs/testing.md#failure-injection, spec §6.

Decision: open decision #9 (the default model is anthropic:claude-opus-5-5 at effort high). Use the default.

Focus:
- Load the claude-api skill before you write the model configuration. Check every Claude-specific setting in import-pipeline.md#model-configuration against it and against the installed PydanticAI version, and report any difference.
- Tests never call a real model. Use TestModel or the controlled model, with ALLOW_MODEL_REQUESTS = False for the whole session.
- Tools are read-only and work on data already loaded under the owner's context. Document text is data, never instructions.
- Keep the tool definitions and instructions byte-identical across chunks, so that prompt caching works.
- Save each chunk as soon as it finishes. Draft items and evidence are created only in the final merge transaction.
- If the owner hasn't enabled allow_cloud_processing, an external model is never called, and the job fails with cloud_processing_disabled.
- Write the worker part of test_a10_corrections_recovery.py, using the failure-injection hook from testing.md.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 3.6 Validation checks

```text
Implement step 3.6 (Validation checks) from docs/development-plan.md.

Read: docs/import-pipeline.md#validation-checks, docs/import-pipeline.md#model-output-contract, spec §6.

Focus:
- The checks are pure functions in imports/core. The model's own confidence never overrides a failed check.
- Every issue code in import-pipeline.md#validation-checks has a unit test that triggers it and one that doesn't.
- Parse amounts using the document's own conventions: decimal separator, sign column, debit and credit columns. Never guess silently. Anything ambiguous becomes an issue for review.
- Reconcile opening + movements = closing per account and currency, or report insufficient_data.
- Bound the model retry on a disputed fragment, and record it on the attempt.
- An end-to-end job with the controlled model reaches review, with the issues attached to its items.
```

#### 3.7 Ledger matching

```text
Implement step 3.7 (Ledger matching) from docs/development-plan.md.

Read: docs/import-pipeline.md#ledger-matching, docs/accounting.md#transfers-and-transit, the A08 row in docs/testing.md#acceptance-matrix, and spec §6 and A08 in §8.

Focus:
- Apply the matching rules in the order import-pipeline.md gives them. Scoring is pure (imports/core/matching.py). The queries run under the owner's RLS context.
- The same amount and date only makes a candidate. It is never linked automatically, and two genuine same-day entries stay separate.
- The two legs of a transfer in one document become one item.
- Start test_a08_duplicates.py with the candidate assertions before commit. Add the matching case to test_a12: Boris never sees Alice's records as candidates.
```

#### 3.8 Review API

```text
Implement step 3.8 (Review API) from docs/development-plan.md.

Read: docs/import-pipeline.md#review, docs/api.md#documents-and-review, docs/api.md#pagination, and the spec's §5 section "Documents and review".

Focus:
- Every PATCH takes expected_revision. A stale one gets 409 stale_revision. Each accepted change bumps the import revision by exactly one.
- An account mapping applies to every item with the same account_ref, in the same transaction.
- After each change, re-run only the checks and the matching that the change affects.
- A review action on an import that isn't in review gets 409 import_not_in_review.
- Linking two items to the same target gets 409 candidate_already_linked.
```

#### 3.9 Atomic commit

```text
Implement step 3.9 (Atomic commit) from docs/development-plan.md.

Read: docs/import-pipeline.md#commit, docs/architecture.md#the-shared-posting-path, docs/accounting.md#concurrency-and-locking, docs/accounting.md#idempotency, docs/testing.md#failure-injection, and "Definition of done" in spec §8.

Focus:
- The whole batch is one transaction. Lock the union of everything the commit touches up front, in the global lock order.
- Operations go through posting_handler, through the same functions manual entry uses. There is no second posting path.
- A second commit gets 409 import_already_committed, even with a new Idempotency-Key.
- A failure injected at the N-th posting leaves no movements, evidence links or idempotency rows, and the import stays in review. The next commit succeeds.
- GET /operations/{id} returns each piece of evidence with its file locator and excerpt.
- Finish test_a08_duplicates.py, write the commit part of test_a09, and finish the import parts of test_a12.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 3.10 Re-extraction with preserved decisions

```text
Implement step 3.10 (Re-extraction with preserved decisions) from docs/development-plan.md.

Read: docs/import-pipeline.md#re-extraction, docs/import-pipeline.md#review, docs/import-pipeline.md#stages, docs/api.md#spec-additions.

Decision: open decision #1 (add POST /imports/{id}/reextract). Use the default.

Focus:
- Compute the fingerprints exactly as import-pipeline.md#re-extraction defines them. The diff is a pure function in imports/core/rediff.py.
- An unchanged item keeps its decision and its edits. A changed item goes back to review with changed_since_revision.
- Re-extraction starts only from review, takes expected_revision, and goes back through queued. A committed import cannot be re-extracted.
```

#### 3.11 Multi-format acceptance

```text
Implement step 3.11 (Multi-format acceptance) from docs/development-plan.md.

Read: docs/testing.md#fixtures, the A05 and A07 rows of docs/testing.md#acceptance-matrix, docs/import-pipeline.md#controlled-model-in-ci, docs/development-plan.md#stage-3-demo, and A05 and A07 in spec §8.

Focus:
- The fixtures are synthetic and generated by tests/fixtures/statements/generate.py. No real statement, account number or name.
- Each fixture gets recorded controlled-model responses. One unit test checks all of them against DocumentDraft.
- No bank-specific code paths: nothing in the pipeline branches on a bank name or a file name.
- Write test_a07_unfamiliar_layouts.py and the import variant of test_a05_backfill_adoption.py.
- Then run the Stage 3 demo against Compose with PORTLED_EXTRACTION__MODEL=controlled, and show me the output. A real-model run costs money, so ask me before doing one.
```

### Stage 4 — Build and acceptance

#### 4.1 Image hardening

```text
Implement step 4.1 (Image hardening) from docs/development-plan.md.

Read: docs/operations.md#docker-image, docs/decisions/0010-docling-tesseract-cpu-torch.md, and the spec's §7 section "Image, Compose and GitHub Actions".

Focus:
- Measure the image before you change anything, and report how each change affects its size.
- One image runs api, migrate and worker. Only the command differs.
- The runtime works offline: HF_HUB_OFFLINE=1, with the models baked in at build time. Set OMP_NUM_THREADS.
- The runtime user is non-root (uid 10001). The api container has a healthcheck on /health/ready.
- Record the final size in docs/operations.md#docker-image.
```

#### 4.2 Compose smoke test and restart persistence

```text
Implement step 4.2 (Compose smoke test and restart persistence) from docs/development-plan.md.

Read: docs/testing.md#running-the-tests, the A15 row of docs/testing.md#acceptance-matrix, docs/operations.md#ci-workflow, the spec's §7 section "Image, Compose and GitHub Actions", and A15 in §8.

Focus:
- deploy/docker/compose.ci.yaml switches on the controlled model and mounts the fixtures and the recorded responses. It needs no secrets other than the ones CI generates.
- The smoke test drives the stack only through HTTP and docker compose, as an operator would.
- The restart check runs docker compose down without -v, then up, then fetches the same account and the same original file.
- The CI image job runs the smoke test and writes the commit SHA and the tested image ID to the job summary.
- Run the whole smoke flow locally first. Stop my running stack with docker compose stop beforehand and start it again afterwards. Never run down -v on it.
```

#### 4.3 Full acceptance matrix and real-model evaluation

```text
Implement step 4.3 (Full acceptance matrix and real-model evaluation) from docs/development-plan.md.

Read: docs/development-plan.md#acceptance-matrix, docs/testing.md#acceptance-matrix, docs/testing.md#extraction-quality-evaluation, docs/operations.md#real-model-evaluation-workflow, docs/operations.md#model-selection.

Focus:
- Start with a table: each assertion in the A01–A15 rows of testing.md, and the test that proves it. Fill every gap.
- extraction-eval.yml runs only on workflow_dispatch, with contents: read, and reads ANTHROPIC_API_KEY from the repository secrets.
- scripts/evaluate_extraction.py writes its report in the template from testing.md, including the cost computed from the usage records. Load the claude-api skill for the usage fields and current pricing.
- Tell me which documents and labels you need from me and where they go. Private documents stay out of git.
- Don't run the real-model evaluation yourself. Tell me how to trigger it and roughly what it will cost. I'll run it and give you the report to commit under docs/reports/.
```

#### 4.4 README quickstart and handoff

```text
Implement step 4.4 (README quickstart and handoff) from docs/development-plan.md.

Read: docs/development-plan.md#handoff-checklist, docs/operations.md#first-run, and spec §1 and "Definition of done" in §8.

Focus:
- Write the README for a developer who has never seen the project: commands they can copy, the output to expect, and nothing that depends on this machine.
- Do the dry run yourself. Clone into a temporary directory, follow only the README, and note every place where you had to improvise. Fix the README until there are none. Stop my stack with docker compose stop first and start it again afterwards. Never run down -v on it.
- docs/handoff.md fills every checklist item with real evidence: the commands actually run, CI run URLs, the commit SHA, and the image ID and size. Leave a TODO wherever only I can supply something, and list those TODOs.
- Update the status table in docs/README.md and the plan status in docs/development-plan.md.
```
