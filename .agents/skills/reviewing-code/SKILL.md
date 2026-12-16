---
name: reviewing-code
description: Reviews a diff, branch or pull request in portfolio-ledger, and handles review feedback received. The review covers correctness, conformance to the spec and docs, security and owner isolation, tests, and the engineering standard (Clean Code, SOLID, KISS, DRY, YAGNI and typing). Use when asked to review, before reporting a step as done, or when responding to review comments.
---

# Reviewing code

A review finds the problems that matter, and backs each one with evidence. It is not a style pass: Ruff, mypy and Pyright already check style and types.

## Giving a review

### 1. Gather

- The change: `git diff main...HEAD`, plus uncommitted and untracked files (`git status`).
- What it was meant to do: the step in `docs/development-plan.md`, its Done when, and the docs it links to.

### 2. Check, in this order

1. **Correctness.** Does it do what the step says? Trace one real input through the code. Look for wrong results, unhandled cases, off-by-one dates, lost `Decimal` precision, wrong transaction boundaries and races.
2. **Spec and docs.** Behaviour, names, status codes and reason codes match the spec and `docs/`. A deviation is a finding unless the docs were updated in the same change.
3. **Security and isolation.**
   - The owner ID never comes from the client. It comes from the `CurrentUser` that `current_user_dependency` returns. Sessions come only from `owner_transaction` or `system_transaction`, and nothing else sets `app.owner_id`.
   - Every new `/api/v1` endpoint depends on `current_user_dependency`, and every `/internal/v1` endpoint on `service_caller_dependency`. A person's token never reaches `/internal/v1`, and a service token never reaches a user. An internal request never takes an owner: it comes from the job row of the request's lease, and every request about a job checks that lease. No code outside `src/auth` reads a token, a claim or a Keycloak-specific field. No login form, password check, session, personal token or custom token issuance comes back without an ADR that supersedes ADR-0017.
   - Token validation keeps its checks: an allowed asymmetric algorithm, the signature, `typ` `at+jwt`, the exact issuer, the audience, the times. Nothing trusts an unverified claim or takes a URL or algorithm from a token.
   - A new private table has `owner_id`, `UNIQUE (owner_id, id)` and composite foreign keys, and its migration calls `enable_owner_rls()` and `grant_runtime()`.
   - No SQL is built from strings. Secrets are compared in constant time. No secrets, tokens, `Authorization` headers, lease tokens, presigned URLs, document text or model output reach the logs.
   - Original bytes never travel over the internal API. A presigned URL is issued only with a valid lease, for one object, and never outlives the lease.
   - A change to `docs/contracts/document-extraction-v1.yaml` is additive within v1 and bumps its minor version, and the contract tests cover it.
4. **Tests.**
   - Each Done when item has a test that would fail without the change.
   - Each test is in the right layer.
   - Routes, RLS and concurrency run on real PostgreSQL.
   - No test calls a real model, runs the real extractor outside the smoke tests, or sleeps.
5. **Design** (`docs/engineering-practices.md`).
   - Layering: routes are thin, services own transactions, repositories own SQL, rules live in the pure `core/`, and postings go only through `posting_handler`.
   - SOLID, KISS and DRY: each unit has one job, no rule is duplicated, and no abstraction exists without a second use or a needed substitution.
   - YAGNI: no placeholders, no unused dependencies, nothing for later steps. Direct dependencies are pinned with `==`, except the project's own extras in the `dev` group.
   - No unused code: every new class, function, constant, field and setting is referenced by name in application code or in a test. A `getattr` loop over a list of names doesn't count. Search for each name, fields included (`grep -rnw`). No test was deleted without the user's OK.
6. **Readability.** Domain names, small functions, comments that explain why, docstrings where they're needed, precise types, no `Any`, and no `type: ignore` without a reason.
7. **Docs.** Affected docs are updated, versions were looked up and recorded, and no accepted ADR was edited.

### 3. Verify every finding

Confirm each finding before you report it: read the surrounding code, run the test or a quick script. Drop anything you can't back with a concrete failure scenario or a rule in the docs.

### 4. Report

Order the findings by severity, one entry each:

```markdown
**[Critical | Important | Minor] path/to/file.py:42: one-line summary**
What is wrong, and the rule or requirement it breaks.
Failure scenario: a concrete input or state, and the wrong result it leads to.
Fix: the smallest change that resolves it.
```

- **Critical:** wrong results, data leaking across owners, a security hole or a broken check. It blocks the change.
- **Important:** a deviation from the spec or docs, a missing test, or a broken design rule. Fix it before merging.
- **Minor:** naming, clarity or a small simplification. Fixing it is optional.

End with a one-line verdict: ready, ready after the listed fixes, or not ready. If no finding survived verification, say so. Don't invent findings.

## Receiving a review

- Read every comment in full before changing anything, and restate what it asks for.
- Check it against the code and the docs. A reviewer can be wrong, or missing context.
- If it's right, write or extend a test that fails because of it, fix the code, and run the checks. Handle one finding at a time.
- If it's wrong, say why with evidence (code, test output or a doc section), and leave the code alone.
- If it's unclear, ask before implementing anything.
- Don't agree for the sake of it. Report what changed and how you verified it.
