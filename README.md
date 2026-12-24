# portled-api

The Portfolio Ledger API. Each person signs in, records their accounts and operations or uploads bank statements, and asks what they held, where and why on any date.

**What works today.** Everything in this README except [extracting a statement](#6-start-the-extraction-service). On 2026-12-24 the extraction service, portled-doc-extractor, isn't published, so an uploaded statement waits in the queue. What was run and what is missing is in [docs/handoff.md](docs/handoff.md).

## How it fits together

- **Keycloak** signs people in, and keeps every credential, session and token. It runs as its own service, with its own database.
- **The API** validates each request's access token locally, with Keycloak's public keys, and maps its identity to a local user. That user's ID scopes every row the request reaches, and PostgreSQL's row policies enforce it.
- **PostgreSQL 18** holds the ledger and the document job queue in database `portled`, and Keycloak's data in database `keycloak`, each reached only by its own roles.
- **Object storage**, any S3-compatible store, keeps the original documents in a private bucket. Locally it is Garage.
- **portled-doc-extractor**, a separate service in its own repository, reads and extracts uploaded documents. It takes jobs from this API over an internal HTTP API, downloads each original through a short-lived URL, and returns structured results for the owner to review. It can stay off for months: the API keeps working and the jobs wait.

The design and its reasons are in [architecture.md](docs/architecture.md), [security.md](docs/security.md), [ADR-0017](docs/decisions/0017-keycloak-oidc-local-authorization.md), and [ADR-0019](docs/decisions/0019-document-extraction-service.md) to [ADR-0024](docs/decisions/0024-extractor-owned-source-checks.md).

## Quickstart

You need git, curl, Python 3 and Docker with Compose, on macOS or Linux. The ports 8000, 8080 and 3900 must be free on `127.0.0.1`. The commands are for bash or zsh. In zsh, the default on macOS, run `setopt interactive_comments` first, so that it accepts the comments in them.

Run every step in the same terminal, from the repository root: later steps use the functions and variables of earlier ones. All names and amounts are fictional.

### 1. Start the stack

```bash
git clone https://github.com/sokol88-dap/portled-api.git
cd portled-api
(umask 077; python3 -c 'import re, secrets
print(re.sub("(?m)=change-me$", lambda _: "=" + secrets.token_hex(32), open(".env.example").read()), end="")' > .env)
docker compose up --build -d --wait
docker compose ps -a
```

The third command copies `.env.example` to `.env`, readable only by you, with a random value for each secret. Keep the file: the database keeps the passwords it was created with. Git ignores it.

The first start builds the image and takes a few minutes. `docker compose ps -a` then shows:

| Service | Status |
|---|---|
| `api`, `db`, `keycloak`, `objectstore` | `Up … (healthy)` |
| `migrate`, `objectstore-init` | `Exited (0)`: they run once |

```bash
curl -sS http://127.0.0.1:8000/health/ready; echo
```

```json
{"status":"ready"}
```

- The API's documentation: <http://127.0.0.1:8000/docs>
- Keycloak's admin console: <http://localhost:8080/admin>. Sign in as `admin`, with `KEYCLOAK_ADMIN_PASSWORD` from `.env`.

### 2. Invite two people

People are created in Keycloak, and the role `portled-user` lets them use Portled. This invites Alice and Boris with Keycloak's own command-line tool. The admin console does the same ([operations.md](docs/operations.md#inviting-a-person)).

```bash
kcadm() { docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh "$@" < /dev/null; }
admin() {    # sign kcadm in, with the administrator's password that the container already has
  docker compose exec -T keycloak bash -c 'KC_CLI_PASSWORD="$KC_BOOTSTRAP_ADMIN_PASSWORD" \
    /opt/keycloak/bin/kcadm.sh config credentials --server http://localhost:8080 --realm master --user admin' < /dev/null
}
invite() {    # invite <user name> <first name>
  kcadm create users -r portled -s username="$1" -s firstName="$2" -s lastName=Example \
    -s email="$1@example.test" -s emailVerified=true -s enabled=true
  kcadm add-roles -r portled --uusername "$1" --rolename portled-user
  docker compose exec keycloak /opt/keycloak/bin/kcadm.sh set-password -r portled --username "$1" --temporary
}
admin
```

Then run these one at a time. Each asks for a temporary password of at least 12 characters, without showing what you type. The person replaces it at their first sign-in:

```bash
invite alice Alice
```

```bash
invite boris Boris
```

### 3. Sign in

**In the browser.** Open <http://127.0.0.1:8000/docs> and choose **Authorize**. Under **oidc (OAuth2, authorization_code with PKCE)**, choose **Authorize** again and sign in as `alice`. **Try it out** on `GET /api/v1/auth/me` returns her user. The first request of each person creates it.

**In the terminal**, which the next steps use. These functions keep each person's tokens in files that only you can read, so none appears in a command line:

```bash
TOKENS=$(mktemp -d)
OIDC=http://localhost:8080/realms/portled/protocol/openid-connect
API=http://127.0.0.1:8000/api/v1

# field <key>...: one value of the JSON on standard input.
field() { python3 -c 'import json, sys
value = json.load(sys.stdin)
for key in sys.argv[1:]: value = value[int(key) if key.isdigit() else key]
print(value, end="")' "$@"; }

# sign_in <name>: get that person's first tokens, through the browser.
sign_in() {
  curl -sS -d client_id=portled-cli "$OIDC/auth/device" > "$TOKENS/device.json"
  field device_code < "$TOKENS/device.json" > "$TOKENS/device-code"
  echo "Open this link, sign in as $1, then press Enter here:"
  field verification_uri_complete < "$TOKENS/device.json"; echo
  read -r _
  curl -sS -d client_id=portled-cli --data-urlencode device_code@"$TOKENS/device-code" \
    -d grant_type=urn:ietf:params:oauth:grant-type:device_code "$OIDC/token" > "$TOKENS/$1.json"
}

# call <name> <path> [curl options]: one API request as that person, with a fresh access token.
call() {
  field refresh_token < "$TOKENS/$1.json" > "$TOKENS/refresh-token"
  curl -sS -d client_id=portled-cli --data-urlencode refresh_token@"$TOKENS/refresh-token" \
    -d grant_type=refresh_token "$OIDC/token" > "$TOKENS/$1.json"
  { printf 'Authorization: Bearer '; field access_token < "$TOKENS/$1.json"; } > "$TOKENS/header"
  curl -sS -H @"$TOKENS/header" "$API$2" "${@:3}"
}

# send <method> <name> <path> <json>: the same, with a JSON body.
send() { call "$2" "$3" -X "$1" -H 'Content-Type: application/json' -d "$4"; }
```

Sign in as each person. Open Boris's link in a private window, because the browser stays signed in as Alice:

```bash
sign_in alice
```

```bash
sign_in boris
```

Keycloak asks for the temporary password and a new one, unless the person has already signed in at `/docs`, and then whether to give `portled-cli` access. Check both:

```bash
call alice /auth/me; echo
call boris /auth/me; echo
```

```json
{"id":"…","issuer":"http://localhost:8080/realms/portled","subject":"…"}
{"id":"…","issuer":"http://localhost:8080/realms/portled","subject":"…"}
```

The two `id`s differ. Each is an owner, and owns every row that person creates.

If a call ends in `KeyError: 'refresh_token'`, the person's session has ended, for example after 30 minutes without a request. Run `sign_in` again.

### 4. Enter operations by hand

Alice has 1,000 USD at Bank A. She exchanges it for 2,700 GEL, moves 2,000 GEL to a term deposit, and gets 20 GEL of interest. This is scenario A01 of the [specification](portfolio-ledger-spec-en.md#8-acceptance-criteria).

Her bank, her two accounts, and the deposit's terms, which promise 80 GEL of interest:

```bash
BANK=$(send POST alice /institutions '{"name":"Bank A","type":"bank","country":"GE"}' | field id)
CURRENT=$(send POST alice /accounts '{"kind":"bank","label":"Current","tracking_mode":"ledger",
  "institution_id":"'$BANK'","currencies":["USD","GEL"],"opened_on":"2026-09-30"}' | field id)
DEPOSIT=$(send POST alice /accounts '{"kind":"term_deposit","label":"Term deposit 41","tracking_mode":"ledger",
  "institution_id":"'$BANK'","currencies":["GEL"],"opened_on":"2026-10-02"}' | field id)
send PATCH alice "/accounts/$DEPOSIT" '{"terms":{"effective_on":"2026-10-02","maturity_on":"2027-10-02",
  "rate":"4.00","rate_unit":"percent_per_year","compounding":"none",
  "expected_payments":[{"due_on":"2027-10-02","amount":"80.00","currency":"GEL","kind":"interest"}]}}'; echo
USD=$(call alice '/assets?identifier=USD' | field 0 id)
GEL=$(call alice '/assets?identifier=GEL' | field 0 id)
```

Her opening balances, then the exchange, the transfer and the interest. Each command prints the record it made:

```bash
send POST alice /balance-snapshots '{"account_id":"'$CURRENT'","asset_id":"'$USD'","quantity":"1000",
  "observed_on":"2026-09-30","purpose":"opening","source":"Bank A statement for September"}'; echo
send POST alice /balance-snapshots '{"account_id":"'$CURRENT'","asset_id":"'$GEL'","quantity":"0",
  "observed_on":"2026-09-30","purpose":"opening","source":"Bank A statement for September"}'; echo
send POST alice /operations '{"type":"fx",
  "debit":{"account_id":"'$CURRENT'","asset_id":"'$USD'","amount":"1000","booked_on":"2026-10-01"},
  "credit":{"account_id":"'$CURRENT'","asset_id":"'$GEL'","amount":"2700","booked_on":"2026-10-01"}}'; echo
send POST alice /operations '{"type":"transfer","from_account_id":"'$CURRENT'","to_account_id":"'$DEPOSIT'",
  "asset_id":"'$GEL'","quantity":"2000","sent_on":"2026-10-02","received_on":"2026-10-02"}'; echo
send POST alice /operations '{"type":"interest","account_id":"'$DEPOSIT'","asset_id":"'$GEL'",
  "net_amount":"20","booked_on":"2026-10-31"}'; echo
```

Now ask what she held at the end of October:

```bash
# holdings <name> <date>: the quantity, account and asset of each position.
holdings() { call "$1" "/positions?as_of=$2" | python3 -c 'import json, sys
for p in json.load(sys.stdin)["positions"]:
    print(p["quantity"], "account", p["holder"]["account_id"], "asset", p["asset_id"])'; }
holdings alice 2026-10-31 | sed "s/$CURRENT/current/; s/$DEPOSIT/deposit/; s/$USD/USD/; s/$GEL/GEL/"
call alice '/portfolio/summary?as_of=2026-10-31&currency=GEL' | field known_total; echo
```

The positions can come in another order. The last line is her known total in GEL:

```text
700.000000000000000000 account current asset GEL
0.000000000000000000 account current asset USD
2020.000000000000000000 account deposit asset GEL
2720.00
```

Boris sees none of it:

```bash
holdings boris 2026-10-31
call boris "/accounts/$CURRENT"; echo
```

The first command prints nothing. The second gets the answer of an account that doesn't exist:

```json
{"error":{"reason":"not_found","message":"Not Found","fields":[]}}
```

### 5. Upload a statement

The extraction service isn't running, and an upload doesn't need it. Boris opens a deposit at his own Bank A, allows cloud processing, and uploads the deposit's synthetic statement. Without that setting, the API gives his documents only to an extractor whose model runs locally ([security.md](docs/security.md#llm-data-handling-and-prompt-injection)).

```bash
send PATCH boris /settings '{"allow_cloud_processing":true}'; echo
BANK=$(send POST boris /institutions '{"name":"Bank A","type":"bank","country":"GE"}' | field id)
DEPOSIT=$(send POST boris /accounts '{"kind":"term_deposit","label":"Term deposit 57","tracking_mode":"ledger",
  "institution_id":"'$BANK'","currencies":["GEL"],"opened_on":"2026-10-01"}' | field id)
STATEMENT=tests/fixtures/statements/bank_a_deposit_gel.xlsx
IMPORT=$(call boris /imports -F file=@$STATEMENT | field import_id)
call boris "/imports/$IMPORT" | field stage; echo
call boris "/imports/$IMPORT/file" | cmp - $STATEMENT && echo "same bytes"
```

The last two commands print:

```text
queued
same bytes
```

The import stays `queued` until an extractor takes it, however long that is.

### 6. Start the extraction service

**Not possible yet.** On 2026-12-24 portled-doc-extractor has no published repository, image or README. Its README is the reference for its settings and commands, so they aren't repeated here. This stack gives it:

| It needs | Value on the same PC |
|---|---|
| A Docker network to join | `portled-link`, which this stack creates |
| The API | `http://portled-api:8000` |
| Keycloak's token endpoint | `http://portled-keycloak:8080/realms/portled/protocol/openid-connect/token` |
| Its client ID | `portled-doc-extractor` |
| Its client secret | Generated by Keycloak when it imported the realm |

Copy the secret from Keycloak's admin console, realm `portled`, **Clients → portled-doc-extractor → Credentials**, or write it to a file that only you can read:

```bash
admin
CLIENT=$(kcadm get clients -r portled -q clientId=portled-doc-extractor --fields id | field 0 id)
kcadm get "clients/$CLIENT/client-secret" -r portled | field value > "$TOKENS/extractor-secret"
```

The secret goes in the extractor's own `.env`, never in this repository. Run once in drain mode, the extractor takes every queued job and exits. [operations.md](docs/operations.md#the-extraction-service) covers stopping it, upgrading it and running it on another PC.

### 7. Review and commit the statement

This step needs an extractor to have brought the import to `review`:

```bash
call boris "/imports/$IMPORT" | field stage; echo
call boris "/imports/$IMPORT/items" | python3 -c 'import json, sys
for item in json.load(sys.stdin)["items"]:
    fields, issues = item["fields"], [issue["code"] for issue in item["issues"]]
    print(fields["type"] or fields["balance_role"], fields["booked_on"], fields["amount"], fields["currency"], *issues)'
```

```text
review
opening 2026-10-01 0.00 GEL account_unmapped
cash_in 2026-10-02 2000.00 GEL account_unmapped
interest 2026-10-31 20.00 GEL account_unmapped
closing 2026-10-31 2020.00 GEL account_unmapped
```

Nothing is in the ledger yet. Each item waits because the statement's account isn't mapped to one of Boris's. Mapping it on one item maps it on all of them. Then he commits the revision he reviewed:

```bash
ITEM=$(call boris "/imports/$IMPORT/items" | field items 0 id)
REVISION=$(send PATCH boris "/imports/$IMPORT/items/$ITEM" '{"account_id":"'$DEPOSIT'"}' | field revision)
COMMIT=$(send POST boris "/imports/$IMPORT/commit" '{"expected_revision":'$REVISION'}')
echo "$COMMIT"
holdings boris 2026-10-31 | sed "s/$DEPOSIT/deposit/"
```

```text
{"created":4,"linked":0,"skipped":0,"operation_ids":["…","…"],"snapshot_ids":["…","…"],"terms_ids":[]}
2020.000000000000000000 account deposit asset …
```

### 8. Open the evidence of an operation

Each committed operation leads back to the words of the statement that support it, and to the file:

```bash
evidence() { call "$1" "/operations/$2" | python3 -c 'import json, sys
operation = json.load(sys.stdin)
for piece in operation["evidence"]:
    print(operation["type"], "|", piece["sheet"], piece["cell_range"], "|", piece["excerpt"], "|", piece["file_url"])'; }
evidence boris "$(echo "$COMMIT" | field operation_ids 0)"
evidence boris "$(echo "$COMMIT" | field operation_ids 1)"
```

```text
cash_in | Deposit GEL A6:D6 | 02.10.2026 | Cash paid in | 2,000.00 | GEL | /api/v1/imports/…/file
cash_in | Deposit GEL A2:B2 | Account | Term deposit 57 | /api/v1/imports/…/file
interest | Deposit GEL A7:D7 | 31.10.2026 | Interest | 20.00 | GEL | /api/v1/imports/…/file
interest | Deposit GEL A2:B2 | Account | Term deposit 57 | /api/v1/imports/…/file
```

`file_url` is the path of the original at the API, the file of [step 5](#5-upload-a-statement).

### Stop, start and clean up

```bash
rm -f "$TOKENS"/{alice.json,boris.json,device.json,device-code,refresh-token,header,extractor-secret}
rmdir "$TOKENS"
docker compose stop
```

The first two commands delete the tokens and secrets of this session. `docker compose stop` keeps everything, and `docker compose up -d --wait` starts it again.

`docker compose down` removes the containers too, and keeps the data, which is on the volumes `portled_pgdata` and `portled_objectstore`. `docker compose down -v` deletes the data too.

For anything but a trial on one PC, read [Keycloak in production](docs/operations.md#keycloak-in-production) and [Backups and restore](docs/operations.md#backups-and-restore) first.

## Upgrading an existing database

1. Read [Upgrading an existing database](docs/operations.md#upgrading-an-existing-database) for the versions between yours and the new one: some need a step of their own. From a version without Keycloak, follow [Upgrading to Keycloak](docs/operations.md#upgrading-to-keycloak) instead of this list.
2. Back up both databases first. The dumps hold everyone's data, so they go outside the checkout:

   ```bash
   docker compose exec db pg_dump -U postgres -Fc portled > ../portled-$(date +%F).dump &&
   docker compose exec db pg_dump -U postgres -Fc keycloak > ../keycloak-$(date +%F).dump
   ```

   Then back up the originals ([Backups and restore](docs/operations.md#backups-and-restore)). In the other order, a statement uploaded in between is in the database backup without its original.

3. Update the checkout with `git pull`. Add to `.env` each variable that `.env.example` gained, and keep your passwords.
4. Build the new image, stop the old API, migrate, and start everything:

   ```bash
   docker compose build &&
   docker compose stop api &&
   docker compose run --rm migrate &&
   docker compose up -d --wait --remove-orphans
   ```

**Past the bundled worker.** Older versions ran a `worker` container, which `--remove-orphans` removes. Then turn its database role off, once:

```bash
docker compose restart db &&
docker compose exec db /docker-entrypoint-initdb.d/10-bootstrap-roles.sh
```

The API and Keycloak lose their connections to the database in this restart, so the first few requests after it can fail.

The realm of such a version has no client for the extractor, and Keycloak never changes a realm it has imported: add it as [The extractor's client](docs/operations.md#the-extractors-client) says. [Upgrading past the bundled worker](docs/operations.md#upgrading-past-the-bundled-worker) covers the rest, such as the old volume.

**Before the web interface's client.** For the same reason, a realm imported before step 5.2 has no client for the web interface, portled-ui. Add it before you run portled-ui, as [Upgrading to the web interface's client](docs/operations.md#upgrading-to-the-web-interfaces-client) says.

## Choosing the model

This API calls no model and holds no provider key. The model, its effort and its key are settings of portled-doc-extractor, by default `anthropic:claude-opus-5-5` at effort `high`. [Model selection](docs/operations.md#model-selection) says how to compare models.

## Checks and tests

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.10, the version this project pins. uv installs Python 3.14 if you don't have it.

```bash
uv sync --locked --group dev
uv run --locked pytest tests/unit    # needs no Docker
uv run --locked pytest -n auto       # all but the smoke tests; starts PostgreSQL and Garage in Docker
```

No test calls a real model or runs the real extractor: a [controlled extractor](docs/testing.md#controlled-extractor) sends recorded results. The full list of checks is in [AGENTS.md](AGENTS.md#checks). The smoke tests run against a throwaway stack ([testing.md](docs/testing.md#end-to-end-tests-with-keycloak)).

## Documentation

- [Specification](portfolio-ledger-spec-en.md): the requirements (v1.5)
- [docs/](docs/README.md): architecture, data model, security, accounting, API, import pipeline, operations, testing and ADRs
- [Handoff](docs/handoff.md): what was run and verified, and what is still missing
- [Internal contract](docs/contracts/document-extraction-v1.yaml) with portled-doc-extractor, and the [requirements handed over to it](docs/extractor-requirements.md)
- [Development plan](docs/development-plan.md): the step-by-step build plan, with a "Done when" check for each step and the A01–A16 acceptance matrix
- [Engineering practices](docs/engineering-practices.md): how code is written and reviewed (Clean Code, SOLID, KISS, DRY, PEP 8, Ruff, mypy and Pyright)
- [Build prompts](docs/build-prompts.md): the prompts for running the plan one step at a time
- [AGENTS.md](AGENTS.md): the standing rules for AI coding agents (Claude Code, Codex and Cursor), with the agent skills in `.agents/skills/`
