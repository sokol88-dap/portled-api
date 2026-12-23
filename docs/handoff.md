# Handoff

What was run, what it showed and what is missing, as the [checklist](development-plan.md#handoff-checklist) in the plan asks. Everything here was run on 2026-12-24, against commit `9cb6d1b73612b378330a069c81498afa9e8f0507`, unless it says otherwise.

**The first release isn't finished.** On 2026-12-24 portled-doc-extractor has no published repository, image, README or evaluation report. So no real extractor has processed a statement for this API, no real model was called, and [step 4.4](development-plan.md#44-readme-quickstart-and-handoff) isn't done. Everything that needs no extractor was run and works.

| Checklist item | State |
|---|---|
| [Startup commands](#startup-commands) | Done for this repository. The extractor's start is missing. |
| [Checks actually run](#checks-actually-run) | Done |
| [Verified commit](#verified-commit) | Done |
| [The extractor tested with it](#the-extractor-tested-with-it) | Missing |
| [Supported formats](#supported-formats) | What this repository requires. The extractor's own statement is missing. |
| [Model usage](#model-usage) | Done for this repository: no real model was called. The extractor's part is missing. |
| [Extraction evaluation](#extraction-evaluation) | Missing |
| [Offline operation](#offline-operation) | Done with the controlled extractor. A run with the real one is missing. |
| [Definition-of-done walkthrough](#definition-of-done-walkthrough) | Done but for the extractor, which a stand-in replaced |
| [Outstanding limitations](#outstanding-limitations) and [open decisions](#open-decisions) | Done |

## What only the user can supply

1. **TODO:** the address of portled-doc-extractor's repository, with a README whose quickstart starts it. [What that README needs](#what-the-extractors-readme-needs) is below. This repository's README then links to it in its step 6.
2. **TODO:** the extractor's published image: its name, its release and the contract version it was built with. Step 4.2 pins its digest.
3. **TODO:** the report of the extractor's real-model evaluation, with everything [step 4.3](development-plan.md#43-full-acceptance-matrix-and-evaluation-evidence) lists.
4. **TODO:** the formats and known exclusions that the extractor's own handoff states.
5. **TODO:** a person's reading of the README, with a sign-in at `/docs` in a real browser. In the dry run a script filled in Keycloak's pages, and nobody clicked **Authorize**.
6. **TODO:** open decisions 13 and 18, before the first deployment on two PCs ([open decisions](#open-decisions)).

With 1 and 2, finish step 4.2 and repeat the walkthrough with both repositories. With 3, finish step 4.3.

## Startup commands

The [README's quickstart](../README.md#quickstart), from a fresh clone. IDs are shortened to `…`.

```text
$ docker compose up --build -d --wait
$ docker compose ps -a --format 'table {{.Service}}\t{{.Status}}'
SERVICE            STATUS
api                Up 18 seconds (healthy)
db                 Up 22 seconds (healthy)
keycloak           Up 20 seconds (healthy)
migrate            Exited (0) 18 seconds ago
objectstore        Up 23 seconds (healthy)
objectstore-init   Exited (0) 20 seconds ago
$ curl -sS http://127.0.0.1:8000/health/ready; echo
{"status":"ready"}
```

Inviting two people in Keycloak, and their first sign-in:

```text
$ admin
Logging into http://localhost:8080 as user admin of realm master
$ invite alice Alice
Enter password:
$ invite boris Boris
Enter password:
$ sign_in alice
$ sign_in boris
$ call alice /auth/me; echo
{"id":"…","issuer":"http://localhost:8080/realms/portled","subject":"…"}
$ call boris /auth/me; echo
{"id":"…","issuer":"http://localhost:8080/realms/portled","subject":"…"}
```

At each `sign_in`, Keycloak showed "Sign in to your account", "Update password", "Grant Access to Portfolio Ledger command-line clients" and "Device Login Successful". The two `id`s differ.

**The extractor's start** wasn't run: there is nothing to start.

## Checks actually run

The checks of the [spec's table](../portfolio-ledger-spec-en.md#environment-and-checks). "CI" is [run 51389641038](https://github.com/sokol88-dap/portled-api/actions/runs/51389641038), on `main` at the commit above, which succeeded: jobs [`checks`](https://github.com/sokol88-dap/portled-api/actions/runs/51389641038/job/158780560673) and [`image`](https://github.com/sokol88-dap/portled-api/actions/runs/51389641038/job/158786542115). "Local" is the same commit, before step 4.4 changed any file.

| Check | Command | Local | CI |
|---|---|---|---|
| Dependencies | `uv lock --check`, `uv sync --locked --group dev` | Passed | Passed |
| Lint and format | `uv run --locked ruff check .` | `All checks passed!` | The same |
| | `uv run --locked ruff format --check .` | `312 files already formatted` | The same |
| Types | `uv run --locked mypy src` | `Success: no issues found in 138 source files` | The same |
| | `uv run --locked mypy tests` | `Success: no issues found in 173 source files` | The same |
| | `uv run --locked pyright` | `0 errors, 0 warnings, 0 informations` | The same |
| Behaviour | `uv run --locked pytest -n auto`, in CI with `--cov` | `3480 passed` | `3480 passed`, coverage 99.4% |
| Build files | `actionlint`, `hadolint deploy/docker/Dockerfile` | Both clean | Both passed |
| Vulnerabilities, dependencies | `pip-audit` ([command](operations.md#vulnerability-scanning)) | Not run | `No known vulnerabilities found` |
| Vulnerabilities, images | Trivy ([command](operations.md#vulnerability-scanning)) | Not run | Passed: no critical vulnerability with a fix in the images that are a gate |
| Smoke tests | `uv run --locked pytest -m smoke tests/smoke` | `24 passed`, against the dry run's stack | `24 passed`, against the image CI built |

A01–A16 are covered as the [table of evidence](testing.md#acceptance-evidence) says. Three of its rows wait for the extractor's image.

## Verified commit

- **Commit:** `9cb6d1b73612b378330a069c81498afa9e8f0507`, step 4.3. Step 4.4 changes only documentation after it.
- **CI run:** <https://github.com/sokol88-dap/portled-api/actions/runs/51389641038>, succeeded.
- **The image CI built and tested:** `sha256:3516ef235e07e0ca00e8447caf04107a41084732ef0a39b899c8c0e0a99efce3`, the manifest list that the build log of job `image` names. CI doesn't record its size.
- **The image built from a fresh clone of the same commit**, for linux/arm64, with `docker build --file deploy/docker/Dockerfile`:
  - ID `sha256:50818b7d716184c7b6f261f5b2e30765f7a923df2828639ba1146ef0abe4f96c`
  - 366,210,932 bytes, as `docker image inspect --format '{{.Size}}'` prints it, within the [budget of 400 MB](operations.md#docker-image)

The two IDs differ because each build is for its own platform. The README is part of the package's metadata, so the dry run's own images, built with the new README, have other IDs too.

## The extractor tested with it

**None.** No image of portled-doc-extractor exists, so there is no digest, release or contract version of its to record.

- **TODO:** the image's digest, its release and the contract version it was built with.
- This API serves contract version 1.1 ([`document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml), `info.version` 1.1.0).

## Supported formats

The [requirements](extractor-requirements.md#readers-and-fragments) hand these over to the extractor. This API stores any file, and doesn't read it.

| Format | What was tested here |
|---|---|
| CSV, XLS (BIFF), XLSX, PDF with a text layer, scanned PDF | A synthetic statement of each, through its recorded result: `tests/acceptance/test_a07_unfamiliar_layouts.py`. The reading itself wasn't tested. |

Known exclusions, each with a [failure reason](import-pipeline.md#stages) that tells the owner what to do: a file of any other format, HTML or SpreadsheetML named `.xls`, a password-protected or damaged file, an empty document, a scan without readable text, and a document that is too long.

**TODO:** the formats and exclusions as the extractor's handoff states them.

## Model usage

- **Controlled responses:** every check of this repository, in CI and in the dry run. The [controlled extractor](testing.md#controlled-extractor) sends recorded or test-built results.
- **A real model:** none was called. So nothing was observed about how well a model extracts.
- **TODO:** the model, its version and the observations of the extractor's evaluation.

## Extraction evaluation

**Not supplied.** There is no figure for the dataset, missed and spurious items, accuracy, evidence, manual edits, duration or cost.

**TODO:** the extractor's report, committed as `docs/reports/extraction-eval-<date>.md` ([template](testing.md#extraction-quality-evaluation)).

## Offline operation

**A16** passes in the CI run above, with the controlled extractor: `tests/acceptance/test_a16_extractor_offline.py`. It covers 180 days without an extractor on the test clock, then two extractors, a stop, a takeover, and repeated requests.

**By hand**, on the dry run's stack. With no extractor, the upload waited and its original downloaded unchanged:

```text
queued
same bytes
```

Then the **stand-in**, which is not portled-doc-extractor, drained the queue once. It is this repository's controlled extractor (`tests/support/controlled_extractor.py`), started by a short script from a container on `portled-link`. It signed in with the secret of the client `portled-doc-extractor`, declared an external model, downloaded the original and sent the recorded result of the same statement. It read no document and called no model. The script isn't in this repository.

```text
token: 200
claim: 200 contract 1.1
complete: 200 {'job_id': '…', 'attempt_id': '…', 'stage': 'review', 'item_count': 4}
claim: 204
```

**TODO:** the same with the real extractor in drain mode, once its image exists. Step 4.2 automates it.

## Definition-of-done walkthrough

| Part of the [definition of done](../portfolio-ledger-spec-en.md#8-acceptance-criteria) | Result |
|---|---|
| Start the service from the README | Done |
| Invite two people in Keycloak | Done |
| Reproduce A01 | Done: 0 USD, 700 GEL and 2,020 GEL, known total `2720.00` |
| Commit a reviewed statement | Done, but the stand-in brought it to `review`, not the extractor |
| Open its supporting fragment from the operation | Done, on the same import |
| From fresh clones of both repositories | **Not done.** There is only this one. |

Alice's holdings after A01, and what Boris got for her account:

```text
700.000000000000000000 account current asset GEL
0.000000000000000000 account current asset USD
2020.000000000000000000 account deposit asset GEL
2720.00
{"error":{"reason":"not_found","message":"Not Found","fields":[]}}
```

Boris's statement, `tests/fixtures/statements/bank_a_deposit_gel.xlsx`: its items in review, the commit, his position, and the evidence of the two operations:

```text
review
opening 2026-10-01 0.00 GEL account_unmapped
cash_in 2026-10-02 2000.00 GEL account_unmapped
interest 2026-10-31 20.00 GEL account_unmapped
closing 2026-10-31 2020.00 GEL account_unmapped
{"created":4,"linked":0,"skipped":0,"operation_ids":["…","…"],"snapshot_ids":["…","…"],"terms_ids":[]}
2020.000000000000000000 account deposit asset …
cash_in | Deposit GEL A6:D6 | 02.10.2026 | Cash paid in | 2,000.00 | GEL | /api/v1/imports/…/file
cash_in | Deposit GEL A2:B2 | Account | Term deposit 57 | /api/v1/imports/…/file
interest | Deposit GEL A7:D7 | 31.10.2026 | Interest | 20.00 | GEL | /api/v1/imports/…/file
interest | Deposit GEL A2:B2 | Account | Term deposit 57 | /api/v1/imports/…/file
```

After `docker compose down`, without `-v`, and `docker compose up -d --wait`, both people's positions and the original were the same.

### How the dry run differed from the README

The README was followed twice, each time in a fresh clone of the commit above with the new README copied in: once in zsh while it was being written, and once in bash 3.2 with its final commands.

- **Project name.** Every Compose command ran with `COMPOSE_PROJECT_NAME=portled-s44`, or `portled-s44b` in the second run. `compose.yaml` names its project `portled`, so a clone started as documented uses the volumes of any stack already there. `docker compose config` was checked before the first `up`: the volumes were `portled-s44_pgdata` and `portled-s44_objectstore`.
- **Image tag.** An override file outside the clone gave the image a tag of its own, so `portfolio-ledger:local` stayed as it was.
- **Typing and browser.** A script typed the README's code blocks into an interactive shell. Another one filled in Keycloak's pages behind the `sign_in` links. The sign-in at `/docs` wasn't clicked through. The smoke tests sign in with the same client and flow.
- **Step 6.** The stand-in took the extractor's place.

### What had to be improvised, and the fix

| Found | Fixed in |
|---|---|
| `docker compose exec` and `run` read the lines pasted after them, which then never ran | README: `kcadm` and `admin` read no input, and the upgrade's commands are joined with `&&` |
| zsh refuses pasted comments by default, and asks before `rm "$TOKENS"/*` | README: `setopt interactive_comments`, and the files by name |
| `kcadm.sh set-password` asks for the password once, not twice | README, [operations.md](operations.md#inviting-a-person) |
| After `docker compose restart db`, Keycloak refused the first three requests | README, [operations.md](operations.md#upgrading-past-the-bundled-worker) |
| The database dumps landed in the checkout, where git doesn't ignore them | README: they go outside it |

In the second run nothing in this repository's part had to be improvised. Step 6 can't be followed at all until the extractor exists.

### Upgrade

The README's upgrade was run in a third project, `portled-s44up`, from step 2.11 (`329b435`), the last version with the bundled worker, with two users in it. `git checkout` of the new commit replaced `git pull`.

- `migrate` applied revisions 0016 to 0025. All services became healthy, and `--remove-orphans` removed the `worker` container.
- Both users kept their IDs. After the bootstrap, `portled_worker` can't sign in.
- Not run: removing the old `originals` volume, restoring a backup, and adding the extractor's client to the old realm.

### What the extractor's README needs

For the walkthrough to work from the two READMEs alone, the extractor's has to say:

- how to get its image or build it, and that this stack must be started first, because it creates the network `portled-link`
- how to fill in its `.env`: the four values and the client secret from this README's step 6
- how to run it with its controlled model, without a provider's key, on this repository's `tests/fixtures/statements/`
- how to choose the model and its effort, where the provider's key goes, and that an external model needs the owner's `allow_cloud_processing`
- the commands for drain and daemon mode, the output to expect, the exit status, and how to stop it
- how to see why a job failed, or wasn't claimed
- the contract version it was built with, and the formats it reads and refuses

## Outstanding limitations

- **No extraction.** Without the extractor, an uploaded statement stays `queued`. Accounts, operations, balances and reports work.
- **Unmeasured quality.** Nothing shows how well a model reads real statements.
- **Steps 4.2, 4.3 and 4.4 aren't done.** Each lists in the [plan](development-plan.md#stage-4--build-and-acceptance) what it waits for.
- **Hand-written recordings.** The recorded extraction results were written by hand from the synthetic statements. The extractor's real output replaces them.
- **One PC only.** The stack was run on one PC, over plain HTTP on loopback. [Keycloak in production](operations.md#keycloak-in-production) lists what a deployment changes. None of it was tried.
- **An older realm** gets no client for the extractor when it is upgraded: an administrator adds it by hand ([The extractor's client](operations.md#the-extractors-client)).
- **Not in the first release:** [saved column mappings](development-plan.md#312-saved-column-mappings-deferred), and what the [spec](../portfolio-ledger-spec-en.md#first-release-coverage) leaves to later stages.

## Open decisions

The numbers are those of the [plan's table](development-plan.md#open-decisions-and-additions-to-the-spec).

| Status | Decisions |
|---|---|
| Built with the plan's default | 1, 2, 3, 4, 7, 8, 10, 11, 12, 14, 15, 16 |
| Withdrawn | 5 |
| Wait for the extractor | 6, 9, 17, 19 |
| Open: the user decides before the first deployment on two PCs | 13, how the PCs are connected; 18, how the extractor authenticates |
