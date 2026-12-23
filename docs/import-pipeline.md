# Document import pipeline

This document describes how an uploaded statement becomes reviewed ledger facts, from portled-api's side. It implements [spec §6](../portfolio-ledger-spec-en.md#6-document-import-with-pydanticai). The HTTP endpoints are listed in [api.md](api.md#documents-and-review), and the internal ones in [the contract](contracts/document-extraction-v1.yaml).

Reading and extraction happen in a separate service, **portled-doc-extractor** ([ADR-0019](decisions/0019-document-extraction-service.md)). What that service must do (readers, chunking, the agent, the model and its own checks) is in [extractor-requirements.md](extractor-requirements.md).

## Overview

```mermaid
sequenceDiagram
    participant O as Owner
    participant A as portled-api
    participant PG as PostgreSQL
    participant S as Object store
    participant X as portled-doc-extractor
    participant M as Model provider
    O->>A: POST /imports (file)
    A->>PG: stored_files pending
    A->>S: PutObject
    A->>PG: stored, import_jobs queued
    A-->>O: 202 import_id
    Note over X: may be off for months, jobs wait
    X->>A: POST /internal/v1/jobs/claim
    A->>PG: claim_extraction_job (lease), attempt, consent
    A-->>X: job, Lease-Token, presigned URL, checkpoint
    X->>S: GET presigned URL
    X->>X: check SHA-256, read, chunk
    loop each chunk
        X->>M: fragments (only with consent)
        X->>A: PUT chunks/{n} (fragments, items, carry_out)
        A->>PG: import_chunks, document_fragments
        X->>A: heartbeat (every 40 s)
    end
    X->>A: POST complete
    A->>PG: one tx: draft items, evidence, checks, matching, stage review
    A-->>X: 200 stage review
    O->>A: GET items, PATCH decisions
    O->>A: POST commit
    A->>PG: one tx: locks, matching, posting_handler, evidence links, committed
```

