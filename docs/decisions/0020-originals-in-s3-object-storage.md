# ADR-0020: Originals in private S3-compatible object storage, read by the extractor through presigned URLs

- **Status:** Accepted, 2026-12-15
- **Spec:** [§6 Intake](../../portfolio-ledger-spec-en.md#from-original-file-to-draft) and [How PostgreSQL separates portfolios](../../portfolio-ledger-spec-en.md#how-postgresql-separates-portfolios), point 4, as revised in spec v1.4
- **Supersedes:** [ADR-0011](0011-file-then-row-intake.md)

## Context

[ADR-0011](0011-file-then-row-intake.md) kept originals on a volume that the API and the worker shared. With the extractor in its own service, possibly on another PC ([ADR-0019](0019-document-extraction-service.md)), a shared filesystem no longer fits:
- A volume can't be shared across PCs without a network filesystem.
- The extractor would need read access to every owner's files, not only the one it is working on.

The spec still requires:
- `202` only after both the original and the job are durable.
- The extractor sees only originals that are actually available.
- Recovery or clean-up when storage and the database don't both succeed.
- Originals namespaced and kept private by owner.
- Deduplication on `(owner_id, sha256)`, so two owners with identical bytes stay independent.

Object storage and PostgreSQL can't share a transaction.

## Decision

**Store.** Originals live in one private bucket of an S3-compatible object store.
- The API uses only standard S3 operations: `PutObject`, `GetObject`, `HeadObject`, `DeleteObject`, `ListObjectsV2` and presigned `GetObject` (signature version 4, with the query string carrying the signature), with path-style addressing.
- Any store that supports them works. The choice of implementation stays open.
- The bucket has no public access, no anonymous policy and no CORS rules. Browsers never fetch from it.
- Each object's key is `owners/<owner_id>/originals/<file_id>`, built only from server-generated UUIDs. The client's filename is metadata and never part of a key.
- Only the API holds credentials. They allow those operations on that bucket only.

**Intake order.** `POST /imports` runs these steps ([import-pipeline.md](../import-pipeline.md#intake-and-object-storage)):

```mermaid
sequenceDiagram
    participant C as Client
    participant A as portled-api
    participant PG as PostgreSQL
    participant S as Object store
    C->>A: POST /imports (multipart, Bearer)
    A->>A: spool to a temporary file,<br/>SHA-256 and size on the way, size limit
    A->>PG: owner tx 1: stored_files (owner, sha256)<br/>insert pending, or touch the existing row
    PG-->>A: file_id, storage_key, storage_state
    alt not yet stored
        A->>S: PutObject(storage_key) with the SHA-256
    end
    A->>PG: owner tx 2: storage_state = stored,<br/>import_jobs(queued), idempotency row
    A-->>C: 202 {import_id, stage: queued}
```

1. Stream the upload to a temporary file, computing its SHA-256 and size. Enforce the size limit on the way. An empty file or a broken upload stops here and leaves nothing behind.
2. In one owner transaction, insert a `stored_files` row in state `pending`, or find the owner's row for the same SHA-256 and touch its `updated_at`. Commit.
3. If the row isn't `stored`, put the object at the row's key.
4. In a second owner transaction, set the row to `stored`, insert the `import_jobs` row in stage `queued`, and store the idempotency response if the request has a key. Commit.
5. Return `202`.

A job row is only ever inserted with a `stored` file, so a job always points to an object that was written in full.

**The extractor reads through presigned URLs.**
- The API issues a presigned `GET` URL for one object only when it hands out or renews a lease on the job ([ADR-0021](0021-internal-job-api-over-postgresql-queue.md)).
- A URL lives at most `PORTLED_OBJECT_STORE__PRESIGN_SECONDS` (default 300) and never beyond the lease. The extractor can ask for a new one while its lease is valid.
- A URL is never stored in the database, written to a log, or returned by any other endpoint.
- The extractor needs no S3 credentials and cannot list the bucket.
- The API signs URLs for `PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL`, the address at which the extractor reaches the store. That can differ from the API's own `PORTLED_OBJECT_STORE__ENDPOINT_URL`, because signature version 4 signs the host.
- The extractor checks the bytes against the SHA-256 and size it was given before it reads them.

**Owners download through the API.** `GET /imports/{id}/file` loads the import under the owner's row policies, then streams the object. Owners never get a presigned URL.

**Recovery** is defined for each failure ([import-pipeline.md](../import-pipeline.md#storage-recovery)):

| Failure | Result | Recovery |
|---|---|---|
| Upload fails or is interrupted before step 2 | Nothing stored | The temporary file is deleted. The client retries. |
| Object put fails (step 3) | A `pending` row, maybe a partial object | `503 object_store_unavailable`. A retry of the same bytes reuses the row. `storage sweep` removes rows left `pending`. |
| Object stored, step 4 fails | A `pending` row with its object, no job | As above. A retry marks it `stored` and makes the job. |
| Step 4's commit has an unknown outcome | A job may or may not exist | A retry with the same `Idempotency-Key` returns the first `202` if it committed, or makes the job if not. Without a key, a retry makes a second import of the same file, marked `duplicate_of_id`, which matching links to the first. |
| Concurrent uploads of the same bytes by one owner | Both reach the same row | The unique index serialises step 2. Both put the same bytes at the same key, and each gets its own job. |
| Orphaned object, with no row | Storage garbage | `storage sweep` deletes objects with no row after a grace period. |
| Object missing or corrupted | A job or download can't read it | The API marks the file `missing` or `corrupt`, fails its open jobs with `original_unavailable`, and answers downloads with `409 original_unavailable`. A restore, or an upload of the same bytes, makes it `stored` again. |

**Cleanup and retention.**
- An original is kept as long as its import exists. The first release deletes no import, so it deletes no original that a job uses.
- `portfolio-ledger storage sweep` removes `pending` rows and objects without a row that are older than a grace period (default one hour). `portfolio-ledger storage verify` checks that every `stored` object exists with its size, and with `--deep` its SHA-256. Both run as `portled_migrator`, which alone may list users, and work through each owner's files in that owner's context ([operations.md](../operations.md#object-storage)).
- A sweep deletes the database row first and the object second, under a condition on `updated_at`. An upload that touched the row in the meantime keeps both.

**Local development store.** Garage is the recommended local store:
- It is a single binary built for self-hosting on small machines. A single-node layout runs in one container with one data directory.
- It implements the operations above, presigned `GET` URLs and path-style addressing.
- Its project is maintained. MinIO's community edition is not: its upstream repository was archived in February 2026, and its official images stopped in October 2025.
- Its licence, AGPL-3.0, doesn't reach this repository, which only talks to it over HTTP.
- What it lacks: bucket versioning and object lock, which local development doesn't need. Backups copy the bucket instead ([operations.md](../operations.md#backups-and-restore)).

SeaweedFS (Apache-2.0) is the fallback if Garage fails a requirement during step 3.2. Step 3.2 pins the image and proves presigned `GET`, expiry, path-style addressing and the API's credentials against it before anything is built on it.

## Consequences

- No volume is shared between services. The extractor reaches one object, for a limited time, while it holds a lease.
- A `pending` row is the only trace of a failed upload. The sweep removes it, and a retry of the same bytes reuses it.
- Deduplication stays on `(owner_id, sha256)`. Each owner's bytes are stored once, and each upload still gets its own import.
- The store needs its own backups, taken together with the database's.
- Readiness doesn't depend on the store. While the store is down, uploads and downloads answer `503 object_store_unavailable`, and everything else works.
- A presigned URL is a bearer credential for one object until it expires. It must travel only over TLS between PCs, and the extractor must keep it out of its logs ([security.md](../security.md#presigned-urls)).
- `boto3` becomes a runtime dependency in step 3.2, unless the step's lookup shows a better fit.

## Alternatives considered

- **A shared volume (ADR-0011).** It can't span PCs, and it gives the extractor every owner's files.
- **Bytes through the internal API.** It is simpler to secure, but every byte would pass through the API twice, and large documents would hold API workers. The spec now forbids it.
- **Long-lived S3 credentials for the extractor.** It would be able to read every original at any time.
- **Object first, then row (as ADR-0011 did with files).** Concurrent uploads of the same bytes, or a sweep, could delete an object that another request has just committed a row for. Writing the row first makes the row the lock.
- **Content-addressed keys (`<owner_id>/<sha256>`).** The same race with deletes applies. A row-first design needs no content addressing.
- **MinIO for local development.** Its community edition is archived and has no official images.
