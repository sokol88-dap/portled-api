# Operations

This document covers configuration, local runtime, the Docker image, upgrades and CI. It implements the [environment, image, Compose and GitHub Actions requirements of spec §7](../portfolio-ledger-spec-en.md#image-compose-and-github-actions).

## Environment variables

`.env.example`, in the repository root, lists every variable that `deploy/docker/compose.yaml` reads, with placeholders for secrets. To set up a local environment, copy it to `.env` and fill in the secrets. `.env` is git-ignored and excluded from the Docker build context.

- **Run `docker compose` from the repository root.** `.env` sets `COMPOSE_FILE=deploy/docker/compose.yaml`, so a plain `docker compose up --build -d` finds the stack. From another folder Compose finds no configuration.
- **With `-f`, add `--env-file .env`.** Compose then looks for `.env` beside the first file, in `deploy/docker/`, and finds no secrets there.
- Compose reads `.env` only to find and fill in `deploy/docker/compose.yaml`. No service reads the file whole, so a variable reaches a container only when `compose.yaml` passes it on.
- A variable joins `.env.example` and `deploy/docker/compose.yaml` in the step whose code first reads it. The table below lists them all.

| Variable | Used by | Default / example | Secret |
|---|---|---|---|
| `POSTGRES_PASSWORD` | `db` (superuser, used only for initdb) | `change-me` | yes |
| `PORTLED_DB_PASSWORD` | `db` bootstrap, `migrate`, `api`, `worker` | `change-me`. The one password of `portled_migrator`, `portled_api` and `portled_worker`. | yes |
| `PORTLED_DATABASE__HOST` / `__PORT` / `__NAME` | `migrate`, `api`, CLI, `worker` | `db` / `5432` / `portled` | no |
| `PORTLED_DATABASE__USER` | `migrate`, `api`, CLI, `worker` | The process's own role: `portled_migrator`, `portled_api` or `portled_worker`. No default. | no |
| `PORTLED_DATABASE__PASSWORD` | `migrate`, `api`, CLI, `worker` | That role's password. Compose sets it from `PORTLED_DB_PASSWORD`. No default. | yes |
| `PORTLED_SECRET_KEY` | `api` | 32+ random bytes, base64. Generate with `python -c "import secrets;print(secrets.token_urlsafe(48))"`. Shorter than 32 characters stops the API at start. The CLI doesn't need it. | yes |
| `PORTLED_PUBLIC_URL` | `api` | `http://127.0.0.1:8000`. A loopback HTTP URL turns on local mode. Any other `http://` URL stops the API at start, and so does one without a host or with a port that isn't valid. Compose passes it as optional, so an empty value keeps the default. | no |
| `PORTLED_TRUSTED_PROXIES` | `api` | empty. Comma-separated addresses or networks, such as `10.0.0.2,172.18.0.0/16`, whose `X-Forwarded-For` names the client. Empty trusts none. | no |
| `PORTLED_FILES_DIR` | `api`, `worker` | `/var/lib/portled/files` | no |
| `PORTLED_MAX_UPLOAD_BYTES` | `api` | `26214400` (25 MB) | no |
| `PORTLED_SESSION__TTL_SECONDS` / `PORTLED_SESSION__IDLE_SECONDS` | `api` | `28800` / `1800`. Zero or less stops the API at start. | no |
| `PORTLED_TOKEN__DEFAULT_TTL_DAYS` / `PORTLED_TOKEN__MAX_TTL_DAYS` | `api` | `90` / `365`. Zero or less, or a default beyond the maximum, stops the API at start. | no |
| `PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_LOGIN` / `__MAX_FAILURES_PER_IP` / `__WINDOW_SECONDS` | `api` | `5` / `30` / `900`. Zero or less stops the API at start, because it would turn the limit off. | no |
| `PORTLED_EXTRACTION__MODEL` | `worker` | `anthropic:claude-opus-5-5` (`controlled` in CI) | no |
| `PORTLED_EXTRACTION__EFFORT` | `worker` | `high` | no |
| `PORTLED_EXTRACTION__MAX_TOKENS` | `worker` | `16000` | no |
| `PORTLED_EXTRACTION__REFUSAL_FALLBACK` | `worker` | `true` | no |
| `PORTLED_CONTROLLED_RESPONSES_DIR` | `worker` (CI only) | `/fixtures/model_responses` | no |
| `ANTHROPIC_API_KEY` | `worker` | — | yes |
| `PORTLED_OCR_LANGUAGES` | `worker` | `eng+rus+kat` | no |
| `PORTLED_JOBS__LEASE_SECONDS` / `__POLL_SECONDS` / `__MAX_ATTEMPTS` | `worker` | `120` / `2` / `3` | no |
| `PORTLED_LOG_LEVEL` | all | `INFO` | no |

Every process reads the same `PORTLED_DATABASE__*` variables, and each one signs in as its own role. In Compose the three login roles share one password, `PORTLED_DB_PASSWORD`, so `.env` holds only two secrets: that one and the superuser's.

- **The cost.** `api` and `worker` hold a password that also signs in as `portled_migrator`, which owns the tables and could turn off row-level security. RLS still stops a bug in application code, because each process connects as its own role. It doesn't stop someone who has taken over the `api` or `worker` container.
- **Separate passwords** stay possible. The bootstrap still takes one password per role, so a cluster set up by hand can be given three ([Database roles](#database-roles)).

Options such as `sslmode` come from libpq's own variables, for example `PGSSLMODE`.

Each process reads its own settings class in `src.config`: `MigrationSettings`, `ApiSettings`, `WorkerSettings`, or `CliSettings` for `users create` and `users disable`, which need only the database.
- An optional variable that Compose passes as `${VAR:-}` arrives empty when `.env` leaves it empty, and an empty value counts as not given, so the default applies.
- A class is made of groups, and each group is a class of its own, such as `DatabaseSettings`. A group's variables are named `PORTLED_<GROUP>__<FIELD>` ([ADR-0016](decisions/0016-settings-groups.md)).
  - **Two or more settings of one concern form a group.** The group is a model named `<Concern>Settings`, and the process's class has a field named after the concern. For example, the session lifetime and idle timeout are `ApiSettings.session`, a `SessionSettings`, read from `PORTLED_SESSION__TTL_SECONDS` and `PORTLED_SESSION__IDLE_SECONDS`.
  - **A setting with no siblings stays flat**, as `PORTLED_SECRET_KEY` does.
  - **Two flat fields of one class never start with the same word.** Such a pair is a family that belongs in a group, and `tests/unit/test_config.py` fails on it.
  - A group variable that is left out, or given empty, keeps its default. The rest of its group is read as usual.
- A class has a field only once code uses that field by name, so each step adds the fields it uses.
- A setting without a default must be given. A process that lacks one stops at start, and a value given empty counts as not given. The error names the missing field, but never quotes a value it was given.
- An optional secret, such as `ANTHROPIC_API_KEY`, is `None` when it is not given.

## Database roles

The roles and their grants are described in [data-model.md](data-model.md#roles-bootstrap-and-grants). They are created by `deploy/postgres/bootstrap-roles.sql`:

- **New Compose volume.** The script runs automatically from `/docker-entrypoint-initdb.d/10-bootstrap-roles.sh`, which passes `PORTLED_DB_PASSWORD` from the environment as all three passwords. Compose mounts the script at `/opt/portled/bootstrap-roles.sql`.
  - The postgres image runs initdb scripts only when it creates a new cluster. To change a password in `.env` later, run the bootstrap again as below.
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
| `db` | `postgres:18` (pinned by digest) | default | `pgdata:/var/lib/postgresql`, `deploy/postgres/initdb:/docker-entrypoint-initdb.d:ro`, `deploy/postgres/bootstrap-roles.sql:/opt/portled/bootstrap-roles.sql:ro` | none published |
| `migrate` | project image | `alembic upgrade head` | — | — |
| `api` | project image | the image's default: `uvicorn src.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers` | `originals:/var/lib/portled/files` | `127.0.0.1:8000:8000` |
| `worker` | project image | `document-import-worker`. Until step 3.2 it is a placeholder, `sleep infinity`, under `init: true` so that it stops at once. | `originals:/var/lib/portled/files` | — |

- **Files.** The stack is `deploy/docker/compose.yaml`. Its relative paths start from its own folder, so it writes the mounts above as `../postgres/…` and the build context as `../..`, the repository root.
- **Project and image names.** `deploy/docker/compose.yaml` sets `name: portled`, so the volumes are `portled_pgdata` and `portled_originals`. The project image is `portfolio-ledger:local`, built from `deploy/docker/Dockerfile`.

- **PostgreSQL 18 volume path.** Mount the volume at `/var/lib/postgresql`, not `/var/lib/postgresql/data`. The PG 18 image keeps its data in a versioned subdirectory. Mounting the old path silently creates an empty cluster.
- **Start order.**
  - `api` and `worker` both depend on `migrate` with `condition: service_completed_successfully`.
  - `migrate` depends on `db` with `condition: service_healthy`.
  - Docker reference: [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).
- **Health checks.**
  - `db` runs `pg_isready` over TCP (`--host=127.0.0.1`). While the initdb script runs, the server listens only on its socket, so `db` turns healthy only after the roles exist.
  - `api` has a container healthcheck that calls `/health/ready`.
- **CI override.** `deploy/docker/compose.ci.yaml` changes two things:
  - It sets `PORTLED_EXTRACTION__MODEL=controlled`.
  - It mounts `tests/fixtures/model_responses` read-only.

  The override doesn't change the image. The CI `image` job starts the stack with `docker compose up --no-build`, so Compose runs the image the job built ([CI workflow](#ci-workflow)).

### First run

The final wording lives in the README (step 4.4). The sequence is:

```bash
cp .env.example .env            # fill in every "change-me" and PORTLED_SECRET_KEY
docker compose up --build -d
docker compose exec api portfolio-ledger users create alice
open http://127.0.0.1:8000/login   # sign in, issue a personal token
curl -H "Authorization: Bearer plt_…" http://127.0.0.1:8000/api/v1/auth/me
```

### Managing users

`users create` and `users disable` run in the `api` container and sign in as `portled_api`. `users list` runs in the `migrate` service and signs in as `portled_migrator`, the only role that may list users ([ADR-0015](decisions/0015-user-administration-lookups.md)):

```bash
docker compose run --rm migrate portfolio-ledger users list
```

| Command | What it does |
|---|---|
| `users create <login>` | Creates an active user and its `owner_settings` row, then prints the normalised login ([security.md](security.md#passwords)). The password must have 1 to 1024 characters. `--display-currency` and `--goal-currency` default to `USD`. `--spending-currency` and `--spending-country` are optional. It names any code that is missing from the ISO lists and creates nothing. |
| `users disable <login>` | Sets `status` to `disabled`. Disabling a disabled user keeps the first `disabled_at`. |
| `users list` | Prints one tab-separated line per user, after a header: login, status, `created_at` and `disabled_at`, in UTC. It never prints a hash. Run as `portled_api`, it fails with an error that says where to run it. |

Exit statuses, for scripts:
- `1`: the command was refused, for example a taken login or an unknown currency code. It prints `Error: …` to stderr.
- `2`: a usage error, such as a missing login or an unknown option. Click prints the usage and the problem to stderr.

**The password never goes in argv**, so it never shows in the process list, the shell history or `docker inspect`.
- At a terminal, `users create` asks for it twice with hidden input (`getpass`). `docker compose exec` gives the command a terminal by default.
- When stdin is not a terminal, the password is the first line of stdin, without its line ending. The rest of stdin is ignored. Scripts and tests use this path. With Compose, `-T` turns the terminal off:

  ```bash
  IFS= read -rs NEW_PASSWORD   # without echo; IFS= keeps leading and trailing spaces
  printf '%s\n' "$NEW_PASSWORD" | docker compose exec -T api portfolio-ledger users create alice
  ```

  `printf` is a shell builtin, so the password is in no process's argv.
- A traceback from the CLI never shows local variables, so an unexpected error can't print the password either ([security.md](security.md#logging-and-secrets)).

## Upgrading an existing database

1. Back up the database and the originals volume (see below).
2. Compare your `.env` with the new `.env.example`, and add each variable it gains, keeping your existing passwords. A required variable that is missing stops every Compose command, `migrate` included. Step 1.3 adds `PORTLED_SECRET_KEY`. Generate it with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` and append it to `.env`.
3. Pull or build the new image.
4. Run `docker compose run --rm migrate`. Alembic applies only the new revisions, as `portled_migrator`.
5. Run `docker compose up -d api worker`. Readiness returns `503` until the schema matches the head shipped with the image, so an API on a new image never serves against an old schema.

Production upgrades only go forward. Downgrade scripts exist for development, but they are not a rollback strategy. To roll back, restore the backup.

**Users from before revision 0003.** Before step 1.2 a user had only an ID and a login, and no password. Revision 0003 keeps each such user with its ID and data, and disables it with the hash of a password nobody knows. Its login loses any surrounding whitespace, as `users create` stores a login, and its normalised login is stored next to it. Its `created_at` is the time of the upgrade. Its owner gets `USD` as the display and goal currency, in a new settings row if it had none. If a login isn't valid after normalisation, or two logins normalise to the same value, the upgrade stops before it changes anything and names them. Change them as the database superuser, who bypasses the row policies, then run `migrate` again:

```bash
docker compose exec db psql -U postgres portled
```

## Backups and restore

- **Database:** `docker compose exec db pg_dump -U postgres -Fc portled > portled-$(date +%F).dump`
- **Originals:** archive the `originals` volume, for example `docker run --rm -v portled_originals:/data -v "$PWD":/backup alpine tar czf /backup/originals.tgz -C /data .`
- **Consistency.** Back up the database first, then the files. A file without a database row is harmless, because the orphan sweep removes it. A database row without its file is not.

## Docker image

`deploy/docker/Dockerfile` has several stages, built with the repository root as the context ([Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/)):

| Stage | Base | Does |
|---|---|---|
| `builder` | `python:3.14.10-slim-trixie` (pinned by digest) + uv from `ghcr.io/astral-sh/uv:<pinned>` | Runs `uv sync --locked --no-dev --no-install-project`, then copies the source and runs `uv sync --locked --no-dev --no-editable`. The project is installed as a package, so `.venv` holds the application and its migrations. Torch comes from the PyTorch CPU index. Downloads the Docling layout and TableFormer models into a model cache. |
| `runtime` | `python:3.14.10-slim-trixie` (pinned by digest) | Installs `tesseract-ocr`, `tesseract-ocr-eng`, `tesseract-ocr-rus` and `tesseract-ocr-kat` with apt, using `--no-install-recommends`. Copies `.venv` and the model cache from `builder`, and `alembic.ini` from the build context. Creates the user `portled` (uid 10001) and `/var/lib/portled/files`, owned by it, so a new `originals` volume is writable. Sets `HF_HUB_OFFLINE=1` and `OMP_NUM_THREADS`. Runs as `USER 10001:10001`. The default command serves the API. |

- **One image.** The same image runs `migrate`, `api`, `worker` and the CLI. Only the command differs.
- **Size budget.** The target is under 2.5 GB, driven by CPU torch and the OCR models. Step 4.1 records the measured size here.
- **Build context.** `deploy/docker/Dockerfile.dockerignore` excludes everything (`*`), then lets in only what the Dockerfile copies: `pyproject.toml`, `uv.lock`, `README.md`, `LICENSE`, `alembic.ini` and `src/`, without `__pycache__/`. `uv_build` needs the README and the license to build the package.
  - So `.env`, `.venv/`, `.git/`, the caches, the agent settings, `tests/fixtures/private/`, dumps and any statement saved anywhere in the checkout stay out.
  - BuildKit reads an ignore file that sits beside the Dockerfile and carries its name, so the repository root needs no `.dockerignore`. Its paths start from the build context.
  - A new `COPY` in the Dockerfile needs its path let in there too.

## Pre-commit hook

`.githooks/pre-commit` stops a commit that would fail the [CI checks](#ci-workflow) that need no Docker. Turn it on once per clone:

```bash
git config core.hooksPath .githooks
```

- **What it runs.** In order: `uv lock --check`, `ruff check`, `ruff format --check`, `mypy src`, `mypy tests`, `pyright` and `pytest tests/unit`. It stops at the first one that fails.
- **What it leaves to CI.** The integration and acceptance tests need PostgreSQL, so only CI runs them.
- **What it checks.** The working tree, not only the staged files, so an unstaged change can make it fail.
- **Formatting.** It only checks formatting. Run `uv run --locked ruff format .` to fix it, then stage the result.
  - In VS Code and Cursor, `.vscode/settings.json` makes the Ruff extension (`charliermarsh.ruff`) format Python and sort its imports on save. It reads `pyproject.toml`, so a saved file already passes the check. It overrides a user-level formatter such as Black, whose layout differs.
  - The same file makes the Ruff and Mypy extensions run the versions in `.venv`, which `uv.lock` pins, instead of the copies they bundle. A bundled mypy can be older than Python 3.14's standard library and report, for example, that `uuid.uuid7` doesn't exist.
  - Pylance reads `[tool.pyright]` in `pyproject.toml`, which sets strict mode, overriding a user-level `python.analysis.typeCheckingMode`. Its bundled Pyright can be a few releases behind the pinned `pyright`, so the command is what decides.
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
        B --> C["mypy src<br/>mypy tests<br/>pyright"]
        C --> D["pytest --cov<br/>(unit, integration, acceptance,<br/>PORTLED_REQUIRE_OCR_TESTS=1)<br/>job summary: test coverage"]
        D --> E["actionlint<br/>hadolint deploy/docker/Dockerfile"]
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
| Types | `uv run --locked mypy src`, `uv run --locked mypy tests` and `uv run --locked pyright` |
| Behaviour | `uv run --locked pytest` (PostgreSQL service, `-n auto`, `--cov`) |
| Test coverage | `uv run --locked coverage report`, written to the job summary: the total, then the modules not fully covered ([testing.md](testing.md#coverage)) |
| Build files | `actionlint` and `hadolint deploy/docker/Dockerfile` at pinned versions |
| Image | `docker build`, a Compose smoke test, a restart, and a persistence check |

- **Runner.** Both jobs run on the [pinned](#pinned-tool-versions) `ubuntu-26.04` image, never on `ubuntu-latest`, so GitHub can't move the build to a new Ubuntu release unannounced.
  - Its PostgreSQL 18 client is the `psql` the integration tests run the role bootstrap with ([testing.md](testing.md#database-fixtures)).
  - actionlint 1.7.12 predates that label and reports it as unknown. `.github/actionlint.yaml` lists it, which is actionlint's way to accept a label it doesn't know.
- **Test database.** The `checks` job starts the pinned `postgres:18` image as a service and points `PORTLED_TEST_DATABASE__HOST` and `__PASSWORD` at it. The service's superuser password exists only in the workflow, and nothing outlives the job.
- **Linters.** actionlint and hadolint run from their Docker images, pinned by tag and digest. The actionlint image includes shellcheck, so it checks the `run:` scripts too.
- **One image.** The `image` job runs `docker build` once, then `docker compose up --no-build`, so Compose runs that image. Then `curl --retry` waits for `/health/ready`.
- **Secrets in CI.** The `image` job copies `.env.example` to `.env` and replaces every `change-me` with a random value. A secret that `.env.example` gains later needs no change to the workflow.
- **OCR in CI.** The `checks` job installs Tesseract and its language packs with apt. It caches the Docling models with `actions/cache`, keyed on the Docling version.
- **On failure.** The `image` job prints `docker compose logs` when it fails.
- **Every check is required.** Any failing step fails the workflow.
- **Job summary.** The workflow writes the commit SHA (`$GITHUB_SHA`) and the tested image ID (`docker image inspect --format '{{.Id}}'`) to `$GITHUB_STEP_SUMMARY`.

### Pinned tool versions

Pin these at step 0.1, 0.6 or 0.7, using the release that is current at that time. Then record them here. An image is pinned by its tag and its index digest, which covers every platform. `docker buildx imagetools inspect <image>:<tag>` prints it.

| Tool | Where pinned | Version |
|---|---|---|
| Python | `.python-version`, `requires-python` in `pyproject.toml`, the Ruff and mypy targets, Docker base image | 3.14. Image `python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604` (looked up 2026-12-02) |
| uv | `[tool.uv] required-version`, the `uv_build` pin in `[build-system]`, `astral-sh/setup-uv` `version:`, `deploy/docker/Dockerfile` `COPY --from=ghcr.io/astral-sh/uv:<x.y.z>@<digest>` | 0.13.10 (released 2026-11-24). Image `ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f` |
| PostgreSQL | Compose `db` image, CI service image, `SERVER_IMAGE` in `tests/conftest.py` | 18.7. Image `postgres:18.7-trixie@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328` (looked up 2026-12-02) |
| coverage, pytest-cov | `dev` group of `pyproject.toml`, locked in `uv.lock` | coverage 7.18.0 (released 2026-11-29) and pytest-cov 7.1.0 (released 2026-03-21), both looked up 2026-12-03. coverage ships wheels for CPython 3.14, and pytest-cov is pure Python. |
| Pyright | `pyright[nodejs]` in the `dev` group of `pyproject.toml`, locked in `uv.lock` | 1.1.414 (released 2026-09-10, looked up 2026-12-02). The `nodejs` extra installs Node.js from `nodejs-wheel-binaries` 24.19.0, so no system Node.js is needed. Pylance 2026.4.1 bundles its own, older copy. |
| pydantic-core | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 2.50.5, the exact version that pydantic 2.14.4 requires (read from its metadata, 2026-12-03). Move both pins together. It ships wheels for CPython 3.14. `auth/schemas.py` imports `PydanticCustomError` from it, as Pydantic's documentation does, which makes it a direct dependency. |
| python-multipart | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 0.0.34 (released 2026-11-16, looked up 2026-12-02). FastAPI needs it to read form fields. It ships a pure-Python wheel and requires Python 3.11 or later. |
| GitHub runner | `runs-on` of both jobs in `ci.yml`, `self-hosted-runner.labels` in `.github/actionlint.yaml` | `ubuntu-26.04`. Image version 20261122.9.1 ships PostgreSQL 18.7 (looked up 2026-12-02). |
| actionlint | `ci.yml`, `checks` job | 1.7.12 (released 2026-03-30). Image `rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667` (looked up 2026-12-02) |
| hadolint | `ci.yml`, `checks` job | 2.15.1 (released 2026-07-31). Image `hadolint/hadolint:v2.15.1@sha256:32dac94127fd60b7b7e3fbfc65e1383b9b5e25c9bfd7b8536de7a539fe68a12d` (looked up 2026-12-02). The image is amd64 only, so on an Apple silicon Mac add `--platform linux/amd64`. |
| GitHub Actions | `ci.yml`, pinned by commit SHA | `actions/checkout` v7.0.1 at `3d3c42e5aac5ba805825da76410c181273ba90b1`. `astral-sh/setup-uv` v10.4.1 at `2a39bcff78b189a5800d31cfcf0205c7a3e8381e`. Both looked up 2026-12-02. |

`required-version` makes every other uv refuse to run in this project. Install the pinned release with `brew upgrade uv`, `uv self update 0.13.10` or the [installer](https://docs.astral.sh/uv/getting-started/installation/). To move to a new uv, change every place in the uv row in one commit.

To move an action to a new release, look up the release's commit, never its tag object. `gh api repos/<owner>/<repo>/commits/<tag> --jq .sha` dereferences an annotated tag. Write that SHA in `uses:` and the tag in the trailing comment.

## Model selection

- `PORTLED_EXTRACTION__MODEL` takes any PydanticAI model string. The default is `anthropic:claude-opus-5-5`, with `PORTLED_EXTRACTION__EFFORT=high`.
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
  - `request_id` comes from the request being served (`src.logging.REQUEST_ID`). The other fields are passed with `extra=`.
  - The formatter is `src.logging.JsonFormatter`. It writes no tracebacks, because exception messages can quote document text. A failure is logged with its `reason` code.
  - An exception that no handler catches is logged as `request.failed`, with `route`, `status` `500`, `reason` `internal_server_error` and the exception's class name in `exception`. The API answers it itself, so the server never logs a traceback for it.
- **What is never logged.** Secrets, document text and model output ([security.md](security.md#logging-and-secrets)).
