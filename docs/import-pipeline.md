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
    A->>PG: one tx: posting_handler, evidence links, committed
```

| Part | Who | Where described |
|---|---|---|
| Intake, private storage, downloads | API | [Intake and object storage](#intake-and-object-storage) |
| Job queue, leases, retries, recovery | API | [Jobs, leases and retries](#jobs-leases-and-retries) |
| Download, format detection, reading, OCR, chunking, extraction, preliminary checks | Extractor | [extractor-requirements.md](extractor-requirements.md) |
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

- An exact reupload by the same owner reuses the stored file, matched on `(owner_id, sha256)`, and gets a job of its own. Matching offers all its items as links to the records already committed from that file.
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

   The chunks are read one at a time, without their fragments, which are stored apart, so a large attempt is never all in memory. They are read three times (`imports/results.py::save_draft`): first for the merged sections and account refs, which every item's checks need; then with the fragments their items cite, for each section's reconciliation, which counts an item only as far as its checks support it; and last for the items, which are checked against the fragments they cite and written once, with their issues. `UNIQUE (owner_id, attempt_id, seq)` and `UNIQUE (owner_id, draft_item_id, fragment_id)` guard the merge, so it happens once. The job row's lock serializes two completions of one lease: the second gets the stored answer. The completion locks the job's original before the job, the order in which marking an original missing or corrupt locks them, so the two never deadlock.
3. Record `detected_format` on the stored file, and the coverage, usage and finishing time on the attempt.
4. Run the [validation checks](#validation-checks) as the items are written in step 2, then [matching](#ledger-matching). On a re-extraction, run the [rediff](#re-extraction).
5. Set the attempt `completed`, the job to `review`, and end the lease as `completed` with its digest and response.

A job in `review` has no lease, and no claim takes it: the claim looks only at jobs in `queued`, `reading`, `extracting` or `checking`. Until step 3.7, step 4 runs no matching.

**What each attempt records** (`import_attempts`), as [spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy) requires: the file ID, the schema, instruction, reader and chunking versions, the extractor version, the model identifier, where inference ran, the coverage, the token usage, and the outcome: its `status` and `finished_at`, with the job's `failure_reason` for a failed one.

## Validation checks

The extractor checks the source first, to retry the model while it can ([extractor-requirements.md](extractor-requirements.md#preliminary-validation)). The API then decides, in Python, whether each extracted value is supported by its source. It never relies on the extractor's verdicts. The checks are pure functions in `imports/core/checks.py`, `conventions.py` and `reconciliation.py`, and they read the stored excerpts and fragments. Each item gets a list of issues, each with a severity: **blocking** issues prevent a clear decision, **warnings** don't.

| Issue code | Raised by | Severity | Check |
|---|---|---|---|
| `amount_not_in_excerpt` | API | blocking | The amount, parsed with the document's number conventions (decimal and thousands separators, minus sign, parentheses or debit and credit columns), must appear in the cited excerpt. For a spreadsheet it must also equal the cell's stored value. |
| `date_not_in_excerpt` | API | blocking | The date, parsed with the document's date convention, must appear in the excerpt. |
| `currency_ambiguous` | API | blocking | The currency is missing, conflicts with the section context or with a currency its evidence shows, or the symbol is ambiguous, such as `$`. |
| `currency_not_in_excerpt` | API | warning | The currency comes only from context, such as the section heading. |
| `sign_mismatch` | API | blocking | `direction`, or a balance's sign, conflicts with the debit or credit column or the sign in the excerpt, or the evidence shows no single sign. |
| `classification_unverified` | API | warning | The `type` doesn't match the words of the excerpt, for example "interest" or "процент". |
| `fee_mismatch` | API | blocking | The fees in the components don't match the fees in the excerpt. |
| `reconciliation_discrepancy` | API | blocking | For an (account, currency) pair in a section, opening + movements ≠ closing. The difference is shown. Two balances of one role and date that differ are a discrepancy too. |
| `reconciliation_insufficient_data` | API | warning | No opening or closing balance is stated, or an item that could move the balance can't be counted, so the section can't be reconciled. |
| `evidence_missing` | API | blocking | A material field (amount, date, currency, type) cites no evidence. |
| `account_unmapped` | API | blocking until mapped | The `account_ref` is not resolved to one of the owner's accounts yet. |
| `ocr_correction_unconfirmed` | extractor | blocking | The value differs from the OCR text, and OCR again at twice the resolution doesn't confirm it. Only the extractor has the image. |
| `model_retry_exhausted` | extractor | blocking | The extractor's single retry on a disputed fragment didn't confirm a value. |
| `ambiguous_layout` | extractor | warning | The extractor is unsure what a column means. |

An issue the extractor raised is stored as it came, marked `source: extractor`. The API's checks run as well, whatever the extractor said.

How the API reads the evidence:
- **Conventions** (`imports/core/conventions.py`). A fragment is read with the number and date conventions, and the column meanings, of the chunk that sent it, its `carry_out`, even when a later chunk's item cites it. Text they can't read one way only gives no value, never a guess: a convention with one separator for decimals and thousands reads no amount, a two-digit year names no date, and a date of the convention, such as `20261112` in a YMD document without separators, is no amount. Only the marker the convention's `negative_style` declares, next to its number, makes an amount negative. Any other marker, a parenthesis without its pair, or a sign apart from its number behind spaces of any kind, a currency's symbol or its code (`- 45.50`, `-₾45.50`, `(45.50 GEL)`) leaves its sign unclear, never positive, and belongs to the reading. So does any dash but the minus `-` and `−` (U+2212), next to its number or apart, such as an en dash in `–45.50`, any sign no convention declares, such as `±45.50`, a plus apart from its number, and any sign beyond the one the number takes, as in `–+45.50`, `- +45.50` or `- + 45.50`. No amount starts right after a sign it couldn't take as its own, or after a mark that groups or continues another number, so no part of `Amount:−45.50` or `-1’234.50` reads as a positive amount, and a sign apart from its number counts however far apart it stands. A number grouped in thousands in a way the convention doesn't read as one amount, such as `-1'234.50` or `-1 234.50` in a document grouping with commas or not at all, gives no amount, and no part of it is one. More generally, digits joined by points, commas, apostrophes or runs of horizontal spaces of any kind, thin and no-break spaces and tabs included, are one run, read outside the convention's dates, wherever its first digit stands, right after a currency's code too, as in `-GEL1  234.50`. A decimal part ends a number, and spaces after it start the next, so `45.50  954.50` is two amounts. Each number of the run must be one the convention reads whole, or no part of the run is an amount: `-1  234.50`, `-1  23.50`, `-1234  567.89`, `-1234,567  890.50` and the `123  456.50` of `2026-11-12 123  456.50` in a YMD document give none, in any convention, and no part of them counts. A date of the convention, such as `2026-11-12` or `20261112`, joins no run, so an amount after it is read.
- **Rates.** A number that `%` follows, after spaces or not, is a rate, never money: no amount check, sign, fee or reconciliation reads `2.15%` as 2.15, and only a term's rate is one.
- **Exact values.** Amounts are `Decimal`, compared exactly, with no step that rounds. An amount that `NUMERIC(38,18)` can't hold is `amount_not_in_excerpt` with `detail.reason` `scale_exceeded`, and is never summed, so no sum overflows or rounds. The item is kept and goes to review.
- **Columns.** Where a fragment's chunk declares `column_meanings`, each value is read only in a column that may hold it: an operation's amount in an `amount`, `debit` or `credit` column, a balance's in an `amount` or `balance` one, `booked_on` and `value_on` each in its own, and the currency in a `currency` column or the amount's. A column the chunk declares nothing of may hold any value. A CSV's parts are its columns from A. A spreadsheet's are placed by its cells' coordinates, from its `cell_range`, which may be one cell such as `C12`, and whose columns must be as many as the parts, or without one, from cells that fill one row column by column. A cell may be left out, as an empty one is, but cells in another row, outside the range, or twice in one column can't be placed, and support nothing.
- **Citations.** The checks read each citation as the extractor sent it, before the merge widens any excerpt for storage. A citation supports only the fields it names. Its excerpt supports them only where a fragment it cites holds it word for word, cutting no word, and no amount or date the fragment reads, signs included: `45.50 | GEL` quoted from `-145.50 | GEL`, or `₾45.50` from `-₾45.50`, supports nothing. An excerpt no fragment holds whole supports nothing, and the check never falls back to the fragment's whole text. A material field that the item states and no citation names is `evidence_missing`, and so are a type, a currency and terms cited only by excerpts no fragment holds, whose own checks would only warn. A fee's amount, the first amount after a fee word in its cell or the next, is never the item's amount, unless the item is a fee, and for an item with components, neither is a withholding's, unless the item is a tax withheld: in `gross 50.00 tax 25.00, net 25.00%` no 25.00 supports a net of 25.
- **Spreadsheets.** For a `detected_format` of `xls` or `xlsx`, every amount, sign, fee and term must stand in a cell that stores it: a fragment without cells supports none. A currency cell must store the currency it shows, whatever its type: a cell that shows a currency and stores none, such as an empty value, a number, a boolean or a date, a code of no currency such as `ATM`, or another currency, supports none, and the item's or the payment's currency is `currency_ambiguous` and never counts. Only the number cell that stores the supported amount it shows with its currency stores the number alone: another number in a currency column, as in a cell that shows `1 GEL` and stores 999, supports no currency. The cells of a fee's clause store the fee's currency, not the item's: they must store the currency they show, or the fee matches no component, and they never contradict the item's currency. A cell that shows the item's currency beside a fee's clause, such as `GEL fee 2.00 USD`, must store all it shows, each currency in its role: a stored `USD fee 2.00 GEL` swaps them, and supports neither the item's currency, which is `currency_ambiguous`, nor the fee. Where the row leaves the cell out, as the contract's example of `A8:D8` leaves out `D8`, its text alone is read. Each cell the excerpt shows the amount in must store exactly what it shows, sign included. In a debit or credit column that is the unsigned amount. A cell shown with the date must store that date and show no other, and a date cell must show the date it stores: shown as `####`, blank or with a two-digit year, it supports nothing. A cell that shows a value but stores another, or a row whose text doesn't split into as many parts as it has cells, leaves the value unsupported. A cell outside the excerpt supports nothing.
- **Currency.** An item's context is its section's currency, or else its account's. A currency that conflicts with the context, or that the excerpts citing the currency, or the row showing the amount, contradict by another ISO 4217 code or symbol, or show only by an ambiguous symbol, is `currency_ambiguous`, and never counts, whatever another citation shows. The row showing the amount says so in the part the amount stands in and in each part that may hold a currency, a column the chunk declares a `currency` one, with other meanings such as `description` or `amount` or alone, or one it declares nothing of, however much of the row the amount's excerpt quotes. Only a code of the repository's ISO 4217 currencies is a currency: an item's, its context's, a fee's or a payment's code that is none, such as `ATM`, is ambiguous and never counts. The codes are the repository's ISO 4217 currencies (`src/migrations/data/iso4217_currencies.csv`), which a unit test keeps alike with `imports/core/conventions.py`. Every currency symbol is ambiguous but `€`, `₾`, `₽`, `₴` and `₸`: `$`, `¥`, `£`, `₹` and the rest are written by several currencies, or aren't known as one currency's. What a fee's clause says, from the fee word to its amount and a currency written right after it, is the fee's, not the amount's. A currency they don't show at all is `currency_not_in_excerpt` when the context states it, and `currency_ambiguous` otherwise.
- **Signs.** One reading of the amount and its sign serves the checks and the reconciliation (`imports/core/checks.py::counted`). A column the fragment's chunk declares only a `debit` one gives `out`, and only a `credit` one `in`, whatever the document's `negative_style`: a minus in a credit column contradicts it. A column it declares more than one meaning, such as `debit` and `credit`, or `debit` and `amount`, gives no direction, whatever the style: the operation's sign is unclear, `sign_mismatch`, and never counts. That holds for a column of an amount's meaning and another, such as `debit` and `description`, or `amount` and `currency`, too: no amount is read there, but the amount it shows still leaves the sign unclear, whether another column shows it again or not. Otherwise the amount's sign does, and in a spreadsheet only if its cell stores that sign. With `debit_credit_columns`, a column with no such meaning, or with both, leaves the sign unclear, except a balance's own `balance` column. An operation's `direction`, and a balance's sign, count only when the evidence shows exactly that one sign. An amount shown both ways, or with an unclear sign, is `sign_mismatch`, with or without a `direction`. Evidence that shows no sign raises no issue, and never agrees: the item is not counted.
- **Types and fees.** A type with words of its own, such as `interest`, needs one of them in its excerpt, and a type without, such as `cash_out`, must have none of another type's. English words match whole, with the inflections listed ("tax", "taxes", but not "taxi"), and Russian ones by their stems. The fees any of the item's valid excerpts states, each once, must be the `fee` components: a fee is the first number after a fee word in its cell or the next that is no date, and one the convention can't read, such as `fee 2,50` in a document with a decimal point, matches no component. They must be the components by amount, currency and number of times, and the excerpts citing `components` must state each fee component. A fee whose sign is unclear, as in `fee –4.50` or `fee - 4.50`, matches no component. An excerpt states a fee once it holds the fee word and the fee's number: the clause stands as its fragment writes it, so an excerpt that stops before the fee's currency still states the fee, in that currency. A fee's currency is the one its clause names, by its code, its own symbol, or an ambiguous one such as `$` or `kr`, which matches no component, or else the item's. A fee in an ambiguous symbol, in two currencies, or that its cell doesn't store, matches no component. A `fee` item is its own fee. The roles are read in the whole fragment, whatever its excerpts quote. A role a word names, "gross", "net", a tax's or a fee's, takes precedence over the income's own words, such as "interest", which name its gross only in a fragment that names none, and a number labelled `net` is never a gross or a deduction. For an item with components, the withholdings any of its excerpts states, after a word for a tax, must be its withholding components, as its fees must be its fee components, even one whose number is unclear, of an unclear sign or not one the convention reads, as in `tax –4.50`, which matches none: income claimed at its gross, as `50.00` from `gross 50.00 less tax 4.50, net 45.50`, leaves out a withholding, and its components are `amount_not_in_excerpt` with `fields` `components`. a number that a fee's clause and a clause of another role the item claims both state, as the `4.50` of `fee tax 4.50` for a fee and a withholding, is no component of either. A `gross` or `withholding` component must be shown in the excerpts citing `components`, each by a number of its own that a clause of its own role states, and no other role's: the first number after "gross" or the income's own words, such as "interest", for the gross, and after a word for a tax, such as "tax" or "withheld", for a withholding, in its part or the next. The number is no rate, a spreadsheet's cell stores it, a gross is shown positive and a withholding with a clear sign, and it is in the currency its clause names, or else the item's. Otherwise the component is `amount_not_in_excerpt` with `fields` `components`: `Interest 50.00 USD less tax 4.50 USD` shows no GEL components, `Interest –50.00` no gross, and `gross 4.50 tax 50.00` no gross of 50.00.
- **Terms.** A `contract_terms` item's terms need a valid excerpt citing `terms`, which must show each of their dates, their rate followed by `%`, and each expected payment's due date and amount, which no `%` follows, as `date_not_in_excerpt` and `amount_not_in_excerpt` with `fields` `terms`. The rate and each payment's amount must have the sign the evidence shows: `-12%` is no rate of 12, and `-20.00 GEL` no payment of 20. A payment's amount must be bound to its due date in its own evidence, each shown amount to one payment only. The binding is the fragment's, read whole, so no excerpt that clips the row binds it otherwise: an excerpt shows a payment only when it holds its amount and its due date. The layout is the one the row shows: a cell storing another value than it shows still stands where it shows, and binds nothing, so it never lets another amount bind past it. An amount is bound in its own part to the date there, or, standing in a part of its own with at most its currency, to the date of a part that shows one date and nothing else: a date among words, as in `Maturity 01.12.2026`, or an amount among them, as in `account fee 20.00 GEL`, binds no other part's. Either way, when the run's first amount follows a date, each amount takes the nearest date before it, and otherwise the nearest after it, with no other amount between: an amount that gets no date this way, as in `01.12.2026 | 20.00 | 30.00 | 01.01.2027`, binds none. A number among words in its part, such as the `41` of `Term deposit 41`, `REF 41` or `Term deposit 41 payable 01.12.2026`, is a label and no payment, unless its currency is written beside it, however little of the part the excerpt quotes. Only a currency's code or `kr` beside a number is no word. In a spreadsheet each value must stand in a cell that stores it, and a due date in a cell that shows and stores it alike, however it shows it, `01.12.2026` or `2026-12-01`, read once in any convention; a rate's cell may store it as a fraction formatted as a percentage, or as text in which that signed number is followed by `%`. A payment's currency is what its row writes beside its amount, on both sides and in the neighbouring parts that show only a currency, by a code, an own symbol or an ambiguous one such as `kr`, whatever the excerpt quotes, with what their cells store; with none there, it must be the item's context, its section's or its account's currency. It never borrows another payment's, from the same excerpt or another one. Each payment takes one shown payment of its due date and amount, in its currency first. A currency written there that isn't the payment's, as in `20.00 GEL on 01.12.2026` for a payment in USD, two of them, as in `USD 20.00 GEL`, a neighbouring cell that stores another currency than it shows, a currency the excerpts name that no payment has, or an ambiguous symbol, is `currency_ambiguous` for `terms`.
- **Reconciliation** (`imports/core/reconciliation.py`). It counts what `checks.counted` supports of an item, by the same reading: its amount, only where the excerpts citing the amount support it (a citation of the direction alone never does), signed as above, and its currency only if nothing in its evidence or its context contradicts it and either shows it. An unsupported currency could be any: the item leaves every ledger of its section and account unresolved. Per section, account and currency, across chunks: the first opening balance, plus the operations signed as above, must equal the last closing balance. Two balances of one role and ledger that differ are a conflict, never one replacing the other, unless the dates their excerpts cite and show for `booked_on` tell them apart: a `reconciliation_discrepancy` whose `detail` names the `conflicting` role and, if the evidence establishes one, the date it is stated `on`. A conflict hides nothing else: a ledger with an uncounted item or a balance left unstated has its insufficient data beside it. A date the evidence doesn't show, or no date, tells nothing apart and is never reported. Balances of successive periods, on different dates their evidence shows, stay reconcilable from the earliest opening to the latest closing those dates show, whatever order the statement gives its periods in; without such dates, from the first opening to the last closing. An item without a `section_ref`, or with one no merged section names, could belong to any section's ledger of its account and currency: when such a ledger exists, the item is uncounted for `section`, and those ledgers have insufficient data. Only when no named section's ledger could hold it is its membership unambiguous, and it is reconciled with the other items of no section. `restrict` and `release` move no balance, and a balance without a role between the two is left out. Nothing that could move a balance is dropped. An item no ledger can count, for lack of an `account`, a `currency`, an `amount` a ledger column holds or one agreed `sign`, an `unclassified` item with an amount, an operation with `components`, and an operation without them whose evidence states a fee (`fees`), which may have been charged on top of it, has an issue of its own naming that reason in `detail.uncounted`, and leaves every ledger it could belong to with insufficient data, never a clean result or a discrepancy. A component may be in the amount, charged on top of it, or booked on another line, and nothing in it says which ([accounting.md](accounting.md#operation-variants)). The one exception is income, `interest` or `dividend`, whose amount is its one gross less its withholdings and fees, all in its currency, when the excerpts citing its components show the gross, each withholding and each fee: that net is counted once. A deduction is its magnitude, as its checks read it, so one written negative never raises the net above the gross. Components the evidence doesn't show are flagged, as above, and leave the ledger with insufficient data. A fee booked on a line of its own is an operation like any other, counted once. A balance without a role that can't be counted has an issue only when no ledger could hold it. A ledger's issue goes on its balances, or with none on its movements and balances without a role. A discrepancy's `detail` holds the opening, the movements, the closing and the difference. Insufficient data names what is `unstated`, and how many items are `uncounted_items`, so no issue grows with the document.
- **Accounts.** An item whose `account_ref` has no `mapped_account_id`, or that has none, is `account_unmapped`.

