# ADR-0016: Settings of one concern form a group

- **Status:** Accepted, 2026-12-03
- **Spec:** [§7](../../portfolio-ledger-spec-en.md#image-compose-and-github-actions), which asks for settings separated by role and documented in `.env.example`

## Context
Each process reads one settings class from the environment ([operations.md](../operations.md#environment-variables)). The docs already allowed groups, such as `DatabaseSettings`, read from `PORTLED_<GROUP>__<FIELD>`. They gave no rule for when settings form one. So families of settings that belong together were listed as flat names with a shared prefix, such as `PORTLED_SESSION_TTL_SECONDS` and `PORTLED_SESSION_IDLE_SECONDS`. Code then read them one by one, and nothing showed that they belong together.

## Decision
- Two or more settings that configure one concern form a group:
  - a pydantic model of its own, named `<Concern>Settings`, such as `SessionSettings`
  - a field of the process's settings class named after the concern, such as `session`
  - variables named `PORTLED_<GROUP>__<FIELD>`, such as `PORTLED_SESSION__TTL_SECONDS`
- A setting with no siblings stays a flat field, `PORTLED_<FIELD>`, such as `PORTLED_SECRET_KEY`.
- Two flat fields of one class never start with the same word. `tests/unit/test_config.py` fails if they do, because such a pair is a family that should be a group.
- These variables are renamed. ADR-0012's decision stands, and `PORTLED_EXTRACTION__MODEL` is the new name of the variable it describes.

| Old name | New name | Step |
|---|---|---|
| `PORTLED_SESSION_TTL_SECONDS`, `PORTLED_SESSION_IDLE_SECONDS` | `PORTLED_SESSION__TTL_SECONDS`, `PORTLED_SESSION__IDLE_SECONDS` | 1.3 |
| `PORTLED_LOGIN_MAX_FAILURES_PER_LOGIN`, `_PER_IP`, `PORTLED_LOGIN_WINDOW_SECONDS` | `PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_LOGIN`, `__MAX_FAILURES_PER_IP`, `__WINDOW_SECONDS` | 1.3 |
| `PORTLED_TOKEN_DEFAULT_TTL_DAYS`, `PORTLED_TOKEN_MAX_TTL_DAYS` | `PORTLED_TOKEN__DEFAULT_TTL_DAYS`, `PORTLED_TOKEN__MAX_TTL_DAYS` | 1.4 |
| `PORTLED_EXTRACTION_MODEL`, `_EFFORT`, `_MAX_TOKENS`, `_REFUSAL_FALLBACK` | `PORTLED_EXTRACTION__MODEL`, `__EFFORT`, `__MAX_TOKENS`, `__REFUSAL_FALLBACK` | 3.5 |
| `PORTLED_WORKER_LEASE_SECONDS`, `_POLL_SECONDS`, `_MAX_ATTEMPTS` | `PORTLED_JOBS__LEASE_SECONDS`, `__POLL_SECONDS`, `__MAX_ATTEMPTS` | 3.2 |

The worker's group is named `jobs`, after the import jobs it claims, not `worker`: inside `WorkerSettings` the process's own name would say nothing.

## Consequences
- A group shows which settings belong together, and code reads it as one value, such as `settings.session`. A group maps onto the object built from it, such as `SessionPolicy`.
- A group variable that is left out, or given empty, keeps its default. The others in its group are read as usual.
- Names have a double underscore, as `PORTLED_DATABASE__*` already did.
- No release used the old names. The first two families were added in step 1.3 and the others aren't built yet, so no `.env` outside development needs a change.

## Alternatives considered
- **Keep the flat names, and map each one onto a group field with an alias.** Rejected: every field would have two spellings, and the names would hide the structure that the code has.
- **Group only when a family reaches three settings.** Rejected: a pair such as the session lifetime and idle timeout is as much one concern as three settings are.
