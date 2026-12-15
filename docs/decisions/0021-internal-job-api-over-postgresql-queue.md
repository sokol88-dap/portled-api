# ADR-0021: A versioned internal job API over a PostgreSQL job queue

- **Status:** Accepted, 2026-12-15
- **Spec:** [§6 Failure recovery, revisions and privacy](../../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy), A10, A14 and A16, as revised in spec v1.4
- **Amends:** [ADR-0004](0004-rls-roles-and-definer-functions.md). Its fourth lookup, `claim_import_job` for the worker role, becomes two functions that the API role executes: `claim_extraction_job` and `job_lease_for_token`.

## Context

With extraction in its own service ([ADR-0019](0019-document-extraction-service.md)), something has to hand out jobs, keep track of who holds each one, keep progress across crashes and accept results. The constraints:
- The extractor has no database access, and it starts every exchange.
- Several extractor instances may run at once, possibly on other PCs.
- The extractor can be off for months. Jobs must neither expire nor use up their retries meanwhile, and the API must stay fully usable.
- A process, a PC or the network can fail at any moment. A lost response after a committed write must be safe to retry.
- No RabbitMQ, Kafka, Redis or other messaging infrastructure in the first release.

## Decision

**PostgreSQL is the queue, and only the API touches it.** `import_jobs` holds the jobs. `job_leases`, `import_attempts` and `import_chunks` hold who holds a job, each extraction run and its saved progress ([data-model.md](../data-model.md#imports)).

**A versioned internal HTTP API under `/internal/v1`.** The contract is [`docs/contracts/document-extraction-v1.yaml`](../contracts/document-extraction-v1.yaml), and this repository owns it.

| Endpoint | Purpose |
|---|---|
| `POST /jobs/claim` | Take the next job, with a new lease, a presigned URL and the checkpoint. `204` when no job is available. |
| `POST /jobs/{id}/heartbeat` | Renew the lease, report the phase, and learn whether external inference is still allowed. |
| `POST /jobs/{id}/download-url` | Get a new presigned URL while the lease is valid. |
| `GET /jobs/{id}/context` | The owner's catalog snapshot and hints, for the agent's catalog tool. |
| `PUT /jobs/{id}/chunks/{n}` | Save chunk `n` of the current attempt. This is the checkpoint. |
| `POST /jobs/{id}/complete` | End the attempt. The API merges the chunks into draft items and runs its checks and matching. |
| `POST /jobs/{id}/fail` | Report a failure by reason code. The API decides whether it is retried. |
| `POST /jobs/{id}/release` | Give the job back on a graceful stop, without counting a failure. |

Three of these go beyond the starting design. `download-url` is needed to renew a URL. `context` replaces the worker's in-process catalog snapshot. `release` lets a graceful stop end a lease without counting a failure. Checkpoint recovery needs no endpoint of its own: every claim returns the checkpoint.

**Leases with fencing tokens.**
- A claim creates a `job_leases` row and returns a random 256-bit token once. The API stores only its SHA-256.
- Every later request about the job sends the token in the `Lease-Token` header. The API finds the lease by the token's hash with `job_lease_for_token`, then works in the owner's context and locks the job row.
- A request is accepted only if its lease is the job's current one, not ended, and not expired. Otherwise it gets `409 lease_lost`, with `lease_status` `expired`, `superseded` or `released`. A worker that has lost its lease can no longer change the job.
- A lease lasts `PORTLED_JOBS__LEASE_SECONDS` (default 120). The extractor sends a heartbeat every third of that. Lease times come from the API's `Clock`, so tests move them without sleeping.
- Expiry is lazy. Nothing runs in the background. A claim treats an expired lease as abandoned, ends it, and may hand the job to anyone.

```mermaid
stateDiagram-v2
    [*] --> active: claim
    active --> active: heartbeat, chunk saved
    active --> ended_completed: complete
    active --> ended_failed: fail
    active --> ended_released: release
    active --> expired: no renewal before expires_at
    expired --> ended_expired: next claim of the job
    ended_completed --> [*]
    ended_failed --> [*]
    ended_released --> [*]
    ended_expired --> [*]
```

**Attempts and checkpoints.**
- An attempt is one extraction run of a job, with the versions that produced it: extractor, reader, chunking, schema, instructions and model.
- A claim resumes the job's open attempt if the claiming extractor's versions give the same `checkpoint_key`. Otherwise it supersedes the open attempt and starts a new one, so chunks from different versions never mix.
- Chunks are saved in order. Each saved chunk is durable progress, and the next claim returns its number and the last `carry_out`.
- Draft items and evidence are written only when the attempt completes, in one transaction, guarded by unique keys. A resumed attempt therefore never duplicates evidence.

**Idempotency without client keys.**

| Request | Same request again | A different request |
|---|---|---|
| `PUT chunks/{n}` | `200` with `Idempotent-Replayed: true`, nothing written | `409 chunk_conflict` |
| `complete`, `fail`, `release` | The stored response of the lease's end, with `Idempotent-Replayed: true`, even after the lease has ended | `409 lease_lost` |
| `heartbeat`, `download-url`, `context` | Safe by nature | — |
| `claim` | Not idempotent | A lost claim response leaves a lease nobody holds. It expires, and the job is claimed again. |

"Same request" means the same lease and the same SHA-256 of the canonical request body.

**Retries.** The API classifies every failure, from the extractor's reason code or its own observation:
- **Permanent:** the document can't be processed, for example `unsupported_format` or `password_protected`. The job fails with that reason.
- **Technical:** for example `model_unavailable` or `original_download_failed`. The job goes back to `queued` with an exponential backoff, from `PORTLED_JOBS__RETRY_BASE_SECONDS` (default 30) up to `PORTLED_JOBS__RETRY_MAX_SECONDS` (default 3600).
- **A lease that expired without progress** counts as one technical failure, found at the next claim.
- `technical_failures` counts consecutive technical failures. A saved chunk resets it. At `PORTLED_JOBS__MAX_TECHNICAL_FAILURES` (default 5) the job fails with `extraction_retries_exhausted`, and the detail names the last code.
- Financial uncertainty is never a failure. It goes to `review`.

**Offline operation.**
- Nothing in the API depends on the extractor running. Readiness checks only the database schema.
- Retries are counted only on events that an extractor causes: a failure report, or a claim that finds an abandoned lease. While no extractor runs, nothing is counted.
- No job has an expiry time. A presigned URL is made at claim time, never at upload time.
- When an extractor starts, its first claim finds the oldest claimable job. Jobs are claimed oldest first.

**The public stages stay** `queued → reading → extracting → checking → review → committed`, with `failed`. A claim moves a job to `reading`, heartbeats move it on, and a completion moves it through `checking` to `review` in one transaction. A job whose lease has expired, or was released, is shown as `queued` ([import-pipeline.md](../import-pipeline.md#stages)).

**Cloud processing consent** is checked at every claim, heartbeat, URL renewal and chunk, against the owner's current setting ([import-pipeline.md](../import-pipeline.md#cloud-processing-consent)).

**Definer functions** ([ADR-0004](0004-rls-roles-and-definer-functions.md)). `portled_job_dispatch` owns both. `portled_api` alone may execute them:
- `claim_extraction_job(job_types, holder, claimed_at, expires_at, token_sha256, max_technical_failures)` locks the next claimable job with `FOR UPDATE SKIP LOCKED`, ends an expired lease, counts and fails as above, and creates the lease. It returns the job ID, its owner ID and the lease ID.
- `job_lease_for_token(token_sha256)` returns the job, owner and lease of one token. It needs the exact hash, so it can't list jobs.

Everything else happens in `owner_transaction(owner_id)`, with the owner taken from the job row. The extractor never sends an owner ID.

**Versioning and compatibility.**
- The path carries the major version. `info.version` in the contract carries the full version, and every request and response carries `Portled-Contract-Version`.
- Within v1 a change is additive only: a new optional request field, a new response field, a new endpoint or a new reason code with a classification. The API ships it first.
- The API refuses a request whose minor version is newer than its own with `400 unsupported_contract_version`. It accepts every older minor version.
- The extractor ignores response fields it doesn't know. The API refuses request fields it doesn't know, as every request model here does.
- A breaking change is `/internal/v2`, with a new ADR. The API serves both majors until the extractor has moved.

**No message broker.** Polling with bounded backoff is enough for a handful of owners. The metrics that would justify a broker are defined in [operations.md](../operations.md#job-queue-metrics-and-scaling). They come before any decision to add one.

## Consequences

- The API needs no background process. Expired leases and backoffs are evaluated when a claim runs.
- Every guarantee is in one database: the claim, the lease, the checkpoint and the results commit or roll back together.
- An idle extractor in daemon mode polls once a minute at most, by default. That is the cost of having no push channel.
- A lost claim response delays its job by one lease period and counts one technical failure. A graceful stop costs nothing.
- Final validation and matching run inside the `complete` request. A slow ledger query slows that request, not the API's other work.
- A job keeps its original owner context through every call, and A14's pooled-connection test now covers the API's own claim path.
- `portled_job_dispatch` keeps its role from ADR-0004, with new functions and a new grantee.

## Alternatives considered

- **A message broker (RabbitMQ, Kafka, Redis).** The product owner ruled it out for the first release. It would add a component that must be backed up and kept in step with PostgreSQL.
- **PostgreSQL `LISTEN/NOTIFY` to wake idle extractors.** The extractor can't reach the database, and the API would need a long-poll or a push endpoint. It is the first thing to try if polling becomes a measured problem.
- **A long-poll claim.** It cuts the idle polls but holds API connections. Not worth it at this scale.
- **Leases checked by the extractor's clock.** Clocks on two PCs drift. The API's clock decides.
- **`Idempotency-Key` headers on internal requests.** A lease and a body digest already identify a request uniquely, so a client key adds nothing.
- **Failing a queued job after a timeout.** The extractor may be off for months by design.
