# ADR-0004: Row-level security, separate roles and SECURITY DEFINER lookups

- **Status:** Accepted, 2026-11-30
- **Spec:** [How PostgreSQL separates portfolios](../../portfolio-ledger-spec-en.md#how-postgresql-separates-portfolios)

## Context
The spec puts these constraints on owner isolation:
- Owner isolation must be enforced by PostgreSQL itself, using `ENABLE` and `FORCE ROW LEVEL SECURITY`.
- A transaction-scoped owner context must be in place for every read and write.
- Runtime roles must have no superuser privilege, no table ownership and no `BYPASSRLS`, and migrations must run under a separate role.
- Pre-authentication credential lookups must stay inside the authentication module.

Some lookups have to happen before any owner is known: finding a user by login, resolving a session or a token, and claiming the next import job across all owners.

## Decision
- **Roles.**
  - `portled_migrator` owns the schema.
  - `portled_api` and `portled_worker` are runtime roles that own nothing and do not bypass RLS.
  - Two NOLOGIN roles own the definer functions.
  - All of them are created by an idempotent bootstrap script that runs outside Alembic.
- **Policies.** One `owner_isolation` policy per private table, comparing `owner_id` to `current_owner_id()` in both `USING` and `WITH CHECK`. An empty context gives `NULL`, so no rows are visible and every write fails.
- **Context.** `owner_transaction()` runs `set_config('app.owner_id', …, true)` at the start of every transaction. It is never set at session level.
- **Pre-auth lookups** go through four narrow SECURITY DEFINER functions:
  - `auth_find_login`
  - `auth_resolve_session`
  - `auth_resolve_token`
  - `claim_import_job`

  Each function has a fixed `search_path` and is executable only by the role that needs it. Its owner role has column-limited `SELECT` plus a policy that names only that owner role.

## Consequences
- No runtime role holds `BYPASSRLS`. A bug in application code cannot read another owner's rows, because PostgreSQL denies it.
- The session and token functions need a secret's digest, so they cannot be used to list users. The `users.status` check inside them means disabling a user takes effect immediately.
- Coverage tests confirm that every table with an `owner_id` has RLS and the policy, and that the grants match the documented matrix ([data-model.md](../data-model.md#roles-bootstrap-and-grants)).
- An existing cluster needs one manual run of the bootstrap script ([operations.md](../operations.md#database-roles)).

## Alternatives considered
- **An auth role with `BYPASSRLS`.** It violates the spec's restriction on runtime roles.
- **Auth tables without RLS and with restricted grants.** It is simpler, but the API role could then read every user's password hash.
