# ADR-0015: User administration through definer functions

- **Status:** Accepted, 2026-12-02
- **Spec:** [Owner accounts and access](../../portfolio-ledger-spec-en.md#owner-accounts-and-access), which has the administrator provision each account with `portfolio-ledger users create <login>`
- **Extends:** [ADR-0004](0004-rls-roles-and-definer-functions.md)

## Context
Step 1.2 adds `users create`, `users disable` and `users list`. The CLI runs in the `api` container and signs in as `portled_api`, as the API does ([architecture.md](../architecture.md#runtime-processes)).

The `users` row policy compares `id` with the owner context. In any one transaction, `portled_api` sees at most one user: the owner's own.
- `users create` needs no lookup. It writes the new user in the new user's own owner context. The unique index on `login_normalized` covers every row, including rows the policy hides, so a duplicate login fails the insert.
- `users disable <login>` has to find a user's ID from a login before any owner context exists.
- `users list` has to read every user.

ADR-0004 allows only four definer functions, and none of them lists users. Its `auth_find_login` returns the password hash of the login it is given, because sign-in verifies the password in the API. ADR-0004 rejected a design because the API role could then read every user's hash. A list of logins that `portled_api` could call would bring that back: one call for the logins, then one `auth_find_login` call per login.

## Decision
- **`auth_find_login`** arrives in step 1.2 instead of 1.3. `users disable` finds the user's ID with it, then sets `status` and `disabled_at` in that user's own owner context. Sign-in uses the same function from step 1.3.
- **`auth_list_users()`** is a fifth definer function. It returns `login`, `status`, `created_at` and `disabled_at` for every user, ordered by `login_normalized`. It never returns the password hash.
- **Only `portled_migrator` may execute `auth_list_users`.** `users list` signs in as the migrator and runs in the `migrate` service: `docker compose run --rm migrate portfolio-ledger users list`. `users create` and `users disable` stay on `portled_api` in the `api` container, as the spec's command has it.
- Both functions follow ADR-0004's hardening:
  - `portled_auth_lookup` owns them.
  - Each has a fixed `search_path`.
  - `EXECUTE` is granted to one calling role only.
  - The owner role reads `users` through column-level `SELECT` and the `auth_lookup` policy, which names only that role.

  Giving a function to `portled_auth_lookup` needs that role to hold `CREATE` on schema `portled`. The migration grants it just before the ownership change and revokes it just after, in the same transaction. The owner role then grants `EXECUTE`: a grant the migrator gave itself before the change would pass to the new owner along with the function.
- Only `auth/repository.py` calls the `portled.auth_*` functions. `tests/unit/test_architecture.py` enforces this from this step on.

## Consequences
- `portled_api` still can't list users. SQL that runs as `portled_api`, for example through an injection, needs an exact login to read a hash.
- This doesn't protect against a takeover of the API process itself. In Compose the three login roles share one password, `PORTLED_DB_PASSWORD`, so the `api` container holds the migrator's password too. Splitting the passwords would close that, and is outside this step.
- `users list` run in the `api` container fails with an error that says to run it in the `migrate` service.
- The architecture test keeps the calls inside the authentication module, so a route can't list users or read a hash by accident.
- `tests/integration/db/test_definer_functions.py` finds every definer function in the catalog by its full signature. It checks each one's owner, `search_path` and `EXECUTE` grants, so a function or an overload added later fails the test until the test names it.

## Alternatives considered
- **`portled_api` executes `auth_list_users`.** It is the simplest, but the API role could then read every user's password hash, which ADR-0004 ruled out.
- **A separate admin login role** with its own password, used only by an admin Compose service. While the login roles share one password it protects no more than the migrator does, and it needs a new role, password and variable in the bootstrap, `.env.example` and Compose.
- **No `users list`.** It removes the problem with the least code, but leaves the administrator unable to see the users or their status.
- **`users create` only, with list and disable left for later.** It meets the Done when, but leaves the administrator with no way to stop a user from signing in.