Each issue is stored in `draft_items.issues` as `{code, severity, source, fields}`, with the extractor's `detail_code`, or the API's `detail`, when there is one.

## Ledger matching

Matching runs under the owner's RLS context, so candidates can only ever be the owner's own records (`imports/core/matching.py`). Rules are applied in order:

1. **Exact reupload** on `(owner_id, sha256)`: link to the records already committed from that file.
2. **Stable external ID** on `(account, source_system, external_id)` in `operation_sources`: link.
3. **Receiving side of a pending transfer.**
   - Conditions: an incoming item matches a pending transfer to this account, with the same asset and quantity, and a `sent_on` up to 10 days before.
   - Proposal: link the item and supply `received_on` through a transfer correction.
   - The transfer's current revision is recorded and checked again at commit.
4. **Same account, asset and amount, date within ±3 days.** Offered as candidates only. Never linked automatically.
5. **Both sides of an internal transfer in one document** (two opposite items between two of the owner's accounts): merged into one `transfer` item with **two** pieces of evidence.

- Two genuine entries on the same day with the same amount but different external IDs stay **separate** (A08).
- One target can be linked by only one item. A second link returns `409 candidate_already_linked` at commit.
- Matching runs at completion and again after each review change that affects it.

## Review

- An item is **clear** when it has no blocking issues and exactly one proposal (create, or link to a single target). The client can confirm all clear items together. At commit, a clear item without an explicit decision takes its proposal.
- `PATCH /imports/{id}/items/{item_id}`:
  1. Lock the import job. Check `expected_revision` if one was sent.
  2. Apply the change:
     - **Field edits.** Edits are stored separately from the extracted values, so both stay visible.
     - **Account mapping.** It applies to the item's `account_ref` across the whole import, and the response lists every other item it affected.
     - **Decision.** One of `create`, `link` with `target_id`, or `skip` with `reason`.
  3. Increment `import_jobs.revision`. Store `decided_revision` on the item.
  4. Re-run the checks for that item and its section's reconciliation, then re-run matching for the items affected.

## Commit

`POST /imports/{id}/commit` with `{expected_revision}` and an `Idempotency-Key` runs in **one transaction**:

1. Lock the import job. If it is not in stage `review`:
   - already committed: `409 import_already_committed`, even with a new key
   - any other stage: `409 import_not_in_review`

   Then check `expected_revision` and claim the idempotency key.
2. Work out each item's effective decision. If any item has none, return `409 unresolved_items` with the IDs.
3. Collect every account, lot and operation the batch touches, and lock them in the [global order](accounting.md#concurrency-and-locking).
4. Process the items in date order:
   - **Operations** go to `posting_handler.post_operation`, with `source = ImportSource(job, evidence)`.
   - **Snapshots** go to `record_snapshot`, honouring `adopt_as_opening`.
   - **Contract terms** go to `catalog.service.add_terms_version`.
   - **Links** go to `evidence_links`. A link to a pending transfer that supplies a receipt date becomes a transfer correction, checked against the revision captured at matching time.
5. Write the `evidence_links` and `operation_sources` rows. Set the stage to `committed`, with `commit_result` holding the counts of created, linked and skipped items. Store the idempotency response.

If anything fails, the whole transaction rolls back. The import stays in `review` with its decisions intact and can be committed again safely (A09). In tests, a failure is injected partway through by a monkeypatched handler that raises on the N-th item.

After the commit, `GET /operations/{id}` lists each piece of evidence with:
- its `import_id`
- its locator (sheet and cells, page and bbox, or rows)
- its excerpt
- a link to `GET /imports/{id}/file`

That makes it possible to open the supporting fragment from the operation, as the definition of done requires.

**No duplicate postings.** A commit happens once per import, whatever the key. A committed import can't be re-extracted. An exact reupload matches the records already committed from that file, and a repeated chunk or completion writes nothing.

## Re-extraction

`POST /imports/{id}/reextract` takes `{expected_revision}`. It moves the job from `review` back to `queued`, with `next_claim_at = now()` and `technical_failures = 0`. The job's attempt is `completed`, so the next claim starts a new attempt, under the owner's consent at that time. When the new attempt completes, `imports/core/rediff.py` compares its items with the previous attempt's, using a **fingerprint**: kind, type, resolved account, dates, amount, currency and the locator of the primary evidence.

| Situation | Result |
|---|---|
| Same fingerprint and same evidence | The earlier decision and edits are kept. |
| Same item, but a field or the evidence changed | The decision is cleared. The item goes back to review with `changed_since_revision`. |
| In the old draft but missing from the new one | Marked `withdrawn` and excluded from the commit. |
| Only in the new draft | Marked `pending`. |

A committed import cannot be re-extracted into a second posting. Re-extraction is refused after commit (`409 import_not_in_review`), and commit is protected against reposting.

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
