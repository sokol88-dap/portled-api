# portled-api
Portfolio Ledger API

## How it fits together

- **Keycloak** signs people in, and keeps every credential, session and token. It runs as its own service, with its own database.
- **The API** validates each request's access token locally, with Keycloak's public keys, and maps its identity to a local user. That user's ID scopes every row the request reaches, and PostgreSQL's row policies enforce it.
- **PostgreSQL 18** holds the ledger and the document job queue in database `portled`, and Keycloak's data in database `keycloak`, each reached only by its own roles.
- **Object storage**, any S3-compatible store, keeps the original documents in a private bucket. Locally it is Garage, from step 3.2.
- **portled-doc-extractor**, a separate service in its own repository, reads and extracts uploaded documents. It takes jobs from this API over an internal HTTP API, downloads each original through a short-lived URL, and returns structured results for the owner to review. It can stay off for months: the API keeps working and the jobs wait.

The design and its reasons are in [ADR-0017](docs/decisions/0017-keycloak-oidc-local-authorization.md), [ADR-0019](docs/decisions/0019-document-extraction-service.md) to [ADR-0024](docs/decisions/0024-extractor-owned-source-checks.md), [architecture.md](docs/architecture.md) and [security.md](docs/security.md).

## Running it locally

```bash
cp .env.example .env    # replace every change-me with a long random value
docker compose up --build -d
docker compose ps       # db and keycloak healthy; api running
```

Then:
1. Open Keycloak's admin console at `http://localhost:8080/admin` as `admin`, with `KEYCLOAK_ADMIN_PASSWORD` from `.env`. In realm `portled`, create a person and give them the role `portled-user` ([operations.md](docs/operations.md#inviting-a-person)).
2. Open `http://127.0.0.1:8000/docs`, choose **Authorize**, then **authorization_code with PKCE**, and sign in as that person.
3. Try `GET /api/v1/auth/me`. The first call creates the person's user in Portled.

Getting a token for `curl`, linking users from before Keycloak, production settings and troubleshooting are in [operations.md](docs/operations.md#identity-provider).

## Checks and tests

```bash
uv sync --locked --group dev
uv run --locked pytest      # integration tests need Docker, or PORTLED_TEST_DATABASE__*
```

The full list is in [AGENTS.md](AGENTS.md#checks). The smoke tests, with sign-in through Keycloak, run with `pytest -m smoke` against a throwaway stack, which they take down and up again ([testing.md](docs/testing.md#smoke-tests-of-the-compose-stack)).

## Documentation

- [Specification](portfolio-ledger-spec-en.md): the requirements (v1.5)
- [docs/](docs/README.md): architecture, data model, security, accounting, API, import pipeline, operations, testing and ADRs
- [Internal contract](docs/contracts/document-extraction-v1.yaml) with portled-doc-extractor, and the [requirements handed over to it](docs/extractor-requirements.md)
- [Development plan](docs/development-plan.md): the step-by-step build plan, with a "Done when" check for each step and the A01–A16 acceptance matrix
- [Engineering practices](docs/engineering-practices.md): how code is written and reviewed (Clean Code, SOLID, KISS, DRY, PEP 8, Ruff, mypy and Pyright)
- [Build prompts](docs/build-prompts.md): the prompts for running the plan one step at a time
- [AGENTS.md](AGENTS.md): the standing rules for AI coding agents (Claude Code, Codex and Cursor), with the agent skills in `.agents/skills/`
