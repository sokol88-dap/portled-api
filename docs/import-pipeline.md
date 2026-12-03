# Document import pipeline

This document describes how an uploaded statement becomes reviewed ledger facts. It implements [spec §6](../portfolio-ledger-spec-en.md#6-document-import-with-pydanticai). The HTTP endpoints are listed in [api.md](api.md#documents-and-review).

## Overview

```mermaid
flowchart LR
    U["POST /imports"] --> IN["Intake<br/>(api)"]
    IN -->|"file durable, then job row"| Q[("import_jobs<br/>queued")]
    Q --> CL["Claim with lease<br/>(worker)"]
    CL --> RD["Read<br/>CSV, XLS, XLSX, PDF, OCR"]
    RD --> EX["Extract<br/>PydanticAI, per chunk"]
    EX --> CK["Check<br/>Python validation"]
    CK --> MT["Match<br/>against the owner's ledger"]
    MT --> RV["review"]
    RV -->|"PATCH items"| RV
    RV -->|"POST commit<br/>(api, one transaction)"| CM["committed"]
    CM --> L["Ledger and catalog<br/>via posting_handler"]
```

The API owns intake, review and commit. The worker owns reading, extraction, checking and matching. **The worker never writes to the ledger.**

## Stages

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> reading: claimed
    reading --> extracting
    extracting --> checking
    checking --> review
    review --> committed: POST commit
    review --> queued: POST reextract
    reading --> failed: unreadable file / retries exhausted
    extracting --> failed: model or technical error, retries exhausted
    checking --> failed: retries exhausted
    committed --> [*]
    failed --> [*]
```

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
| `cloud_processing_disabled` | The owner has not enabled cloud processing. Enable it in settings and retry. |
| `model_refused` | The provider declined the request, even after the configured fallback. |
| `worker_retries_exhausted` | Repeated technical errors such as provider timeouts. The detail holds the last error code. |

## Jobs, leases and retries

- **Claiming.** The worker calls the SECURITY DEFINER function `claim_import_job(worker, lease_seconds)`, which uses `FOR UPDATE SKIP LOCKED` ([data-model.md](data-model.md#security-definer-functions)). It returns `job_id`, `owner_id`, `lease_token` and `lease_expires_at`. From then on, every read and write runs in `owner_transaction(owner_id)`, using the owner from the trusted job record ([spec](../portfolio-ledger-spec-en.md#how-postgresql-separates-portfolios)).
- **Heartbeat.** While working, the worker renews its lease with `UPDATE … SET lease_expires_at = … WHERE id = :id AND lease_token = :token`. If that updates zero rows, the lease is lost and the worker abandons the job without writing anything else.
- **Recovery.** A worker that dies leaves its lease to expire. Another worker can then claim the job and resume it from the first unfinished chunk (A10).
- **Retries.**
  - A technical error (a provider 5xx, a timeout, a lost connection) sets `next_attempt_at` with exponential backoff, up to `PORTLED_JOBS__MAX_ATTEMPTS` (default 3).
  - More than 5 claims without progress fail the job with `worker_retries_exhausted`.
  - Permanent reading errors fail immediately.
- **Defaults:** `PORTLED_JOBS__LEASE_SECONDS=120` and `PORTLED_JOBS__POLL_SECONDS=2`.

## Intake and the file store

`OriginalFileStore` is a narrow protocol with methods `put_temp`, `promote`, `open`, `delete` and `list_owner_keys`. v1 implements it with `LocalFileStore`, which lays files out under `PORTLED_FILES_DIR` like this:

```
owners/<owner_id>/tmp/<file_id>.part
owners/<owner_id>/originals/<file_id>
```

**Intake sequence** in `POST /imports` ([ADR-0011](decisions/0011-file-then-row-intake.md)):

1. Stream the upload to `tmp/<file_id>.part`, computing its SHA-256 and size on the way.
   - Over `PORTLED_MAX_UPLOAD_BYTES` (default 25 MB): `413`.
   - Zero bytes: `422 empty_file`.
2. `fsync` the file, rename it into `originals/`, then `fsync` the directory.
3. In one owner transaction, insert a `stored_files` row and an `import_jobs(stage='queued')` row.
   - If a `stored_files` row with the same `(owner_id, sha256)` already exists, reuse it and set `duplicate_of_id` on the new job.
4. Return `202`.
   - The job row exists only after the bytes are durable, so a worker never sees a missing original.

**Cleanup.**
- If step 3 fails, the request deletes the promoted file.
- A crash between steps 2 and 3 leaves an orphan file. The worker's housekeeping loop, and `portfolio-ledger files sweep-orphans`, remove originals that have no row and are more than 1 hour old. They check each owner's directory in that owner's context.

**Reuploads and duplicates.**
- An exact reupload by the same owner is matched on `(owner_id, sha256)`. All of its items are offered as links to the records already committed from that file.
- Two different owners who upload identical bytes get completely independent files, jobs and drafts (A12).

## Readers and fragments

Readers turn a file into a `ReadDocument(units, fragments, skipped_regions)`. Each **fragment** is a unit the model can cite, with a stable `ref`. Fragments are saved in `document_fragments` so that evidence can always be traced back to them.

| Format | Detection | Library | Fragment locator | Notes |
|---|---|---|---|---|
| CSV | Not OLE2, ZIP or PDF, and decodes as text | stdlib `csv` + `charset-normalizer` | `rows:12` or `rows:12-14` | Detects the encoding (cp1251, utf-8-sig and others) and sniffs the delimiter |
| XLSX | ZIP with `xl/workbook.xml` | `openpyxl` (`read_only=True`, `data_only=True`) | `Deposit GEL!A8:D8` | Keeps the sheet name, row number, cell range, raw value and number format. The text is the cells joined with `" \| "`. |
| XLS (BIFF) | OLE2 magic bytes | `xlrd` 2.x | `Sheet1!A8:D8` | HTML or SpreadsheetML disguised as `.xls` fails with `xls_is_html` |
| Text PDF | `%PDF` with a text layer | Docling | `p3-t17`, `p3-tbl2-r5` | Records the page, bounding box (from Docling provenance) and table structure |
| Scanned PDF | `%PDF` pages without text | Docling + Tesseract CLI OCR (`eng+rus+kat`) | `p2-t4` with `ocr: true` | OCR runs only on pages that need it. Each fragment records its OCR confidence. |

Detection uses the file's content (magic bytes), never its extension. Encrypted inputs fail with `password_protected`. Regions that could not be read, such as an image-only page with no OCR result, are listed in `skipped_regions` and reported in the coverage figures.

## Chunking and carry context

- **Chunk size.** Spreadsheets: about 200 rows per chunk, with any detected header rows repeated in every chunk. PDFs: about 3 pages or 20k characters.
- **Order and carry context.** Chunks run in order. Each one receives a `carry_in` from the previous chunk: the current section heading, account ref, currency, column meanings, the account refs seen so far, and the number and date conventions. It returns a `carry_out` for the next chunk. This is how headings, currency and account context survive across chunk boundaries ([spec](../portfolio-ledger-spec-en.md#from-original-file-to-draft)).
- **Saving progress.** When a chunk finishes, its result is committed to `import_chunks` with `status = extracted`. A resumed worker skips chunks that are already extracted.
- **Final merge.** Draft items and evidence are created only in a single final transaction. That transaction is guarded by the unique key `(attempt_id, seq)`. A crash and resume therefore never duplicates evidence (A10).
- **Coverage.** Every sheet and page is covered. Coverage per attempt (units seen, units extracted, skipped regions) is stored in `import_attempts.coverage` and shown by `GET /imports/{id}`.

## Extraction

### Model output contract

`DocumentDraft` (in `imports/core/draft.py`) is deliberately **flat and permissive**. It is a superset of the [spec example](../portfolio-ledger-spec-en.md#model-output-contract). Amounts and dates are strings, because Python validates them afterwards. The stricter posting schemas, selected by `kind` and `type`, apply only at review and commit.

```python
class EvidenceCite(BaseModel):
    fields: list[str]                 # which item fields this excerpt supports
    fragment_refs: list[str] = []     # refs from ReadDocument
    sheet: str | None = None; cells: str | None = None
    page: int | None = None; rows: str | None = None
    text: str                         # verbatim excerpt

class DraftItem(BaseModel):
    section_ref: str | None
    kind: Literal["operation", "balance_snapshot", "contract_terms", "unclassified"]
    type: str | None                  # operation type when kind == "operation"
    account_ref: str | None; counter_account_ref: str | None
    booked_on: str | None; value_on: str | None; document_date: str | None
    amount: str | None; currency: str | None
    asset_hint: str | None; quantity: str | None; price: str | None
    direction: Literal["in", "out"] | None
    external_id: str | None; description: str | None
    components: list[DraftComponent] = []   # gross / withholding / fee
    terms: DraftTerms | None = None         # for contract_terms
    reason: str | None = None               # required for unclassified
    evidence: list[EvidenceCite]

class DocumentDraft(BaseModel):
    schema_version: Literal["1"]
    document: DocumentInfo            # language, institution, period, number and date conventions
    sections: list[DraftSection]
    accounts: list[DraftAccount]      # document-local refs, resolved to account_id during review
    items: list[DraftItem]
    skipped_regions: list[SkippedRegion] = []
    carry_out: CarryContext | None = None
```

| `kind` | Effect after the owner confirms it |
|---|---|
| `operation` | Posted through `posting_handler.post_operation`, or linked to an existing fact |
| `balance_snapshot` | Recorded through `record_snapshot`. A reported blocked balance does **not** create a `restrict` operation. |
| `contract_terms` | Added as a terms version through `catalog.service.add_terms_version`. Expected income stays a contract term. |
| `unclassified` | Shown with its evidence and reason. The owner classifies it, fixes it, or skips it. |

### Agent

```python
extraction_agent = Agent(
    model,                       # from PORTLED_EXTRACTION__MODEL
    output_type=DocumentDraft,
    deps_type=ExtractionDeps,
    instructions=INSTRUCTIONS_V1,  # versioned text in imports/extraction/instructions.py
)
```

**Read-only tools.** The tools never touch the database. Their data is loaded under the owner's context before the run starts.

| Tool | Returns | Boundary |
|---|---|---|
| `read_fragments(refs)` | The text and locators of the requested fragments | Only refs that belong to this job's `ReadDocument`. Any other ref gets an error result. |
| `read_unit(n)` | One whole page or sheet window | Only this job's document |
| `search_catalog(query, kind)` | Matches among the owner's institutions, accounts and assets | Searches an in-memory `CatalogSnapshot` that was loaded under the owner's RLS context |

Prompt-injection posture and consent rules are described in [security.md](security.md#llm-data-handling-and-prompt-injection).

**What each attempt records** (`import_attempts`):
- file ID
- `schema_version`
- `instruction_version`
- `reader_version`
- model identifier
- coverage
- token usage
- outcome and reason code

### Model configuration

The default model is **Claude Opus 5.5** through PydanticAI's Anthropic provider (`pydantic-ai-slim[anthropic]`). The model is set in configuration, so any PydanticAI-supported provider can replace it.

| Setting | Default | Notes |
|---|---|---|
| `PORTLED_EXTRACTION__MODEL` | `anthropic:claude-opus-5-5` | A PydanticAI model string. The special value `controlled` selects the CI model. |
| `PORTLED_EXTRACTION__EFFORT` | `high` | Sent as `output_config.effort`. Claude Opus 5.5 defaults to `medium` when effort is not set, so the project sets it explicitly. Step 4.3's evaluation decides the final value. |
| `PORTLED_EXTRACTION__MAX_TOKENS` | `16000` | Per chunk. Raise it only together with streaming. |
| `PORTLED_EXTRACTION__REFUSAL_FALLBACK` | `true` | Enables Anthropic's server-side refusal fallback (see below). |
| `ANTHROPIC_API_KEY` | — | Provided from outside, never committed or baked into the image. |

**API constraints for Claude Opus 5.5** (checked against the current Anthropic API reference):
- **Thinking.** Thinking is always on, in adaptive mode. Do not send `thinking: {type: "disabled"}` or `budget_tokens`: both return `400`. Depth is controlled only through `effort`.
- **Sampling.** Sampling parameters (`temperature`, `top_p`, `top_k`) are rejected with `400`. Do not set them in PydanticAI model settings.
- **Tool choice.** Forced `tool_choice` (`any` or a named tool) is rejected with `400`. Structured output must therefore use native structured outputs (`output_config.format`) or `auto` tool choice.
  - At step 3.5, confirm that the installed PydanticAI version uses one of these for this model when `output_type=DocumentDraft` is given.
  - If it does not, wrap the type as `NativeOutput(DocumentDraft)`. That still satisfies the spec's `output_type` requirement.
  - Keep `DocumentDraft` flat so that it fits the limits on structured-output schema complexity.
- **Refusals.** A refusal comes back as HTTP 200 with `stop_reason: "refusal"`. Check `stop_reason` before reading the content.
  - With `PORTLED_EXTRACTION__REFUSAL_FALLBACK=true`, requests send the beta `server-side-fallback-2026-07-01` with `fallbacks: "default"`, passed through PydanticAI's extra request body or headers settings.
  - A refusal that survives the fallback fails the attempt with `model_refused`.
- **Prompt caching.** The cache matches on a prefix, in the order tools → system → messages.
  - Keep the tool definitions and `INSTRUCTIONS_V1` byte-identical across chunks: no timestamps or IDs in them, and tools always in the same order.
  - Put the chunk content and the carry context in the messages.
  - Mark the stable prefix for caching, and check `usage.cache_read_input_tokens` in the attempt's usage record.

### Controlled model in CI

In CI, `PORTLED_EXTRACTION__MODEL=controlled` selects a PydanticAI `FunctionModel` built in `imports/extraction/controlled.py` ([ADR-0012](decisions/0012-controlled-model-in-ci.md)). It:
1. reads a `document-key: <sha256>#<chunk_no>` marker from the prompt
2. optionally calls `read_fragments` once, so that the tool path is exercised
3. returns the recorded `DocumentDraft` JSON from `PORTLED_CONTROLLED_RESPONSES_DIR/<sha256>/<chunk_no>.json`

Unit tests use PydanticAI's `TestModel`, with `ALLOW_MODEL_REQUESTS = False` set for the whole test session. A real model is called only by the manual evaluation workflow ([testing.md](testing.md#extraction-quality-evaluation)).

## Validation checks

Python decides whether each value is supported by its source (`imports/core/checks.py`, `conventions.py`, `reconciliation.py`). Each item gets a list of issues, and each issue has a severity: **blocking** issues prevent a clear decision, **warnings** do not.

| Issue code | Severity | Check |
|---|---|---|
| `amount_not_in_excerpt` | blocking | The amount, parsed with the document's number conventions (decimal and thousands separators, minus sign or parentheses), must appear in the cited excerpt. For spreadsheets it must also equal the numeric cell value. |
| `date_not_in_excerpt` | blocking | The date, parsed with the document's date convention, must appear in the excerpt. |
| `currency_ambiguous` | blocking | The currency is missing, conflicts with the section context, or the symbol is ambiguous, such as `$`. |
| `currency_not_in_excerpt` | warning | The currency is inferred only from context, such as the section heading. |
| `sign_mismatch` | blocking | `direction` conflicts with the debit/credit column or the sign in the excerpt. |
| `classification_unverified` | warning | The `type` does not match the lexicon of the excerpt, for example "interest" or "процент". |
| `fee_mismatch` | blocking | Fees in the components don't match the fees in the excerpt. |
| `reconciliation_discrepancy` | blocking | For an (account, currency) pair in a section, opening + movements ≠ closing. The difference is shown. |
| `reconciliation_insufficient_data` | warning | There are no opening or closing totals, so the section cannot be reconciled. |
| `ocr_correction_unconfirmed` | blocking | The model's value differs from the OCR text, and re-running OCR on that bounding box at 2× DPI does not confirm it. |
| `evidence_missing` | blocking | A material field (amount, date, currency, type) has no evidence cited. |
| `account_unmapped` | blocking until mapped | The `account_ref` is not yet resolved to an `account_id`. |

When a check disputes a fragment, the model may get **one** bounded retry on that fragment alone, up to 10 per job. The retry's result is checked again like any other.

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

## Re-extraction

`POST /imports/{id}/reextract` takes `{expected_revision}`. It moves the job from `review` back to `queued` and creates a new attempt. When the new draft arrives, `imports/core/rediff.py` compares it with the previous items using a **fingerprint**: kind, type, resolved account, dates, amount, currency and the locator of the primary evidence.

| Situation | Result |
|---|---|
| Same fingerprint and same evidence | The earlier decision and edits are kept. |
| Same item, but a field or the evidence changed | The decision is cleared. The item goes back to review with `changed_since_revision`. |
| In the old draft but missing from the new one | Marked `withdrawn` and excluded from the commit. |
| Only in the new draft | Marked `pending`. |

A committed import cannot be re-extracted into a second posting. Re-extraction is refused after commit, and commit is protected against reposting.

## Privacy and diagnostics

- Originals, fragments and drafts are private to their owner, both through RLS and through the owner-scoped file layout.
- Logs and metrics carry IDs, stages, timings, token counts and reason codes. They never carry document text or model output ([security.md](security.md#logging-and-secrets)).
- External inference only happens when the owner has turned on cloud processing. Only the fragments the task needs are sent.

## Deferred: saved column mappings

Recurring spreadsheet layouts could skip the model by saving an approved column mapping with a **layout signature**: sheet names, a hash of the header row, and column types. Any of the following would send the section back to extraction:
- new columns
- unknown row types
- a reconciliation discrepancy

The spec says this optimisation comes after the end-to-end import of unfamiliar layouts. It is step 3.12, deferred beyond v1.
