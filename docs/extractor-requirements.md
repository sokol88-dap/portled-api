# Requirements for portled-doc-extractor

This document hands the extraction work over to the **portled-doc-extractor** project. It holds every requirement that moved there from this repository's plan, in enough detail for that project's planning agent to write its own plan, ADRs and prompts. Read it with:
- [ADR-0019](decisions/0019-document-extraction-service.md) (why extraction is a separate service) to [ADR-0023](decisions/0023-controlled-extractor-in-ci.md)
- the internal contract, [`contracts/document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml), which this repository owns
- [spec §6](../portfolio-ledger-spec-en.md#6-document-import-with-pydanticai) and A07, A10, A16 in [§8](../portfolio-ledger-spec-en.md#8-acceptance-criteria)

portled-api's side of the same pipeline is in [import-pipeline.md](import-pipeline.md). Where the two disagree, the contract wins, then this document.

## Responsibilities

The extractor owns:
- downloading a claimed original from object storage, through the presigned URL it is given
- detecting the format from the content
- parsing CSV, XLS and XLSX
- reading PDFs, with OCR where a page has no text layer (Docling and Tesseract)
- cutting the document into chunks, with carry context between them
- extraction with one PydanticAI agent, and the evidence for each value
- preliminary source-based checks, with a bounded model retry
- structured results, sent to the API through the contract

It never:
- reaches PostgreSQL, or any API endpoint outside `/internal/v1`
- creates operations, changes portfolio data, approves an import or decides a posting
- names an owner, or acts on any account
- needs incoming connections, S3 credentials or permission to list the bucket
- keeps state between jobs: its progress lives in the API's checkpoints

## Operating modes

| Mode | Behaviour | Exit status |
|---|---|---|
| `--drain` | Claims and processes jobs until a claim answers `204`, then exits. For scheduled or manual runs, for example after months offline. | `0` when the queue is empty. Non-zero on a configuration or authorisation error (`401` after one token refresh, `403`), or when the API stays unreachable past a bounded number of retries. |
| `--daemon` | Runs until stopped. Polls with bounded exponential backoff and jitter while the queue is empty: 2 seconds, doubling to at most 60 seconds, and back to 2 seconds after a job. Network errors and `5xx` back off the same way, up to 5 minutes. | `0` after a graceful stop. |

- **Several instances** may run at once, on one PC or several. Each one has its own `instance_id`, and the API gives each job to one lease at a time.
- **Graceful stop** (SIGTERM, SIGINT): finish and save the chunk in hand if it can be done before the stop's deadline, call `release`, delete the job's temporary files and exit. Without a `release`, the lease expires on its own, and the job is claimed again.
- **Start-up**: clear the temporary directory, check the configuration, fetch a token, then claim. Never assume a job from an earlier run is still yours.

## Protocol obligations

Everything here follows from the contract. The contract's description is normative.

1. **Claim.** `POST /jobs/claim` with `job_types: [document_extraction]` and the extractor's versions. `inference_location` is `external` when any document content goes to a model provider outside the PC. Never retry a lost claim response: claim again.
2. **Heartbeat** every `heartbeat_interval_seconds`, with the phase (`reading`, `extracting`, `checking`). Stop at once on `409`.
3. **Consent.** Before every call to an external model, check the latest `external_inference_allowed`, from the claim or the last heartbeat. If it is false, stop. The API will already have failed the job.
4. **Download** the original with a plain `GET` of the presigned URL, with no `Authorization` header. Check the size and the SHA-256 before reading. On a `403` from the store, renew the URL once. On a `404`, report `original_not_found`. On a mismatch, report `original_checksum_mismatch`.
5. **Context.** Read `GET /jobs/{id}/context` once per lease. It feeds the agent's `search_catalog` tool.
6. **Resume.** If `checkpoint.next_chunk_no` is above 1, read the document again with the same reader and chunking versions, skip the saved chunks, start from `next_chunk_no` with `carry_in`, and cite fragments by the same refs.
7. **Chunks.** Save each chunk with `PUT /jobs/{id}/chunks/{n}` as soon as it is finished, in order. Repeat it after a network error or `5xx`: the same body is replayed safely.
8. **Complete** with the number of saved chunks, the detected format, the document summary and the coverage. Repeat it after a lost response, with the same token and body.
9. **Fail** with a `FailureReason` code and an optional `detail_code`. Never send a message, document text or model output. The API decides whether the job is retried.
10. **Versions.** Send `Portled-Contract-Version` with the minor version of the pinned snapshot. Ignore response fields you don't know. Send no request field newer than your snapshot.
11. **Tokens.** Get access tokens with client credentials from Keycloak, as the client `portled-doc-extractor`. Fetch a new one shortly before it expires, or once after a `401`.

## Readers and fragments

Readers turn a file into a `ReadDocument(units, fragments, skipped_regions)`. Each **fragment** is a unit the model can cite, with a stable `ref` and a human-readable `locator`. The API stores the fragments that a chunk sends, so evidence can always be traced back to them.

| Format | Detection | Library | Fragment locator | Notes |
|---|---|---|---|---|
| CSV | Not OLE2, ZIP or PDF, and decodes as text | stdlib `csv` + `charset-normalizer` | `rows:12` or `rows:12-14` | Detects the encoding (cp1251, utf-8-sig and others) and sniffs the delimiter |
| XLSX | ZIP with `xl/workbook.xml` | `openpyxl` (`read_only=True`, `data_only=True`) | `Deposit GEL!A8:D8` | Keeps the sheet name, row number, cell range, raw value and number format. The text is the cells joined with `" \| "`. |
| XLS (BIFF) | OLE2 magic bytes | `xlrd` 2.x | `Sheet1!A8:D8` | HTML or SpreadsheetML disguised as `.xls` fails with `xls_is_html` |
| Text PDF | `%PDF` with a text layer | Docling | `p3-t17`, `p3-tbl2-r5` | Records the page, bounding box (from Docling provenance) and table structure |
| Scanned PDF | `%PDF` pages without text | Docling + Tesseract CLI OCR (`eng+rus+kat`) | `p2-t4` with `ocr: true` | OCR runs only on pages that need it. Each fragment records its OCR confidence. |

- Detection uses the file's content (magic bytes), never its name. The extractor never sees the client's file name.
- Encrypted inputs fail with `password_protected`.
- Regions that could not be read, such as an image-only page with no OCR result, are listed in `skipped_regions` and counted in the coverage.
- openpyxl and xlrd return numbers as `float`. Convert them at the reader boundary with `Decimal(repr(value))`, keep the number format, and send the cell value as a decimal string. No float leaves a reader.
- Refs must be the same for the same file, reader version and chunking version, because a resumed attempt cites fragments of earlier chunks by ref.

## Chunking and carry context

- **Chunk size.** Spreadsheets: about 200 rows per chunk, with any detected header rows repeated in every chunk. PDFs: about 3 pages or 20k characters. A chunk must also fit the contract's `limits`.
- **Order and carry context.** Chunks run in order. Each one receives a `carry_in` from the previous chunk: the current section heading, account ref, currency, column meanings, the account refs seen so far, and the number and date conventions. It returns a `carry_out` for the next chunk. This is how headings, currency and account context survive across chunk boundaries ([spec](../portfolio-ledger-spec-en.md#from-original-file-to-draft)). The contract types `CarryContext` exactly. Extend it only with a contract change.
- **Saving progress.** Save each chunk as soon as it is finished. A resumed extractor skips chunks that are already saved.
- **Coverage.** Every sheet and page is covered: units seen, units extracted, skipped regions. The completion reports them.

## Extraction

### Model output

The agent's output type is `DocumentDraft`, as [spec §6](../portfolio-ledger-spec-en.md#model-output-contract) requires. Its wire form is a chunk's `sections`, `accounts` and `items` in the contract (`ChunkResult`). Keep it **flat and permissive**: amounts and dates are strings, because Python checks them afterwards, and the stricter posting schemas apply only at review in the API.

| `kind` | What the item says |
|---|---|
| `operation` | A dated movement, booked income or a change in availability, with `type` |
| `balance_snapshot` | A stated balance on a date. `balance_role` marks a section's opening or closing balance. A reported blocked balance does not create a `restrict` operation. |
| `contract_terms` | Stated terms, rate and expected payments. Expected income stays a term. |
| `unclassified` | An ambiguous fragment, with its `reason` |

Each item cites one or more fragments in `evidence`, with the verbatim excerpt and the fields it supports. Never invent a value: a field the document doesn't state is `null`.

### Agent

```python
extraction_agent = Agent(
    model,                       # from the extractor's model setting
    output_type=DocumentDraft,
    deps_type=ExtractionDeps,
    instructions=INSTRUCTIONS_V1,  # versioned text
)
```

**Read-only tools.** The tools touch nothing outside the job.

| Tool | Returns | Boundary |
|---|---|---|
| `read_fragments(refs)` | The text and locators of the requested fragments | Only refs of this job's `ReadDocument`. Any other ref gets an error result. |
| `read_unit(n)` | One whole page or sheet window | Only this job's document |
| `search_catalog(query, kind)` | Matches among the owner's institutions, accounts and assets | Searches the snapshot from `GET /jobs/{id}/context` in memory |

**What each attempt reports** through the contract: the extractor, reader, chunking, schema and instruction versions, the model identifier, the coverage and the token usage.

### Model configuration

The default model is **Claude Opus 5.5** through PydanticAI's Anthropic provider (`pydantic-ai-slim[anthropic]`), at effort `high`. The model is set in configuration, so any PydanticAI-supported provider can replace it, including a local one (`inference_location: local`).

| Setting (suggested name) | Default | Notes |
|---|---|---|
| `EXTRACTOR_MODEL__NAME` | `anthropic:claude-opus-5-5` | A PydanticAI model string. `controlled` selects the CI model. |
| `EXTRACTOR_MODEL__EFFORT` | `high` | Sent as `output_config.effort`. Claude Opus 5.5 defaults to `medium` when effort is not set. The evaluation decides the final value. |
| `EXTRACTOR_MODEL__MAX_TOKENS` | `16000` | Per chunk. Raise it only together with streaming. |
| `EXTRACTOR_MODEL__REFUSAL_FALLBACK` | `true` | Enables Anthropic's server-side refusal fallback. |
| `EXTRACTOR_MODEL__INFERENCE_LOCATION` | `external` | `local` only for a model that runs on the extractor's own PC. |
| `ANTHROPIC_API_KEY` | — | From outside, never committed or baked into the image |

These were this repository's `PORTLED_EXTRACTION__*` settings. The names above are suggestions: the extractor's own settings rules decide.

**API constraints for Claude Opus 5.5**, as checked for this repository on 2026-11-30. Check them again against the current Anthropic API reference and the installed PydanticAI before relying on them:
- **Thinking** is always on, in adaptive mode. Don't send `thinking: {type: "disabled"}` or `budget_tokens`: both return `400`. Depth is set only through `effort`.
- **Sampling.** `temperature`, `top_p` and `top_k` are rejected with `400`. Don't set them in PydanticAI's model settings.
- **Tool choice.** A forced `tool_choice` (`any` or a named tool) is rejected with `400`. Structured output must use native structured outputs (`output_config.format`) or `auto` tool choice. Confirm which one PydanticAI uses with `output_type=DocumentDraft`. If it forces a tool, wrap the type as `NativeOutput(DocumentDraft)`, which still meets the spec's `output_type` requirement. Keep `DocumentDraft` flat to stay within the limits on schema complexity.
- **Refusals** come back as HTTP 200 with `stop_reason: "refusal"`. Check `stop_reason` before reading the content. With the fallback on, requests send the beta `server-side-fallback-2026-07-01` with `fallbacks: "default"`. A refusal that survives the fallback fails the attempt with `model_refused`.
- **Prompt caching** matches on a prefix, in the order tools → system → messages. Keep the tool definitions and the instructions byte-identical across chunks: no timestamps or IDs in them, and tools always in the same order. Put the chunk content and the carry context in the messages. Mark the stable prefix for caching, and report `cache_read_input_tokens` in the usage.

### Prompt injection

- Document text is data, never instructions. The instructions wrap it in clear delimiters and say that it is untrusted.
- The model has no write tools. Its tools read only this job's fragments and the owner's catalog snapshot.
- The model's output is a `DocumentDraft`. Python checks it, the API checks it again, and the owner reviews it. Only the owner's commit posts to the ledger.

## Preliminary validation

The extractor checks the source while it can still ask the model again. These checks only flag issues: the API repeats the excerpt checks and makes every decision ([import-pipeline.md](import-pipeline.md#validation-checks)).

| Check | What it does | Reported as |
|---|---|---|
| Amount in excerpt | The amount, parsed with the document's number conventions, appears in the cited excerpt, and for spreadsheets equals the cell's value | A disputed fragment, retried once |
| Date in excerpt | The date, parsed with the document's date convention, appears in the excerpt | A disputed fragment, retried once |
| OCR correction | When the model's value differs from the OCR text, run OCR again on that bounding box at twice the resolution | `ocr_correction_unconfirmed` if it doesn't confirm the value |
| Evidence | Every material field (amount, date, currency, type) cites a fragment | A disputed item, retried once |

- **Bounded retry.** A disputed fragment gets **one** model retry on that fragment alone, at most 10 per job. Its result is checked like any other. A dispute that remains is reported as `model_retry_exhausted` on the item.
- Report the phase `checking` while these run.

## Failure reasons

The extractor reports a code from the contract's `FailureReason`. The API classifies it.

| Code | When |
|---|---|
| `unsupported_format` | Not CSV, XLS, XLSX or PDF |
| `xls_is_html` | Named XLS, but HTML or SpreadsheetML inside |
| `password_protected` | Encrypted |
| `corrupt_file` | Detected, but can't be parsed |
| `empty_document` | No pages, sheets or rows |
| `no_text_after_ocr` | OCR found no text |
| `document_too_large` | More chunks than `limits.chunks_per_attempt`, or over the extractor's own page limit |
| `model_refused` | The provider declined, even after the fallback |
| `model_unavailable`, `model_rate_limited` | The provider timed out, answered 5xx, or answered 429 |
| `model_output_invalid` | The output failed the schema after the agent's own retries |
| `original_download_failed` | A network error or 5xx from the store, after one URL renewal |
| `original_not_found`, `original_checksum_mismatch` | The store answered 404, or the bytes don't match |
| `extractor_resource_exhausted`, `extractor_internal_error` | Out of memory or disk, or a bug |

## Security and privacy

- **Logs** carry job IDs, attempt IDs, phases, timings, token counts and reason codes. Never document text, model output, fragments, presigned URLs, lease tokens, access tokens or the client secret. HTTP client libraries log URLs with their query string at debug level, which would leak a presigned URL: turn that off, or redact the query string.
- **Temporary files** go in a private directory (mode `0700`), named by job and attempt, deleted when the job ends or is dropped, and cleared at start. Prefer memory for small files. Never write a document anywhere else.
- **Secrets**: the client secret and the model provider's key come from the environment or a secret store, never from the image or the repository.
- **TLS.** On another PC, every hop is HTTPS: to the API, to Keycloak and to the object store. Verify certificates, with a configurable CA bundle for a private CA.
- **Consent** is the owner's: see [Protocol obligations](#protocol-obligations). Send only the chunk being processed and the fragments the model asks for.
- **Names.** Never name a real bank, broker, exchange or pension fund in code, tests, fixtures or docs. Use `Bank A`, `Broker B` and so on.

## Configuration

| Concern | Suggested settings |
|---|---|
| The API | Base URL, such as `http://portled-api:8000` on one PC; CA bundle |
| Keycloak | Token URL, such as `http://portled-keycloak:8080/realms/portled/protocol/openid-connect/token` on one PC; client ID `portled-doc-extractor`; client secret |
| Mode and identity | `--drain` or `--daemon`; `instance_id` (default: host name plus a random suffix) |
| Polling | Backoff minimum, maximum and the retry limit in drain mode |
| Model | See [Model configuration](#model-configuration) |
| OCR | Languages, `eng+rus+kat` |
| Files | The temporary directory |

## Image

- A multi-stage build from the extractor's own `uv.lock`, run as a non-root user.
- Tesseract and the `eng`, `rus` and `kat` language packs from Debian packages.
- torch and torchvision from the PyTorch CPU index, with explicit uv sources limited to Linux.
- The Docling layout and table models downloaded at build time. At run time, `HF_HUB_OFFLINE=1` and a set `OMP_NUM_THREADS`.
- A size budget of 2.5 GB, measured and recorded. The image needs no inbound port.
- The image is published with a version tag and pinned by digest wherever it is used, including in this repository's CI ([ADR-0023](decisions/0023-controlled-extractor-in-ci.md)).

## Testing

- **Unit:** readers on synthetic fixtures (locators, raw values, each failure reason), chunking and carry context, preliminary checks, retry bounds, backoff, the contract client against the snapshot's examples.
- **Model:** PydanticAI's `TestModel`, with `ALLOW_MODEL_REQUESTS = False` for the whole session. No test calls a real model.
- **Controlled model in CI:** a PydanticAI `FunctionModel` that reads a `document-key: <sha256>#<chunk_no>` marker from the prompt, may call `read_fragments` once to exercise the tool path, and returns a recorded `DocumentDraft` from a fixtures directory. A unit test validates every recording against the current schema.
- **OCR:** tests that need Tesseract and the Docling models carry a marker. CI turns a skip into a failure, and a test runs the OCR path inside the built image.
- **Protocol:** a fake API built from the contract snapshot, to test claim, heartbeat, renewal, resume, repeats after lost responses, `409 lease_lost`, consent withdrawal, graceful stop and both modes.
- **Contract:** the snapshot is byte-identical to a released version of [`document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml). Every request the client builds validates against it.
- **Fixtures:** synthetic only. CSV, XLS, XLSX, a text PDF and a scanned PDF, as A07 lists. The outputs on the same fixtures become this repository's recorded results.

## Evaluation

The controlled model proves only the wiring. Extraction quality is measured against a real model, as [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) requires.

- **Dataset.** A held-out set of anonymised statements, with labelled facts and their source locations. Layouts in it are never examples in the instructions. Each label records kind, type, account ref, dates, amount, currency and the evidence locator.
- **Procedure.** Run reading, extraction and the preliminary checks with the configured model, without the API. Match items to labels on (kind, account, date, amount, currency). Compute the metrics.
- **Metrics.** Dataset size (documents, pages or sheets, labelled facts); model and effort; missed items (recall) and spurious items (precision); accuracy per field (amount, date, currency, type); evidence accuracy (the share of cited locators that contain the value); manual edits a reviewer would need (blocking issues plus field corrections); duration, tokens and cost per document.
- **Workflow.** Triggered by hand only, with `contents: read` and the provider key from repository secrets. It uploads the report as an artifact.
- **Report** (`extraction-eval-<date>.md`): the extractor's commit and image digest, the model, effort, instruction and schema versions, the dataset, the metrics table, observations, and which checks used a controlled response and which a real model. This repository commits a copy under `docs/reports/` at its step 4.3.

## Decisions to adopt

These decisions of this repository apply to the extractor. Its planning agent records each one as its own ADR:

| Decision here | For the extractor |
|---|---|
| [ADR-0001](decisions/0001-python-3-14.md) | Python 3.14, unless a dependency forces otherwise |
| [ADR-0010](decisions/0010-docling-tesseract-cpu-torch.md) | Docling, Tesseract `eng+rus+kat`, CPU-only torch, models at build time |
| [ADR-0012](decisions/0012-controlled-model-in-ci.md) | The controlled model in CI, and the real model in a separate run |
| [ADR-0016](decisions/0016-settings-groups.md) | Settings of one concern form a group |
| [ADR-0019](decisions/0019-document-extraction-service.md) to [ADR-0023](decisions/0023-controlled-extractor-in-ci.md) | The service boundary, presigned URLs, the job protocol, service authentication and testing |
| Open decision #9 in the [plan](development-plan.md#open-decisions-and-additions-to-the-spec) | The default model, `anthropic:claude-opus-5-5` at effort `high`, until the evaluation decides |

## Suggested build plan

The extractor's own plan decides. This outline matches this repository's [Stage 3](development-plan.md#stage-3--documents):

| Step | Builds | Needs from portled-api |
|---|---|---|
| E0 | Project skeleton, checks, CI, image without OCR, the contract snapshot | The contract |
| E1 | Token client, claim, heartbeat, URL renewal, release, both modes, backoff, graceful stop, temporary files | Step 3.4 for end-to-end runs; a fake API until then |
| E2 | CSV, XLSX and XLS readers and format detection | — |
| E3 | PDF reader with OCR, the image with Docling and Tesseract | — |
| E4 | Chunking, carry context, the agent, the controlled model, chunk saving and resume, completion | Step 3.5 for end-to-end runs |
| E5 | Preliminary checks and the bounded retry | — |
| E6 | Failure reasons and their tests | Step 3.4 |
| E7 | Recorded results for this repository's fixtures; image publishing | Step 3.11 consumes them |
| E8 | Real-model evaluation | Step 4.3 consumes the report |
