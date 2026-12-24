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
| `PORTLED_DB_PASSWORD` | `db` bootstrap, `migrate`, `api` | `change-me`. The one password of `portled_migrator` and `portled_api`. Until step 3.1 it was also `portled_worker`'s. | yes |
| `KEYCLOAK_DB_PASSWORD` | `db` bootstrap, `keycloak` | `change-me`. The password of the role `keycloak`, which reaches only database `keycloak`. | yes |
| `KEYCLOAK_ADMIN_PASSWORD` | `keycloak` | `change-me`. The temporary administrator `admin`, made on Keycloak's first start only ([First administrator](#first-administrator)). | yes |
| `KEYCLOAK_PUBLIC_URL` | `keycloak`, `api` | `http://localhost:8080`. Where browsers reach Keycloak. Every token names `<this>/realms/portled` as its issuer, and Compose gives the API that as `PORTLED_OIDC__ISSUER`. Production: `https://` ([Keycloak in production](#keycloak-in-production)). | no |
| `PORTLED_DATABASE__DRIVER` | `migrate`, `api`, CLI | `asyncpg`. The driver SQLAlchemy reaches PostgreSQL through: `asyncpg` or `psycopg`. An image holds only the driver it was built with, and sets this variable to it. In `.env`, it picks the driver Compose builds the image with ([Database driver](#database-driver)). Any other value stops the process at start, or the build. | no |
| `PORTLED_DATABASE__HOST` / `__PORT` / `__NAME` | `migrate`, `api`, CLI | `db` / `5432` / `portled` | no |
| `PORTLED_DATABASE__USER` | `migrate`, `api`, CLI | The process's own role: `portled_migrator` or `portled_api`. No default. | no |
| `PORTLED_DATABASE__PASSWORD` | `migrate`, `api`, CLI | That role's password. Compose sets it from `PORTLED_DB_PASSWORD`. No default. | yes |
| `PORTLED_PUBLIC_URL` | `api`, `keycloak` | `http://127.0.0.1:8000`. A loopback HTTP URL turns on local mode. Any other `http://` URL stops the API at start, and so does one without a host, with a port that isn't valid, a trailing slash, a query or a fragment. A path, such as `https://ledger.example/ledger`, is the prefix a proxy serves the API under: OpenAPI names it as the server, so `/docs` sends its requests under it. Its segments hold only letters, digits and `-._~`, and none is empty, `.` or `..`, so it can never name another host, as `//elsewhere.example` would. Compose passes it as optional, so an empty value keeps the default. Keycloak's realm import registers `<this>/docs/oauth2-redirect` for the documentation client. | no |
| `PORTLED_UI_PUBLIC_URL` | `keycloak` | `http://127.0.0.1:3000`. Where browsers reach the web interface, portled-ui, which has the same value in its own environment. No trailing slash. Keycloak's realm import registers `<this>/auth/callback` and `<this>/signed-out` for the client `portled-ui` ([The web interface's client](#the-web-interfaces-client)). The API doesn't read it. | no |
| `PORTLED_OIDC__ISSUER` | `api`, CLI | No default. The issuer the API trusts, compared exactly with every token's `iss`. `https://`, or `http://` on loopback. Compose sets it from `KEYCLOAK_PUBLIC_URL`. | no |
| `PORTLED_OIDC__DISCOVERY_URL` | `api`, CLI | `<issuer>/.well-known/openid-configuration`. Where the API reads the discovery document, when that differs from the issuer's address. Compose sets `http://keycloak:8080/realms/portled/.well-known/openid-configuration` ([Identity provider](#identity-provider)). | no |
| `PORTLED_OIDC__AUDIENCE` | `api`, CLI | `portled-api`. The `aud` value that names the API. | no |
| `PORTLED_OIDC__ALGORITHMS` | `api`, CLI | `["RS256"]`, a JSON list. Only asymmetric JWS algorithms are allowed; any other value stops the process at start. | no |
| `PORTLED_OIDC__REQUIRED_ROLE` | `api`, CLI | `portled-user`. The role in a token's `roles` claim that lets the identity use Portled. | no |
| `PORTLED_OIDC__USER_CLIENTS` | `api`, CLI | `["portled-swagger", "portled-cli", "portled-ui"]`, a JSON list. A list set in `.env` replaces this one, so it has to name `portled-ui` too. The clients whose tokens act for a person, by the token's `client_id` or `azp`. Only their tokens reach or provision a user ([security.md](security.md#local-users)). It must include `PORTLED_OIDC__SWAGGER_CLIENT_ID`, or the process stops at start. | no |
| `PORTLED_OIDC__JWKS_CACHE_SECONDS` / `__HTTP_TIMEOUT_SECONDS` | `api`, CLI | `300` / `5`. How long the signing keys are used before they are fetched again, and the longest one request to the provider may take, from connecting to its last byte. Zero or less stops the process at start. | no |
| `PORTLED_OIDC__SWAGGER_CLIENT_ID` | `api`, CLI | `portled-swagger`. The public client that `/docs` signs in as. | no |
| `PORTLED_MAX_UPLOAD_BYTES` | `api` | `26214400` (25 MB). The largest file `POST /imports` takes. Compose passes it as optional, so an empty value keeps the default. If you raise it, raise the size of the `api` service's `/tmp` with it ([Read-only containers](#compose)). | no |
| `PORTLED_LOCAL_HOST_ALIASES` | `api` | Empty, a JSON list. Extra host names that local HTTP mode accepts, each one DNS label with no dot. Any other name stops the API at start. Compose sets `["portled-api"]`, the API's name on the shared network ([security.md](security.md#local-http-mode)). From step 3.3. | no |
| `PORTLED_OBJECT_STORE__ENDPOINT_URL` | `api`, `migrate` (storage commands) | No default. Where the API reaches the object store, an `http://` or `https://` URL. Compose: `http://portled-objectstore:3900`. From step 3.2. | no |
| `PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL` | `api` | The endpoint URL. Where the extractor reaches the store: presigned URLs are signed for this host. On separate PCs, the store's `https://` address as the extractor's PC sees it. From step 3.3. | no |
| `PORTLED_OBJECT_STORE__REGION` / `__BUCKET` | `api`, `migrate` | No default. Compose sets `garage` / `portled-originals`. The region must be the one the store signs with. From step 3.2. | no |
| `PORTLED_OBJECT_STORE__ACCESS_KEY_ID` / `__SECRET_ACCESS_KEY` | `api`, `migrate`, `objectstore-init` | No default. The API's key, limited to the bucket ([Object storage](#object-storage)). `.env.example` names the key `portled-api`. `objectstore-init` imports it into a new store. From step 3.2. | the secret is |
| `PORTLED_OBJECT_STORE__PRESIGN_SECONDS` | `api` | `300`. The longest life of a presigned URL. A URL never outlives its lease either. Zero or less stops the API at start. From step 3.3. | no |
| `GARAGE_RPC_SECRET` / `GARAGE_ADMIN_TOKEN` | `objectstore`; the token also `objectstore-init` | No default. Garage's own secrets ([Local object store](#local-object-store)). The RPC secret is 64 hex characters. From step 3.2. | yes |
| `PORTLED_JOBS__LEASE_SECONDS` | `api` | `120`. How long a lease lasts after a claim, heartbeat, saved chunk or URL renewal. A lease keeps the duration its claim granted, whatever the setting is later. The extractor sends a heartbeat every third of it. Under 10 stops the API at start, because the contract promises at least 10. From step 3.3. | no |
| `PORTLED_JOBS__MAX_TECHNICAL_FAILURES` | `api` | `5`. Consecutive technical failures before a job fails with `extraction_retries_exhausted`. From step 3.4. | no |
| `PORTLED_JOBS__RETRY_BASE_SECONDS` / `__RETRY_MAX_SECONDS` | `api` | `30` / `3600`. The backoff after a technical failure doubles from the base, up to the maximum. From step 3.4. | no |
| `PORTLED_EXTRACTOR__CLIENT_IDS` | `api` | `["portled-doc-extractor"]`, a JSON list. The clients whose tokens may use `/internal/v1`, by `client_id` or `azp`. It must not share a client with `PORTLED_OIDC__USER_CLIENTS`, or the API stops at start. From step 3.3. | no |
| `PORTLED_EXTRACTOR__REQUIRED_ROLE` | `api` | `portled-extractor`. The role a service token must carry. From step 3.3. | no |
| `PORTLED_LOG_LEVEL` | all | `INFO` | no |

The object store's own secrets, Garage's RPC secret and admin token, reach only the `objectstore` and `objectstore-init` services.

The extraction service's variables, including its client secret and the model provider's key, belong to its own project and its own `.env` ([The extraction service](#the-extraction-service)). Until step 3.1, this table also listed the bundled worker's: `PORTLED_FILES_DIR`, `PORTLED_EXTRACTION__*`, `PORTLED_CONTROLLED_RESPONSES_DIR`, `ANTHROPIC_API_KEY`, `PORTLED_OCR_LANGUAGES` and `PORTLED_JOBS__POLL_SECONDS` / `__MAX_ATTEMPTS`. None was ever read by the code.

Compose passes every optional `PORTLED_OIDC__*` variable to `api` as `${VAR:-}`, so a value set in `.env` reaches the API, and one left empty keeps the default. Only `PORTLED_OIDC__ISSUER` and `PORTLED_OIDC__DISCOVERY_URL` are set by Compose itself. `PORTLED_DATABASE__DRIVER` in `.env` is a build argument instead: it picks the driver the image holds, and the image sets the variable for every service.

Every process reads the same `PORTLED_DATABASE__*` variables, and each one signs in as its own role. In Compose the two portled login roles share one password, `PORTLED_DB_PASSWORD`. So `.env` holds that one, the superuser's, Keycloak's database password, Keycloak's first administrator's and, from step 3.2, the object store's secrets.

- **The cost.** `api` holds a password that also signs in as `portled_migrator`, which owns the tables and could turn off row-level security. RLS still stops a bug in application code, because each process connects as its own role. It doesn't stop someone who has taken over the `api` container.
- **Separate passwords** stay possible. The bootstrap still takes one password per role, so a cluster set up by hand can be given two ([Database roles](#database-roles)).

Options such as `sslmode` come from libpq's own variables, for example `PGSSLMODE`. psycopg reads all of them, through libpq. asyncpg, the default driver, reads only some: the `PGSSL*` TLS variables and `PGTARGETSESSIONATTRS` among them ([TLS to the database](#tls-to-the-database)). It ignores the others, such as `PGOPTIONS`, `PGCONNECT_TIMEOUT` and `PGAPPNAME`, so a server setting like `statement_timeout` given through `PGOPTIONS` takes effect only with psycopg.

Each process reads its own settings class in `src.config`: `MigrationSettings`, `ApiSettings`, `CliSettings` for `users disable` and `users link`, which need the database and the issuer of the identities they name, or `StorageSettings` for the storage commands, which need the database as `portled_migrator` and the object store (`ObjectStoreSettings`). Step 3.1 removes `WorkerSettings`.
- An optional variable that Compose passes as `${VAR:-}` arrives empty when `.env` leaves it empty, and an empty value counts as not given, so the default applies.
- A class is made of groups, and each group is a class of its own, such as `DatabaseSettings`. A group's variables are named `PORTLED_<GROUP>__<FIELD>` ([ADR-0016](decisions/0016-settings-groups.md)).
  - **Two or more settings of one concern form a group.** The group is a model named `<Concern>Settings`, and the process's class has a field named after the concern. For example, the identity provider's settings are `ApiSettings.oidc`, an `OidcSettings`, read from `PORTLED_OIDC__ISSUER`, `PORTLED_OIDC__AUDIENCE` and the rest.
  - **A setting with no siblings stays flat**, as `PORTLED_PUBLIC_URL` does.
  - **Two flat fields of one class never start with the same word.** Such a pair is a family that belongs in a group, and `tests/unit/test_config.py` fails on it.
  - A group variable that is left out, or given empty, keeps its default. The rest of its group is read as usual.
- A class has a field only once code uses that field by name, so each step adds the fields it uses.
- A setting without a default must be given. A process that lacks one stops at start, and a value given empty counts as not given. The error names the missing field, but never quotes a value it was given.
- An optional secret is `None` when it is not given.

## Database roles

The roles and their grants are described in [data-model.md](data-model.md#roles-bootstrap-and-grants). They are created by `deploy/postgres/bootstrap-roles.sql`:

- **New Compose volume.** The script runs automatically from `/docker-entrypoint-initdb.d/10-bootstrap-roles.sh`, which passes `PORTLED_DB_PASSWORD` from the environment as both passwords. Until step 3.1 it passed a third, the worker's. Compose mounts the script at `/opt/portled/bootstrap-roles.sql`. Then `20-bootstrap-keycloak.sh` runs `deploy/postgres/bootstrap-keycloak.sql` with `KEYCLOAK_DB_PASSWORD`, which creates the role and database `keycloak` ([data-model.md](data-model.md#roles-bootstrap-and-grants)).
  - The postgres image runs initdb scripts only when it creates a new cluster. To change a password in `.env` later, run the bootstrap again as below.
- **Existing cluster, or managed PostgreSQL.** Run it once as a superuser or admin:
  ```bash
  psql "$ADMIN_URL" -v migrator_password=… -v api_password=… \
       -f deploy/postgres/bootstrap-roles.sql
  ```
  The script is idempotent. Running it again updates the passwords and leaves the attributes unchanged, except `portled_worker`'s (below). Keycloak's database is made the same way:
  ```bash
  psql "$ADMIN_URL" -v keycloak_password=… -f deploy/postgres/bootstrap-keycloak.sql
  ```
- **Rules for running it.**
  - Each of the two variables must be given and must not be empty. Otherwise the script stops before it changes anything. Before step 3.1 the script also took `worker_password`.
  - From step 3.1 the script makes `portled_worker` NOLOGIN with no password, and revokes its `CONNECT`, on every run ([Upgrading past the bundled worker](#upgrading-past-the-bundled-worker)).
  - Don't pass `--single-transaction`. The script creates database `portled` if it is missing, and `CREATE DATABASE` cannot run inside a transaction block.
  - The script turns off psql's statement echo, so `-a` or `-e` cannot copy a password into a log.

## Database driver

Every process reaches PostgreSQL through async SQLAlchemy, with one of two drivers ([ADR-0018](decisions/0018-async-sqlalchemy-with-asyncpg.md)). Each driver is an extra of the package, and an image holds exactly one:

| Driver | Extra and build argument `DATABASE_DRIVER` | Image size on 2026-12-23 |
|---|---|---|
| asyncpg, the default | `asyncpg` | 366 MB |
| psycopg 3, in its async mode | `psycopg` | 368 MB |

[Docker image](#docker-image) says how they are measured. On 2026-12-07 the two were 344 MB and 346 MB, and an image that held both drivers was 365 MB.

- **Choosing the driver.** Set `PORTLED_DATABASE__DRIVER=psycopg` in `.env`, then run `docker compose up --build -d`. Compose builds the image with that driver alone. Without Compose, run `docker build --build-arg DATABASE_DRIVER=psycopg --file deploy/docker/Dockerfile .`.
- **Using it.** The image sets `PORTLED_DATABASE__DRIVER` to the driver it holds, so `migrate`, `api` and the CLI use it with nothing more to set.
- **A driver the image lacks.** A process given the other driver, as in `docker run -e PORTLED_DATABASE__DRIVER=…`, stops at start with `ModuleNotFoundError`. A build given a name that isn't an extra stops at its first `uv sync`.
- **Outside Docker.** `uv sync --locked --group dev` installs both drivers, so the tests can check each one. A runtime install names its driver: `uv sync --locked --no-dev --extra asyncpg`.

### TLS to the database

Compose's `db` is reached over Compose's own network, without TLS. A database elsewhere, such as a managed one, should be reached with TLS that verifies the server.

- **Both drivers read libpq's variables.** Give the processes `PGSSLMODE=verify-full` and `PGSSLROOTCERT=<a CA file>`. The image holds the system's CA roots at `/etc/ssl/certs/ca-certificates.crt`, for a server whose certificate a public CA signed. Compose passes neither variable, so add them to the services that need them.
- **`PGSSLROOTCERT=system` works only with psycopg.** libpq reads it as the system's CA roots, verifies the server by default, and refuses any mode but `verify-full`. asyncpg reads it as a file name: without `PGSSLMODE` it would not verify the server at all, and with `PGSSLMODE=disable` it would connect without TLS. So a process on asyncpg refuses it at start, in any mode, and says to name the CA file instead.
- **asyncpg needs `PGSSLMODE` with a CA file.** libpq checks the server against a CA file whenever it has one: the file `PGSSLROOTCERT` names, or else `~/.postgresql/root.crt` if it exists. asyncpg reads either file only with `PGSSLMODE` set to `require`, `verify-ca` or `verify-full`. Without it, or below `require`, asyncpg accepts any certificate. So a process on asyncpg that has such a file and no such mode refuses to start.
- **`PGSSLMODE=disable` turns TLS off for both drivers**, so they don't differ, and a process on asyncpg starts whatever CA file it has. `PGSSLROOTCERT=system` is still refused, as libpq refuses it.
- **libpq's demands that asyncpg never reads.** A process on asyncpg refuses to start when one of these would make libpq enforce something: `PGREQUIRESSL=1` without `PGSSLMODE` (TLS, so set `PGSSLMODE` instead), `PGCHANNELBINDING=require`, `PGGSSENCMODE=require`, any `PGREQUIREAUTH`, any `PGSSLCRLDIR`, or any `PGSERVICE`. asyncpg reads a service file only from a connection string, which SQLAlchemy never gives it, so the `sslmode` and `sslrootcert` of a service would be lost: set them as `PGSSLMODE` and `PGSSLROOTCERT` instead. A deployment that needs one of the others uses psycopg.

## Compose

```mermaid
flowchart LR
    DB["db<br/>postgres:18<br/>healthcheck: pg_isready"] -->|service_healthy| MIG["migrate<br/>alembic upgrade head<br/>(one-shot)"]
    DB -->|service_healthy| KC["keycloak<br/>start --import-realm<br/>healthcheck: /health/ready"]
    MIG -->|service_completed_successfully| API["api<br/>uvicorn"]
    OS["objectstore<br/>Garage"] -->|service_healthy| OSI["objectstore-init<br/>bucket + key (one-shot)"]
    OSI -->|service_completed_successfully| API
```

| Service | Image | Command | Volumes | Ports |
|---|---|---|---|---|
| `db` | `postgres:18` (pinned by digest) | default | `pgdata:/var/lib/postgresql`, `deploy/postgres/initdb:/docker-entrypoint-initdb.d:ro`, `deploy/postgres/bootstrap-roles.sql:/opt/portled/bootstrap-roles.sql:ro` | none published |
| `keycloak` | `quay.io/keycloak/keycloak` (pinned by digest) | `start --import-realm` | `deploy/keycloak/import:/opt/keycloak/data/import:ro` | `127.0.0.1:8080:8080` |
| `migrate` | project image | `alembic upgrade head` | — | — |
| `objectstore` | Garage (pinned by digest, from step 3.2) | `/garage server --single-node` | `objectstore:/var/lib/garage`, `deploy/objectstore/garage.toml:/etc/garage.toml:ro` | `127.0.0.1:3900:3900` |
| `objectstore-init` | the Python image the project image is built on (pinned by digest). Garage's image has no shell. | `python -I /opt/portled/objectstore-init.py`, as user 65534 | `deploy/objectstore/init.py:/opt/portled/objectstore-init.py:ro` | — |
| `api` | project image | the image's default: `uvicorn src.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers` | none. A `tmpfs` at `/tmp`. | `127.0.0.1:8000:8000` |

Until step 3.1 the stack also had a `worker` service, running `sleep infinity`, and an `originals` volume mounted in `api` and `worker`. Step 3.1 removes both ([Upgrading past the bundled worker](#upgrading-past-the-bundled-worker)).

- **Files.** The stack is `deploy/docker/compose.yaml`. Its relative paths start from its own folder, so it writes the mounts above as `../postgres/…` and the build context as `../..`, the repository root.
- **Project and image names.** `deploy/docker/compose.yaml` sets `name: portled`, so the volumes are `portled_pgdata` and, from step 3.2, `portled_objectstore`. The project image is `portfolio-ledger:local`, built from `deploy/docker/Dockerfile`.
- **The shared network.** From step 3.2 the stack creates the network `portled-link`, named so other projects can join it. `objectstore` joins it as `portled-objectstore`, and `api` and `migrate` join it to reach the store there. From step 3.3 `api` and `keycloak` join it as `portled-api` and `portled-keycloak`. The extractor's project joins it as an external network ([The extraction service](#the-extraction-service)).

- **PostgreSQL 18 volume path.** Mount the volume at `/var/lib/postgresql`, not `/var/lib/postgresql/data`. The PG 18 image keeps its data in a versioned subdirectory. Mounting the old path silently creates an empty cluster.
- **Start order.**
  - `api` depends on `migrate` and, from step 3.2, `objectstore-init`, each with `condition: service_completed_successfully`.
  - `migrate` and `keycloak` depend on `db` with `condition: service_healthy`.
  - `api` doesn't wait for `keycloak`. The two are deployed independently: the API fetches the signing keys on the first request that needs them, and answers `503 identity_provider_unavailable` until it can.
  - `db`, `keycloak`, `objectstore` and `api` restart unless stopped. `migrate` and `objectstore-init` run once.
  - Nothing here waits for the extractor, which isn't part of this stack.
  - Docker reference: [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).
- **Health checks.**
  - `db` runs `pg_isready` over TCP (`--host=127.0.0.1`). While the initdb script runs, the server listens only on its socket, so `db` turns healthy only after the roles exist.
  - `keycloak` checks `/health/ready` on its management port, 9000, with bash, because the image has no curl. The port is never published.
  - `objectstore` runs `/garage health --quiet`, Garage's own check, because the image has no shell.
  - `api` calls its own `/health/ready` with Python, because the image has no curl. So it is unhealthy while the database is down or its schema isn't at the image's migration head. Nothing restarts it for that: it turns healthy again when the database is back.
- **Read-only containers.** From step 4.1 `api` and `migrate`, and so every CLI command, run with a read-only root filesystem (`read_only: true`).
  - The one path the API may write to is `/tmp`, a `tmpfs` that only its user can open. The API spools uploads and downloads there. `migrate` spools nothing, so it has none.
  - Docker also gives every container `/dev/shm` and `/dev/mqueue`, small in-memory mounts that nothing here uses.
  - The `tmpfs` is in memory and holds 256 MB, ten files of the default `PORTLED_MAX_UPLOAD_BYTES`. An upload that finds it full gets `500`, and its space is free again when the request ends. If you raise `PORTLED_MAX_UPLOAD_BYTES`, raise `size` in `deploy/docker/compose.yaml` with it.
- **Extractor override.** Not built yet: it waits for the extractor's published image ([development-plan.md](development-plan.md#42-integration-smoke-tests-and-restart-persistence)). `deploy/docker/compose.extractor.yaml` will add one service: that image, pinned by digest, with its controlled model and the synthetic fixtures mounted read-only, in drain mode. CI will use it. Locally it will be optional, and the extractor's own Compose project is the normal way to run it.
- **The image CI runs.** The CI `image` job starts the stack with `docker compose up --no-build`, so Compose runs the image the job built ([CI workflow](#ci-workflow)).

### First run

The final wording lives in the README (step 4.4). The sequence is:

```bash
cp .env.example .env            # fill in every "change-me"
docker compose up --build -d
docker compose ps -a            # db, keycloak and objectstore healthy, migrate and objectstore-init exited 0, api running
```

Then:
1. Invite a person in Keycloak ([Inviting a person](#inviting-a-person)).
2. Open `http://127.0.0.1:8000/docs`, choose **Authorize**, then **authorization_code with PKCE**, and sign in as that person ([Getting an access token](#getting-an-access-token)).
3. Call `GET /api/v1/auth/me`. The first call creates the person's user in Portled.
4. To process documents, start the extraction service from its own project ([The extraction service](#the-extraction-service)). Everything else works without it.

### Managing users

People are managed in Keycloak: inviting, credentials, MFA, roles, sessions and disabling ([Identity provider](#identity-provider)). The `portfolio-ledger users` commands act on Portled's local users. `users disable` and `users link` run in the `api` container and sign in as `portled_api`. `users list` runs in the `migrate` service and signs in as `portled_migrator`, the only role that may list users ([ADR-0015](decisions/0015-user-administration-lookups.md)):

```bash
docker compose run --rm migrate portfolio-ledger users list
docker compose exec api portfolio-ledger users disable <subject>
docker compose exec api portfolio-ledger users link <user-id> <subject>
```

| Command | What it does |
|---|---|
| `users list` | Prints one tab-separated line per user, oldest first, after a header: `id`, `issuer`, `subject`, `legacy_login`, `status`, `created_at` and `disabled_at`, in UTC. A user from before revision 0006 shows its old login and no identity until it is linked. Run as `portled_api`, it fails with an error that says where to run it. |
| `users disable <subject>` | Disables the user of the identity `<subject>` at `PORTLED_OIDC__ISSUER`. Its next request gets `403 account_disabled`, even with an access token that hasn't expired ([security.md](security.md#revocation)). Disabling a disabled user keeps the first `disabled_at`. |
| `users link <user-id> <subject>` | Makes the identity `<subject>` sign in as the existing user `<user-id>`, and so reach its data ([Linking an identity](#linking-an-identity)). It refuses an identity that another user already has. |

The subject is the person's ID in Keycloak: the **ID** field on their page in the admin console, and the `subject` that `GET /api/v1/auth/me` returns.

Exit statuses, for scripts:
- `1`: the command was refused, for example an unknown subject or an identity that another user has. It prints `Error: …` to stderr.
- `2`: a usage error, such as a missing subject, a user ID that isn't a UUID, or an unknown command. Click prints the usage and the problem to stderr.

## Object storage

Originals live in one private bucket of an S3-compatible object store ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)). Its layout and the intake order are in [import-pipeline.md](import-pipeline.md#intake-and-object-storage).

- **Bucket.** `portled-originals`, with no public access, no anonymous policy, no CORS rules and no lifecycle rule that deletes objects. Keys are `owners/<owner_id>/originals/<file_id>`.
- **The API's key** may put, get, head, delete and list in that bucket, and nothing else. The extractor has no key: it gets presigned URLs ([security.md](security.md#presigned-urls)).
- **What the API needs of a store:** `PutObject`, `GetObject`, `HeadObject`, `DeleteObject`, `ListObjectsV2` and presigned `GetObject` (signature version 4, signed in the query string), with path-style addressing. Any store that has them works.
- **Readiness** doesn't check the store. While it is down, uploads and downloads answer `503 object_store_unavailable`, and everything else works.
- **Threads.** boto3 blocks, so each call to the store runs in a worker thread, one of 10 that only store calls use (`STORE_THREADS` in `imports/object_store.py`), as many as the client keeps connections. A slow store makes other store calls wait, never token validation or any other request. From step 3.3.
- **Encryption at rest.** Use the store's own where it has one, or the disk's.

### Local object store

Compose runs **Garage**, a single-binary S3-compatible store, as `objectstore`, in a single-node layout with its data on the `objectstore` volume. Why Garage, and the fallback, are in [ADR-0020](decisions/0020-originals-in-s3-object-storage.md). Its image is pinned by digest ([Pinned tool versions](#pinned-tool-versions)).

- **Configuration.** `deploy/objectstore/garage.toml` holds no secret. The RPC secret and the admin token come from `GARAGE_RPC_SECRET` and `GARAGE_ADMIN_TOKEN` in `.env`. The RPC secret is 32 bytes in hex, from `openssl rand -hex 32`.
- **Layout.** `garage server --single-node` applies the single-node layout on the first start, which Garage does since 2.3.0.
- **`objectstore-init`**, a one-shot service, runs `deploy/objectstore/init.py` against Garage's admin API. It imports the API's key from `.env`, creates the bucket and allows the key to read and write it. The key gets no owner rights on the bucket and may create no bucket, so it can't change CORS rules or delete the bucket. On a store that already has them it changes nothing. It stops with an error, before it allows the key on the bucket, if the store holds the key with another secret, or a key that may already create buckets, use another bucket or own this one.
  - Garage's `--default-bucket` would make the key and the bucket itself, but it gives the key owner rights and the right to create buckets.
- **Ports.** The S3 port, 3900, is published on `127.0.0.1` only, for backups and maintenance. The API and the extractor reach it on the shared network as `portled-objectstore`. The admin port, 3903, is never published.
- **What step 3.2 proved of it**, in `tests/integration/imports/test_object_store_capabilities.py`: a presigned `GET` with path-style addressing reads its object, is refused for another key, and is refused once it expires; a put whose SHA-256 differs from its `x-amz-checksum-sha256` is refused. Garage answers an expired URL with `400 InvalidRequest`, where S3 answers `403`.

### Storage commands

The storage commands run in the `migrate` service as `portled_migrator`, which alone may list users ([ADR-0015](decisions/0015-user-administration-lookups.md)). They go through each owner's files in that owner's context, with the API's object store key. From step 3.2:

```bash
docker compose run --rm migrate portfolio-ledger storage sweep              # default grace: 1 hour
docker compose run --rm migrate portfolio-ledger storage sweep --older-than 24h
docker compose run --rm migrate portfolio-ledger storage verify             # existence and size
docker compose run --rm migrate portfolio-ledger storage verify --deep      # and SHA-256: reads every object
```

| Command | What it does |
|---|---|
| `storage sweep` | Deletes `pending` rows untouched for the grace period, then their objects, and objects with no row older than the grace period, under every owner's prefix in the bucket, also an owner the database lacks. `--older-than` takes a number and a unit, `s`, `m`, `h` or `d`. The grace period is measured on the database's clock. It prints the counts, never a file name. |
| `storage verify` | Marks each `stored` file whose object is missing as `missing`, each one whose object has another size as `corrupt`, and with `--deep` each one whose SHA-256 differs as `corrupt`, then fails their open jobs with `original_unavailable`. It sets a file whose object is back and correct to `stored` again, after checking its SHA-256 even without `--deep`, so a corrupt file never goes back on its size alone. A file an upload changed while it looked is left to the next run. With the bucket missing it changes nothing and fails. It prints the counts: the files missing or corrupt now, those an earlier run or a download marked included, and those it stored again. |

Run `storage sweep` daily, for example from cron or a systemd timer on the host, and `storage verify` after every restore. Neither deletes an original that an import uses.

## The extraction service

portled-doc-extractor runs from its own repository and image ([ADR-0019](decisions/0019-document-extraction-service.md)). Its own README is the reference for its settings. This section covers what this stack provides for it.

**On one PC** ([architecture.md](architecture.md#one-pc)):
1. Start this stack first. It creates the Docker network `portled-link`, on which `api`, `keycloak` and `objectstore` have the aliases `portled-api`, `portled-keycloak` and `portled-objectstore`.
2. Copy the extractor's client secret from Keycloak into the extractor's `.env` ([The extractor's client](#the-extractors-client)).
3. In the extractor's checkout, start it with its own Compose file, which joins `portled-link` as an external network, in daemon mode, or run it once in drain mode.

| The extractor needs | Value on one PC |
|---|---|
| The API's base URL | `http://portled-api:8000` |
| Keycloak's token endpoint | `http://portled-keycloak:8080/realms/portled/protocol/openid-connect/token` |
| Its client ID and secret | `portled-doc-extractor`, and the secret from Keycloak |
| The contract version | The snapshot it was built with. This API must be at least as new. |

**Stopping it.** Stop it at any time, for as long as you like: `docker compose stop` in its project. This stack doesn't notice, apart from jobs waiting. Uploads, downloads and every accounting request keep working, and queued jobs keep their place and their retry budget ([import-pipeline.md](import-pipeline.md#jobs-leases-and-retries)). Started again, the extractor takes the oldest jobs first. To work through a backlog and stop, run it in drain mode.

**Watching the queue.** The superuser sees every owner's rows:

```bash
docker compose exec db psql -U postgres portled -c "SELECT stage, count(*), min(queued_at) AS oldest FROM portled.import_jobs GROUP BY stage"
```

**Upgrading.** Upgrade this API first when the extractor's contract version is newer: an older API answers `400 unsupported_contract_version`. An extractor on an older minor version keeps working with a newer API.

**On separate PCs.** The same settings, with `https://` URLs as PC 2 sees them, and `PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL` set to the store's address as PC 2 sees it. Publish the API, Keycloak's token endpoint and the store through a TLS reverse proxy, and limit `/internal/` to the extractor's address where you can ([architecture.md](architecture.md#separate-pcs)). How the two PCs are connected is still an [open decision](development-plan.md#open-decisions-and-additions-to-the-spec).

## Identity provider

Keycloak signs people in and issues the tokens the API accepts ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)). It runs as the `keycloak` service, in production mode (`start`), with its data in database `keycloak` on the `db` server.

### The realm

`deploy/keycloak/import/portled-realm.json` defines the realm `portled`. Keycloak imports it on start when the realm doesn't exist yet, and never changes an existing realm. To apply a change to the file, change the realm in the admin console too, or start from a new Keycloak database. The file holds no people and no secrets. From step 3.3 its one user entry is the extractor's service account, which has no credential. `${PORTLED_PUBLIC_URL}` and `${PORTLED_UI_PUBLIC_URL}` in it are filled in from the `keycloak` service's environment.

| Setting | Value | Why |
|---|---|---|
| Registration | off | An administrator invites each person. |
| Email | login by email allowed, verification required, recovery on | Keycloak sends the emails once an SMTP server is set ([Keycloak in production](#keycloak-in-production)). |
| Password policy | at least 12 characters, at most 128, not the user name or email, not one of the last 3 | Keycloak hashes and checks passwords. |
| Brute-force protection | on: after 5 failures, wait 60 s, growing to 15 min, never a permanent lockout | Slows guessing without letting anyone lock a person out for good. |
| Access tokens | 5 minutes | Bounds how long a revoked person keeps access ([security.md](security.md#revocation)). |
| Sessions | idle 30 minutes, at most 10 hours | |
| Refresh tokens | rotated on every use; a reused one is refused | A stolen refresh token is caught on its second use. |
| MFA | TOTP, WebAuthn and passkeys available as required actions | An administrator can require them per person, or for everyone through the authentication flows. |
| Events | login and admin events kept for 30 days | An audit trail of sign-ins and administration. |
| Role `portled-user` | granted by an administrator, no one has it by default | The one role that lets an identity use Portled. |
| Role `portled-extractor` | granted by the import to the extractor's service account only, from step 3.3 | Lets a service process `document_extraction` jobs at `/internal/v1` ([The extractor's client](#the-extractors-client)). |

Three clients that act for a person come with the realm. The first two are public and have no secret.

| Client | Flow | Settings |
|---|---|---|
| `portled-swagger` | Authorization code with PKCE (`S256` required) | The API documentation. Redirect URI `${PORTLED_PUBLIC_URL}/docs/oauth2-redirect` only, web origin `+` (the redirect URI's origin). |
| `portled-cli` | Device authorization grant | Terminals and scripts. No redirect URIs. |
| `portled-ui` | Authorization code with PKCE (`S256` required) and a client secret | The web interface's server ([The web interface's client](#the-web-interfaces-client)). |

All three issue access tokens with:
- the header `typ` `at+jwt` (RFC 9068), from the client attribute `access.token.header.type.rfc9068`
- the audience `portled-api`, from an audience mapper
- the realm roles as a flat `roles` claim, from a realm-role mapper

The mappers sit on each client, not in a realm client scope: a realm import that lists client scopes replaces Keycloak's built-in ones, and access tokens then lose their `sub` claim.

A service that calls the API gets a confidential client of its own, with client credentials. Its client is not in `PORTLED_OIDC__USER_CLIENTS`, so the API refuses its tokens at `/api/v1` with `403 access_denied` and never provisions a user for it, even if its service account holds `portled-user`. The extraction service is the one such service: its client reaches only `/internal/v1` ([The extractor's client](#the-extractors-client)).

### Hostname and the API's view of Keycloak

Browsers, the issuer of every token and the API's `PORTLED_OIDC__ISSUER` must all name Keycloak by one address, `KEYCLOAK_PUBLIC_URL`. Never turn issuer checking off to make an address work.

- `KC_HOSTNAME` is `KEYCLOAK_PUBLIC_URL`, so every token's `iss` is `<KEYCLOAK_PUBLIC_URL>/realms/portled`.
- Inside Compose, `localhost:8080` isn't Keycloak, so the API reads the discovery document at `http://keycloak:8080` (`PORTLED_OIDC__DISCOVERY_URL`). With `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true`, Keycloak answers that request with the public `issuer` and with a `jwks_uri` at `keycloak:8080`. The API checks that the document's issuer is `PORTLED_OIDC__ISSUER`, then fetches the keys.

### First administrator

The `keycloak` service makes a temporary administrator, `admin`, with `KEYCLOAK_ADMIN_PASSWORD`, on its first start only. Open the admin console at `http://localhost:8080/admin`. Then:
1. In the `master` realm, create your own administrator, with MFA, and grant it the `admin` role.
2. Sign in as it, and delete the temporary `admin`.
3. Keep realm administration in the `master` realm. A Keycloak administrator gets no access to anyone's financial data: Portled grants that only to `portled-user` identities, and only to their own rows.

### Inviting a person

In the admin console, realm `portled`:
1. **Users → Create new user.** Give the email, tick **Email verified** if you have checked it, and add the required actions **Update Password** and, if wanted, **Configure OTP**.
2. **Role mapping → Assign role → portled-user.**
3. **Credentials → Set password**, as a temporary password, or send the person an action email once SMTP is set.

The same from a terminal, with Keycloak's admin CLI inside the container. It asks for the administrator's password and keeps none on disk outside the container:

```bash
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 --realm master --user admin
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh create users -r portled \
  -s username=alice -s email=alice@example.test -s emailVerified=true -s enabled=true \
  -s 'requiredActions=["UPDATE_PASSWORD"]'
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh add-roles -r portled \
  --uusername alice --rolename portled-user
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh set-password -r portled \
  --username alice --temporary
```

The last command asks for the temporary password once, without echo, so it never appears in a command line or the shell history. Choose a long random one, for example from `python3 -c 'import secrets; print(secrets.token_urlsafe(18))'`, and give it to Alice through a channel you trust. She replaces it at her first sign-in. Once SMTP is set, **Credentials → Reset password → Send email** avoids handling a password at all.

### Getting an access token

**In the API documentation**, open `<PORTLED_PUBLIC_URL>/docs` at exactly that address, choose **Authorize**, and in **oidc (OAuth2, authorization_code with PKCE)** choose **Authorize** again. Keycloak's page opens; after signing in, every **Try it out** sends the access token. The code comes back in the URL's fragment, so the API's log never holds it. The dialog lists other grant types from Keycloak's discovery document; the client refuses them.

**In a terminal or a script**, tokens, codes and secrets go only into files in a directory that only you can open, and from there into curl through `@file` or `-K`. So none ever appears in a command line, the process list or the shell history. Set up the shell you will use first:

```bash
umask 077             # every file made from here on: only you can read it
TOKENS=$(mktemp -d)   # and only you can open this directory
ISSUER=http://localhost:8080/realms/portled
# field <file> <name>: one field of a JSON file in $TOKENS, on standard output.
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]], end="")' "$2" < "$TOKENS/$1"; }
```

- **For a person**, with the device authorization grant of `portled-cli`. The device code fetches the person's tokens, so it stays in a file too:

  ```bash
  curl -sS -d client_id=portled-cli "$ISSUER/protocol/openid-connect/auth/device" > "$TOKENS/device.json"
  field device.json verification_uri_complete; echo   # open it in a browser and sign in
  field device.json device_code > "$TOKENS/device-code"
  curl -sS -d client_id=portled-cli --data-urlencode device_code@"$TOKENS/device-code" \
    -d grant_type=urn:ietf:params:oauth:grant-type:device_code \
    "$ISSUER/protocol/openid-connect/token" > "$TOKENS/tokens.json"
  ```

  The last call answers `authorization_pending` until the person has signed in. Wait at least the `interval` that `device.json` gives, in seconds, between two calls: one sent sooner gets `slow_down`. Its `access_token` lasts five minutes; its `refresh_token` gets the next one:

  ```bash
  field tokens.json refresh_token > "$TOKENS/refresh-token"
  curl -sS -d client_id=portled-cli --data-urlencode refresh_token@"$TOKENS/refresh-token" \
    -d grant_type=refresh_token "$ISSUER/protocol/openid-connect/token" > "$TOKENS/tokens.json"
  ```

- **For a service**, with client credentials of its own confidential client. Its secret goes in a curl config file in that directory, `$TOKENS/service.curl`, holding one line: `user = "<client-id>:<client-secret>"`. Write it with an editor, not with `echo`, which would put the secret in the shell history.

  ```bash
  curl -sS -K "$TOKENS/service.curl" -d grant_type=client_credentials \
    "$ISSUER/protocol/openid-connect/token" > "$TOKENS/tokens.json"
  ```

Then call the API with the access token as a header read from a file:

```bash
{ printf 'Authorization: Bearer '; field tokens.json access_token; } > "$TOKENS/auth-header"
curl -sS -H @"$TOKENS/auth-header" http://127.0.0.1:8000/api/v1/auth/me
rm -r "$TOKENS"   # when you are done: every token and secret in it goes
```

To check that owners are isolated, sign in as two people and call `GET /api/v1/auth/me` with each token: the `id`s differ, and each person's requests run in their own owner context. From step 1.6 on, a resource one person creates gets `404` for the other.

### The extractor's client

From step 3.3, the realm import declares the confidential client `portled-doc-extractor` and the role `portled-extractor` ([ADR-0022](decisions/0022-service-authentication-for-internal-endpoints.md)).

| Setting | Value |
|---|---|
| Client authentication | On (a confidential client). The import holds no secret: Keycloak generates one. |
| Grants | Client credentials only: no standard flow, no device grant, no direct access grant |
| Service account | On. The import's only user entry is this service account, `service-account-portled-doc-extractor`, linked to the client by `serviceAccountClientId`, enabled, with the realm role `portled-extractor` only. An imported user gets no default roles, so its tokens carry no other role. |
| Mappers | `portled-api` audience, realm roles as `roles`, `at+jwt` access tokens, as on the other clients. The import doesn't add Keycloak's `service_account` scope, so a token may lack the `client_id` claim. The API then reads the client from `azp`, which Keycloak always sets. |

Read the secret after the import, in the admin console under **Clients → portled-doc-extractor → Credentials**, or with `kcadm.sh`:

```bash
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 --realm master --user admin
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh get clients -r portled \
  -q clientId=portled-doc-extractor --fields id
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh get clients/<id>/client-secret -r portled
```

Put it in the extractor's `.env` or secret store, never in this repository. A realm imported before step 3.3 lacks the client and the role: create them in the admin console as the table says, since Keycloak never re-imports an existing realm ([The realm](#the-realm)).

On separate PCs, **Signed JWT** client authentication (`private_key_jwt`) can replace the secret. The extractor then signs with a key that only it holds, and Keycloak keeps only the public key. The API doesn't change.

### Rotating the extractor's secret

1. In the realm, turn on Keycloak's client secret rotation policy for the client (**Realm settings → Client policies**), with a grace period long enough for a redeploy, such as one day.
2. **Clients → portled-doc-extractor → Credentials → Regenerate.** The old secret keeps working until the grace period ends.
3. Put the new secret in the extractor's secret store and restart it. Its next token request uses it.
4. After the grace period the old secret stops working. A leaked secret is cut off at once by regenerating without a grace period, or by disabling the client. Access tokens issued before stay valid for five minutes at most.

### The web interface's client

portled-ui, the web interface, signs people in on its server ([security.md](security.md#browser-clients)). From step 5.2, the realm import declares its confidential client, `portled-ui`. portled-ui is configured to match [the same values](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/contracts.md#the-client-portled-ui).

| Setting | Value |
|---|---|
| Client authentication | On (a confidential client). The import holds no secret: Keycloak generates one. |
| Grants | Authorization code only, and the refresh that comes with it. No implicit flow, no direct access grant, no service account, no device grant. |
| PKCE | `S256`, required |
| Redirect URI | `${PORTLED_UI_PUBLIC_URL}/auth/callback` only |
| Address after signing out | `${PORTLED_UI_PUBLIC_URL}/signed-out` only |
| Web origins | None. Only portled-ui's server calls the token endpoint. |
| Front-channel logout | Off |
| Mappers | `portled-api` audience, realm roles as `roles`, `at+jwt` access tokens, as on the other clients |

- **Its scopes** are Keycloak's default ones, `profile` among them. portled-ui asks for `openid profile`, and the ID token then holds the person's name.
- **The addresses** are filled in once, at the import. If you change `PORTLED_UI_PUBLIC_URL` later, change both addresses of the client in the admin console too.
- **A realm imported before step 5.2** lacks the client: [add it](#upgrading-to-the-web-interfaces-client).

**Read its secret** in the admin console under **Clients → portled-ui → Credentials**, or with `kcadm.sh`. Sign it in first. It asks for the administrator's password:

```bash
docker compose exec keycloak /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 --realm master --user admin
```

Then write the secret to a file that only you can read, so that it never appears in the terminal, a command line or the shell history:

```bash
kcadm() { docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh "$@" < /dev/null; }
CLIENT=$(kcadm get clients -r portled -q clientId=portled-ui --fields id --format csv --noquotes)
SECRET_FILE=$(mktemp)
kcadm get "clients/$CLIENT/client-secret" -r portled --fields value --format csv --noquotes > "$SECRET_FILE"
```

Copy it from there to portled-ui's own environment with an editor, never to this repository. Then delete the file:

```bash
rm "$SECRET_FILE"
```

### Rotating the web interface's secret

Keycloak generates a new secret, and refuses the old one from that moment. Sign `kcadm.sh` in as [above](#the-web-interfaces-client), then:

```bash
kcadm() { docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh "$@" < /dev/null; }
CLIENT=$(kcadm get clients -r portled -q clientId=portled-ui --fields id --format csv --noquotes)
kcadm create "clients/$CLIENT/client-secret" -r portled
```

The last command prints nothing, the new secret included. Read it as [above](#the-web-interfaces-client), put it in portled-ui's environment and restart portled-ui.

Until portled-ui has the new secret:
- **Nobody can sign in there.** Keycloak answers the exchange of the code with `401 unauthorized_client`.
- **An open session can't renew its access token.** The refresh gets the same `401`. The access token it holds works until it expires, five minutes at most.

The old secret's `401` uses up no refresh token: the same one works with the new secret. But portled-ui keeps its sessions in memory, so its restart drops them. The next request goes through Keycloak, which asks for no password while its own session lasts ([system ADR-0002](https://github.com/sokol88-dap/portled-platform/blob/main/docs/system/decisions/0002-portled-ui-is-a-backend-for-frontend.md)).

### Linking an identity

`users link <user-id> <subject>` gives an existing local user a new identity. Use it when:
- a user from before revision 0006 has no identity yet ([Upgrading to Keycloak](#upgrading-to-keycloak))
- a person was deleted from Keycloak and made again, and so has a new subject

Link **before** you grant the identity `portled-user`. A request of an identity with the role provisions a new, empty user for it, and the link then fails, because the identity is taken. Without the role, its requests get `403 access_denied` and provision nothing, so the order holds however early the person signs in. Portled never links by email address.

### Keycloak in production

The Compose file runs Keycloak in production mode, with plain HTTP on loopback for local use. In production:
- **TLS.** Put Keycloak and the API behind a TLS-terminating proxy. Set `KEYCLOAK_PUBLIC_URL` and `PORTLED_PUBLIC_URL` to their `https://` addresses, and add `KC_PROXY_HEADERS=xforwarded` to the `keycloak` service. Keep `KC_HTTP_ENABLED=true` only for the proxy's hop. Neither the API nor Keycloak accepts plain HTTP from a network: the realm's `sslRequired` is `external`.
- **Hostname.** The issuer changes with `KEYCLOAK_PUBLIC_URL`, so tokens of the old address stop working. Pick the address before the first person signs in.
- **Administration.** Expose only `/realms/` and `/resources/` through the proxy. Serve `/admin/` on an internal address (`KC_HOSTNAME_ADMIN`) or not at all. The management port, 9000, stays private.
- **Credentials.** Give the `keycloak` role a password of its own, never the portled one. Replace the temporary administrator. Store the secrets in your secret manager, not in `.env`.
- **Email.** Set an SMTP server for the realm (**Realm settings → Email**), so verification and recovery emails go out.
- **MFA.** Make **Configure OTP** a default action, or require WebAuthn or passkeys in the browser flow, for every person.
- **Redirect URIs and web origins.** The import registers exactly one redirect URI per client. Add no wildcards.
- **Several nodes.** `KC_CACHE=local` is for one node. A cluster needs Keycloak's distributed cache.
- **Images.** Keep the image pinned by digest, and upgrade it deliberately, with a backup of database `keycloak` first ([Backups and restore](#backups-and-restore)).

### Rotating signing keys

The API fetches a key it doesn't know at once, but no more often than every 30 seconds ([security.md](security.md#signing-keys)). To rotate without refusing a single token:
1. In **Realm settings → Keys → Providers**, add a new `rsa-generated` provider with a lower priority than the active one. Keycloak publishes its key in the JWKS but doesn't sign with it yet.
2. Wait longer than `PORTLED_OIDC__JWKS_CACHE_SECONDS`, so every API process has fetched it.
3. Give the new provider the highest priority. New tokens use its key.
4. After the access-token lifetime, five minutes, make the old provider passive, and later delete it. A token of a deleted key gets `401`.

### Troubleshooting sign-in

The API logs why it refuses a token, as `auth.token_rejected` with a `reason`, never the token. Read it with `docker compose logs api`.

| Symptom | Reason in the log | Cause and fix |
|---|---|---|
| `401 invalid_token` for every token | `wrong_issuer` | The token's `iss` differs from `PORTLED_OIDC__ISSUER`, often `localhost` against `127.0.0.1`, or `http` against `https`. Make `KEYCLOAK_PUBLIC_URL` the one address everyone uses, and sign in again. |
| `401 invalid_token` | `wrong_audience` | The token isn't for `portled-api`: its client lacks the audience mapper. Add it to the client ([The realm](#the-realm)). |
| `401 invalid_token` | `not_an_access_token` | An ID token was sent, or the client doesn't set `at+jwt`. Send the `access_token`, and set **Use "at+jwt" as access token header type** on the client. |
| `401 invalid_token` | `expired` or `not_yet_valid` | The token is over five minutes old, or the clocks of the API and Keycloak differ by more than 30 seconds. Refresh the token, or fix the clocks. |
| `401 invalid_token` | `unknown_key` | The key isn't in Keycloak's JWKS: it was deleted, or the token comes from another realm or server. |
| `503 identity_provider_unavailable` | `oidc.signing_keys_unavailable` with `unreachable` | The API can't reach `PORTLED_OIDC__DISCOVERY_URL`, or the connection broke off mid-answer. Check that `keycloak` is healthy and on the same network. |
| `503 identity_provider_unavailable` | `oidc.signing_keys_unavailable` with `timeout`, `unexpected_status` or `no_content_length` | Keycloak didn't send the whole document within `PORTLED_OIDC__HTTP_TIMEOUT_SECONDS`; or answered with another status than `200`, such as a redirect, which the API never follows; or sent a body without a `Content-Length`, as a proxy that rechunks responses might ([security.md](security.md#signing-keys)). |
| `401 invalid_token` for every token | `oidc.no_signing_keys` | Keycloak's JWKS lists no key the API may verify with: none for signing with an allowed algorithm. Check the realm's key providers and `PORTLED_OIDC__ALGORITHMS`. |
| `503 identity_provider_unavailable` | `oidc.signing_keys_unavailable` with `issuer_mismatch` | The discovery document names another issuer than `PORTLED_OIDC__ISSUER`. Check `KC_HOSTNAME` and `KC_HOSTNAME_BACKCHANNEL_DYNAMIC`. |
| `403 access_denied` | `auth.access_denied` with `missing_role` | The person lacks the `portled-user` role. Assign it in Keycloak, then sign in again. |
| `403 access_denied` | `auth.access_denied` with `not_a_user_client` | The token was issued to a client that isn't in `PORTLED_OIDC__USER_CLIENTS`, such as a service's. A new client that acts for people joins that list. |
| `403 account_disabled` | `auth.access_denied` with `account_disabled` | `users disable` disabled the local user. |
| Keycloak says "Invalid parameter: redirect_uri" | — | `/docs` was opened at another address than `PORTLED_PUBLIC_URL`, or the realm was imported with another `PORTLED_PUBLIC_URL`. For portled-ui, the same holds of `PORTLED_UI_PUBLIC_URL`. A trailing slash in `PORTLED_PUBLIC_URL` stops the API at start, because the realm would register `…//docs/oauth2-redirect`. |
| `/docs` can't reach Keycloak | — | The browser blocks a cross-origin call: open `/docs` at `PORTLED_PUBLIC_URL`, whose origin the client allows. |

## Upgrading an existing database

1. Back up the database and the object store (see below).
2. Compare your `.env` with the new `.env.example`, and add each variable it gains, keeping your existing passwords. A required variable that is missing stops every Compose command, `migrate` included. Remove variables it no longer lists.
3. Pull or build the new image.
4. If one of the new revisions needs the old API stopped, stop it: `docker compose stop api`. Revisions 0009 and 0013 do ([Upgrading to assets](#upgrading-to-assets), [Upgrading to lots](#upgrading-to-lots)). An upgrade across revision 0006 follows [Upgrading to Keycloak](#upgrading-to-keycloak) instead of these steps. An old API left running answers `/health/ready` with `503` once `migrate` moves the database past the head it ships with, until step 6 replaces it.
5. Run `docker compose run --rm migrate`. Alembic applies only the new revisions, as `portled_migrator`.
6. Run `docker compose up -d api`. It starts the new API, and replaces a running one. The extraction service needs nothing, unless the new API's contract version is older than the extractor's ([The extraction service](#the-extraction-service)). Readiness returns `503` until the schema matches the head shipped with the image, so an API on a new image never serves against an old schema.

Production upgrades only go forward. Downgrade scripts exist for development, but they are not a rollback strategy. To roll back, restore the backup.

### Upgrading past the bundled worker

Step 3.1 removes the bundled worker ([ADR-0019](decisions/0019-document-extraction-service.md)). Revision 0016 revokes every privilege of `portled_worker`. The bootstrap then makes it a role that can't sign in. The role stays, because revisions 0001 to 0015 grant to it and must replay on a clean database.

1. Back up the database ([Backups and restore](#backups-and-restore)).
2. Run the usual steps. `migrate` applies revision 0016. In the last one, add `--remove-orphans`, which stops and removes the old `worker` container. It never did anything:
   ```bash
   docker compose up -d --remove-orphans api
   ```
   `docker compose rm worker` can't remove it, because the new `compose.yaml` no longer names that service. `--remove-orphans` removes every container of the project that the command's Compose files don't name, so give it the same `-f` files you always use.
3. Restart `db`, then run the bootstrap again as superuser, without `worker_password`. It makes `portled_worker` NOLOGIN with no password and revokes its `CONNECT` ([Database roles](#database-roles)):
   ```bash
   docker compose restart db
   docker compose exec db /docker-entrypoint-initdb.d/10-bootstrap-roles.sh
   ```
   - The restart makes `db` see the new bootstrap file. Docker binds a mounted file when the container starts, and the update replaced the file. Until the restart, `db` sees the old file, or on Docker Desktop no file at all, and the bootstrap fails.
   - The restart closes every connection to the server, the API's and Keycloak's, so choose a quiet moment. A sign-in during the restart fails. The first requests after it can fail, at the API and at Keycloak, and `/health/ready` answer `503` once, while their pools replace the closed connections.
4. Remove the `originals` volume, which no service mounts any more and which never held a file, since no step before 3.2 stored one: `docker volume rm portled_originals`.

On a clean installation, the bootstrap creates the role NOLOGIN from the start and the migrations leave it with nothing.

### Upgrading to object storage

Step 3.2 adds the object store, `objectstore-init` and the network `portled-link` to the stack ([Local object store](#local-object-store)). Revision 0017 adds the empty tables `stored_files` and `import_jobs`.

1. Add the four variables `.env.example` gains, each with a value of its own: `GARAGE_RPC_SECRET` (from `openssl rand -hex 32`), `GARAGE_ADMIN_TOKEN`, `PORTLED_OBJECT_STORE__ACCESS_KEY_ID` (`portled-api`) and `PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY`.
2. Run the usual steps. In the last one, `docker compose up -d api` also starts `objectstore` and runs `objectstore-init`, which `api` now waits for.
3. Check the store: `docker compose ps -a` shows `objectstore` healthy and `objectstore-init` exited with 0.

### Upgrading to the account rules

Revision 0008 adds two checks to `accounts`. An account created under revision 0007 that breaks one stops the upgrade, which then changes nothing:
- a bank, term deposit, exchange or brokerage account without an institution
- an account whose `closed_on` is before its `opened_on`

List them first. The superuser sees every owner's rows:
```bash
docker compose exec db psql -U postgres portled -c "SELECT id, owner_id, kind, opened_on, closed_on FROM portled.accounts WHERE (institution_id IS NULL AND kind NOT IN ('wallet', 'pension')) OR closed_on < opened_on"
```
While the API still runs the old version, have each owner correct such an account with `PATCH /accounts/{id}`: give it its institution, or a later `closed_on`. The new version allows only a pension provider to be recorded later. Then upgrade. The revision also gives each row of `account_currencies` an `id` of its own.

### Upgrading to assets

Revision 0009 adds assets. It gives each owner the fiat asset of every currency its accounts hold, with the currency's ISO name, as opening such an account now does ([api.md](api.md#assets)).

An upgrade that applies it stops the old API before `migrate` runs, at step 4 of [the usual steps](#upgrading-an-existing-database). The old API opens accounts without fiat assets, so an account it opened after the migration would hold a currency that no asset stands for.

### Upgrading to lots

Revision 0013 marks `unresolved` each leg that took non-fiat units out of an account before lots existed, and each of a transfer's legs that carried them on, as posting such a leg now does ([accounting.md](accounting.md#lots-and-cost-lineage)). `GET /lots` then reports those units as `unresolved_attribution`, not `no_lot`. It also checks that `lot_status` holds no other value, and indexes `lot_allocations` by movement and by lot.

An upgrade that applies it stops the old API before `migrate` runs, at step 4 of [the usual steps](#upgrading-an-existing-database). The old API names no lot and marks no leg, so a draw it posted after the migration would look like units that came with no lot.

### Upgrading to the web interface's client

Step 5.2 adds the client `portled-ui` to the realm file, for the web interface ([The web interface's client](#the-web-interfaces-client)). Keycloak never imports a realm again that it already has, so add the client once. Nothing else needs it: without portled-ui you can do this later.

1. Add `PORTLED_UI_PUBLIC_URL` to `.env`, the address where browsers will reach portled-ui, without a trailing slash. If `.env` sets `PORTLED_OIDC__USER_CLIENTS`, add `portled-ui` to that list. Otherwise the API answers portled-ui's tokens with `403 access_denied`.
2. Run [the usual steps](#upgrading-an-existing-database).
3. Give Keycloak the new variable. This restarts it, so nobody can sign in for a moment:
   ```bash
   docker compose up -d --wait keycloak
   ```
4. Sign `kcadm.sh` in. It asks for the administrator's password:
   ```bash
   docker compose exec keycloak /opt/keycloak/bin/kcadm.sh config credentials \
     --server http://localhost:8080 --realm master --user admin
   ```
5. Take the client from the realm file, fill in the address that Keycloak now has, and create it:
   ```bash
   python3 -c 'import json, sys
   realm = open("deploy/keycloak/import/portled-realm.json").read()
   clients = json.loads(realm.replace("${PORTLED_UI_PUBLIC_URL}", sys.argv[1]))["clients"]
   print(json.dumps(next(each for each in clients if each["clientId"] == "portled-ui")))' \
     "$(docker compose exec -T keycloak printenv PORTLED_UI_PUBLIC_URL < /dev/null)" |
     docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh create clients -r portled -f -
   ```
   It prints `Created new client with id '…'`.
6. Check the two addresses, which must start with your `PORTLED_UI_PUBLIC_URL`:
   ```bash
   docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh get clients -r portled -q clientId=portled-ui \
     --fields 'clientId,redirectUris,attributes(post.logout.redirect.uris)' < /dev/null
   ```
7. [Read the secret](#the-web-interfaces-client) that Keycloak generated, for portled-ui's environment.

### Upgrading to Keycloak

Revision 0006 replaces logins, passwords, sessions and personal tokens with Keycloak's identities ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)). It is destructive for credentials and keeps all data:
- It drops the tables `sessions`, `api_tokens` and `login_throttle`, and the columns `users.login` and `users.password_hash`. Every session and personal token stops working. No password is migrated: people set new ones in Keycloak.
- Every user keeps its `id`, its `status`, its settings and everything it owns. Its old normalised login stays in `legacy_login`, only so you can tell users apart.
- No user has an identity yet, so none can sign in until you link one.

The procedure:
1. Back up the database ([Backups and restore](#backups-and-restore)).
2. Add `KEYCLOAK_DB_PASSWORD`, `KEYCLOAK_ADMIN_PASSWORD` and `KEYCLOAK_PUBLIC_URL` to `.env`, and remove `PORTLED_SECRET_KEY`, `PORTLED_TRUSTED_PROXIES` and the `PORTLED_SESSION__*`, `PORTLED_TOKEN__*` and `PORTLED_LOGIN_THROTTLE__*` variables.
3. The existing data volume never runs the initdb scripts again, so create Keycloak's role and database by hand. Recreate `db` first, so it gets the new password and the mounted bootstrap; the data volume stays:
   ```bash
   docker compose up -d db
   docker compose exec db /docker-entrypoint-initdb.d/20-bootstrap-keycloak.sh
   ```
4. Build and start: `docker compose up --build -d`. `migrate` applies revision 0006, and `keycloak` imports the realm.
5. List the old users: `docker compose run --rm migrate portfolio-ledger users list`.
6. For each person, create them in Keycloak **without** the `portled-user` role ([Inviting a person](#inviting-a-person), leaving out its role step), read their ID, and link it to their old user:
   ```bash
   docker compose exec api portfolio-ledger users link <user-id> <subject>
   ```
   Then grant `portled-user`. Until then every request of theirs gets `403 access_denied` and provisions nothing, so a person who signs in early can't make a new, empty user that would take their identity.
7. Ask each person to sign in, and check with `GET /api/v1/auth/me` that the `id` is their old user's.

A user that was disabled stays disabled after linking. To undo the upgrade, restore the backup: revision 0006's downgrade exists for development and gives every user a login and no usable password.

**Users from before revision 0003.** Before step 1.2 a user had only an ID and a login, and no password. Revision 0003 keeps each such user with its ID and data, and disables it with no password that signs in. Its login loses any surrounding whitespace, as `users create` stored a login, and its normalised login is stored next to it. Its `created_at` is the time of the upgrade. Its owner gets `USD` as the display and goal currency, in a new settings row if it had none. If a login isn't valid after normalisation, or two logins normalise to the same value, the upgrade stops before it changes anything and names them. Change them as the database superuser, who bypasses the row policies, then run `migrate` again:

```bash
docker compose exec db psql -U postgres portled
```

## Backups and restore

- **Database:** `docker compose exec db pg_dump -U postgres -Fc portled > portled-$(date +%F).dump`
- **Keycloak:** `docker compose exec db pg_dump -U postgres -Fc keycloak > keycloak-$(date +%F).dump`. It holds the people, their credentials, the clients with their secrets and the realm. Back it up with the portled database: a restore of one without the other can leave a user's identity pointing at no one.
- **Originals:** copy the bucket with any S3 tool, using the API's key, for example `rclone sync` from the store's `127.0.0.1:3900` to a backup location. On one PC you can archive the store's volume instead while the store is stopped: `docker run --rm -v portled_objectstore:/data -v "$PWD":/backup alpine tar czf /backup/objectstore.tgz -C /data .`
- **Order.** Back up the database first, then the bucket. An object without a row is harmless, because the sweep removes it. A row without its object is not.
- **Restore.** Restore the database and the bucket from the same backup pair, then run `storage verify` and `storage sweep` ([Storage commands](#storage-commands)). `verify` marks every file whose object didn't come back and fails its open jobs. Uploading the same bytes again makes such a file `stored` again.
- The extraction service holds no state to back up.

## Docker image

`deploy/docker/Dockerfile` has several stages, built with the repository root as the context ([Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/)):

| Stage | Base | Does |
|---|---|---|
| `builder` | `python:3.14.10-slim-trixie` (pinned by digest) + uv from `ghcr.io/astral-sh/uv:<pinned>` | Runs `uv sync --locked --no-dev --no-install-project`, then copies the source and runs `uv sync --locked --no-dev --no-editable`. Both add `--extra <driver>`, from the build argument `DATABASE_DRIVER`, by default `asyncpg` ([Database driver](#database-driver)). The project is installed as a package, so `.venv` holds the application and its migrations. |
| `runtime` | `python:3.14.10-slim-trixie` (pinned by digest) | Copies `.venv` from `builder`, without botocore's data for the AWS services the API doesn't call, and `alembic.ini` from the build context. Creates the user `portled` (uid 10001). Runs as `USER 10001:10001`. The default command serves the API. |

- **One image.** The same image runs `migrate`, `api` and the CLI. Only the command differs. It holds no OCR, no torch and no model SDK: those are in the extractor's image ([ADR-0019](decisions/0019-document-extraction-service.md)). Until step 3.1 the runtime stage also created `/var/lib/portled/files` for the `originals` volume.
- **Size budget: 400 MB**, as `docker image inspect --format '{{.Size}}'` prints it. Step 4.1 measured 366 MB with asyncpg. A change that passes the budget needs a reason, and a new budget here.
  - Measured on 2026-12-23 for linux/arm64 with Docker 29.8.2 and its containerd image store. There the size is the compressed layers plus the unpacked ones. Docker's older image store counts only the unpacked ones, so it prints less.

    | Step 4.1's change | `docker image inspect` | Compressed | Unpacked |
    |---|---|---|---|
    | Before | 409,179,346 bytes | 94 MB | 315 MB |
    | `alembic.ini` readable by every user | 409,179,361 bytes | 94 MB | 315 MB |
    | Of botocore's data, only S3's | 366,210,948 bytes | 78 MB | 288 MB |

  - The read-only root filesystem, the `tmpfs` and the healthcheck are Compose settings, so they add nothing to the image.
  - The Python base image is 160 MB of the unpacked size, and `.venv` 128 MB. Its bytecode stays: the runtime user can't write any, so without it every start would compile the packages again.
- **botocore's data.** botocore ships a description of every AWS service, 29 MB in all. The runtime stage copies only S3's and the files all services share. A call to another AWS service needs its folder copied in the Dockerfile too.
- **File modes.** `COPY` keeps the modes of the checkout, and git creates files under the user's umask. The Dockerfile sets the mode of `alembic.ini`, so an image built from a checkout with a strict umask still lets the runtime user read it.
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
        A["uv lock --check<br/>uv sync --locked --group dev<br/>pip-audit"] --> B["ruff check<br/>ruff format --check"]
        B --> C["mypy src<br/>mypy tests<br/>pyright"]
        C --> D["pytest --cov<br/>(unit, integration, contract, acceptance,<br/>PostgreSQL service, object store via testcontainers)<br/>job summary: test coverage"]
        D --> E["actionlint<br/>hadolint deploy/docker/Dockerfile"]
    end
    subgraph image["job: image"]
        F["docker build"] --> G["compose up (built image,<br/>Keycloak, object store)"]
        G --> H["smoke: readiness, Keycloak sign-in<br/>(code flow + PKCE), access-token requests,<br/>uploads stay queued and download<br/>while no extractor runs"]
        H --> I["compose down (no -v) + up,<br/>account, originals and imports persist"]
        I --> V["Trivy: images"]
        V --> J["job summary:<br/>commit SHA + image ID"]
    end
    checks --> image
```

| Check | Command |
|---|---|
| Dependencies | `uv lock --check`, then `uv sync --locked --group dev` |
| Dependency vulnerabilities | `pip-audit` on the locked runtime dependencies, with both drivers ([Vulnerability scanning](#vulnerability-scanning)) |
| Lint and format | `uv run --locked ruff check .` and `uv run --locked ruff format --check .` |
| Types | `uv run --locked mypy src`, `uv run --locked mypy tests` and `uv run --locked pyright` |
| Behaviour | `uv run --locked pytest` (PostgreSQL service, `-n auto`, `--cov`) |
| Test coverage | `uv run --locked coverage report`, written to the job summary: the total, then the modules not fully covered ([testing.md](testing.md#coverage)) |
| Build files | `actionlint` and `hadolint deploy/docker/Dockerfile` at pinned versions |
| Image | `docker build`, a check that each image holds only the driver it was built with and starts on it, and a Compose smoke test with Keycloak and the object store, which takes the stack down and up and checks what persists. The extractor's pinned image isn't part of it yet. |
| Image vulnerabilities | Trivy on the images the stack runs, and on the psycopg image ([Vulnerability scanning](#vulnerability-scanning)) |

- **Runner.** Both jobs run on the [pinned](#pinned-tool-versions) `ubuntu-26.04` image, never on `ubuntu-latest`, so GitHub can't move the build to a new Ubuntu release unannounced.
  - Its PostgreSQL 18 client is the `psql` the integration tests run the role bootstrap with ([testing.md](testing.md#database-fixtures)).
  - actionlint 1.7.12 predates that label and reports it as unknown. `.github/actionlint.yaml` lists it, which is actionlint's way to accept a label it doesn't know.
- **Test database.** The `checks` job starts the pinned `postgres:18` image as a service and points `PORTLED_TEST_DATABASE__HOST` and `__PASSWORD` at it. The service's superuser password exists only in the workflow, and nothing outlives the job.
- **Linters.** actionlint and hadolint run from their Docker images, pinned by tag and digest. The actionlint image includes shellcheck, so it checks the `run:` scripts too.
- **One image.** The `image` job runs `docker build` once, then `docker compose up --no-build`, so Compose runs that image. Before that, it checks that the image holds asyncpg alone, and that the CLI loads and the app is built on asyncpg with the image's own settings. It also builds `portfolio-ledger:psycopg` with `DATABASE_DRIVER=psycopg`, and checks the same of it with psycopg ([Database driver](#database-driver)). Then `curl --retry` waits for `/health/ready` and for the realm's discovery document.
- **End to end.** The `image` job runs `pytest -m smoke tests/smoke` against the stack: people sign in at Keycloak's own login page and call the API ([testing.md](testing.md#end-to-end-tests-with-keycloak)), and an account, two originals and their imports survive `docker compose down` and `up` ([testing.md](testing.md#smoke-tests-of-the-compose-stack)). The job's Compose project is `portled-smoke`, set by `COMPOSE_PROJECT_NAME`, because the restart test refuses `portled`. It reads the Keycloak administrator's password from `.env` and masks it in the log.
- **Secrets in CI.** The `image` job copies `.env.example` to `.env` and replaces every `change-me` with a random value. A secret that `.env.example` gains later needs no change to the workflow.
- **Object store in CI.** From step 3.2 the integration tests start the pinned object store through testcontainers, as they do PostgreSQL when no server is named ([testing.md](testing.md#object-store)). The `checks` job needs no OCR and no model: those are tested in the extractor's repository.
- **On failure.** The `image` job prints `docker compose logs` when it fails.
- **Every check is required.** Any failing step fails the workflow.
- **Job summary.** The workflow writes the commit SHA (`$GITHUB_SHA`) and the tested image ID (`docker image inspect --format '{{.Id}}'`) to `$GITHUB_STEP_SUMMARY`, with the fixable vulnerabilities of each image. The extractor's digest and contract version join them with its image.

### Vulnerability scanning

| What | Tool | Fails the build on |
|---|---|---|
| The runtime dependencies in `uv.lock`, with both drivers | `pip-audit`, run with `uvx`, on `uv export --no-dev --all-extras` with hashes | Any known vulnerability |
| `portfolio-ledger:local`, `portfolio-ledger:psycopg`, and every other image the stack runs but PostgreSQL's: Keycloak, Garage and the Python image of `objectstore-init` | Trivy, from its pinned image | A critical vulnerability that has a fix |
| Every image the stack runs, and `portfolio-ledger:psycopg` | Trivy | Nothing: the high and critical ones that have a fix go to the job summary |

- The images this repository builds or adds are a gate. On 2026-12-17 Garage's has no finding, and the Python image's are high ones only. The PostgreSQL image is only reported: on 2026-12-04 its only critical finding is in the Go runtime of its `gosu` binary. Move its pin when a newer image fixes it.
- On 2026-12-04 the gate passes. The high findings are in the base images' own packages (`pip`'s bundled libraries and Debian's in the Python image; `guava` and `sqlite-libs` in Keycloak's), not in Portled's dependencies.
- Run the same locally:

  ```bash
  uv export --locked --no-dev --all-extras --no-emit-project --format requirements-txt > /tmp/requirements.txt
  uvx --from pip-audit==2.10.1 pip-audit --disable-pip --require-hashes --strict -r /tmp/requirements.txt
  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
    aquasec/trivy:0.77.0 image --scanners vuln --ignore-unfixed --severity HIGH,CRITICAL portfolio-ledger:local
  ```

### Pinned tool versions

Pin these at step 0.1, 0.6 or 0.7, using the release that is current at that time. Then record them here. An image is pinned by its tag and its index digest, which covers every platform. `docker buildx imagetools inspect <image>:<tag>` prints it.

| Tool | Where pinned | Version |
|---|---|---|
| Python | `.python-version`, `requires-python` in `pyproject.toml`, the Ruff and mypy targets, Docker base image, Compose `objectstore-init` | 3.14. Image `python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604` (looked up 2026-12-02) |
| uv | `[tool.uv] required-version`, the `uv_build` pin in `[build-system]`, `astral-sh/setup-uv` `version:`, `deploy/docker/Dockerfile` `COPY --from=ghcr.io/astral-sh/uv:<x.y.z>@<digest>` | 0.13.10 (released 2026-11-24). Image `ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f` |
| PostgreSQL | Compose `db` image, CI service image, `SERVER_IMAGE` in `tests/conftest.py` | 18.7. Image `postgres:18.7-trixie@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328` (looked up 2026-12-02) |
| Keycloak | Compose `keycloak` image | 26.8.2 (released 2026-11-05, the latest release on 2026-12-04). Image `quay.io/keycloak/keycloak:26.8.2@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3` (looked up 2026-12-04) |
| PyJWT, cryptography | `pyjwt[crypto]` in `dependencies`, `cryptography` in the `dev` group, both locked in `uv.lock` | PyJWT 2.15.1 (released 2026-09-28) and cryptography 51.0.0 (released 2026-12-02), both looked up 2026-12-04. PyJWT is pure Python. cryptography ships `cp311-abi3` wheels, which CPython 3.14 installs. The tests use cryptography directly to make RSA keys, so the `dev` group pins it too. |
| asyncpg, greenlet | the extra `asyncpg` and `sqlalchemy[asyncio]` in `dependencies`, locked in `uv.lock` | asyncpg 0.32.0 (released 2026-10-06), the latest release on 2026-12-07. `sqlalchemy[asyncio]` brings greenlet 3.5.6 (released 2026-09-14). Both ship CPython 3.14 wheels for x86_64 and aarch64 Linux and for macOS ([ADR-0018](decisions/0018-async-sqlalchemy-with-asyncpg.md)). |
| psycopg | the extra `psycopg` in `pyproject.toml`, locked in `uv.lock`. The `dev` group installs both drivers' extras. | 3.3.9 (released 2026-11-12, looked up 2026-12-07), with `psycopg-binary` 3.3.9, which ships CPython 3.14 wheels. |
| anyio | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 4.16.0 (released 2026-11-01, looked up 2026-12-07), the version FastAPI's Starlette already brings. Pure Python. Its pytest plugin runs the async tests ([testing.md](testing.md#async-tests)). From step 3.3 it is a runtime dependency: `imports/object_store.py` runs store calls on a thread limiter of its own. Until then it was in the `dev` group. |
| pip-audit | `ci.yml`, `checks` job, run with `uvx --from pip-audit==<x.y.z>` | 2.10.1 (released 2026-06-10, looked up 2026-12-04) |
| Trivy | `ci.yml`, `image` job | 0.77.0 (released 2026-12-01). Image `aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36` (looked up 2026-12-04) |
| coverage, pytest-cov | `dev` group of `pyproject.toml`, locked in `uv.lock` | coverage 7.18.0 (released 2026-11-29) and pytest-cov 7.1.0 (released 2026-03-21), both looked up 2026-12-03. coverage ships wheels for CPython 3.14, and pytest-cov is pure Python. |
| pydantic-core | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 2.50.5, the exact version that `pydantic==2.14.4` requires (read from its metadata on 2026-12-04). The API imports `PydanticCustomError` from it, so it is a direct dependency. The two pins move together. |
| Hypothesis | `dev` group of `pyproject.toml`, locked in `uv.lock` | 6.170.28 (released 2026-12-04, looked up 2026-12-04). It ships wheels for CPython 3.14. The property tests over decimal strings and cursors use it. |
| python-multipart | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 0.0.34 (released 2026-11-16, looked up 2026-12-04). Pure Python. `POST /imports` parses its body with it as the body streams in (`imports/uploads.py`), so from step 3.2 it is a runtime dependency. Until then only the owner-override tests declared a form, and it was in the `dev` group. |
| Pyright | `pyright[nodejs]` in the `dev` group of `pyproject.toml`, locked in `uv.lock` | 1.1.414 (released 2026-09-10, looked up 2026-12-02). The `nodejs` extra installs Node.js from `nodejs-wheel-binaries` 24.19.0, so no system Node.js is needed. Pylance 2026.4.1 bundles its own, older copy. |
| GitHub runner | `runs-on` of both jobs in `ci.yml`, `self-hosted-runner.labels` in `.github/actionlint.yaml` | `ubuntu-26.04`. Image version 20261122.9.1 ships PostgreSQL 18.7 (looked up 2026-12-02). |
| actionlint | `ci.yml`, `checks` job | 1.7.12 (released 2026-03-30). Image `rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667` (looked up 2026-12-02) |
| hadolint | `ci.yml`, `checks` job | 2.15.1 (released 2026-07-31). Image `hadolint/hadolint:v2.15.1@sha256:32dac94127fd60b7b7e3fbfc65e1383b9b5e25c9bfd7b8536de7a539fe68a12d` (looked up 2026-12-02). The image is amd64 only, so on an Apple silicon Mac add `--platform linux/amd64`. |
| Object store (Garage) | Compose `objectstore`, `OBJECT_STORE_IMAGE` in `tests/conftest.py` | 2.6.0 (released 2026-11-24, the latest stable release on 2026-12-16; 3.0.0-beta1 is a pre-release). Image `dxflrs/garage:v2.6.0@sha256:4b5a318fc9fe2fbec5d3af590eeafe05d83492e6411266fa0b9e215c20264013` (looked up 2026-12-16). `tests/integration/imports/test_object_store_capabilities.py` proves what the API needs of it ([Local object store](#local-object-store)). |
| boto3 | `dependencies` in `pyproject.toml`, locked in `uv.lock` | 1.45.1 (released 2026-12-15, looked up 2026-12-16), with botocore 1.45.1 and s3transfer 0.19.4. All three are pure-Python wheels that declare Python 3.14. |
| boto3-stubs-lite | `boto3-stubs-lite[s3]` in the `dev` group, locked in `uv.lock` | 1.45.1 (released 2026-12-16, looked up 2026-12-16), with mypy-boto3-s3 1.45.0. boto3 ships no types. The full `boto3-stubs` types `boto3.client` with an overload per AWS service, and Pyright reports the overloads of services whose stubs aren't installed as unknown. The lite stubs leave those out, so `s3_client` annotates its client as `S3Client`. |
| PyYAML, jsonschema | `dev` group of `pyproject.toml`, locked in `uv.lock`. The contract tests read the YAML contract and validate against its schemas. | PyYAML 6.0.5 (released 2026-12-15), with CPython 3.14 wheels for Linux and macOS, and jsonschema 4.26.0 (released 2026-01-07), pure Python, both looked up 2026-12-17. jsonschema brings `rpds-py` 2026.9.1, which ships CPython 3.14 wheels, `referencing` 0.37.0, `jsonschema-specifications` 2025.9.1 and `attrs` 26.1.0. |
| types-PyYAML, types-jsonschema | `dev` group of `pyproject.toml`, locked in `uv.lock` | types-PyYAML 6.0.12.20261217 (released 2026-12-17) and types-jsonschema 4.26.0.20261006 (released 2026-10-06), both looked up 2026-12-17. Neither library ships types, and mypy and Pyright run in strict mode on the tests. |
| portled-doc-extractor | `deploy/docker/compose.extractor.yaml`, by digest | Not pinned yet: no image is published on 2026-12-23. Step 4.2 pins the first one, with the contract version it was built with. |
| GitHub Actions | `ci.yml`, pinned by commit SHA | `actions/checkout` v7.0.1 at `3d3c42e5aac5ba805825da76410c181273ba90b1`. `astral-sh/setup-uv` v10.4.1 at `2a39bcff78b189a5800d31cfcf0205c7a3e8381e`. Both looked up 2026-12-02. |

`required-version` makes every other uv refuse to run in this project. Install the pinned release with `brew upgrade uv`, `uv self update 0.13.10` or the [installer](https://docs.astral.sh/uv/getting-started/installation/). To move to a new uv, change every place in the uv row in one commit.

To move an action to a new release, look up the release's commit, never its tag object. `gh api repos/<owner>/<repo>/commits/<tag> --jq .sha` dereferences an annotated tag. Write that SHA in `uses:` and the tag in the trailing comment.

## Model selection

The model and its provider are the extraction service's configuration, not this API's ([extractor-requirements.md](extractor-requirements.md#model-configuration)). The default is `anthropic:claude-opus-5-5` at effort `high` ([open decision #9](development-plan.md#open-decisions-and-additions-to-the-spec)).

- The provider's key goes in the extractor's environment. This repository holds none.
- To compare models or effort levels, run the extractor's evaluation for each candidate. Choose using accuracy, the number of manual edits, and cost per document ([extractor-requirements.md](extractor-requirements.md#evaluation)). Step 4.3 commits the chosen run's report under `docs/reports/`. None has been supplied on 2026-12-23.
- An extractor that sends content to a provider outside the PC declares `inference_location: external`. The API then gives it only jobs whose owners allow cloud processing ([security.md](security.md#llm-data-handling-and-prompt-injection)).

## Job queue metrics and scaling

The first release has no message broker ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)). These metrics show whether that still holds, and if not, which part is short. They come from the API's job events and from `job_leases`, which keeps every lease. Decide on measurements against the delay the owners accept, not on fixed thresholds.

| Metric | Source | What it shows |
|---|---|---|
| Queue depth | claimable jobs: `stage` in (`queued`, `reading`, `extracting`, `checking`) with no live lease and `next_claim_at` passed | Work waiting |
| Oldest queued job age | `now() - min(queued_at)` of those jobs | How long an owner waits for the first result. An import that waits to be [extracted again](import-pipeline.md#re-extraction) counts from its upload. |
| Claim request rate, and the share of empty claims | `job.claimed` and `job.claim_empty` per minute | Polling load, and idle extractors |
| Claim latency | `duration_ms` on `job.claimed` and `job.claim_empty`, p50 and p95 | The cost of `claim_extraction_job` in the database |
| Database load of the queue | `pg_stat_statements` for the claim and lease statements: calls, mean time, rows; lock waits on `import_jobs` | Whether coordination competes with accounting |
| Lease expiration frequency | leases ended `expired` ÷ all ended leases, per day | Crashed or overloaded extractors, or a lease that is too short |
| Heartbeat rate | heartbeats per minute | Write load from running jobs |
| Extraction duration | claim to `complete` per attempt, and per chunk, from `job_leases` and `import_chunks.saved_at` | How long a document takes |
| Throughput | attempts completed per hour | Capacity actually used |

**Telling capacity from coordination.**
- **Extraction capacity is short** when the queue depth and the oldest age grow while claims stay fast and rarely empty, and every extractor is always busy. Add extractor instances or a faster model. A broker wouldn't help.
- **Coordination is short** when claim latency or lock waits grow with the number of extractors or with the polling rate, when empty claims dominate the database's queue statements, or when the queue's statements take a visible share of the database's time. Tune first: polling backoff, the claim index, a longer lease with rarer heartbeats. Then consider PostgreSQL `LISTEN/NOTIFY` behind a long-poll claim. Only after measuring those, consider a broker, in a new ADR.
- **Expiring leases** with low throughput point at the extractors (memory, crashes, a lease shorter than a chunk), not at coordination.

The queries, as superuser:

```sql
-- depth and oldest age
SELECT count(*), now() - min(queued_at) FROM portled.import_jobs
 WHERE stage IN ('queued', 'reading', 'extracting', 'checking') AND next_claim_at <= now();
-- lease endings in the last day
SELECT end_reason, count(*) FROM portled.job_leases
 WHERE ended_at > now() - interval '1 day' GROUP BY end_reason;
```

## Observability

- **Logs.** Structured JSON goes to stdout, and Docker collects it. `src.logging.log_as_json` sets it up: `create_app` calls it when uvicorn starts the API, and `migrations/env.py` when Alembic runs. It also sets the `botocore` loggers to `WARNING`, even under a root logger set up before it: below that, botocore writes signatures into the message (`QUIET_LIBRARIES` in `logging.py`). Uvicorn's own lines, its startup and one access line per request with the path, keep uvicorn's plain format. The authorization code of `/docs` never appears in them: it travels in the URL's fragment ([security.md](security.md#browser-clients)).
- **Sign-in events.** `auth.token_rejected` and `auth.access_denied` with their `reason`, `auth.user_provisioned` with the new `owner_id`, and `oidc.signing_keys_fetched` and `oidc.signing_keys_unavailable` with a `reason`. None carries a token or a claim value ([Troubleshooting sign-in](#troubleshooting-sign-in)).
- **Job events** (from step 3.3): `job.claimed`, `job.claim_empty`, `job.lease_expired`, `job.chunk_saved`, `job.completed`, `job.failed`, `job.released` and `job.consent_refused`. None carries a lease token, a URL or document text ([Job queue metrics and scaling](#job-queue-metrics-and-scaling)).
- **Fields.** `ts`, `level`, `event`, `request_id`, `route`, `status`, `duration_ms`, `owner_id`, `import_id`, `stage`, `reason`, `exception`, and for job events `job_id`, `attempt_id`, `lease_id`, `client_id`, `holder`, `chunk_no` and `usage`.
  - Every line has `ts` (ISO 8601, UTC), `level` and `event`.
  - `request_id` comes from the request being served (`src.logging.REQUEST_ID`). The other fields are passed with `extra=`.
  - The formatter is `src.logging.JsonFormatter`. It writes no tracebacks, because exception messages can quote document text. A failure is logged with its `reason` code.
  - An exception that no handler catches is logged as `request.failed`, with `route`, `status` `500`, `reason` `internal_server_error` and the exception's class name in `exception`. The API answers it itself, so the server never logs a traceback for it.
- **What is never logged.** Secrets, tokens, lease tokens, presigned URLs, document text and model output ([security.md](security.md#logging-and-secrets)).