| Part | Who | Where described |
|---|---|---|
| Intake, private storage, downloads | API | [Intake and object storage](#intake-and-object-storage) |
| Job queue, leases, retries, recovery | API | [Jobs, leases and retries](#jobs-leases-and-retries) |
| Download, format detection, reading, OCR, chunking, extraction, validation against the source | Extractor | [extractor-requirements.md](extractor-requirements.md) |
| Checkpoints, results, draft items and evidence | API | [Extraction results and checkpoints](#extraction-results-and-checkpoints) |
| Final validation and reconciliation | API | [Validation checks](#validation-checks) |
| Matching, review, commit, re-extraction | API | [Ledger matching](#ledger-matching) and the sections after it |

**The extractor never writes to the ledger.** Every posting goes through `ledger/posting_handler.py`, at commit, in the API.

## Stages

```mermaid
stateDiagram-v2
    [*] --> queued: POST /imports
    queued --> reading: claim
    reading --> extracting: heartbeat phase or first chunk
    extracting --> checking: heartbeat phase or complete
    checking --> review: complete (final checks, matching)
    reading --> queued: release, technical failure, lease expired
    extracting --> queued: release, technical failure, lease expired
    checking --> queued: release, technical failure, lease expired
    review --> committed: POST commit
    review --> queued: POST reextract
    queued --> failed: no consent at claim, retries exhausted
    reading --> failed: permanent failure, original unavailable
    extracting --> failed: permanent failure, consent withdrawn
    checking --> failed: permanent failure
    committed --> [*]
    failed --> [*]
```

- **The stored stage** is the furthest phase the current lease reached. A claim sets `reading`, heartbeats and chunks move it forward, and a completion moves it through `checking` to `review` in one transaction.
- **The public stage** of a job whose lease has expired, or was released, is `queued`, whatever its stored stage: no one is working on it. A job whose current attempt has completed is the exception: it waits for the API, not for an extractor, and shows its stage. `imports/core/stages.py::public_stage(stage, lease_expires_at, now, extracted=...)` computes it, and `GET /imports/{id}` shows it with `progress.chunks_saved`. A release and a technical failure write `queued` back. An expired lease is noticed at the next claim, which moves the job straight to `reading` or `failed`.
- **Financial ambiguity is never a failure.** Unclear currencies, discrepancies and possible duplicates all go to `review`.
- `failed` always carries a `failure_reason` code and a `failure_detail` that tells the owner what to do.

| `failure_reason` | Meaning and what the owner can do |
|---|---|
| `unsupported_format` | The file type is not supported. Upload CSV, XLS, XLSX or PDF. |
| `xls_is_html` | The file is named `.xls` but contains HTML or SpreadsheetML. Save it as XLSX or CSV and upload again. |
| `password_protected` | The file is encrypted. Remove the password and upload again. |
| `corrupt_file` | The file could not be parsed. Download it from the bank again. |
| `empty_document` | No pages, sheets or rows were found. |
| `no_text_after_ocr` | OCR found no text. Check the scan quality. |
| `document_too_large` | The document has more pages or rows than one extraction takes. Split it and upload the parts. |
| `model_refused` | The provider declined the request, even after the configured fallback. |
| `cloud_processing_disabled` | The owner has not enabled cloud processing, or withdrew it during extraction. Enable it in settings and upload the file again. |
| `original_unavailable` | The stored original is missing or damaged. Upload the same file again, or ask the operator to restore it ([Storage recovery](#storage-recovery)). |
| `extraction_retries_exhausted` | Repeated technical errors, such as provider timeouts. The detail holds the last error code. Upload the file again later. |

An upload of the same bytes after a failure makes a new import of the same stored file ([Reuploads and duplicates](#reuploads-and-duplicates)).

## Intake and object storage

Originals live in one private bucket of an S3-compatible object store ([ADR-0020](decisions/0020-originals-in-s3-object-storage.md)). `imports/object_store.py` holds the narrow `OriginalStore` protocol and its S3 implementation, `S3OriginalStore`. Only that module imports the S3 library. boto3 blocks, so each call runs in a worker thread, one of the store's own 10, so a slow store never takes the threads other requests need ([operations.md](operations.md#object-storage)).

| Method | Does |
|---|---|
| `put(key, file, size, sha256)` | `PutObject`, with the SHA-256 in `x-amz-checksum-sha256`, so the store refuses bytes that differ |
| `open(key)` | `GetObject`: an `OpenedObject`, the bytes in chunks with the length the store states, or `None` if there is no such object |
| `head(key)` | `HeadObject` with checksum mode on: a `StoredObject`, the object's size and the SHA-256 the store keeps for it, or `None` if there is no such object. Only an object put with a SHA-256 has one. |
| `delete(key)` | `DeleteObject` |
| `keys(prefix)` | `ListObjectsV2` under a prefix, page by page: each key with its last-modified time |
| `presign_get(key, expires_in)` | A `PresignedUrl`: a presigned `GET` URL signed for `PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL`, or the endpoint when that is empty, and its `expires_at`, the signature's own date (`X-Amz-Date`) plus `expires_in`, as the store judges it. No network call. From step 3.3. |

Any error but a missing object is `ObjectStoreUnavailable`, which the API answers with `503 object_store_unavailable`. Only a lookup, `open` or `head`, takes a `404` to mean that the object is missing: to a put, a listing or a delete it means the store can't do it now. A missing bucket is unavailable too: a `HEAD` can answer it with the same bare `404` as a missing object, so `open` and `head` check the bucket before they answer `None`. A put reads the file from its start, so a second put of one spool sends the same bytes. Its log line `object_store.unavailable` names the operation and the store's error code, never a key. The client uses signature version 4 and path-style addressing, gives up connecting after 5 seconds, and makes two attempts at each call in all.

The key of each original is `owners/<owner_id>/originals/<file_id>`, built by `original_key(owner_id, file_id)`. A CHECK on `stored_files` refuses any other key.

**Intake sequence** in `POST /imports`:

1. Stream the upload to a temporary file, computing its SHA-256 and size on the way (`imports/uploads.py`). Starlette's own form parser would write the whole file before the route ran.
   - Over `PORTLED_MAX_UPLOAD_BYTES` (default 25 MB): `413 file_too_large`, while streaming, before the rest of the body is read. Everything else the body holds, boundaries, part headers, field names and values, and any file sent under another name, may take 64 KB in all, and gets the same `413` past that. Only the file is kept on disk.
   - The first part named `file` is the file, with a `filename` or without one, as RFC 7578 allows. Zero bytes: `422 empty_file`. No part `file`: `422 missing`. A field other than `account_id` and `language`, `owner_id` included, is refused as in every request body. A malformed or truncated body, or a multipart one without a boundary: `400 bad_request`.
   - An `account_id` that isn't the owner's gets `404` here, in the first transaction, before anything is stored.
   - A broken or interrupted upload ends here. The temporary file is unlinked as it is made, and closed, so deleted, in every case.
2. In one owner transaction, upsert `stored_files` on `(owner_id, sha256)`:
   - a new row gets a new `file_id`, its key and `storage_state = 'pending'`
   - an existing row gets `updated_at = clock_timestamp()`, so a running sweep leaves it alone
3. Unless the row is `stored` and the store holds its object with the right size and SHA-256 (`head`), put the object at the row's key. So the same bytes uploaded again put back an object lost while its row still says `stored`, and replace other bytes of the same size, as a bad restore can leave. The store is down: `503 object_store_unavailable`.
4. In a second owner transaction:
   - set the row to `stored`, checking that it still exists
   - insert `import_jobs` with stage `queued`, `job_type = 'document_extraction'`, and `queued_at` and `next_claim_at` from the API's `Clock`, which the claim compares them with
   - set `duplicate_of_id` to the owner's earliest other import of the same file, if there is one
   - store the idempotency response, if the request had an `Idempotency-Key`
5. Return `202`, with `Location` under the path prefix of `PORTLED_PUBLIC_URL`, if it has one.

Setting the row to `stored` locks it, so of two uploads of one file at once, the second finds the first one's import as the earlier one, and takes its `queued_at` after it. An upload that put nothing sets the row in step 4 only while it still is `stored`: a download or `storage verify` may have found the object gone meanwhile. One that put its bytes sets it only while the row is still there: a sweep with no grace period may have removed it. If either has happened, the upload starts once more from step 2.

An `Idempotency-Key` is claimed in the second transaction, after the row is set ([ADR-0013](decisions/0013-idempotency-in-write-transaction.md)). So a retry that replays the first `202` still stores a `missing` or `corrupt` file whose bytes it put again, and makes no job. The same key sent with another file gets `409 idempotency_key_reused` there, after that file was put: its `pending` row is the sweep's to remove.

A job row is inserted only together with a `stored` file, so the extractor never gets a lease on an original that isn't there. **The API never sends original bytes over the internal API.**

**Downloads.** `GET /imports/{id}/file` loads the import and its file under the owner's row policies, so a missing or foreign ID gets `404` before any storage call. It streams the object with the headers in [security.md](security.md#file-privacy). The content type follows `detected_format`, which the extractor reports at completion, and is `application/octet-stream` until then. A file in state `missing` or `corrupt` gets `409 original_unavailable`. A `404` from the store marks the file `missing` first, and an object whose length isn't the file's marks it `corrupt`, before a response could promise a length the stream can't keep.

The bytes are checked before any of them is sent. The API reads the whole object into a temporary file, unlinked as it is made, and checks its SHA-256 before the response starts. So a store that fails while it sends gets `503`, a different object marks the file `corrupt` and gets `409`, and a client never receives a byte of a wrong one. The response then streams the temporary file, which is deleted once it is read or the client goes away. An original is at most `PORTLED_MAX_UPLOAD_BYTES`, so the file is at most that size.

**Marking a file.** A download and `storage verify` mark a file `missing` or `corrupt`, and fail its open jobs, only if nothing changed the row since they read it (`updated_at` serves as its version). Failing a job also ends its lease as `failed`, at the database's time, and fails its open attempt, so no extractor goes on with it. An upload that stored it again meanwhile keeps it `stored` with its new import, and the next `verify` looks again.

### Reuploads and duplicates

- An exact reupload by the same owner reuses the stored file, matched on `(owner_id, sha256)`, and gets a job of its own. [Matching](#ledger-matching) offers each item the records already committed from that file.
- Two different owners who upload identical bytes get completely independent files, objects, jobs and drafts (A12).
- **Retrying an upload.** `POST /imports` accepts an optional `Idempotency-Key`, scoped as for commands ([api.md](api.md#idempotency)). The fingerprint is the file's SHA-256 with `account_id` and `language`. A retry with the same key returns the first `202`. Without a key, a retry makes a second import of the same file, marked with `duplicate_of_id`.

### Storage recovery

| Failure | What is left | Recovery |
|---|---|---|
| The upload fails or is interrupted before step 2 | Nothing | The temporary file is deleted. The client retries. |
| The object put fails | A `pending` row, maybe a partial object | `503 object_store_unavailable`. A retry of the same bytes reuses the row and puts the object again. Otherwise the sweep removes both. |
| The object is stored, then step 4 fails | A `pending` row with its object, no job | `500`. A retry marks the row `stored` and makes the job. Otherwise the sweep removes both. |
| Step 4's commit has an unknown outcome | A job, or none | A retry with the same `Idempotency-Key` replays the `202` or makes the job. |
| Two uploads of the same bytes by one owner, at once | One row, one key | The unique index serialises step 2. Both put the same bytes at the same key. Each gets its own job. |
| An object with no row | Garbage | The sweep deletes it after the grace period. |
| An object missing, or with the wrong size or SHA-256 | A `stored` row without good bytes | The extractor reports `original_not_found` or `original_checksum_mismatch`. The API checks with `head`, and with a hash of its own download for a mismatch. A missing object marks the file `missing`, a different one `corrupt`. Every open job of the file fails with `original_unavailable`, and downloads get `409 original_unavailable`. If the API's own check passes, the report counts as a technical failure. |
| A missing or corrupt original is restored | The row is still `missing` or `corrupt` | `portfolio-ledger storage verify` finds the good object and sets the row back to `stored`. An upload of the same bytes does the same. Failed imports stay failed: upload again to extract. |

**Maintenance commands** run as `portled_migrator`, which alone may list users ([ADR-0015](decisions/0015-user-administration-lookups.md)). They take the owners from `auth_list_users` and work through each owner's files in `owner_transaction(owner_id)` ([operations.md](operations.md#object-storage)):

- `portfolio-ledger storage sweep [--older-than 1h]`
  - deletes each `pending` row not touched within the grace period, then its object
  - deletes each object under `owners/<owner_id>/originals/` that has no row and is older than the grace period, for every `<owner_id>` the bucket holds, also one the database lacks, as after restoring a database older than the bucket. It reads the rows after it lists the objects: an upload writes its row before its object, so a row of any object listed is already there.
  - deletes a row only under the condition on `updated_at`, and the object only after the row, so an upload that touched the row in the meantime keeps both
- `portfolio-ledger storage verify [--deep]`
  - checks that each `stored` object exists with its size, and with `--deep` that its SHA-256 matches
  - marks a missing or different object, and sets a restored one back to `stored`
  - fails the open jobs of a file it marks

**Retention.** An original is kept as long as its import exists. The first release deletes no import, so it deletes no original that an import uses. Removing an owner's data is a separate, deliberate operation that the first release doesn't offer ([security.md](security.md#account-lifecycle)).

## Jobs, leases and retries

PostgreSQL is the queue, and only the API touches it ([ADR-0021](decisions/0021-internal-job-api-over-postgresql-queue.md)). The extractor reaches it only through `/internal/v1`, signed in as a service ([security.md](security.md#service-access)).

**Claiming.** `POST /internal/v1/jobs/claim` runs, in order:
1. `claim_extraction_job(...)`, the SECURITY DEFINER function, in its own transaction ([data-model.md](data-model.md#security-definer-functions)). It takes the oldest claimable job, by `next_claim_at` then `id`, with `FOR UPDATE SKIP LOCKED`:
   - its `job_type` is one the caller's roles allow
   - its stage is `queued`, `reading`, `extracting` or `checking`
   - it has no current lease, or its lease has expired
   - its `next_claim_at` has passed

   If the job's lease has expired, the function ends it as `expired`. If that lease saved no chunk, it adds one technical failure with the code `lease_expired`, and fails the job with `extraction_retries_exhausted` once the limit is reached, then takes the next job. Otherwise it creates the new lease, with the duration it grants, and moves the job to `reading`. It returns the job ID, the owner ID and the lease ID, with each expired lease it ended. A job it failed at the limit comes back without a lease. The API logs `job.lease_expired` and `job.failed` for them once the claim has committed.
2. Then, in `owner_transaction(owner_id)` with the owner from the job row. Everything below happens in that one transaction, the URL's signing included, and the response leaves only once it has committed:
   - **Still claimable?** It locks the job, and goes back to step 1 unless the job is still open, still under this lease, and its original still `stored`. Between the two transactions a download or `storage verify` may have found the original gone and failed the job ([Marking a file](#intake-and-object-storage)). If the lease has run out meanwhile, by the API's `Clock`, the claim writes nothing and answers `204`.
   - **Consent.** It reads `allow_cloud_processing` with a share lock, held until the transaction ends, so a withdrawal waits for the claim and is never acknowledged before a grant made on the old value. If the extractor declared `inference_location: external` and consent is off, the job fails with `cloud_processing_disabled`, the lease ends, and the API goes back to step 1, at most 10 times per request.
   - **Attempt.** It resumes the job's open attempt if the extractor's versions give the same `checkpoint_key`. Otherwise it marks the open attempt `superseded` and starts a new one.
   - **Response.** It reads the checkpoint, signs the URL with the job still locked, and returns the job. The URL lives for what is left of the lease when it is signed, less one second, and at most `PORTLED_OBJECT_STORE__PRESIGN_SECONDS`: the two transactions take some of the lease, and SigV4 dates a signature to the whole second. botocore dates the signature with its own reading of the time, which a pause can put later than the API's, so the claim checks the clock again once it has signed: if the URL could now outlive the lease, it signs once more for what is left. Its `expires_at` is the signature's date plus that life. If less than a second is left, or the second signature is late too, the transaction rolls back, the claim answers `204` and logs `job.lease_expired`, and the lease runs out unused, as after a lost response.
3. No claimable job: `204`.

Several extractor instances can claim at once. `SKIP LOCKED` gives each job to one of them.

**Details of the queue.**
- Ending a lease clears the job's `current_lease_id`. After 10 jobs failed for consent or found failed, the claim answers `204`.
- The function takes over an expired lease after it has locked the job: it ends the lease only if the lease has still expired, because a heartbeat may have renewed it since the search's snapshot. At the limit it also fails the job's open attempt.
- A saved chunk sets its lease's `progressed`, so the expiry of that lease costs no technical failure.
- A release puts the job back in its place in the queue: its `next_claim_at` stays as it was.
- A heartbeat's `chunks_total` is accepted and not stored: nothing shows it yet.

**The lease.**
- A claim returns a random 256-bit token once, as 43 base64url characters. The API stores only the SHA-256 of those characters, in `job_leases.token_sha256`.
- Every later request sends it in `Lease-Token`. The API finds the lease with `job_lease_for_token`, then locks the job row in the owner's context, then reads the lease and its `Clock`. It accepts the request only if the lease is the job's current one, not ended, and `expires_at` is after now. Otherwise the answer is `409 lease_lost`, with `lease_status`:
  - `superseded` when the job has another lease now, however this one ended, and for a token that names no lease of the job in the path
  - otherwise the lease's end: `expired`, `released`, `failed` or `completed`
  - `expired` for a lease past its `expires_at` that no claim has ended yet
- A request whose body names another attempt than the lease's gets `409 attempt_mismatch`.
- A heartbeat, a saved chunk and a URL renewal each extend the lease from now by the duration its claim granted, `PORTLED_JOBS__LEASE_SECONDS` (default 120) at the time. The lease keeps it in `job_leases.duration_seconds`, so an API restarted with another setting doesn't cut short a lease whose heartbeats are scheduled from the old one. The extractor sends a heartbeat every third of it.
- `context` reads the owner's catalog in one `REPEATABLE READ` transaction, so no account names an institution the snapshot lacks, then checks the lease: the answer leaves only while the lease is live.
- Lease times come from the API's `Clock`. Tests move a `FixedClock` instead of sleeping.

**Lease expiry and recovery.**

```mermaid
sequenceDiagram
    participant X1 as Extractor 1
    participant A as portled-api
    participant PG as PostgreSQL
    participant X2 as Extractor 2
    X1->>A: claim
    A->>PG: lease L1 (expires t+120)
    A-->>X1: token T1, checkpoint next_chunk_no 1
    X1->>A: PUT chunks/1 (T1)
    A->>PG: chunk 1 saved, L1 progressed, expires t2+120
    Note over X1: process killed, PC off or network down
    Note over PG: L1 passes expires_at. Nothing runs.
    X2->>A: claim
    A->>PG: L1 ended expired (it saved a chunk, so no failure counted),<br/>lease L2, same attempt
    A-->>X2: token T2, checkpoint next_chunk_no 2, carry_in
    X1->>A: PUT chunks/2 (T1), back online
    A-->>X1: 409 lease_lost, lease_status superseded
    X1->>X1: drop the job, delete temporary files
    X2->>A: PUT chunks/2 (T2) ... complete (T2)
    A-->>X2: 200 stage review
```

Each kind of failure ends the same way:

| What fails | What happens | Effect on the retry budget |
|---|---|---|
| The extractor process is killed, or its PC shuts down | The lease expires. The next claim resumes from the last saved chunk. | One technical failure, unless the lease saved a chunk |
| The extractor stops gracefully | `release` ends the lease. The job is claimable at once. | None |
| The network between them breaks | The extractor retries with backoff while its lease lasts. Past that it gets `409 lease_lost` and claims again. | As for a killed process |
| The API restarts | Leases live in PostgreSQL. In-flight requests fail and are repeated. A lease that ran out meanwhile is lost, as above. | As above |
| A response is lost after a committed write | The repeated request is answered from what was stored (**Idempotency**, below) | None |
| A lost claim response | The lease nobody received expires | One technical failure |

**Retries.** The API classifies every failure. The extractor only reports a code ([the contract's `FailureReason`](contracts/document-extraction-v1.yaml)).
- **Permanent** codes fail the job with that code.
- **Technical** codes end the lease, add one to `technical_failures`, record `last_failure_code`, and put the job back in the queue at `next_claim_at = now + min(PORTLED_JOBS__RETRY_BASE_SECONDS × 2^(n−1), PORTLED_JOBS__RETRY_MAX_SECONDS)`, with defaults of 30 and 3600 seconds.
- **Original problems** (`original_not_found`, `original_checksum_mismatch`) make the API check the object ([Storage recovery](#storage-recovery)). It checks the lease, then the object outside any transaction, then the lease again before it writes, as `storage verify` does. That last transaction locks the file before the job, the order in which marking a file locks the file and then its jobs, so a report and a download or `verify` that mark the same file at once never deadlock. A store it can't reach, or a file an upload stored again meanwhile, counts as a technical failure: the API neither blames the original nor refuses the report.
- `technical_failures` counts consecutive failures. A saved chunk resets it to 0. When it reaches `PORTLED_JOBS__MAX_TECHNICAL_FAILURES` (default 5), the job fails with `extraction_retries_exhausted`, and `failure_detail` names the last code.

**Offline operation.** The extractor can be off for months.
- `GET /health/ready` checks only the database schema. Uploads, downloads, review of earlier imports and every accounting endpoint keep working.
- Retries are counted only when a failure report arrives, or when a claim finds an abandoned lease. No extractor, no counting.
- No job has an expiry time, and a URL is made only at claim time. When an extractor starts, it finds the oldest jobs first.
- At most one lease per job is lost to the shutdown, and it costs at most one technical failure.

**Idempotency.**

| Request | Repeated as is | With different content |
|---|---|---|
| `PUT chunks/{n}` | `200`, `Idempotent-Replayed: true`, nothing written | `409 chunk_conflict` |
| `complete`, `fail`, `release` | The lease's stored end response, with `Idempotent-Replayed: true`, even after the lease has ended | `409 lease_lost` |
| `heartbeat`, `download-url`, `context` | Safe | — |

"As is" means the same lease and the same SHA-256 of the canonical request body, as sent: keys sorted, no insignificant whitespace, UTF-8, strings unchanged. A field left out and the same field sent as `null` are different bodies, and so are two spellings of one UUID. The end of a lease stores its request digest and response on the `job_leases` row (`end_digest`, `end_response`).

**Logging.** Each event is one JSON line, with no token, URL or document text ([operations.md](operations.md#job-queue-metrics-and-scaling)): `job.claimed`, `job.claim_empty`, `job.lease_expired`, `job.chunk_saved`, `job.completed`, `job.failed`, `job.released` and `job.consent_refused`.

## Extraction results and checkpoints

**Chunks.** `PUT /internal/v1/jobs/{id}/chunks/{n}` saves one chunk of the lease's attempt, in one owner transaction:
- A body over 2 MiB, and the body of any other internal request over 64 KiB, gets `413 payload_too_large` from `imports/internal_routes.py::limit_request_bodies` as soon as it is known to be larger: from its `Content-Length`, or while it arrives without one. That happens before the body is parsed or the token checked, so no request makes the API hold more than its limit. The models of `imports/core/results.py` take the contract's `ChunkResult` field for field, so its count and length limits give `422` with Pydantic's reasons. Two things the contract allows the API refuses, because PostgreSQL can't store them: a NUL character in any text (`value_error`), and a page or row past 2,147,483,647, its `integer` columns (`less_than_equal`). The contract tests list both.
- The lease is checked first. Then a saved `n` with the same digest is a replay: `200` with `Idempotent-Replayed: true`, and nothing written, not even the lease's expiry, once consent is checked as below. A saved `n` with another digest gets `409 chunk_conflict`. A larger `n` than the next gets `409 chunk_out_of_order` with `next_chunk_no`. The API reads only the number of saved chunks and the one digest it needs, never the whole checkpoint.
- What a schema can't say gets `422` with a field reason (`imports/core/results.py::chunk_problems`): the body's `chunk_no` must be the path's (`chunk_no_mismatch`), fragment refs are unique within the attempt (`duplicate_fragment_ref`), item numbers run from 1 without gaps (`duplicate_item_no`, `item_numbers_not_contiguous`, at the first item out of place), every cited ref is a fragment of this chunk or of an earlier saved chunk of the attempt (`unknown_fragment_ref`), and an `unclassified` item says why (`missing` at its `reason`). Of the earlier fragments, the API looks up only the refs the chunk defines or cites.
- Consent is checked as at a heartbeat, for a repeated chunk too, and a new chunk extends the lease. A withdrawal fails the job, answers `409 cloud_processing_disabled` and saves nothing.
- The API writes the chunk to `import_chunks`, with its digest, its locator and the body as sent in `result jsonb`, and its fragments to `document_fragments`. It marks the lease as having made progress, resets `technical_failures`, and moves the job to `extracting`.
- The answer is `201` with the digest, `next_chunk_no` and the lease's new expiry.

**The checkpoint** is the attempt's saved chunks. Every claim returns their numbers and digests, the next number, and the last chunk's `carry_out` as `carry_in`. A resumed extractor reads the document again, skips the saved chunks and goes on. A claim with the open attempt's versions goes on with that attempt, and says `resumed: true` only when it has saved chunks, as the contract defines it.

**Checkpoint compatibility.** An attempt records the versions that produced it: extractor, reader, chunking, schema, instructions and model, and where inference runs. Their SHA-256, of their canonical JSON, is the attempt's `checkpoint_key` (`imports/core/checkpoints.py`). A claim from an extractor with other versions supersedes the open attempt, so fragments, refs and items from different versions never mix. Where inference runs is part of the key because a heartbeat checks consent by the attempt's `inference_location`: a resumed attempt keeps its holder's checks. An attempt made before step 3.5 has no key, so the next claim supersedes it.

**Completion.** `POST /internal/v1/jobs/{id}/complete` runs one owner transaction:
1. Check the lease, the attempt and that `chunk_count` equals the saved chunks (`409 chunks_missing` otherwise).
2. Merge the chunks in order (`imports/core/results.py::merge`):
   - sections, into the attempt's `sections`, keeping each one's latest values that aren't null, and the account refs of every chunk that names it
   - account refs, into `import_account_refs`, keeping each one's latest values that aren't null, with a suggested account checked under the owner's row policies: the owner's goes into `mapped_account_id`, and another is dropped
   - items, into `draft_items`, numbered by `seq` in chunk and item order. `fields` holds the item without its number, its evidence, its extractor issues and the fields with columns of their own. `issues` holds the extractor's issues and those of the [validation checks](#validation-checks).
   - their evidence, into `evidence_refs`, one per cited fragment. A fragment one item cites more than once supports the fields of every citation. Its excerpt is theirs while they agree. When they differ, each supported only its own fields, so the fragment's whole text becomes the excerpt, which supports them all.

   The chunks are read one at a time, without their fragments, which are stored apart, so a large attempt's chunks are never all in memory. Matching (step 4) does hold a few facts of every item at once. The chunks are read three times (`imports/results.py::save_draft`): first for the merged sections and account refs, which every item's checks need; then for each section's reconciliation; and last, with the fragments their items cite, for the items, which are checked and written once, with their issues. A [re-extraction](#re-extraction) reads the chunks of both drafts once more, to compare them before it writes the new one. `UNIQUE (owner_id, attempt_id, seq)` and `UNIQUE (owner_id, draft_item_id, fragment_id)` guard the merge, so it happens once. The job row's lock serializes two completions of one lease: the second gets the stored answer. The completion locks the job's original before the job, the order in which marking an original missing or corrupt locks them, so the two never deadlock.
3. Record `detected_format` on the stored file, and the coverage, usage and finishing time on the attempt.
4. Run the [validation checks](#validation-checks) as the items are written in step 2, then [matching](#ledger-matching), once every item is in, because any two of them may be one transfer or exchange. On a re-extraction, the [rediff](#re-extraction) runs before the items are written, so they are checked and matched with the edits, account mappings and decisions it keeps.
5. Set the attempt `completed`, the job to `review`, at a new revision after a re-extraction, and end the lease as `completed` with its digest and response.

A job in `review` has no lease, and no claim takes it: the claim looks only at jobs in `queued`, `reading`, `extracting` or `checking`.

**What each attempt records** (`import_attempts`), as [spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy) requires: the file ID, the schema, instruction, reader and chunking versions, the extractor version, the model identifier, where inference ran, the coverage, the token usage, and the outcome: its `status` and `finished_at`, with the job's `failure_reason` for a failed one.

## Validation checks

The extractor verifies every value against the source, in whatever language the document is written ([extractor-requirements.md](extractor-requirements.md#source-validation)). The API never interprets document text ([ADR-0024](decisions/0024-extractor-owned-source-checks.md)): it stores fragments, cells, excerpts and conventions, and shows them to the owner. It checks the contract's structured data and the accounting arithmetic, and it alone decides what goes to review. The checks are pure functions in `imports/core/checks.py` and `reconciliation.py`. Each item gets a list of issues, each with a severity: **blocking** issues prevent a clear decision, **warnings** don't.

| Issue code | Raised by | Severity | Check |
|---|---|---|---|
| `invalid_value` | API | blocking | A number its ledger column can't hold, or a date that is no calendar date. `detail.reason` says which. |
| `currency_ambiguous` | API | blocking | The item has an amount and no currency, or its code names no currency, or it conflicts with the item's context. A component or an expected payment whose code names no currency gets it too. |
| `sign_mismatch` | API | blocking | An operation has a negative amount and `direction` `in`, or a `type` that contradicts its `direction`. |
| `evidence_missing` | API | blocking | A material field the item states has no citation that names it and whose excerpt a cited fragment holds. |
| `account_unmapped` | API | blocking until mapped | The `account_ref` is not resolved to one of the owner's accounts yet, or there is none. |
| `reconciliation_discrepancy` | API | blocking | For an (account, currency) pair in a section, opening + movements ≠ closing. The difference is shown. Two balances of one role and date that differ are a discrepancy too. |
| `reconciliation_insufficient_data` | API | warning | No opening or closing balance is stated, or an item that could move the balance can't be counted, so the section can't be reconciled. |
| `ocr_correction_unconfirmed` | extractor | blocking | The value differs from the OCR text, and OCR again at twice the resolution doesn't confirm it. |
| `model_retry_exhausted` | extractor | blocking | A dispute about the named fields remains after the extractor's single retry. `detail_code` says why. |
| `ambiguous_layout` | extractor | warning | The extractor is unsure what a column means. |

An issue the extractor raised is stored as it came, marked `source: extractor`. The API's checks run as well, whatever the extractor said, and the extractor's issues don't change what reconciliation counts. So the extractor sends a disputed value, or one that OCR didn't confirm, in a form that isn't counted ([extractor-requirements.md](extractor-requirements.md#bounded-retry-and-reporting)).

**Invalid values.** One issue for each reason, which names every field at fault in `fields`. A value inside the components or the terms is reported as `components` or `terms`.

| `detail.reason` | When |
|---|---|
| `scale_exceeded` | `NUMERIC(38,18)` can't hold the amount, the quantity, the price, a component's amount or an expected payment's amount, or `NUMERIC(12,8)` the terms' rate |
| `invalid_date` | `booked_on`, `value_on`, `document_date` or one of the terms' dates is no calendar date, such as `2026-02-30` |

The item is kept as it came and goes to review. A number its column can't hold is never summed, so no sum overflows or rounds.

**Currencies.** An item's context is its section's currency, or without one its account's. The issue names `currency`, `components` and `terms`, whichever are at fault. The codes are the repository's ISO 4217 currencies (`src/migrations/data/iso4217_currencies.csv`), which a unit test keeps alike with `imports/core/currencies.py`. A code outside them names no currency. Neither does `XXX`, which says that no currency is involved, nor `XTS`, which is for testing.

**Directions.** The direction is that of the item's amount. The ledger books most types one way only ([accounting.md](accounting.md#operation-variants)): `cash_in`, `interest`, `dividend` and `sell` are `in`, and `cash_out`, `buy`, `fee` and `tax_withheld` are `out`. `transfer` and `fx` have a leg each way, so an item may state either. An item moves one account in one currency, so an exchange comes as two `fx` items, and a transfer between two accounts of the document as two `transfer` items. The issue names `type` and `direction` when these two disagree, and `direction` alone when only the amount's sign does. A refunded fee is a `cash_in`, a reversed interest a `cash_out`, and a cancelled trade `unclassified` ([extractor-requirements.md](extractor-requirements.md#types)).

**Citations.** The material fields are `type`, `booked_on`, `value_on`, `document_date`, `amount`, `currency`, `direction`, `components` and `terms`. A citation supports only the fields it names, and only if one of its fragments holds its excerpt as a plain substring, character for character. Nothing is parsed, normalised or joined across fragments. The check proves that an excerpt is real, not that it says what the item claims: that is the extractor's part, and the owner sees the excerpt at review. It reads each citation as the extractor sent it, before the merge widens any excerpt for storage.

**Reconciliation** (`imports/core/reconciliation.py`). Per section, account and currency, across chunks, the first opening balance plus the operations must equal the last closing balance. It counts what `checks.counted` takes from the structured data:
- An operation moves the magnitude of its amount by its `direction`. The API never infers a direction, from the amount's sign or from text. `restrict` and `release` move no balance.
- A balance keeps the sign it states. Its date is `booked_on`, when that is a real date.
- A currency counts unless the item's own is `currency_ambiguous`.
- Income, `interest` or `dividend`, with components counts once, as its net, when its one gross less its withholdings and fees equals its amount, all in one currency. A deduction is its magnitude, so one written negative never raises the net above the gross. No other operation with components counts: a component may be in the amount, charged on top of it, or booked on another line, and nothing in it says which ([accounting.md](accounting.md#operation-variants)). A fee booked on a line of its own is an operation like any other.

Nothing that could move a balance is dropped. An item no ledger can count has an issue of its own, with the reason in `detail.uncounted`, and every ledger it could belong to has insufficient data, never a clean result or a discrepancy:

| `detail.uncounted` | The item |
|---|---|
| `account` | has no `account_ref` |
| `amount` | has no amount, or one a ledger column can't hold |
| `currency` | has an ambiguous currency, which could be any |
| `sign` | is an operation without a `direction` |
| `components` | is an operation with components that isn't net income as above |
| `unclassified` | is `unclassified` and has an amount |
| `section` | has no `section_ref`, or one no merged section names, while a named section has a ledger of its account and currency. When none has, the items of no section are reconciled together. |

- **Two balances of one role and ledger that differ** are a conflict, never one replacing the other, unless their dates tell them apart: a `reconciliation_discrepancy` whose `detail` names the `conflicting` role and, if either balance has a date, the one it is stated `on`. A balance without a real date can't be told apart from any other. Balances of successive periods are reconciled from the earliest opening to the latest closing, whatever order the statement gives its periods in.
- **A conflict hides nothing else.** A ledger with an uncounted item or a balance left unstated has its insufficient data beside it.
- **A balance without a role** between the two is left out. One that can't be counted has an issue only when no ledger could hold it.
- **Where the issues go.** A ledger's issue goes on its balances, or with none on its movements and balances without a role. A discrepancy's `detail` holds the opening, the movements, the closing and the difference. Insufficient data names what is `unstated`, and how many items are `uncounted_items`, so no issue grows with the document.

Each issue is stored in `draft_items.issues` as `{code, severity, source, fields}`, with the extractor's `detail_code`, or the API's `detail`, when there is one.

## Ledger matching

Matching runs inside `complete`, under the owner's RLS context, so candidates can only ever be the owner's own records. The rules are pure: `imports/core/facts.py` reads each item, `joining.py` [joins the legs](#joining-two-legs), and `matching.py` names what to look for. The completion reads it in batches through the ledger, catalog and import repositories, and `matching.py` scores what they return. Only structured fields are compared, exactly ([ADR-0024](decisions/0024-extractor-owned-source-checks.md)).

Each draft item ends with its **candidates** and at most one **proposal**. Blocking issues are separate: an item is [clear](#review) when it has none and has a proposal.

### What is compared

| Fact | Rule |
|---|---|
| Account | The owner's account the item's `account_ref` is mapped to. An unmapped ref finds no record, though legs may still be joined by their refs. |
| Asset | Money is the fiat asset of the item's `currency`. An item states units of a security or a coin when it has an `asset_hint` and a `quantity` and either no `currency`, or it is a `transfer`, `fx`, `restrict`, `release` or balance. Its asset is the one asset of the owner's with an identifier value equal to the hint, character for character. Values are kept in canonical form, so an ISIN in lower case matches none. With no such asset, or two, no record is found. |
| Quantity | The magnitude of the amount, or of the units, signed by `direction`. The units of a `buy` or `sell` are signed by its type, in for a buy and out for a sell, because `direction` is the money's. A balance keeps the sign it states. Without a `direction`, an operation's quantity is compared with no record's, apart from a `restrict` or `release`, which has none. |
| Date | `booked_on`, or `value_on` without it. |

### Rules

The rules are applied in order. The first of rules 1 to 3 that finds a record decides what may be linked.

1. **Exact reupload.** The records that earlier imports of the same stored file committed, found through `evidence_refs.file_id` and `evidence_links`, whose item stated the same facts, at this item's account. Several rows with the same facts, or several such records, are told apart by the locators of their evidence: only the row whose locators a record was committed from claims it, such as the one committed of two identical rows. If the locators don't tell, the records are candidates only. So is a record of another kind than [the item can link](#which-decisions-are-possible): the facts compared are the extracted ones, and the owner may have edited the item's kind, in this import or in the earlier one.
2. **Stable external ID** on `(account, source_system, external_id)` in `operation_sources`. `source_system` is `statement` for every import: the contract sends none, and an account belongs to one institution. The link is proposed only if the operation has a leg at that account with the item's asset, quantity and direction. Otherwise it is a candidate only: banks reuse one ID for a payment and its fee. An `unclassified` item is never proposed one.
3. **Receiving side of a pending transfer.**
   - Conditions: an incoming `transfer` or `cash_in`, and a pending transfer to this account with the same asset and quantity, sent on the item's date or up to 10 days before it.
   - Proposal: link it, with `received_on`, the item's date, and the transfer's current revision, which commit checks again. Only when it is the single match: the single such transfer, and no recorded entry that states the row too. In a [joined pair](#joining-two-legs), the other leg may say which of several transfers it is, such as by an external ID that names one.
   - Sender: a receipt whose `counter_account_ref` is mapped to another of the owner's accounts than the transfer's sender is only offered the transfer. That transfer is none of those that could be the single one, so a single transfer from the named sender is still proposed. An unmapped or unstated sender rules none out.
   - A recorded entry is one that rule 4 finds the item: the same account, asset and quantity within ±3 days, under rule 4's exclusions. The row may be that entry, already recorded, and not the receipt. Then the pending transfer and the entry are both candidates, and nothing is proposed, neither `link` nor `create`: the owner confirms. In a [joined pair](#joining-two-legs), the receiving leg is checked, and both legs are left without a proposal. A link that rule 1 or 2 supports is not withdrawn.
   - What a unit that links by rule 1 or 2 states is no longer such an entry. A link by rule 3 states only a sending and a receipt that nobody recorded, so it never changes what another receipt finds, and the order of the items doesn't matter.
4. **Same account, asset and quantity, date within ±3 days.** Operations, and for a balance item active balance snapshots. Candidates only, never proposed, and their presence prevents a `create` proposal. A `restrict` or `release` is compared only with restrictions and releases. Left out are:
   - a record with another external ID at that account, so two genuine entries of one day stay **separate** (A08). This never hides an itemised fee, the fee of a `transfer`, `fx`, `buy` or `sell`: a statement may give the fee's row an ID of its own, so such a row is offered it. A fee or tax booked as an operation of its own is an entry, and another ID keeps it apart.
   - of a record that another unit links by rules 1 to 3, only what that unit's items state: a leg, or the balance, of their account, asset and quantity, one for each item, a fee for a `fee` item. The record's other legs, such as a fee, a commission or the sending side, stay candidates for the rows that state them, subject to the bullet above.

   Contract terms have no such rule.
5. **Both sides of a transfer or an exchange in one document** stay two items, [joined](#joining-two-legs) through their proposal.

Voided operations, replaced legs and superseded snapshots never match.

### Joining two legs

A transfer between two accounts of the document, and an exchange, arrive as two items, one for each leg ([Items and legs](extractor-requirements.md#items-and-legs)). They stay two draft items, each with its own evidence, and reconciliation counts each in its own ledger. A join lives in the proposal: each leg's `proposed_decision` names the other as `with_item_id`, and the pair is decided, linked and posted as one **unit**. Only an `out` and an `in` leg of one type are joined.

A join is proposed only where the document proves it, in this order:
1. **One reference.** Exactly one `out` and one `in` leg of the type have the same `external_id`.
2. **One row.** Exactly one `out` and one `in` leg cite the same single row for their amount, or for their quantity. A single row is a `table_row`, or a fragment whose `row_start` equals its `row_end`. A `text` fragment never counts, and nor does a row cited only for other fields, such as a heading that names the account.
3. **Transfers only.** The legs name each other's accounts, the receipt is 0 to 10 days after the sending, and each is the other's only possible leg.

In every case two transfer legs have one asset and quantity, two accounts, and no receipt before its sending, and two exchange legs have different assets. They may share an account. A leg whose reference an opposite leg has is never joined by a row.

Any other leg that could be the partner is a candidate only, so the item has no proposal:
- an opposite leg that shares the reference or the row, whatever else it says
- for a transfer, the same asset in another account, received 0 to 10 days after it was sent, with neither leg naming a third account, and either the same quantity, or a smaller receipt between legs that name each other or share a reference or a row. That is a fee taken on the way. The candidate shows the difference, and the two never post as two transfers. If the owner confirms them, the [commit](#commit) posts the received quantity, and the difference as a fee at the sender.
- for an exchange, another asset within ±3 days, with neither leg naming a third account

So an exchange listed under each currency, with no shared reference or row, is never joined, even when only one pairing is possible: a wrong exchange still reconciles, so nothing later would catch it. Several exchanges in one text fragment, and equal transfers on several dates, such as a standing order, are candidates too.

#### A receipt the document calls `cash_in`

A statement may list a transfer's receipt as a payment in, which the extractor types `cash_in`. Creating the transfer and the payment would count the money twice, and a join takes one type. So an `out` transfer that is joined to no `transfer` leg, and an incoming `cash_in`, are each other's `other_leg` candidate when they may be one transfer:
- one asset, two accounts, received 0 to 10 days after it was sent, and neither naming a third account
- a shared reference or row, or at least one of the two naming the other's account
- the same quantity, or a smaller receipt, with the difference shown, between rows that name each other or share a reference or a row

A `cash_in` that nothing ties to the transfer, and one beside a transfer already joined to a `transfer` leg, stay as they are. This holds back only `create`: a link by rules 1 to 3 stands. A row whose other side links a record is explained by that record, so it is listed only where nothing else keeps a row from `create`.

At review the owner resolves it by changing the `cash_in`'s type to `transfer`. Matching then runs again, and joins the two or offers them.

### Proposals

A unit is one item, or two joined legs.

| Proposal | When |
|---|---|
| `link` | Rules 1 to 3 find one record for the unit. In a pair, each leg must allow it, as [below](#what-fits-a-leg). **One record, one unit:** two units that claim one record get no proposal, only the candidate. |
| `create` | No item of the unit has a candidate, the other side of a transfer [called `cash_in`](#a-receipt-the-document-calls-cash_in) included, and each states what posting it takes: an operation its type, a quantity above zero, a date, a currency or an asset, and, except for a `restrict` or `release`, a direction; a `buy` or `sell` its amount and currency, and also its security and units above zero; an operation with components only if [reconciliation](#validation-checks) counts it, as `interest` or `dividend` whose amount is its net, because a component in the amount may be recorded already; a balance its quantity, asset and date; contract terms their `effective_on`, rate and rate unit. An `unclassified` item never does. An unmapped account doesn't hold it back, except for a lone sending, below: that is the `account_unmapped` issue. |
| none | Otherwise |

A leg that stays alone:
- An `fx` leg never has a proposal: one leg can't be posted.
- An `out` transfer may be `create`, a pending transfer, only when its own account is mapped and its counter account is mapped to another of the owner's accounts, unless a [`cash_in` of the document](#a-receipt-the-document-calls-cash_in) may be its receipt.
- An `in` transfer is never `create`: its sending date is unknown.

Two legs in one account with one external ID both resolve to one operation, and the commit stores the ID once. A pair that only the owner joined, at review, is not proven by the document, so a reupload offers each leg its record and proposes neither.

#### What fits a leg

A pair links a record only if both its legs allow it:
- If any of rules 1 to 3 found something for a leg, the first that did found this record too. A leg whose external ID, evidence or receipt points at another record leaves the pair without a proposal.
- And that rule would link it for this leg, or the record **fits** the leg: it has a current leg at the leg's account with the leg's asset and quantity, direction included, within ±3 days of the leg's date. If the leg states an external ID, the record has none at that account, or that one.

A leg that only fits the record, with no rule that would link it for this leg, may not be the row that states it. If an item outside the pair fits the same leg of the record, the pair links nothing and neither is proposed: a pending transfer's sending row, listed apart, would otherwise be posted a second time.

### What is stored

`draft_items.candidates` holds up to **10** entries for an item: in the order of the rules, then other legs, and within each the nearest date first. A record appears once, by its earliest rule, and a proposed record comes first among those of its rule.

```json
[
  {"rule": "same_amount", "target_kind": "operation", "target_id": "0193…"},
  {"rule": "other_leg", "item_id": "0193…", "difference": "2.00"}
]
```

`rule` is `reupload`, `external_id`, `pending_transfer`, `same_amount` or `other_leg`, and `target_kind` is `operation`, `balance_snapshot` or `deposit_terms`. `draft_items.proposed_decision` is `NULL`, or:

```json
{"decision": "link", "target_id": "0193…", "received_on": "2026-11-14", "expected_revision": 1, "with_item_id": "0193…"}
```

`decision` is `create` or `link`. `received_on` and `expected_revision` come only with the receipt of a pending transfer. Matching runs again after each [review](#review) change, given [what the owner has decided](#what-a-decision-changes).

### Matching after a bulk commit

A commit can write thousands of rows, and PostgreSQL learns of them only when it next analyzes the tables. Until then the planner takes the owner to have the few rows its statistics show. A join of two tables that just grew is then planned as a nested loop that reads all the owner's rows again for each row of the other side, so matching a statement of N items reads N² rows or more.

So matching looks a record's parts up table by table, each by one array of IDs, and puts them together in Python: what was [committed from the same file](#rules), the legs with their operations, the pending transfers, and the balances with those that supersede them. Whatever plan such a lookup gets, it reads the owner's rows once.

The parts then come from several statements. At a completion and at a review change matching holds no lock on the owner's accounts, so another transaction may commit between two of them. Each part is read so that no two revisions are mixed:
- **A leg's type, and a transfer's receiver and revision,** come from the revision the leg belongs to, which never changes. So a receipt is matched with the revision whose facts were read. If the owner corrects the transfer meanwhile, the [commit](#commit) finds the receipt outdated.
- **An operation voided, or a balance superseded, meanwhile** is left out.
- **The evidence links of a file** are read by one statement, so another import's commit is seen whole or not at all.

The commit itself matches again under its locks, when nothing it reads can change ([Outdated proposals](#outdated-proposals)).

## Review

- An item is **clear** when it has no blocking issues and exactly one proposal (create, or link to a single target), unless a [re-extraction](#re-extraction) changed it. A [joined pair](#joining-two-legs) is clear when both its items are. The client can confirm all clear items together. At commit, a clear item without an explicit decision takes its proposal, and the commit stores it as the item's decision.
- `PATCH /imports/{id}/items/{item_id}`:
  1. Lock the import job, so the changes of one import take turns. Refuse, in this order: an import or item that is missing or another owner's, or an item of an earlier attempt, a withdrawn one included (`404`); an import in another stage (`409 import_not_in_review`); an `expected_revision`, if one was sent, that isn't the current one, behind it or ahead (`409 stale_revision`).
  2. Apply the change, which may hold any of these:
     - **Field edits.** Edits are stored separately from the extracted values, so both stay visible.
     - **Account mapping.** It applies to the item's `account_ref` across the whole import, and the response lists every other item it affected.
     - **Decision.** One of `create`, `link` with `target_id`, or `skip` with `reason`. `create` takes an optional `with_item_id`, which [joins two legs](#joining-two-legs), so the owner can choose between possible joins. A decision on a joined item is the pair's.
  3. Increment `import_jobs.revision` by one, however much the change does. Store it as `decided_revision` on the items decided.
  4. After an edit or a mapping, check and reconcile the items again, then match them again. After a decision alone, only match them again: no check reads it.

A refused change writes nothing. The response holds the new revision, the item, and every other item whose result, decision or account changed.

**Running the checks again.** An item's check, a section's reconciliation and a match can each depend on any other item, so the stored results after a change are those a full evaluation of the edited draft gives. `imports/results.py` reads the saved chunks again, one at a time as at completion, with the owner's edits and mappings laid over them, and writes only the items whose result changed. It reads the chunks and not `evidence_refs`, because the merge widens some excerpts, and `evidence_missing` must read each citation as the extractor sent it.

### What an edit settles

`edits` can name any field of the item but `description`, `reason` and `section_ref`. Its values follow the [API's own types](api.md#conventions), so an owner can't save an invalid one. `null` clears a field. A later edit keeps the earlier ones of other fields.

An edited field is the owner's statement, not the document's:
- It needs no citation, so it never has `evidence_missing`.
- A currency the owner states is not ambiguous beside another currency of its section or account.
- An issue the extractor raised goes once the owner has edited **every** field it names. While one of them is as extracted, or if it names none, the whole issue stays.

Sending the extracted value again confirms it, which settles the same issues. The other checks still run: a type and a direction that contradict each other are a `sign_mismatch`, whoever states them. A [reupload](#rules) is recognised by the extracted values, so an edit never hides a record of the same file.

### Accounts at review

- **`account_id`** maps the item's `account_ref`. An `account_ref` that the document's list of accounts lacks gets its row with the mapping.
- **An item with no `account_ref`**, which the contract allows, takes a ref that is already mapped to the account and doesn't state another currency than the item's, so it is reconciled with the account's other rows. If there is none, the import gets a new ref, `owner:<uuid>`. The item's `edits.account_ref` names it. Clearing `account_ref` in the same change moves one item away from the account it shares.
- **`edits.account_ref`** and **`edits.counter_account_ref`** take another ref of the import. The item's own extracted ref is always taken, even if the document's list of accounts lacks it. Any other unknown one gets `422 unknown_account_ref`.
- **`edits.counter_account_id`** names the owner's account on the other side, which a statement of one account seldom lists. It becomes a `counter_account_ref` in the same way. Without it, a lone sending could never be created as a pending transfer.

### Which decisions are possible

Candidates and blocking issues never refuse a decision: the owner overrules them. What the ledger could never post is refused with `422`:

| Decision | Refused when |
|---|---|
| `create` | The item is `unclassified`, or an operation without a type: `not_classified` at `decision`. An `fx` leg or an incoming `transfer` that is joined to no other leg: `missing` at `with_item_id`. |
| `create` with `with_item_id` | The two are not an `out` and an `in` leg of one type that matching could offer each other, by the rules of [Joining two legs](#joining-two-legs), a smaller receipt included: `not_joinable`. Legs that share a reference or a row are offered whatever else they say, but joined only if one operation can post them: a transfer between two accounts that delivers no more than was sent, and not before, or an exchange of two assets. |
| `link` | `target_id` is not one of the owner's records of the item's kind: `404`. An `operation` or an `unclassified` item links an operation, a `balance_snapshot` a balance snapshot, `contract_terms` deposit terms. The record is voided or superseded: `not_active`. Another item or pair is linked to it: `409 candidate_already_linked`. |
| `adopt_as_opening` | The item is not a balance: `not_applicable`. It is stored, and the commit applies it. |

**Pairs.** A decision covers the item's partner: the one `with_item_id` names, or the one an earlier decision joined it to, or, for an undecided item, the one its proposal does. Each leg stores the same decision, and names the other in `decision_with_item_id`. `with_item_id: null`, with any decision, decides the item alone. Two legs that no proposal joins are linked to one record in two changes: `create` with `with_item_id`, then `link` on either leg. A former partner that a change leaves out of the pair is undecided again. One that was skipped stays skipped, because a skip needs no partner.

**Later changes keep a decision** unless it would now be refused: a pair whose legs can no longer be joined, a `create` that nothing could post any more, or a link to a record of another kind than the item's. That decision is cleared, on both legs of a pair, and the response lists the items.

### What a decision changes

Matching reads the owner's decisions as facts about the items not yet decided:
- **A link** holds its record, as a unit that links by rule 1 or 2 does. No other unit is proposed the record, and what the item states of it is no other row's `same_amount` candidate.
- **A pair the owner decided** is joined, and neither leg is another item's possible leg.
- **An item decided alone** is joined to none. It is still offered as a possible leg: creating a sending as a pending transfer doesn't say that a `cash_in` beside it is not its receipt.
- **A skipped item** claims no record, holds back no other item, and has no proposal. It keeps its own candidates, possible legs included, in case the owner changes their mind.
- **Only undecided items compete.** A row that was created, skipped or linked elsewhere no longer keeps another from the one record both claimed.

A decided link's `proposed_decision` is that link. When rule 3 finds the pending transfer it names, it holds `received_on`, and the `expected_revision` of the latest matching.

## Commit

`POST /imports/{id}/commit` with `{expected_revision}` and an optional `Idempotency-Key` runs in **one transaction** (`imports/commit.py`, with its rules in `imports/core/commit.py`):

1. Claim the idempotency key, before any lock ([ADR-0013](decisions/0013-idempotency-in-write-transaction.md)). A retry with the same key and body gets the stored reply, also once the import is committed. Then lock the import job and check it:
   - missing, or another owner's: `404`
   - already committed: `409 import_already_committed`, even with a new key
   - any other stage than `review`: `409 import_not_in_review`
   - another `expected_revision` than the current one: `409 stale_revision`
2. Work out each item's effective decision: the owner's, or the proposal of a [clear](#review) item. If any item has none, the commit posts nothing, matches the import again ([Outdated proposals](#outdated-proposals)) and returns `409 unresolved_items` with the IDs in `item_ids`.
3. Turn each item to create into the record it posts ([Items that can't be posted](#items-that-cant-be-posted)). A currency the owner hasn't used yet gets its fiat asset, all of them in one call, if an item to create posts cash in it or states a balance of it. A currency that only values moved units gets none (`imports/core/commit.py::cash_currencies`).
4. Collect every operation, account and lot the batch touches, and lock them in the [global order](accounting.md#concurrency-and-locking).
5. Under those locks, check that the records the owner linked are still active (`422 not_active` at `target_id`), and match again ([Outdated proposals](#outdated-proposals)).
6. Post the records in date order, whichever way the statement lists its rows ([Posting order](#posting-order)).
   - **Operations** go to `posting_handler.post_operation`, with `source = ImportSource(job, document_date)`. A [joined pair](#joining-two-legs) is one operation: its legs are the debit and credit of an `fx`, or the sending and receiving of a transfer. A smaller receipt posts the received quantity, and the difference as a fee at the sender.
   - **Snapshots** go to `record_snapshot`. A balance with the role `opening` is observed the day before its stated date ([statement checkpoints](accounting.md#statement-checkpoints)). It is recorded as a `statement`, unless `adopt_as_opening` makes it an `opening`. Its `source` is the file's name.
   - **Contract terms** go to `catalog.service.add_terms_version`.
   - **A link to a pending transfer that supplies a receipt date** becomes a transfer correction, checked against the revision captured at matching time. Any other link posts nothing.
7. Check every holding the batch touched once, its balances first and then its lots ([deferred checks](accounting.md#deferred-checks)). A batch that really ends a day short gets `409 insufficient_quantity`, and one that leaves a draw its lots don't bear out `409 lot_allocation_conflict`. What only part of the batch would leave is never refused.
8. Write the `evidence_links` of every item created or linked, and the `operation_sources` rows. An external ID is kept once for each account, by the first operation that has it. Store the accepted proposal of each undecided item as its decision: `create`, or `link` with its target, on both legs of a pair, with the import's revision as `decided_revision`. So no item of a committed import is left `pending`. Set the stage to `committed`, with `committed_at`, and `commit_result` holding the counts of created, linked and skipped items. Store the idempotency reply.

The reply is `200 {created, linked, skipped, operation_ids, snapshot_ids, terms_ids}`. The counts are of items, so both legs of a pair count. The IDs are those of the records the commit created, in the order it posted them.

If anything fails, the whole transaction rolls back. The import stays in `review` with its decisions intact and can be committed again safely (A09). In tests, a failure is injected partway through by a monkeypatched handler that raises on the N-th item.

### Posting order

The ledger names the lots of a draw as it is posted, from the legs that are in by then, and the check at the end of the batch asks whether they were the only ones it could be. So the order decides which lots a draw gets, and `imports/core/commit_order.py::in_order` never takes it from the rows of the statement alone.

1. **By day**, an operation on the day of its earliest leg. Within a day, balances and terms go first, then credits, purchases, transfers and exchanges, sales, and debits last. Only then does the document's order count.
2. **A draw waits for what its lots may come from.** An operation that takes units of a security or a coin out of an account goes after every record of the batch that brings some there by the end of that day, or takes some earlier, and after an adopted opening of an earlier day. So of two transfers in a chain on one day, the one that brings the units goes first. An exchange whose cash came first waits until the day its units left. Cash is in no lot, so it makes nothing wait.
3. **An adopted opening that the legs don't explain goes before everything.** One that they do explain, such as a closing balance its statement leads up to, goes after its day's records, as a balance is of the day's end.

**The whole batch judges an opening**, whether the import adopts it or it was recorded before. Before anything is posted, the commit takes the opening that will anchor each holding the batch touches: the one it adopts, or else the one recorded. The legs explain it if they add up to what it holds: the recorded ones up to its day, less those the batch replaces, and the batch's own (`posting_handler.unexplained_openings`). A half-posted batch can't tell, because its legs may add up by chance, or not add up yet.
- **When the legs explain the opening**, it holds no other units, so the draws up to its day keep their lots.
- **When they don't**, its other units may have been there before any draw. So no draw dated on or before the opening has a [single candidate](accounting.md#lots-and-cost-lineage): it is posted `unresolved`, unless it names its lots.

Records can wait for each other: units sent there and back between two accounts on one day, or an exchange of units credited before it is debited. No order suits them all, so the first of them by rule 1 goes first. The ledger may then refuse the batch with `409 lot_allocation_conflict`, as it refuses those records entered by hand one after the other. The owner enters them by hand, naming their lots, and links the items to them.

A `409 lot_allocation_conflict` of a commit lists the recorded operations it would break in `operation_ids`, and the items of its own in `item_ids`: their operations were rolled back.

### Outdated proposals

The owner's records may change between the last matching and the commit, as when one file is uploaded twice before either import is committed. So the commit matches again under its locks, when no other writer can change those records.
- **An undecided item whose proposal changed** makes the commit post nothing and answer `409 unresolved_items` with the items' IDs.
- **An undecided item that isn't clear** is refused in the same way before any lock on the accounts. What it waits for may have been recorded since, such as the sending of a transfer whose receiving statement was uploaded first. So the import is matched again then too, and the answer also names the items whose proposal changed.
- **The owner's own decision stands**, whatever matching finds now. Only the receipt of a decided link rests on one revision of its transfer. If the transfer has changed, the commit posts nothing and answers `409 stale_revision`.

Each time, the refused transaction rolls back, its idempotency key included. A second one then matches the import and stores what it finds. It raises the import's revision by one, but only if a candidate or a proposal changed, and it changes nothing if a review change has matched the import meanwhile. The owner reads the import again, and commits at the new revision. `current_revision` of a `stale_revision` names it.

### Items that can't be posted

An item that lacks what its record takes gets `422 validation_error`, and every such item of the batch is named at once, as `items.<item_id>.<field>`. A pair names the leg at fault.

| Field | Reason |
|---|---|
| `account_id` | `missing`: no account is mapped to the item's `account_ref`. |
| `counter_account_id` | `missing`: a transfer sent alone doesn't say which of the owner's accounts it goes to. |
| `booked_on`, `value_on`, `document_date` | `missing`, or `invalid_date` for no calendar date |
| `amount`, `quantity` | `missing`, `scale_exceeded` or `not_positive` |
| `currency` | `missing` or `unknown_currency` |
| `asset_hint` | `missing`, or `unknown_asset` when it is no identifier of exactly one of the owner's assets. That goes for the asset income is paid on too. |
| `direction` | `missing`, or `not_applicable` when the ledger never books the type that way |
| `components` | `not_applicable`: the components aren't those of [net income](#validation-checks). The owner clears them, or corrects them. |
| `terms.…` | The same reasons, at the term |
| `terms.effective_on` | `duplicate_terms`: several items state terms for one account and day, and each is named. One version would replace the others, so the owner skips or corrects all but one. |

What the ledger refuses of an item, such as a day after its account closed, is named the same way, by the item's own field.

- **Dates.** An operation is booked on the item's `booked_on`, or `value_on` without it, as matching reads it. A trade is booked whole on that day.
- **Trades.** The units and the cash are both at the item's account.
- **Income** may name in `asset_hint` the asset it is paid on. The owner must have that asset, or the revision would lose it without a word. The owner registers the asset, or clears the field.
- **Terms.** `top_ups` is the document's text, which the API never interprets ([ADR-0024](decisions/0024-extractor-owned-source-checks.md)): it is kept word for word in the version's `notes`, and the version's own `top_ups` is `NULL`. A version already recorded for that account and day is replaced whole, so a `top_ups` it had is cleared too ([deposit terms](api.md#deposit-terms)).

### Evidence after the commit

`GET /operations/{id}` and `GET /balance-snapshots` list each piece of evidence with:
- its `import_id`
- its locator (sheet and cells, page and bbox, or rows)
- its excerpt, and the fields it supports
- `file_url`, a link to `GET /imports/{id}/file`

That makes it possible to open the supporting fragment from the operation, as the definition of done requires.

**No duplicate postings.** A commit happens once per import, whatever the key. A committed import can't be re-extracted. An exact reupload matches the records already committed from that file, and a repeated chunk or completion writes nothing.

## Re-extraction

`POST /imports/{id}/reextract` takes `{expected_revision}`. It moves the job from `review` back to `queued`, with `next_claim_at = now()` and `technical_failures = 0`, and answers `202 {import_id, stage: "queued"}`. The next claim starts a new attempt, under the owner's consent at that time. When the new attempt completes, `imports/core/rediff.py` compares its items with the previous attempt's, using a **fingerprint**: kind, type, resolved account, dates, amount, currency and the locator of the primary evidence.

A [joined pair](#joining-two-legs)'s decision is kept only if both legs are unchanged. Otherwise both are cleared.

| Situation | Result |
|---|---|
| Same fingerprint and same evidence | The earlier decision and edits are kept. |
| Same item, but a field or the evidence changed | The decision is cleared. The item goes back to review with `changed_since_revision`. |
| In the old draft but missing from the new one | Marked `withdrawn` and excluded from the commit. |
| Only in the new draft | Marked `pending`, with `changed_since_revision` if an earlier re-extraction withdrew an item. |

A committed import cannot be re-extracted into a second posting. Re-extraction is refused after commit (`409 import_not_in_review`), and commit is protected against reposting.

**The request** is refused, in this order: an import that is missing or another owner's (`404`), one in another stage (`409 import_not_in_review`), a stale `expected_revision` (`409 stale_revision`), and one whose original is marked missing or damaged (`409 original_unavailable`): the job could only fail, and the owner would lose their review with it. It locks the original before the import, the order in which marking an original unavailable locks them.

**Until the new attempt completes**, the import has no current draft: the request clears `current_attempt_id`. So `GET /imports/{id}/items` is empty, `chunks_saved` counts only the new attempt's chunks, and no review change or commit is possible. The earlier attempt keeps its rows. If the re-extraction fails for good, the import is `failed` like any other, and the owner uploads the file again.

**What is compared.** Both drafts are read as the extractor stated them, without the owner's edits. The previous attempt is the job's latest completed one, so an attempt that was superseded or failed in between doesn't count.
- The primary evidence is the first fragment the item cites for its amount or its quantity, or else the first it cites at all. Its locator is the item's **place**: an item may also cite the heading that names its account.
- A **field** is anything else the item states, such as its direction, units, counter account, external ID or description. The amount, the quantity and the price are compared by value. The names an attempt gives its own parts don't count: refs of fragments and sections, and an account's ref while it is mapped to the same account of the owner's. An unmapped account is compared by its ref and by what the document states of it: label, number, currency and institution. Nor do the extractor's issues.
- The **evidence** is each cited fragment's locator, the fields it supports and its excerpt.
- The fingerprint isn't stored. It holds the resolved account, which an account mapping changes during review, so the completion computes it for both drafts.

**Which item is the same.** Items that are unchanged are paired first. Rows that nothing tells apart are unchanged only while both drafts have as many of them. Otherwise nothing says whose decision is whose, so they count as changed. Any other item of the new draft is **changed** if an item of the old draft had its place, or its facts (the fingerprint without the locator) at another place. That holds however many there are: when a row the owner skipped comes back as two items, both go back to review, and neither is new. So where a place is coarse, such as a whole page, an item that really is new there needs a decision too. An item is **new** only when no old item had its place or its facts, and no earlier re-extraction of the import withdrew an item. Once one did, an item that isn't in the old draft may be a withdrawn one that is back, and the owner may have skipped it. So it stays `pending` and has `changed_since_revision`, like a changed one. It isn't compared with the withdrawn items, so every item that isn't unchanged gets it.

An old item is **withdrawn** when no new one stands for it. What isn't unchanged is paired in the document's order, each item once: by the same fingerprint, then by the same facts at another place, then by the same place with other facts. The old items that are left are withdrawn.

**Account mappings.** A ref that both attempts state alike (label, number, currency and institution) keeps the account it was mapped to, whatever the extractor suggests now, and so does an account the owner added. A ref that is stated differently may name another account of the document, so its mapping isn't kept. A ref that wasn't mapped takes the extractor's suggestion, as at a first extraction. An item whose edits name a ref that is stated differently, or that is mapped to another account than before, counts as changed. That includes one that wasn't mapped before: the owner never chose the account it stands for now.

**What is kept.**
- An unchanged item also keeps its `decided_revision`, and a `changed_since_revision` that it already had.
- A changed item loses its edits too, because they corrected another extraction. `changed_since_revision` is the import's revision when it was extracted again.
- An unchanged leg whose partner changed or is missing keeps its edits. It has `changed_since_revision` as well, because its decision was the pair's.
- An undecided item with `changed_since_revision` is never [clear](#review), so the commit doesn't take its proposal: the owner may have skipped it before.
- A withdrawn item stays in its own attempt, with the decision it had. `GET /imports/{id}/items?status=withdrawn` lists those that the current extraction withdrew from the one before. They can't be changed.

The completion then checks and matches the new draft with the kept edits, mappings and decisions, and raises the import's revision by one, whether or not an item changed. So a commit based on the earlier draft gets `409 stale_revision`. The new items have IDs of their own, and a change to one of the earlier draft gets `404`.

## Cloud processing consent

Document fragments go to an external model provider only when the owner has set `allow_cloud_processing = true` ([security.md](security.md#llm-data-handling-and-prompt-injection)). The extractor declares at each claim whether its model is `external` or `local`. For an external one, the API checks the owner's **current** setting at every step that lets work go on:

| When | If consent is off |
|---|---|
| Claim | The job fails with `cloud_processing_disabled`. No lease and no URL are issued, so the bytes never leave the store. |
| Heartbeat, URL renewal, chunk | The job fails with `cloud_processing_disabled`, the lease ends, and the request gets `409 cloud_processing_disabled`. |

The extractor checks the latest `external_inference_allowed` before every model call. So a withdrawal stops external calls within one heartbeat interval, about 40 seconds, and a job queued long ago follows the owner's current choice, not the one at upload. An extractor with a local model needs no consent.

## Privacy and diagnostics

- Originals, fragments and drafts are private to their owner, through RLS and through the owner-scoped object keys.
- The extractor reaches one original at a time, for a few minutes, while it holds that job's lease.
- Logs and metrics carry IDs, stages, timings, token counts and reason codes. They never carry document text, model output, presigned URLs or lease tokens ([security.md](security.md#logging-and-secrets)).
- External inference only happens when the owner has turned on cloud processing. Only the fragments the task needs are sent.

## Deferred: saved column mappings

Recurring spreadsheet layouts could skip the model by saving an approved column mapping with a **layout signature**: sheet names, a hash of the header row, and column types. Any of the following would send the section back to extraction:
- new columns
- unknown row types
- a reconciliation discrepancy

The API would store the owner's approved mappings, and the extractor would receive and apply them through a minor version of the contract. The spec says this optimisation comes after the end-to-end import of unfamiliar layouts. It is step 3.12, deferred beyond v1.
