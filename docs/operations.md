# Operations

This document covers configuration, local runtime, the Docker image, upgrades and CI. It implements the [environment, image, Compose and GitHub Actions requirements of spec §7](../portfolio-ledger-spec-en.md#image-compose-and-github-actions).

## Environment variables

`.env.example` documents every variable and uses placeholders for secrets. To set up a local environment, copy it to `.env` and fill in the secrets. `.env` is git-ignored and excluded from the Docker build context.

| Variable | Used by | Default / example | Secret |
|---|---|---|---|
| `POSTGRES_PASSWORD` | `db` (superuser, used only for initdb) | `change-me` | yes |
| `PORTLED_MIGRATOR_PASSWORD` | `db` bootstrap, `migrate` | `change-me` | yes |
| `PORTLED_API_DB_PASSWORD` | `db` bootstrap, `api` | `change-me` | yes |
| `PORTLED_WORKER_DB_PASSWORD` | `db` bootstrap, `worker` | `change-me` | yes |
| `PORTLED_DATABASE__HOST` / `__PORT` / `__NAME` | `migrate`, `api`, CLI, `worker` | `db` / `5432` / `portled` | no |
| `PORTLED_DATABASE__USER` | `migrate`, `api`, CLI, `worker` | The process's own role: `portled_migrator`, `portled_api` or `portled_worker`. No default. | no |
| `PORTLED_DATABASE__PASSWORD` | `migrate`, `api`, CLI, `worker` | That role's password. Compose sets it from `PORTLED_MIGRATOR_PASSWORD`, `PORTLED_API_DB_PASSWORD` or `PORTLED_WORKER_DB_PASSWORD`. No default. | yes |
| `PORTLED_SECRET_KEY` | `api` | 32+ random bytes, base64. Generate with `python -c "import secrets;print(secrets.token_urlsafe(48))"` | yes |
| `PORTLED_PUBLIC_URL` | `api` | `http://127.0.0.1:8000`. A loopback HTTP URL turns on local mode. | no |
| `PORTLED_TRUSTED_PROXIES` | `api` | empty | no |
| `PORTLED_FILES_DIR` | `api`, `worker` | `/var/lib/portled/files` | no |
| `PORTLED_MAX_UPLOAD_BYTES` | `api` | `26214400` (25 MB) | no |
| `PORTLED_SESSION_TTL_SECONDS` / `PORTLED_SESSION_IDLE_SECONDS` | `api` | `28800` / `1800` | no |
| `PORTLED_TOKEN_DEFAULT_TTL_DAYS` / `PORTLED_TOKEN_MAX_TTL_DAYS` | `api` | `90` / `365` | no |
| `PORTLED_LOGIN_MAX_FAILURES_PER_LOGIN` / `_PER_IP` / `PORTLED_LOGIN_WINDOW_SECONDS` | `api` | `5` / `30` / `900` | no |
| `PORTLED_EXTRACTION_MODEL` | `worker` | `anthropic:claude-opus-5-5` (`controlled` in CI) | no |
| `PORTLED_EXTRACTION_EFFORT` | `worker` | `high` | no |
| `PORTLED_EXTRACTION_MAX_TOKENS` | `worker` | `16000` | no |
| `PORTLED_EXTRACTION_REFUSAL_FALLBACK` | `worker` | `true` | no |
| `PORTLED_CONTROLLED_RESPONSES_DIR` | `worker` (CI only) | `/fixtures/model_responses` | no |
| `ANTHROPIC_API_KEY` | `worker` | — | yes |
| `PORTLED_OCR_LANGUAGES` | `worker` | `eng+rus+kat` | no |
| `PORTLED_WORKER_LEASE_SECONDS` / `_POLL_SECONDS` / `_MAX_ATTEMPTS` | `worker` | `120` / `2` / `3` | no |
| `PORTLED_LOG_LEVEL` | all | `INFO` | no |

Every process reads the same `PORTLED_DATABASE__*` variables, and each one is given the user and password of its own role. In Compose, `api` never gets the worker or migrator password, and the other services are set up the same way. Options such as `sslmode` come from libpq's own variables, for example `PGSSLMODE`.

Each process reads its own settings class in `portfolio_ledger.config`: `MigrationSettings`, `ApiSettings` or `WorkerSettings`.
- A class is made of groups, and each group is a class of its own, such as `DatabaseSettings`. A group's variables are named `PORTLED_<GROUP>__<FIELD>`.
- A class has a field only once code uses that field by name, so each step adds the fields it uses.
- A setting without a default must be given. A process that lacks one stops at start, and a value given empty counts as not given. The error names the missing field, but never quotes a value it was given.
- An optional secret, such as `ANTHROPIC_API_KEY`, is `None` when it is not given.

## Database roles

The roles and their grants are described in [data-model.md](data-model.md#roles-bootstrap-and-grants). They are created by `deploy/postgres/bootstrap-roles.sql`:

- **New Compose volume.** The script runs automatically from `/docker-entrypoint-initdb.d/10-bootstrap-roles.sh`, which passes in the passwords from the environment.
- **Existing cluster, or managed PostgreSQL.** Run it once as a superuser or admin:
  ```bash
  psql "$ADMIN_URL" -v migrator_password=… -v api_password=… -v worker_password=… \
       -f deploy/postgres/bootstrap-roles.sql
  ```
  The script is idempotent. Running it again updates the passwords and leaves the attributes unchanged.
- **Rules for running it.**
  - Each of the three variables must be given and must not be empty. Otherwise the script stops before it changes anything.
  - Don't pass `--single-transaction`. The script creates database `portled` if it is missing, and `CREATE DATABASE` cannot run inside a transaction block.
  - The script turns off psql's statement echo, so `-a` or `-e` cannot copy a password into a log.

## Compose

```mermaid
flowchart LR
    DB["db<br/>postgres:18<br/>healthcheck: pg_isready"] -->|service_healthy| MIG["migrate<br/>alembic upgrade head<br/>(one-shot)"]
    MIG -->|service_completed_successfully| API["api<br/>uvicorn"]
    MIG -->|service_completed_successfully| WRK["worker<br/>document-import-worker"]
```

| Service | Image | Command | Volumes | Ports |
|---|---|---|---|---|
| `db` | `postgres:18` (pinned by digest) | default | `pgdata:/var/lib/postgresql`, `./deploy/postgres/initdb:/docker-entrypoint-initdb.d:ro` | none published |
| `migrate` | project image | `alembic upgrade head` | — | — |
| `api` | project image | `uvicorn portfolio_ledger.api.app:create_app --factory --host 0.0.0.0 --port 8000` | `originals:/var/lib/portled/files` | `127.0.0.1:8000:8000` |
| `worker` | project image | `document-import-worker` | `originals:/var/lib/portled/files` | — |

- **PostgreSQL 18 volume path.** Mount the volume at `/var/lib/postgresql`, not `/var/lib/postgresql/data`. The PG 18 image keeps its data in a versioned subdirectory. Mounting the old path silently creates an empty cluster.
- **Start order.**
  - `api` and `worker` both depend on `migrate` with `condition: service_completed_successfully`.
  - `migrate` depends on `db` with `condition: service_healthy`.
  - Docker reference: [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).
- **Health check.** `api` has a container healthcheck that calls `/health/ready`.
- **CI override.** `compose.ci.yaml` changes three things:
  - It sets `PORTLED_EXTRACTION_MODEL=controlled`.
  - It mounts `tests/fixtures/model_responses` read-only.
  - It uses the image built earlier in the job instead of building a new one.

### First run

The final wording lives in the README (step 4.4). The sequence is:

```bash
cp .env.example .env            # fill in every "change-me" and PORTLED_SECRET_KEY
docker compose up --build -d
docker compose exec api portfolio-ledger users create alice
open http://127.0.0.1:8000/login   # sign in, issue a personal token
curl -H "Authorization: Bearer plt_…" http://127.0.0.1:8000/api/v1/auth/me
```

## Upgrading an existing database

1. Back up the database and the originals volume (see below).
2. Pull or build the new image.
3. Run `docker compose run --rm migrate`. Alembic applies only the new revisions, as `portled_migrator`.
4. Run `docker compose up -d api worker`. Readiness returns `503` until the schema matches the head shipped with the image, so an API on a new image never serves against an old schema.

Production upgrades only go forward. Downgrade scripts exist for development, but they are not a rollback strategy. To roll back, restore the backup.

## Backups and restore

- **Database:** `docker compose exec db pg_dump -U postgres -Fc portled > portled-$(date +%F).dump`
- **Originals:** archive the `originals` volume, for example `docker run --rm -v portled_originals:/data -v "$PWD":/backup alpine tar czf /backup/originals.tgz -C /data .`
- **Consistency.** Back up the database first, then the files. A file without a database row is harmless, because the orphan sweep removes it. A database row without its file is not.

## Docker image

The `Dockerfile` has several stages ([Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/)):

| Stage | Base | Does |
|---|---|---|
| `builder` | `python:3.14-slim` (pinned by digest) + uv from `ghcr.io/astral-sh/uv:<pinned>` | Runs `uv sync --locked --no-dev --no-install-project`, then copies the source and runs `uv sync --locked --no-dev`. Torch comes from the PyTorch CPU index. Downloads the Docling layout and TableFormer models into a model cache. |
| `runtime` | `python:3.14-slim` (pinned by digest) | Installs `tesseract-ocr`, `tesseract-ocr-eng`, `tesseract-ocr-rus` and `tesseract-ocr-kat` with apt, using `--no-install-recommends`. Copies `.venv`, the application, Alembic and the model cache from `builder`. Creates the user `portled` (uid 10001). Sets `HF_HUB_OFFLINE=1` and `OMP_NUM_THREADS`. Runs as `USER portled`. |

- **One image.** The same image runs `migrate`, `api`, `worker` and the CLI. Only the command differs.
- **Size budget.** The target is under 2.5 GB, driven by CPU torch and the OCR models. Step 4.1 records the measured size here.
- **Build context.** `.dockerignore` excludes:
  - `.env*` (but not `.env.example`)
  - `.venv/`
  - `.git/`
  - `**/__pycache__/`
  - `.mypy_cache/`, `.ruff_cache/`, `.pytest_cache/`
  - `.agents/`, `.claude/` and `.cursor/` (agent skills and settings)
  - `tests/fixtures/private/`
  - `*.dump`
  - any local statements directory

## Pre-commit hook

`.githooks/pre-commit` stops a commit that would fail the [CI checks](#ci-workflow) that need no Docker. Turn it on once per clone:

```bash
git config core.hooksPath .githooks
```

- **What it runs.** In order: `uv lock --check`, `ruff check`, `ruff format --check`, `mypy src` and `pytest tests/unit`. It stops at the first one that fails.
- **What it leaves to CI.** The integration and acceptance tests need PostgreSQL, so only CI runs them.
- **What it checks.** The working tree, not only the staged files, so an unstaged change can make it fail.
- **Formatting.** It only checks formatting. Run `uv run --locked ruff format .` to fix it, then stage the result.
  - In VS Code and Cursor, `.vscode/settings.json` makes the Ruff extension (`charliermarsh.ruff`) format Python and sort its imports on save. It reads `pyproject.toml`, so a saved file already passes the check. It overrides a user-level formatter such as Black, whose layout differs.
  - The same file makes the Ruff and Mypy extensions run the versions in `.venv`, which `uv.lock` pins, instead of the copies they bundle. A bundled mypy can be older than Python 3.14's standard library and report, for example, that `uuid.uuid7` doesn't exist.
- **Local uv.** It calls `uv`, which must be the [pinned version](#pinned-tool-versions). Another version refuses to run.

## Merging and cleaning up

- **Merge method.** The GitHub repository allows only **Squash and merge**. Each pull request lands on `main` as one commit, titled after the pull request.
- **Remote branch.** GitHub deletes it when the pull request merges ("Automatically delete head branches").
- **Worktree.** A Claude Code session works in a git worktree under `.claude/worktrees/`. Git refuses to delete a branch while any worktree has it checked out, wherever that worktree lives, so remove the worktree first. Archiving the session in the Claude app also removes a worktree that holds no uncommitted changes, but it moves the session out of the main session list.
- **Local branch.** Delete it from the main checkout once its worktree is gone:
  ```bash
  git worktree list
  git worktree remove .claude/worktrees/<worktree-name>   # only if it is still listed
  git fetch --prune
  git branch -D <branch>
  ```
  Use `-D`, not `-d`. A squash merge puts new commits on `main`, so git reports the branch's own commits as unmerged.

## CI workflow

`.github/workflows/ci.yml` runs on `pull_request` and `push`, with `permissions: contents: read`. Every external action is pinned by commit SHA, and the version is noted in a comment, for example `uses: actions/checkout@<sha> # v5.x.y`.

```mermaid
flowchart LR
    subgraph checks["job: checks (ubuntu, postgres:18 service)"]
        A["uv lock --check<br/>uv sync --locked --group dev"] --> B["ruff check<br/>ruff format --check"]
        B --> C["mypy src"]
        C --> D["pytest<br/>(unit, integration, acceptance,<br/>PORTLED_REQUIRE_OCR_TESTS=1)"]
        D --> E["actionlint<br/>hadolint Dockerfile"]
    end
    subgraph image["job: image"]
        F["docker build"] --> G["compose up (built image,<br/>compose.ci.yaml)"]
        G --> H["smoke: readiness, form sign-in,<br/>token request, statement → review"]
        H --> I["compose down (no -v) + up,<br/>account and original persist"]
        I --> J["job summary:<br/>commit SHA + image ID"]
    end
    checks --> image
```

| Check | Command |
|---|---|
| Dependencies | `uv lock --check`, then `uv sync --locked --group dev` |
| Lint and format | `uv run --locked ruff check .` and `uv run --locked ruff format --check .` |
| Types | `uv run --locked mypy src` |
| Behaviour | `uv run --locked pytest` (PostgreSQL service, `-n auto`) |
| Build files | `actionlint` and `hadolint Dockerfile` at pinned versions |
| Image | `docker build`, a Compose smoke test, a restart, and a persistence check |

- **OCR in CI.** The `checks` job installs Tesseract and its language packs with apt. It caches the Docling models with `actions/cache`, keyed on the Docling version.
- **On failure.** The `image` job prints `docker compose logs` when it fails.
- **Every check is required.** Any failing step fails the workflow.
- **Job summary.** The workflow writes the commit SHA (`$GITHUB_SHA`) and the tested image ID (`docker image inspect --format '{{.Id}}'`) to `$GITHUB_STEP_SUMMARY`.

### Pinned tool versions

Pin these at step 0.1 or 0.7, using the release that is current at that time. Then record them here.

| Tool | Where pinned | Version |
|---|---|---|
| Python | `.python-version`, `requires-python` in `pyproject.toml`, the Ruff and mypy targets, Docker base image | 3.14 |
| uv | `[tool.uv] required-version`, the `uv_build` pin in `[build-system]`, `astral-sh/setup-uv` `version:`, Dockerfile `COPY --from=ghcr.io/astral-sh/uv:<x.y.z>` | 0.13.10 (released 2026-11-24) |
| PostgreSQL | Compose `db` image digest, CI service image, `SERVER_IMAGE` in `tests/integration/conftest.py` | 18 |
| actionlint | CI step | *(record at 0.7)* |
| hadolint | CI step | *(record at 0.7)* |
| GitHub Actions | `ci.yml`, pinned by SHA | *(record at 0.7)* |

`required-version` makes every other uv refuse to run in this project. Install the pinned release with `brew upgrade uv`, `uv self update 0.13.10` or the [installer](https://docs.astral.sh/uv/getting-started/installation/). To move to a new uv, change every place in the uv row in one commit.

## Model selection

- `PORTLED_EXTRACTION_MODEL` takes any PydanticAI model string. The default is `anthropic:claude-opus-5-5`, with `PORTLED_EXTRACTION_EFFORT=high`.
- The provider credentials go in `.env` (for example `ANTHROPIC_API_KEY`). They are never baked into the image.
- To compare models or effort levels, run the extraction evaluation (below) for each candidate. Choose using accuracy, the number of manual edits, and cost per document.
- Owners must turn on `allow_cloud_processing` before any external provider is called ([security.md](security.md#llm-data-handling-and-prompt-injection)).

## Real-model evaluation workflow

`.github/workflows/extraction-eval.yml` is triggered only by `workflow_dispatch`. It never runs on pull requests.
- Permissions: `contents: read`.
- It reads `ANTHROPIC_API_KEY` from repository secrets.
- It runs `scripts/evaluate_extraction.py` over the held-out set of anonymised documents ([testing.md](testing.md#extraction-quality-evaluation)).
- It uploads the report as an artifact.

Commit the reviewed report to `docs/reports/extraction-eval-<date>.md` by hand.

## Observability

- **Logs.** Structured JSON goes to stdout, and Docker collects it.
- **Fields.** `ts`, `level`, `event`, `request_id`, `route`, `status`, `duration_ms`, `owner_id`, `import_id`, `stage`, `reason`, `exception`, and `usage` for model calls.
  - Every line has `ts` (ISO 8601, UTC), `level` and `event`.
  - `request_id` comes from the request being served (`portfolio_ledger.logging.REQUEST_ID`). The other fields are passed with `extra=`.
  - The formatter is `portfolio_ledger.logging.JsonFormatter`. It writes no tracebacks, because exception messages can quote document text. A failure is logged with its `reason` code.
  - An exception that no handler catches is logged as `request.failed`, with `route`, `status` `500`, `reason` `internal_server_error` and the exception's class name in `exception`. The API answers it itself, so the server never logs a traceback for it.
- **What is never logged.** Secrets, document text and model output ([security.md](security.md#logging-and-secrets)).
