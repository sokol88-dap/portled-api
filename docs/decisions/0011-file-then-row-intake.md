# ADR-0011: Durable file first, then database rows

- **Status:** Accepted, 2026-11-30
- **Spec:** [§6 Intake](../../portfolio-ledger-spec-en.md#from-original-file-to-draft)

## Context
The spec requires three things:
- Return `202` only after both the file and the job are durable.
- Workers must see only originals that are actually available.
- An interrupted upload must be recovered or cleaned up when storage and the database do not both succeed.

A file system and a database cannot share one transaction.

## Decision
The upload is processed in this order:
1. Stream it to `owners/<owner_id>/tmp/<file_id>.part`, computing the SHA-256 and size as it goes.
2. `fsync`, rename into `originals/`, then `fsync` the directory.
3. In one owner transaction, insert `stored_files` and `import_jobs(queued)`.
4. Return `202`.

Failures are handled as follows:
- If step 3 fails, the request deletes the file.
- A crash between steps 2 and 3 leaves an orphan file. A housekeeping sweep (in the worker, or `portfolio-ledger files sweep-orphans`) deletes originals that have no row and are more than 1 hour old.

## Consequences
- A job row always points to a file that exists, so workers never race a missing original.
- The worst failure is an orphan file, which is harmless and cleaned up automatically. A row without its file cannot happen.
- Re-uploading the same bytes reuses the stored file, matched on `(owner_id, sha256)`.
