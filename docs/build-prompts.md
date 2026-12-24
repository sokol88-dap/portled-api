# Build prompts

These are ready-to-paste prompts for running the [development plan](development-plan.md) one step at a time. They are written for Claude Code, and they work the same way in Codex and Cursor.

They cover portled-api only. Document extraction is a separate service, portled-doc-extractor, with its own repository, plan and prompts ([ADR-0019](decisions/0019-document-extraction-service.md)). The prompts below that mention it say exactly what to ask for or copy from it. [Hand the extraction work to portled-doc-extractor](#hand-the-extraction-work-to-portled-doc-extractor) starts that project.

The standing rules live in [`AGENTS.md`](../AGENTS.md) at the repo root. Codex and Cursor read it directly, and Claude Code reads it through `CLAUDE.md`, which imports it. The rules cover how to do a step, which checks to run, the code rules and what to report. The workflows (planning, implementing, testing, reviewing, debugging, verifying and docs) are [agent skills](../AGENTS.md#skills) in `.agents/skills/`. That keeps each prompt below short: it names the step, the doc sections to read, and the places where the step is easy to get wrong.

## Before you start

Do these once:

1. **Install the tools.** Docker Desktop must be running. Then:
   ```bash
   brew install gh hadolint actionlint
   gh auth login
   ```
   This repository needs no OCR tools: OCR belongs to the extractor's repository. From step 3.2 the integration tests start an S3-compatible store with Docker, as they start PostgreSQL.
2. **Review the open decisions** in the [plan's table](development-plan.md#open-decisions-and-additions-to-the-spec). The step prompts name the decision due at that step and say "use the default". To override one, edit that line before you paste the prompt, or use the [Change a decision](#change-an-open-decision) prompt first.
3. **Commit the docs** with the [first commit](#first-commit-of-the-docs) prompt, so that every step branch starts from a clean `main`.
4. **After step 0.7**, protect `main` on GitHub: require pull requests and the `checks` and `image` status checks.
5. **Before step 3.3**, start the extractor's project with the [hand-over prompt](#hand-the-extraction-work-to-portled-doc-extractor), so it can build its protocol client against contract 1.0 while this repository builds Stage 3. The two projects then move in parallel, and meet at steps 3.11 and 4.2.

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
| 8 | Tell the extractor | When a step changed the contract, release it and paste [Sync the extractor](#sync-the-extractor-after-a-contract-release) in the extractor's repository. |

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
From step 3.2 the tests also start an object store container: if it fails to start, look at its container log before the tests' output. Once step 4.2 is done the image job also runs the extractor's pinned image: if only that part fails, check whether its digest or contract version moved, and tell me rather than changing the pin.
```

### Resume an unfinished step

```text
Step <N.M> was started in an earlier session and isn't finished. Read git status and git diff, and compare the work with the step in docs/development-plan.md. Tell me what is done and what is left. Then finish the step, following AGENTS.md.
```

### Stage gate

```text
Stage <N> is finished. Check it before I close it:
1. On an up-to-date main, run the checks from AGENTS.md and every Done when test of the steps in Stage <N>. List each one as pass or fail.
2. Rebuild and restart the Compose stack with docker compose up --build -d. Run the Stage <N> demo from docs/development-plan.md#stage-demos and show me the output. Stages 0 and 4 have no demo: for those, show the readiness check instead. For Stage 3, run the extractor from its own project in drain mode with its controlled model unless I say otherwise, or the demo's automated twin if its image doesn't exist yet, and say which. If the demo users already exist, use new logins. Never run docker compose down -v: it deletes the database and the stored originals.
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

### Change the internal contract

```text
I want to change the internal contract, docs/contracts/document-extraction-v1.yaml: <the change>.
Before any code changes:
1. Say whether it is additive (a new optional request field, a response field, an endpoint, a reason code with its class, a higher limit) or breaking. A breaking change is /internal/v2 and needs a new ADR: stop and tell me.
2. Bump info.version's minor number and the version the API sends, and update the YAML, its examples and docs/import-pipeline.md.
3. List what the extractor must do to use it, and what still works for an extractor on the old version.
4. Show me the doc diff and wait for my OK. Then implement it with the contract tests first.
```

### Hand the extraction work to portled-doc-extractor

Paste this in a session in the extractor's repository, not in this one. It starts that project's own planning.

```text
This repository is portled-doc-extractor, a new service. Its requirements come from portled-api, at <path or URL of the portled-api checkout>, which owns the contract between the two.
1. Read, in portled-api: docs/extractor-requirements.md, docs/contracts/document-extraction-v1.yaml, docs/decisions/0019 to 0024, and spec §6 and A07, A10 and A16 in portfolio-ledger-spec-en.md.
2. Copy docs/contracts/document-extraction-v1.yaml into this repository as a pinned snapshot, unchanged, with a note of the portled-api commit it came from. Never edit the copy.
3. Write this project's own AGENTS.md, ADRs (starting with the decisions extractor-requirements.md#decisions-to-adopt lists), development plan and build prompts, following the suggested build plan E0 to E8. Never import portled-api's code or share a package with it.
4. Show me the plan and wait for my OK before writing any code.
```

### Sync the extractor after a contract release

```text
portled-api released contract version <1.N> at commit <sha>. In this repository (portled-doc-extractor):
1. Replace the contract snapshot with that version, byte for byte, and record the commit.
2. Run the contract tests. List what is new, and whether this extractor must change to keep working. An additive version needs no change.
3. Don't send any new request field until the API that serves you is at <1.N> or later.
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
| 3.1 | yes | Approve each test that is removed or rewritten. Run [the upgrade](operations.md#upgrading-past-the-bundled-worker) on your own stack after the merge. |
| 3.2 | yes | After the merge, add the object store's secrets to your `.env` from `.env.example`, and run `docker compose up --build -d`. |
| 3.3 | yes | Start the extractor's project ([hand-over prompt](#hand-the-extraction-work-to-portled-doc-extractor)) if you haven't. Copy the extractor's client secret from Keycloak to the extractor's secret store ([operations.md](operations.md#the-extractors-client)). |
| 3.4, 3.5, 3.7, 3.9 | yes | |
| 3.11 | | Give the path and commit of the extractor's fixtures and recordings, or accept hand-written ones. Choose the controlled or a real model for the demo. |
| 4.2 | | Publish the extractor's image and give its name and contract version |
| 4.3 | | Run the extractor's real-model evaluation in its repository, and give the report |
| 4.4 | | Read both READMEs as a newcomer would, and fill in the TODOs in the handoff |
| 5.1, 5.1.1, 5.3, 5.4, 5.5, 5.5.1, 5.5.2, 5.6.1 | | |
| 5.2 | | After the merge, add the client `portled-ui` once to the realm of a stack you already have, as `docs/operations.md` then says. If your `.env` sets `PORTLED_OIDC__USER_CLIENTS`, add `portled-ui` to it. |
| 5.6, 5.7 | yes | |

The prompts for steps 0.1 to 2.11 are kept as they were run. Some of them mention the bundled worker, the `originals` volume or Docling, which step 3.1 removes or which moved to the extractor.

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

These prompts follow the plan as replanned on 2026-12-15, with extraction in the separate service portled-doc-extractor. Each one is tested here with the controlled extractor, so none waits for the extractor's repository. The prompts of the earlier Stage 3 are replaced. The [step migration](development-plan.md#step-migration-from-the-previous-plan) says where their work went.

#### 3.1 Remove the bundled worker and transition database privileges

```text
Implement step 3.1 (Remove the bundled worker and transition database privileges) from docs/development-plan.md.

Read: docs/decisions/0019-document-extraction-service.md, docs/data-model.md#roles-bootstrap-and-grants, docs/data-model.md#migration-conventions, docs/operations.md#database-roles, docs/operations.md#upgrading-past-the-bundled-worker, docs/testing.md#database-fixtures.

Focus:
- This step removes code that tests cover. AGENTS.md forbids deleting a test, or code a test uses, without my OK. In your plan, list every test you will delete or rewrite, with the reason, and wait for my OK before you touch any.
- Never edit revisions 0001 to 0015: a clean database must still replay them, and they grant to portled_worker. Revision 0016 revokes exactly what they granted, and its downgrade grants it back. Leave grant_runtime's worker parameter as it is; new revisions pass worker=[].
- The bootstrap stays idempotent: it creates portled_worker NOLOGIN on a new cluster, and on every run sets NOLOGIN and PASSWORD NULL and revokes its CONNECT. It takes only migrator_password and api_password.
- worker_id and worker_database in tests/conftest.py belong to pytest-xdist, not to the document worker. Keep them.
- Prove the upgrade on a Compose volume made before this step, as operations.md#upgrading-past-the-bundled-worker describes: use a throwaway project (docker compose -p <name>), never my stack. Show me rolcanlogin and the role's privileges afterwards.
- Finish with the grep from the step's Verification, and show me that it prints nothing.

Plan first: before writing code, show me your plan (files, the revision's grants and revokes, the bootstrap change, and every test you will change) and wait for my OK.
```

#### 3.2 Object storage, document intake and private downloads

```text
Implement step 3.2 (Object storage, document intake and private downloads) from docs/development-plan.md.

Read: docs/decisions/0020-originals-in-s3-object-storage.md, docs/import-pipeline.md#intake-and-object-storage, docs/import-pipeline.md#storage-recovery, docs/security.md#file-privacy, docs/operations.md#object-storage, docs/api.md#documents-and-review, docs/api.md#idempotency, docs/testing.md#object-store, and the "Upload" example in docs/api.md#examples.

Decisions: open decisions #10 (Garage as the local store, SeaweedFS as the fallback), #11 (boto3 behind OriginalStore) and #12 (Idempotency-Key on POST /imports). Use the defaults.

Focus:
- Look up the current Garage release and its image digest, and the current boto3 release, and check boto3 installs on Python 3.14. Record both in docs/operations.md#pinned-tool-versions. Before anything depends on it, prove with a test that the pinned store honours a presigned GET with path-style addressing, refuses it after expiry, and refuses it for another key. If Garage fails, stop and tell me before you switch to SeaweedFS.
- Follow the intake sequence exactly: spool and hash, upsert pending, put, then stored together with the job. Enforce PORTLED_MAX_UPLOAD_BYTES while streaming, and delete the temporary file in every case.
- Object keys are built from owner_id and file_id only, never from the client's filename. Only imports/object_store.py imports boto3 or botocore: extend the architecture test.
- Test every row of import-pipeline.md#storage-recovery that this step can produce, against the real store: a failed put, a failure after the put, a lost commit with an Idempotency-Key, and two concurrent uploads of the same bytes (20 repetitions, asserting the end state).
- The storage commands run as portled_migrator in the migrate service and list owners through the auth service, which alone calls auth_list_users. The sweep deletes the row before the object, under a condition on updated_at.
- Readiness still checks only the database. A store outage gives 503 object_store_unavailable on uploads and downloads only.
- python-multipart moves from the dev group to the runtime dependencies, because an application route now takes a form.
- Start tests/acceptance/test_a16_extractor_offline.py with the offline intake part, and add the file parts of test_a11 and test_a12.
- Run the Done when against Compose: objectstore healthy, objectstore-init completed, an upload and a download with curl that return the same bytes.

Plan first: before writing code, show me your plan (files, tables, the store's Compose services, functions, tests) and wait for my OK.
```

#### 3.3 Service authentication and atomic job claiming

```text
Implement step 3.3 (Service authentication and atomic job claiming) from docs/development-plan.md.

Read: docs/decisions/0021-internal-job-api-over-postgresql-queue.md, docs/decisions/0022-service-authentication-for-internal-endpoints.md, docs/contracts/document-extraction-v1.yaml (the info description, POST /jobs/claim and its schemas), docs/security.md#service-access, docs/security.md#presigned-urls, docs/import-pipeline.md#jobs-leases-and-retries, docs/import-pipeline.md#cloud-processing-consent, docs/data-model.md#imports, docs/data-model.md#security-definer-functions, docs/operations.md#the-extractors-client, docs/testing.md#controlled-extractor, docs/testing.md#contract-tests.

Decision: open decision #3 (allow_cloud_processing defaults to false, and the API checks it at every claim of an external extractor). Use the default.

Focus:
- The contract is the authority. Implement POST /internal/v1/jobs/claim exactly as the YAML defines it, and nothing of the other endpoints yet. If the contract seems wrong, stop and tell me: a change to it is a contract change, not an implementation detail.
- service_caller_dependency reuses AccessTokenValidator and the signing keys, then checks the client, then the role. It never finds or provisions a user. Every /internal/v1 route depends on it and no other route does. ApiSettings refuses a client in both PORTLED_OIDC__USER_CLIENTS and PORTLED_EXTRACTOR__CLIENT_IDS.
- The realm import holds no secret: Keycloak generates the client's. Its only user entry is the client's service account, with portled-extractor. Check Keycloak's documentation for the import format of a service account before you write it.
- claim_extraction_job is a hardened SECURITY DEFINER function owned by portled_job_dispatch, executable only by portled_api, called only from imports/jobs.py. Add it to test_definer_functions.py and the architecture test. In this step it claims only jobs without a lease.
- The lease token is 32 bytes from secrets, returned once, stored as its SHA-256. The presigned URL expires with the lease at the latest. Neither is ever stored or logged: add Lease-Token, lease_token and url to the redaction, and prove it with caplog.
- An external extractor never gets a job whose owner hasn't allowed cloud processing: that job fails with cloud_processing_disabled, no URL is made, and the claim tries the next one.
- Build tests/support/controlled_extractor.py (claim and download only for now) and tests/contract/test_document_extraction_contract.py. Look up PyYAML and jsonschema, pin them in the dev group, and record them.
- Race the claim: 10 concurrent claims for 5 jobs, 20 times, each job leased exactly once.
- PORTLED_LOCAL_HOST_ALIASES accepts single DNS labels only. Prove on a throwaway Compose project that a container on portled-link gets a client-credentials token and claims through http://portled-api:8000, and that the same token gets 403 at /api/v1/auth/me. Never touch my stack.

Plan first: before writing code, show me your plan (files, tables, the definer function, the realm changes, tests) and wait for my OK.
```

#### 3.4 Job leases, heartbeats, retries and recovery

```text
Implement step 3.4 (Job leases, heartbeats, retries and recovery) from docs/development-plan.md.

Read: docs/import-pipeline.md#jobs-leases-and-retries, docs/import-pipeline.md#stages, docs/import-pipeline.md#storage-recovery, docs/import-pipeline.md#cloud-processing-consent, docs/contracts/document-extraction-v1.yaml (heartbeat, download-url, context, fail, release, FailureReason, and the Leases, Retries and Idempotency parts of its description), docs/decisions/0021-internal-job-api-over-postgresql-queue.md, docs/data-model.md#security-definer-functions, docs/testing.md#failure-injection.

Decisions: open decisions #15 (no requeue endpoint: an owner uploads again) and #16 (a 120-second lease, 5 consecutive technical failures, backoff from 30 seconds to 1 hour). Use the defaults.

Focus:
- A request is accepted only if its token's lease is the job's current one, not ended and not expired by the API's Clock. Lock the job row in the owner's context before any write. Everything else gets 409 lease_lost with lease_status. Tests move a FixedClock, never sleep.
- job_lease_for_token is the only lookup by token, hardened like claim_extraction_job. The claim now takes over an expired lease, and counts one technical failure only when that lease saved nothing. Replace the function in a new revision; never edit revision 0018.
- The failure classes and the backoff are pure functions in imports/core/retries.py, with a unit test for every FailureReason.
- complete, fail and release end the lease once and store their digest and response. A repeated request gets the stored response with Idempotent-Replayed: true.
- The offline guarantee is a test: with no extractor and the clock 180 days on, every job is still queued with technical_failures = 0, and a claim then succeeds with a working URL. Add it to test_a16_extractor_offline.py.
- For original_not_found and original_checksum_mismatch, check the object yourself before you fail the job with original_unavailable. A report the object contradicts counts as a technical failure.
- context returns only the owner's catalog, read under RLS. Prove that Boris's job's context holds nothing of Alice's.
- Extend the controlled extractor and the contract tests to every endpoint of this step.

Plan first: before writing code, show me your plan (files, the revision, the lease check, the retry table, tests) and wait for my OK.
```

#### 3.5 Extraction results, chunks and checkpoint persistence

```text
Implement step 3.5 (Extraction results, chunks and checkpoint persistence) from docs/development-plan.md.

Read: docs/import-pipeline.md#extraction-results-and-checkpoints, docs/contracts/document-extraction-v1.yaml (PUT chunks, complete, ChunkResult and its schemas, and the Checkpoints, Evidence references and Payload limits parts of its description), docs/data-model.md#imports, docs/decisions/0023-controlled-extractor-in-ci.md, docs/testing.md#controlled-extractor, docs/testing.md#failure-injection, spec §6.

Decision: open decision #19 (hand-written recordings until the extractor produces them). Use the default.

Focus:
- The result models in imports/core/results.py follow the contract's schemas field for field, with extra="forbid". The contract tests prove the two agree in both directions.
- The digest is the SHA-256 of the canonical JSON of the request body. checkpoint_key is the SHA-256 of the attempt's versions. A claim with other versions supersedes the open attempt.
- Chunks are saved in order. The same digest replays, another one gets 409 chunk_conflict, a gap gets 409 chunk_out_of_order. Every cited fragment ref must be known in the attempt.
- Draft items and evidence are written only in complete, in one transaction, under UNIQUE (owner_id, attempt_id, seq) and UNIQUE (owner_id, draft_item_id, fragment_id). A suggested account that isn't the owner's is dropped.
- Write the extraction part of A10 with the controlled extractor: stop after chunk 1, move the clock past the lease, take over, and check the checkpoint, the stale holder's 409, and evidence identical to an uninterrupted run. Drop the response of a chunk and of complete, repeat them, and check that no row was added.
- Write the CSV fixture's recordings by hand from the synthetic CSV, and say so in your report.
- Until step 3.6, a completed attempt stops at checking.

Plan first: before writing code, show me your plan (files, tables, the merge, the digest, tests) and wait for my OK.
```

#### 3.6 Financial validation and reconciliation

```text
Implement step 3.6 (Financial validation and reconciliation) from docs/development-plan.md.

Read: docs/import-pipeline.md#validation-checks, docs/extractor-requirements.md#source-validation, docs/contracts/document-extraction-v1.yaml (DraftItem, Fragment, Cell, CarryContext, ExtractorIssue), spec §6.

Focus:
- The checks are pure functions in imports/core over the stored items, excerpts and fragments. They never rely on the extractor's own verdicts, and they never call a model.
- Every API issue code in import-pipeline.md#validation-checks has a unit test that raises it and one that doesn't. The extractor's codes are stored as they came, marked source: extractor.
- Parse amounts and dates with the document's own conventions. Never guess silently: an ambiguity becomes an issue for review.
- Reconcile opening + movements = closing per section, account and currency, from the balance_snapshot items with a balance_role, or report reconciliation_insufficient_data.
- The bounded model retry and OCR confirmation are the extractor's, not this step's.
- A completion now ends in review, with the issues on their items. Finish test_a16_extractor_offline.py.
```

#### 3.6.1 Financial validation hardening

```text
Implement step 3.6.1 (Financial validation hardening) from docs/development-plan.md.

Read: docs/import-pipeline.md#validation-checks, docs/accounting.md#operation-variants, docs/contracts/document-extraction-v1.yaml (DraftItem, DraftComponent, DraftTerms, Fragment, Cell, CarryContext), spec §6, and the step 3.6 code: src/imports/core/conventions.py, checks.py and reconciliation.py, and src/imports/results.py.

The final review of step 3.6 found ten gaps. Each one below gives its reproduction and the behaviour it must have. For each, write a regression test first, in the layer named, and see it fail for the reason given. Then fix it, and keep a test of the valid layout beside it. The tests of step 3.6 must keep passing, unchanged in what they assert. Add no issue code, and change neither the contract nor the schema.

Critical:
1. Percentages read as money. In the synthetic CSV without its pending hold, the interest row's evidence shows "2.15%" and the interest item, 2.15 GEL, passes and counts. A number that "%" follows is a rate: no amount check, fee or reconciliation reads it as money. Expect amount_not_in_excerpt, and no count. Unit, test_checks.py and test_reconciliation.py.
2. Ambiguous signs and grouped suffixes. "–45.50", with an en dash, reads as +45.50, and "-1  234.50", with two spaces, reads as +234.50. A sign the convention doesn't declare, including dashes other than the minus and U+2212, leaves the sign unclear, and a group of digits behind any run of grouping spaces is part of the number. Neither is ever read as positive or counted. Unit, test_conventions.py and test_checks.py.
3. Columns of conflicting meanings. With negative_style minus_sign, a column C that the chunk declares both debit and credit, or both debit and amount, accepts an incoming 45.50. A column with more than one declared meaning gives no direction, whatever the style: expect sign_mismatch, and an unresolved sign that reconciliation doesn't count. Unit, test_checks.py.
4. Currencies an excerpt contradicts. In a GEL section, the amount cites "12.11.2026 | Interest | 45.50 | USD", or the same row with "$", and a separate currency citation cites "GEL". A currency that the amount's own row contradicts in its currency column, fee clauses excluded, is currency_ambiguous, blocking, and never counts, whatever the other citation shows. Unit, test_checks.py, and in test_reconciliation.py the item leaves its ledger insufficient.
5. Clipped fee clauses. A transfer's fragment ends "fee 2.00 USD", its excerpt stops after "2.00", and the item has no fee component. The fee is the fragment's, written as it stands: expect fee_mismatch, although the excerpt leaves its currency out. Unit, test_checks.py.
6. Items without a section. In the synthetic CSV without its pending hold, the 300 GEL transfer without its section_ref gives a false discrepancy of -300. The pending hold without its section_ref gives a false clean result instead. An item without a section, or in a section that no merged section names, could belong to any compatible ledger of its account and currency: leave those ledgers with insufficient data, unless its membership is unambiguous. Unit, test_reconciliation.py, and integration, test_complete.py.
7. Successive balances of one ledger. Two closing balances of one section, account, currency and date, 500.00 then 1356.65: the second matches the movements and the first doesn't, and the later value silently replaces the earlier one. Two balances of one role, ledger and date that differ are a conflict: flag it, and don't count the ledger as clean. Balances of successive periods, on different dates, stay reconcilable from the first opening to the last closing. Unit, test_reconciliation.py.
8. Unsigned contract terms. Terms accept a rate of 12 from "-12%", a payment of 20 from "-20.00 GEL", and a payment of 41 from "Term deposit 41". A term's rate and each payment's amount must agree with the sign the evidence shows, and must stand in that payment's own evidence, with its due date and its currency, never in a label. Expect amount_not_in_excerpt with fields terms. Unit, test_checks.py.

Important:
9. Supplied currency cells. In an XLSX, a row shows GEL while its currency cell stores an empty value, or ATM, and the item passes. A term payment's cell shows GEL and stores USD, and passes. A currency cell that the row supplies must store the currency it shows: an empty, unknown or other stored value is currency_ambiguous and never counts. A cell the row leaves out, as the contract's example of A8:D8 leaves out D8, is still read from its text alone. Unit, test_checks.py, with the contract's example still raising nothing.
10. The net-income exception. Interest of 45.50 GEL, with evidence showing that amount alone, accepts an invented gross of 50.00 and a withholding of 4.50, and counts as net income. The exception applies only when the excerpts citing the components show the gross, each withholding and each fee. Otherwise flag the unsupported components, and leave the ledger with insufficient data. Unit, test_checks.py and test_reconciliation.py.

Also:
- Each check and its count read one rule: a value the checks don't support is never counted.
- Update docs/import-pipeline.md#validation-checks with each rule.
- Run every check in AGENTS.md, and both verification commands of the step.
```

#### 3.6.2 Extractor-owned source checks

```text
Implement step 3.6.2 (Extractor-owned source checks) from docs/development-plan.md.

Read: docs/decisions/0024-extractor-owned-source-checks.md, docs/import-pipeline.md#validation-checks, docs/extractor-requirements.md#source-validation, docs/contracts/document-extraction-v1.yaml, spec §6, and the code of steps 3.6 and 3.6.1: src/imports/core/checks.py, conventions.py, reconciliation.py and results.py, src/imports/results.py, and the save_draft call in src/imports/jobs.py.

Focus:
- The API validates structured data and arithmetic only. Remove every word list and all reading of excerpts, cells, columns and conventions, with the five issue codes that came from it. An excerpt is only looked up in its cited fragments, as a plain substring.
- invalid_value is one issue per reason, scale_exceeded or invalid_date, and names every field at fault. Values inside components or terms are reported as components or terms.
- Reconciliation counts an operation's magnitude by its direction, and never infers one. Net income counts once when its components add up. The uncounted reason fees goes.
- Keep the contract's models, and keep storing carry_out, cells and fragments. No migration, no new dependency.
- Contract 1.1.0 changes prose only. A request with version 1.0 is still accepted, with a test.
- Tests whose only subject is how the API reads document text go. Rewrite any test that also covers behaviour that stays. If you are unsure about one, keep it and ask.
- The same structured item gets the same issues with an English, a Russian and a Georgian excerpt.
```

#### 3.7 Ledger matching

```text
Implement step 3.7 (Ledger matching) from docs/development-plan.md.

Read: docs/import-pipeline.md#ledger-matching, docs/accounting.md#transfers-and-transit, the A08 row in docs/testing.md#acceptance-matrix, and spec §6 and A08 in §8.

Focus:
- Apply the matching rules in the order import-pipeline.md gives them. Scoring and joining are pure (imports/core/facts.py, joining.py and matching.py). The queries run under the owner's RLS context, inside the complete transaction, in batches.
- Join two legs only where import-pipeline.md#joining-two-legs says the document proves it. A wrong exchange still reconciles, so every other pairing is a candidate only.
- The same amount and date only makes a candidate. It is never linked automatically, and two genuine same-day entries stay separate.
- Write the A08 recordings for the controlled extractor, and start test_a08_duplicates.py with the candidate assertions before commit. Add the matching case to test_a12: Boris never sees Alice's records as candidates.

Plan first: before writing code, show me your plan (files, functions, queries, tests) and wait for my OK.
```

#### 3.8 Review API

```text
Implement step 3.8 (Review API) from docs/development-plan.md.

Read: docs/import-pipeline.md#review, docs/api.md#documents-and-review, docs/api.md#pagination, and the spec's §5 section "Documents and review".

Focus:
- Every PATCH takes expected_revision. A stale one gets 409 stale_revision. Each accepted change bumps the import revision by exactly one.
- An account mapping applies to every item with the same account_ref, in the same transaction, and the response lists them.
- create takes an optional with_item_id, which joins two legs (import-pipeline.md#joining-two-legs). A decision on a joined item is the pair's.
- After each change, re-run only the checks and the matching that the change affects.
- A review action on an import that isn't in review gets 409 import_not_in_review. Linking two items to the same target gets 409 candidate_already_linked.
- Boris gets 404 on Alice's import and items.
```

#### 3.9 Atomic import commit

```text
Implement step 3.9 (Atomic import commit) from docs/development-plan.md.

Read: docs/import-pipeline.md#commit, docs/architecture.md#the-shared-posting-path, docs/accounting.md#concurrency-and-locking, docs/accounting.md#idempotency, docs/data-model.md#ledger, docs/testing.md#failure-injection, and "Definition of done" in spec §8.

Focus:
- The whole batch is one transaction. Lock the union of everything the commit touches up front, in the global lock order.
- Operations go through posting_handler, through the same functions manual entry uses. There is no second posting path.
- Add source_kind and import_job_id where data-model.md says they arrive with this step, in one revision with a working downgrade.
- A second commit gets 409 import_already_committed, even with a new Idempotency-Key.
- A failure injected at the N-th posting leaves no movements, evidence links or idempotency rows, and the import stays in review. The next commit succeeds.
- GET /operations/{id} returns each piece of evidence with its file locator and excerpt, so the supporting fragment opens from the operation.
- Finish test_a08_duplicates.py, write the commit part of test_a09, and finish the import parts of test_a12.

Plan first: before writing code, show me your plan (files, tables, functions, tests) and wait for my OK.
```

#### 3.9.1 Whole-batch lots and commit follow-ups

```text
Implement step 3.9.1 (Whole-batch lots and commit follow-ups) from docs/development-plan.md.

Read: docs/import-pipeline.md#commit, docs/import-pipeline.md#posting-order, docs/import-pipeline.md#items-that-cant-be-posted, docs/accounting.md#lots-and-cost-lineage, docs/accounting.md#deferred-checks, and the step 3.9 code: src/imports/commit.py, src/imports/core/commit.py and commit_order.py, and src/ledger/posting_handler.py.

The reviews of step 3.9 left five things open. Each one below gives its reproduction and the behaviour it must have. For each reproduction, write a regression test first, in the file named, and see it fail for the reason given. Then fix it. The tests of step 3.9 must keep passing, unchanged in what they assert. Add no migration, no dependency and no setting, and don't change the contract.

Important:
1. An opening already recorded is judged from the half-posted batch. src/ledger/posting_handler.py, _attribute: unexplained_openings covers only the openings the import adopts. For a recorded one, _attribute still calls _unknown_through at each posting, which counts only the legs posted so far. That contradicts step 7 of docs/import-pipeline.md#commit and rule 3 of its posting order. Reproduce over HTTP, at a ledger-mode account that holds one security, with an opening recorded by hand:
   A. An opening of 10 units on 31 October. Import: buy 20 on 1 October, sell 10 on 5 October, sell 10 on 6 October. The commit gets 409 lot_allocation_conflict naming the first sale. The same rows commit when the balance of 10 is adopted in the import. Expect the commit to succeed.
   B. An opening of 7 on 4 November. Import: buy 5 on 1 October, sell 2 on 5 October, buy 4 on 20 October, and a closing balance of 7 on 31 October, adopted. It commits, but the sale is unresolved: lots of 5 and 4, with -2 in no lot. Expect lots of 3 and 4.
   C. An opening of 7 on 31 October, and the trades of B with nothing adopted. It commits with the same loss as B. Expect lots of 3 and 4.
   Fix: before posting, work out the verdict for the opening that will anchor each touched holding after the batch, adopted or recorded, from all the legs: those recorded, less those the batch replaces, and those it posts. With deferred, _attribute uses that verdict instead of _unknown_through. Adding the verdict to the current check is not enough for B and C, where the half-posted batch makes the sale uncertain and the whole batch doesn't. Manual entry stays as it is.
   Tests: A, B and C in tests/integration/imports/test_commit.py, beside test_rows_that_reach_the_closing_balance_only_halfway_do_not_explain_it.

Minor:
2. Income that names an unknown asset loses it. src/imports/core/commit.py, _income: an asset_hint that names no asset of the owner becomes a related_asset_id of null, and nobody is told. Reproduce: a dividend with an ISIN the owner hasn't registered commits. Expect 422 unknown_asset at items.<item_id>.asset_hint, and a commit once the owner clears the field. Tests: test_commit.py, with both, and the rule in tests/unit/imports/test_commit_rules.py.
3. A currency that posts no cash gets a fiat asset. src/imports/commit.py, _read_batch: it collects the currency of every item to create. Reproduce: a joined transfer of 4 shares whose items also state an amount of 50 JPY leaves the owner a Yen asset that nothing uses. Expect none. Fix: collect currencies only from items that post cash. Test: test_commit.py.
4. Two evidence models share a name. src/ledger/schemas.py and src/imports/schemas.py each have an Evidence, so OpenAPI publishes them as src__ledger__schemas__Evidence and src__imports__schemas__Evidence. Before step 3.9 the one of imports was published as Evidence, so a generated client now finds it renamed. Fix: give the ledger's a name of its own, such as RecordEvidence. Test: the schema names in tests/integration/api/test_openapi.py.
5. Documentation and style:
   - docs/development-plan.md, the Files list of step 3.9: it names src/imports/service.py::commit, which doesn't exist, and leaves out the real files.
   - docs/testing.md, Concurrency tests: "The same file" follows another file's name now. It means ledger/test_snapshot_concurrency.py, so name it.
   - src/ledger/posting_handler.py, the docstring of DeferredChecks: one line is unwrapped.

Also:
- Update docs/import-pipeline.md and docs/accounting.md where they say how an opening is judged and what income needs.
- Run every check in AGENTS.md, and the verification commands of the step.
```

#### 3.10 Re-extraction with preserved decisions

```text
Implement step 3.10 (Re-extraction with preserved decisions) from docs/development-plan.md.

Read: docs/import-pipeline.md#re-extraction, docs/import-pipeline.md#review, docs/import-pipeline.md#stages, docs/import-pipeline.md#cloud-processing-consent, docs/api.md#spec-additions.

Decision: open decision #1 (add POST /imports/{id}/reextract). Use the default.

Focus:
- Re-extraction starts only from review, takes expected_revision, resets technical_failures and next_claim_at, and goes back to queued. The next claim starts a new attempt, under the owner's consent at that time. A committed import cannot be re-extracted.
- Compute the fingerprints exactly as import-pipeline.md#re-extraction defines them. The diff is a pure function in imports/core/rediff.py, with a unit test for each row of its table.
- An unchanged item keeps its decision and its edits. A changed item goes back to review with changed_since_revision.
- Drive the second attempt with the controlled extractor and a changed recording.
```

#### 3.11 End-to-end multi-format acceptance

```text
Implement step 3.11 (End-to-end multi-format acceptance) from docs/development-plan.md.

Read: docs/testing.md#fixtures, docs/testing.md#controlled-extractor, the A05 and A07 rows of docs/testing.md#acceptance-matrix, docs/development-plan.md#stage-3-demo, docs/extractor-requirements.md#testing, and A05 and A07 in spec §8.

Focus:
- The statements and their recorded results come from portled-doc-extractor's synthetic fixtures and its output on them. Ask me for the path to its checkout and the commit to copy from. If it can't produce them yet, write the recordings by hand from the synthetic statements and say so in your report. Never a real statement, account number or institution name.
- A contract test validates every recording.
- No bank-specific code paths: nothing in the API branches on a bank name or a file name.
- Write test_a07_unfamiliar_layouts.py, the import variant of test_a05_backfill_adoption.py and tests/acceptance/test_stage3_documents.py.
- Then run the Stage 3 demo against Compose. If the extractor's image exists, run it in drain mode with its controlled model. A real-model run costs money, so ask me before doing one. Otherwise run the demo's twin and say so. Show me the output.
```

### Stage 4 — Build and acceptance

#### 4.1 API image hardening

```text
Implement step 4.1 (API image hardening) from docs/development-plan.md.

Read: docs/operations.md#docker-image, docs/operations.md#compose, docs/decisions/0019-document-extraction-service.md, and the spec's §7 section "Image, Compose and GitHub Actions".

Focus:
- Measure the image before you change anything, and report how each change affects its size.
- One image runs api, migrate and the CLI. Only the command differs. It holds no OCR, torch or model SDK: those belong to the extractor's image.
- The runtime user is non-root (uid 10001). The api container has a healthcheck on /health/ready and a read-only root filesystem, with a tmpfs for upload spooling. Prove an upload still works.
- Record the final size in docs/operations.md#docker-image.
```

#### 4.2 Integration smoke tests and restart persistence

```text
Implement step 4.2 (Integration smoke tests and restart persistence) from docs/development-plan.md.

Read: docs/testing.md#end-to-end-tests-with-the-extractor, docs/testing.md#end-to-end-tests-with-keycloak, the A15 and A16 rows of docs/testing.md#acceptance-matrix, docs/operations.md#ci-workflow, docs/operations.md#the-extraction-service, the spec's §7 section "Image, Compose and GitHub Actions", and A15 and A16 in §8.

Focus:
- Ask me for the published portled-doc-extractor image and the contract version it was built with. Resolve its digest yourself, pin it in deploy/docker/compose.extractor.yaml, and record it in docs/operations.md#pinned-tool-versions. If no image is published yet, do the API-only smoke tests and report the step as not done.
- The smoke tests drive the stack only through HTTP and docker compose, as an operator would, in the order the step lists: uploads while the extractor is stopped, drain mode to review and exit status 0, an API restart during an extraction, the extractor restarted on its own, then docker compose down without -v and up, after which the same account, original and import are there.
- The CI image job runs them and writes the commit SHA, the tested image ID and the extractor's digest with its contract version to the job summary.
- Run the whole smoke flow locally first, on a throwaway project. Stop my running stack with docker compose stop beforehand and start it again afterwards. Never run down -v on it.
```

#### 4.3 Full acceptance matrix and evaluation evidence

```text
Implement step 4.3 (Full acceptance matrix and evaluation evidence) from docs/development-plan.md.

Read: docs/development-plan.md#acceptance-matrix, docs/testing.md#acceptance-matrix, docs/testing.md#extraction-quality-evaluation, docs/extractor-requirements.md#evaluation, docs/operations.md#model-selection.

Focus:
- Start with a table: each assertion in the A01–A16 rows of testing.md, and the test that proves it. Fill every gap.
- The real-model evaluation runs in portled-doc-extractor, not here. Ask me for its report. Commit it under docs/reports/ with the extractor's commit and image digest, and check it has every metric testing.md lists. Don't run a model yourself.
- Say in the report which checks used controlled responses (all of this repository's) and which called a real model.
```

#### 4.4 README, quickstart and handoff

```text
Implement step 4.4 (README, quickstart and handoff) from docs/development-plan.md.

Read: docs/development-plan.md#handoff-checklist, docs/operations.md#first-run, docs/operations.md#the-extraction-service, docs/operations.md#the-extractors-client, and spec §1 and "Definition of done" in §8.

Focus:
- Write the README for a developer who has never seen either project: commands they can copy, the output to expect, and nothing that depends on this machine. Link to the extractor's README for its own setup, and don't repeat it.
- Do the dry run yourself. Clone both repositories into a temporary directory, follow only the READMEs, and note every place where you had to improvise. Fix this README until there are none, and list what the extractor's README needs. Stop my stack with docker compose stop first and start it again afterwards. Never run down -v on it.
- docs/handoff.md fills every checklist item with real evidence: the commands actually run, CI run URLs, the commit SHA, the image ID and size, and the extractor's digest and contract version. Leave a TODO wherever only I can supply something, and list those TODOs.
- Update the status table in docs/README.md and the plan status in docs/development-plan.md.
```

### Stage 5 — What the web interface needs

portled-ui is a separate repository with its own plan. No step here waits for it or changes it. Each of these steps but 5.2 and 5.7 changes the public contract ([development-plan.md](development-plan.md#51-the-public-contract-as-a-file)).

#### 5.1 The public contract as a file

```text
Implement step 5.1 (The public contract as a file) from docs/development-plan.md.

Read: docs/api.md#openapi, docs/testing.md#contract-tests, docs/testing.md#test-layers, src/api/openapi.py, src/api/app.py, and docs/system/decisions/0004-public-api-contract-file.md in portled-platform.

Decision: open decision #20. Use the default.

Focus:
- The file must not depend on a deployment. Build the contract from two apps with different settings, one of them under a path prefix, and compare. Taking the oidc scheme out means taking it out of every operation's security list too, or the document names a scheme it doesn't define.
- Change only a copy of the schema. FastAPI caches app.openapi(), and /openapi.json and /docs must keep the oidc scheme and servers.
- info.version is the contract's, not the package's. portfolio-ledger --version doesn't change.
- The command is a development tool in tests/support. Nothing of it goes into src/, the CLI or the image.
- Give the five schemas in the step's table their names before you write the file for the first time. Later it would break clients. Split the model, don't rename in the finished document, and don't turn separate_input_output_schemas off: it changes which fields other answers require.
- No body and no refusal changes with the split. The tests of deposit terms and imports stay as they are.
- Two runs give the same bytes. Check it in two processes, because a set written into the schema changes its order between them.
```

#### 5.1.1 Reason codes in the contract

```text
Implement step 5.1.1 (Reason codes in the contract) from docs/development-plan.md.

Read: docs/api.md#reason-codes, docs/api.md#errors, docs/api.md#openapi, docs/import-pipeline.md#stages, docs/import-pipeline.md#validation-checks, docs/testing.md#contract-tests, src/common/errors.py, src/api/openapi.py, src/imports/core/checks.py, src/imports/core/reconciliation.py, src/imports/core/retries.py and tests/unit/test_reason_codes.py.

Decision: open decision #27. Use the default.

Focus:
- The lists of reason codes are open: the field accepts any string beside its list. A closed enum would make the next code a breaking change.
- Take each list from where the code raises it. A list typed a second time will drift. Codes that only /internal/v1 gives stay out.
- Pydantic's error types reach fields[].reason too. Derive them from the public request models, as the step says, and let an unknown kind of schema node fail the test.
- The check of every error body belongs into the client fixtures, so that every test helps to prove the lists. If it finds a code that api.md doesn't have, add it to both.
- No answer changes, only what the schema says of it.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.2 The web interface's client in Keycloak

```text
Implement step 5.2 (The web interface's client in Keycloak) from docs/development-plan.md.

Read: docs/operations.md#the-realm, docs/operations.md#the-extractors-client, docs/operations.md#rotating-the-extractors-secret, docs/operations.md#upgrading-an-existing-database, docs/security.md#browser-clients, docs/security.md#local-users, docs/testing.md#end-to-end-tests-with-keycloak, and in portled-platform docs/system/contracts.md, "The client portled-ui" with its row on signing out, and docs/system/decisions/0002-portled-ui-is-a-backend-for-frontend.md.

Focus:
- The step has a table of what was proved in a bare Keycloak and what wasn't. Adding the client to an existing realm, reading its secret and rotating it with kcadm.sh are unproven. Run them on a throwaway stack before you write them down, and write only what worked. Never run them on my stack.
- Make that throwaway stack from the realm file of the commit before this step, so the realm really lacks the client.
- Take the client's definition from the realm file, with the address filled in. Don't write the JSON a second time in the docs.
- No secret or password in a command line, a log, the shell history or your report. In the tests, call whatever takes a token, a code or the secret before the assert, and compare booleans.
- The code comes back in the query here, not in the fragment as for /docs. Nothing listens on port 3000 in the test: read the redirect's Location and don't follow it.
- Try signing out first. It was read in Keycloak's source and never run: revoke the refresh token with the client's secret, then open the end-session endpoint with client_id and post_logout_redirect_uri only. If the running Keycloak asks without another client in the session, keeps the session, or refuses a second revocation, stop and report it with the output. Don't change the test to fit and don't look for another way: system ADR-0002 rests on it.
- For the second client, the same browser signs in through portled-swagger without a password. Check that it really is one session before you judge what Keycloak does.
- Don't list client scopes in the realm file: an import that does replaces Keycloak's own.
- PORTLED_OIDC__USER_CLIENTS set in .env replaces the default, so an operator who set it has to add portled-ui.
- CORS stays off.
```

#### 5.3 The value of each holding

```text
Implement step 5.3 (The value of each holding) from docs/development-plan.md.

Read: docs/decisions/0025-holdings-in-the-portfolio-summary.md, docs/accounting.md#valuation-and-report-currency, docs/accounting.md#statement-checkpoints, docs/api.md#ledger-and-portfolio (positions, balance snapshots and the portfolio summary), src/portfolio/service.py, src/ledger/core/balances.py, _checkpoints and _described in src/ledger/service.py, src/portfolio/core/grouping.py and src/portfolio/core/valuation.py.

Decision: open decision #21. Use the default.

Focus:
- summary() already has the positions and their exact values side by side. Keep them. Don't read or value anything twice.
- Round only in the route, each value on its own. Never add up rounded values, and never adjust one so that they fit the total.
- A holding of nothing is listed with its key, but groups stays exactly as it is today.
- The latest statement needs no new query: _read_holdings has every snapshot and every leg up to as_of. Reconcile one statement for each holding, with reconcile_checkpoint, and only when holdings are asked for.
- Whether a snapshot is a checkpoint is decided once, in the ledger's core. Both routes use it. A snapshot-mode holding has none.
- Move the wire model Reconciliation, don't copy it: two classes of one name rename both in the contract.
- Without holdings=true the body has no new key. Compare whole bodies in the test, not single fields.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.4 Newest first

```text
Implement step 5.4 (Newest first) from docs/development-plan.md.

Read: docs/api.md#pagination, docs/testing.md#query-plans, docs/data-model.md#migration-conventions, src/api/pagination.py, list_operations in src/ledger/repository.py, list_imports in src/imports/repository.py, and tests/integration/imports/test_matching_plans.py.

Decision: open decision #22. Use the default.

Focus:
- An ascending cursor keeps its bytes. Only the descending one carries its order.
- Both sort keys turn around together: the date or time, and the ID. The comparison after a cursor turns with them.
- Test days shared by several operations, with a page that ends in the middle of one.
- Judge a plan by the rows it reads under the runtime role with its row policies, never by time and never as superuser.
- One index per table serves both orders. Don't add a second, descending one.
- include_voided looks at the last revision that isn't a void, not at any earlier leg: an active operation that moved from one account to another must not come back in the first one's list.
- A leg of a voided operation has to meet all the filters by itself, as a current one does. The default list doesn't change.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.5 Currencies and countries

```text
Implement step 5.5 (Currencies and countries) from docs/development-plan.md.

Read: docs/api.md#catalog-and-settings, docs/data-model.md#conventions (the two reference tables), docs/architecture.md#source-layout, src/catalog/repository.py and src/imports/core/currencies.py.

Decision: open decision #23. Use the default.

Focus:
- Read the tables that validation reads. Don't write a second list, and don't read the CSV files at runtime: they belong to the baseline revision.
- XTS and XXX are left out. catalog must not import from imports to do it. The test compares the answer with CURRENCIES.
- minor_units is null where ISO 4217 states none, and 0 is a known zero. Don't mix them up.
- The routes need the access token although the data is public, and Cache-Control says private.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.5.1 Cash in a currency that wasn't used before

```text
Implement step 5.5.1 (Cash in a currency that wasn't used before) from docs/development-plan.md.

Read: docs/decisions/0028-a-currency-beside-the-asset-id.md, docs/decisions/0013-idempotency-in-write-transaction.md, docs/accounting.md#operation-variants, docs/accounting.md#idempotency, docs/accounting.md#concurrency-and-locking, docs/testing.md#concurrency-tests, src/ledger/schemas.py, _command and _fiat_asset in src/ledger/service.py, and ensure_fiat_assets in src/catalog/repository.py.

Decision: open decision #25. Use the default.

Focus:
- Before you touch a request model, write down the fingerprint of a full body of each type and place as main gives it. A new field that shows up as null in the dump breaks every key stored before.
- FxLeg.leg() and DisclosedAmount.disclosed() pass their own dump to the core. With a new field that breaks.
- Collect every currency of the command first, then call ensure_fiat_assets once. One call for each field can deadlock with a command that names the same two the other way round.
- The asset is made in the command's transaction, so a refusal takes it away. Test it for a refusal of every kind, by the list of assets before and after.
- Write the rule of one of the two once, cash_in and cash_out included. Their answers and their fingerprints don't change.
- The core, the payload and the answers don't learn about currency.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.5.2 An operation in the form its correction takes

```text
Implement step 5.5.2 (An operation in the form its correction takes) from docs/development-plan.md.

Read: docs/decisions/0029-an-operations-facts-in-the-form-of-a-command.md, docs/accounting.md#corrections, docs/accounting.md#lots-and-cost-lineage, docs/import-pipeline.md#commit, src/ledger/core/commands.py, src/ledger/schemas.py, _payload in src/ledger/posting_handler.py, find_operation in src/ledger/repository.py, and posting in src/imports/core/commit.py.

Decision: open decision #26. Use the default.

Focus:
- Go through the core command, not from one dict to another. Payloads of before lack later fields, and a small Decimal has an exponent there that the API refuses.
- Write the round-trip test first, for all twelve types, and let it find the optional fields in the request models itself.
- A corrected buy opens a new lot, and one that was sold from can't be corrected. That is how corrections work: state it in the test, and don't change it.
- A model used in a request and in an answer makes FastAPI rename its schema. The names in the contract must stay, and step 5.1's test holds that. Don't turn separate_input_output_schemas off for the whole app: it changes which fields other answers require.
- A void's payload is empty. Take the last revision that isn't a void.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.6 What an import needs from its owner

```text
Implement step 5.6 (What an import needs from its owner) from docs/development-plan.md.

Read: docs/decisions/0026-stored-counts-of-an-imports-items.md, docs/import-pipeline.md#review, docs/import-pipeline.md#joining-two-legs, docs/import-pipeline.md#outdated-proposals, docs/import-pipeline.md#re-extraction, docs/data-model.md#imports, docs/data-model.md#migration-conventions, units in src/imports/core/commit.py, src/imports/drafts.py, src/imports/review.py and src/imports/commit.py.

Decision: open decision #24. Use the default.

Focus:
- One function decides whether an undecided item is clear. units calls it, and the one function that stores its result. No query repeats it. The tests of units stay as they are.
- A joined leg is clear only with its partner. A change to the partner can turn this item's is_clear, which then belongs in affected.
- needs_decision is a filter on stored columns. If you find yourself joining the partner in it, stop: the stored flag is wrong or missing somewhere.
- Find every transaction that writes a proposal, an issue, a decision or changed_since_revision, and store is_clear and the counts last in it. A refused commit is one: its second transaction saves new proposals.
- The list sends the same number of statements whatever it holds, and never names draft_items. Count the statements in the test.
- The revision fills in completed attempts of every owner. Turn FORCE off and on again as revision 0025's downgrade does, and compare the result with the function's in the upgrade test.
- document.period is thrown away today. Store it at completion. For attempts from before, only the sections are left.
- Raise the contract's minor version and write the file in this pull request.

Plan first: before writing code, show me your plan (the rule's function, each transaction that stores its result, the revision with its SQL and grants, and the tests) and wait for my OK.
```

#### 5.6.1 One item, its place, and what became of it

```text
Implement step 5.6.1 (One item, its place, and what became of it) from docs/development-plan.md.

Read: docs/import-pipeline.md#review, docs/import-pipeline.md#commit, docs/import-pipeline.md#evidence-after-the-commit, docs/import-pipeline.md#re-extraction, docs/api.md#documents-and-review, docs/api.md#pagination, docs/data-model.md#imports, src/imports/drafts.py, src/imports/review.py, and _link in src/imports/commit.py.

Decision: open decision #28. Use the default.

Focus:
- The one item and the list come from the same function and the same schema. Compare whole bodies in the test.
- after_seq is a filter, not a cursor. It says greater than, and it combines with every other filter.
- record is read from evidence_links. Add no column and no migration, and don't touch the commit. If you find a created or linked item without a link, stop and tell me.
- Read the records of a page in one statement, and none for an import that isn't committed.
- An import's items get new IDs when it is extracted again. An old ID gets 404, unless the item was withdrawn.
- Raise the contract's minor version and write the file in this pull request.
```

#### 5.7 A controlled extractor that runs against a local stack

```text
Implement step 5.7 (A controlled extractor that runs against a local stack) from docs/development-plan.md.

Read: docs/decisions/0027-controlled-extractor-against-a-throwaway-stack.md, docs/decisions/0023-controlled-extractor-in-ci.md, docs/testing.md#controlled-extractor, docs/testing.md#smoke-tests-of-the-compose-stack, docs/testing.md#end-to-end-tests-with-keycloak, docs/import-pipeline.md#jobs-leases-and-retries, tests/support/controlled_extractor.py, and the claim, context, fail and release operations in docs/contracts/document-extraction-v1.yaml.

Focus:
- Safety comes first. A claim can take a real statement of any owner. Write the tests of the refusals and of the unknown file before anything else.
- fail ends an import for good. Send it only for a file whose own recording is a fail.json. Everything else that goes wrong ends with a release, SIGTERM included.
- Release an unknown file only once the queue is empty. Released at once, it is the next one claimed again. Keep its lease alive until then.
- Declare inference_location local. With external, the claim itself fails the jobs of owners who didn't consent.
- portled-api on the shared network can be another project's container. Check it before the first claim.
- The command needs Docker only: no uv, no Python and no .env of the caller. Try it in a shell whose PATH has neither.
- Never read a document's content. Match by the SHA-256 that the claim states.
- The arguments, the exit status and the output are an interface that portled-ui's CI relies on. Document them in docs/testing.md as the step's table says.
- Test only on a throwaway project. Never run the command, or anything else that claims a job, against my stack.

Plan first: before writing code, show me your plan (how each refusal is checked, what happens to an unknown file on every way out, the image, the script and the tests) and wait for my OK.
```
