# Requirements for portled-doc-extractor

This document hands the extraction work over to the **portled-doc-extractor** project. It holds every requirement that moved there from this repository's plan, in enough detail for that project's planning agent to write its own plan, ADRs and prompts. Read it with:
- [ADR-0019](decisions/0019-document-extraction-service.md) (why extraction is a separate service) to [ADR-0024](decisions/0024-extractor-owned-source-checks.md) (which service checks what)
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
- every check of a value against the source, in any language, with a bounded model retry ([Source validation](#source-validation))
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
- The model's output is a `DocumentDraft`. Python checks it against the source, the API checks the structured data, and the owner reviews it. Only the owner's commit posts to the ledger.

## Source validation

The extractor alone verifies the values it sends against the source. The API stores the document's text and never interprets it: it checks structure, bounds, citations and arithmetic ([import-pipeline.md](import-pipeline.md#validation-checks), [ADR-0024](decisions/0024-extractor-owned-source-checks.md)). So a value the model invented and these checks miss reaches the owner's review with nothing to flag it, unless its section fails to reconcile.

**Languages.** Every rule below holds for a document in any language, and is tested at least in English, Russian and Georgian. A rule that needs words, such as a fee's or a withholding's, must not fail a correct document in a language it has no words for. Take the words from the document's own headings and labels, or have the model name them, and check that they stand in the source. When a rule can't be applied, that is a dispute to report, never a silent pass and never a guess.

**Outcome of each check.** A value the source supports is sent as it is. A disputed one is retried once, and then reported ([Bounded retry](#bounded-retry-and-reporting)).

### Evidence

- Every material field the item states (type, dates, amount, currency, direction, components, terms) has a citation that names it. The API blocks an item that lacks one. The quantity and the price are cited too.
- An excerpt is copied verbatim from one fragment, in the document's own language and script. Never translate it, normalise its spaces or digits, or join two fragments. The API looks it up character for character.
- An excerpt cuts no word, number or date, signs included: `45.50 | GEL` quoted from `-145.50 | GEL`, or `₾45.50` from `-₾45.50`, supports nothing.
- A citation supports only the fields it names. An amount the direction's excerpt shows is no evidence of the amount.

### Amounts and numbers

- Read a number with the conventions of the chunk its fragment came from: the decimal and thousands separators, and the negative style. A later chunk's conventions never apply to an earlier fragment.
- Never guess. Text the conventions can't read in exactly one way gives no value, such as `1.234` where a point separates both decimals and thousands.
- Compare values exactly, as decimals, with no step that rounds and never through a float.
- A number that `%` follows, after spaces or not, is a rate, never money.
- Digits joined by points, commas, apostrophes or horizontal spaces of any kind are one run, wherever the first digit stands, after punctuation or a currency's code too. Each number of the run must be one the convention reads whole, or no part of it is an amount: `-1  234.50` never gives 234.50. A decimal part ends a number, so `45.50  954.50` is two. A date joins no run.
- A date of the convention, such as `20261112` in a YMD document, is no amount. Neither is a number in a label, such as the `41` of `Term deposit 41`.
- A fee's or a withholding's number is not the item's amount, unless the item is that fee or tax.

### Signs and direction

- **Every operation that moves a balance needs a `direction`.** The API never infers one. Without it the operation is not counted, and its section can't be reconciled.
- Only the marker the negative style declares, next to its number, makes an amount negative. Any other sign leaves it unclear, never positive: a dash other than `-` and `−` (U+2212), a sign apart from its number behind spaces, a currency's symbol or its code, a parenthesis without its pair, `±`, or any sign beyond the one the number takes.
- A column that means only debit gives `out`, and only credit `in`, whatever the negative style. A minus in a credit column contradicts it. A column with more than one meaning gives no direction.
- A balance keeps the sign its own column or its number shows.
- The direction must agree with every sign the evidence shows. Send `direction: null` when the source leaves it unclear, never a guess, because the API counts whatever direction it gets.

### Items and legs

- An item moves **one account in one currency**, so an exchange and a transfer inside the document have two legs, and two items.
- **Send each leg once, however many rows show it.** Many statements list a transfer under both accounts, and each row names the other one. That is still two items, not four. Each cites the row in its own account. When only one row shows both legs, both items cite that row.
- **Cite the row for each leg's `amount`, or `quantity`, and send its `external_id`.** The API joins two legs only where one reference or one single row proves it, or two transfer legs name each other ([Joining two legs](import-pipeline.md#joining-two-legs)). Otherwise the owner chooses the pair.
- **Each leg names its own section**, the one of its account and currency, not the section of the row it was read from. Send `section_ref: null` if the document has no such section. A section that holds several currencies has `currency: null`, or its items in the others are `currency_ambiguous`.
- An exchange is two `fx` items: one `out` in the currency given, and one `in` in the currency received. With only one of them, the other currency's balances don't add up, and a correct statement gets a blocking discrepancy.
- A transfer between two accounts of the document is two `transfer` items, one for each account, each naming the other in `counter_account_ref`. A transfer to an account outside the document is one.
- State a fee once, on the leg it was charged to.

### Dates

- Read a date with the date convention of its fragment's chunk. A two-digit year names no date.
- `booked_on` and `value_on` each come from their own column, where the document has both.

### Columns and stored cell values

- Read each value only in a column that may hold it by its declared meaning. A column with no declared meaning may hold any value.
- In a spreadsheet, a value must equal what its cell stores, not only what it shows: amounts with their sign, dates, currencies, fees, rates and payments. In a debit or credit column the cell stores the unsigned amount.
- A cell that shows a value and stores another, or stores none, supports nothing. A date cell shown as `####`, blank or with a two-digit year doesn't show its date.
- A rate's cell may store it as a fraction formatted as a percentage.
- Place the parts of a row by their cells' coordinates. A row whose parts can't be placed supports nothing.

### Currencies

- The currency is the one the amount's own row shows, by an ISO 4217 code or by a symbol or word that only one currency uses, or else its section's or its account's.
- A symbol several currencies use, such as `$`, `¥`, `£` or `kr`, names none. Three capitals that are no ISO 4217 code, such as `ATM`, name none either, and nor do the codes `XXX` (no currency) and `XTS` (testing). Never send one of them for a currency you can't tell.
- A currency that the amount's own row contradicts is a dispute, whatever another citation shows. What a fee's clause says is the fee's currency, not the amount's.
- Send `currency: null` when the source leaves it unclear, never a guess. The API then raises `currency_ambiguous`, and doesn't count the item.

### Types

- The item's `type` must agree with what the document calls the row, in its own language. A row that names another type is a dispute, apart from the refunds and reversals below.
- The ledger books most types one way only, and the API raises `sign_mismatch` for the other way: `cash_in`, `interest`, `dividend` and `sell` are `in`, and `cash_out`, `buy`, `fee` and `tax_withheld` are `out`. The direction is that of the amount, so a purchase is `out` though the units come in.
- **Refunds and reversals.** Send a refunded fee or tax as `cash_in`, and interest or a dividend that is charged or reversed as `cash_out`, whatever word the row uses. That is no dispute about the type. The `description` keeps the row's own words, so the owner sees what it was.
- **Cancelled trades.** Send a cancelled purchase or sale as `kind: unclassified`, with a `reason` that says so. It takes back units as well as cash, and no type does that. This is no dispute either: the API raises no `sign_mismatch`, counts the item in no ledger, and leaves the decision to the owner.

### Fees, withholdings and components

- The fees and withholdings that the item's evidence states must be its `fee` and `withholding` components, by amount, currency and number of times. One left out is a dispute, because the API can't see it in the text.
- Each component is shown by a number of its own that its own role states: a gross, a tax or a fee. One number is never two components, and a number labelled as the net is never a gross or a deduction.
- A deduction whose sign or currency is unclear matches no component.
- An excerpt that stops before a fee's currency still states the fee, in the currency its fragment writes.
- Send income as its net, with its gross and every deduction as components. The API counts it once when they add up.

### Contract terms

- The terms' evidence shows each of their dates, their rate followed by `%`, and each expected payment's due date, amount and currency, with the signs the evidence shows.
- Each payment's amount is bound to its own due date and currency by the row's layout, and each shown amount serves one payment. A payment borrows nothing from another.
- An amount or a date among other words, in a part of its own, binds no other part's.

### OCR

- When the model's value differs from the OCR text, run OCR again on that bounding box at twice the resolution. Report `ocr_correction_unconfirmed` if that doesn't confirm the value, and send the value as [Bounded retry and reporting](#bounded-retry-and-reporting) says for a dispute, so that the API doesn't count it.

### Required cases

The final review of portled-api's step 3.6.1 left these six findings open. That repository closed them by no longer reading text, so they are the extractor's to get right. Each needs a test of the case and of a valid layout beside it, in English, Russian and Georgian where it has words.

| # | Case | Required result |
|---|---|---|
| 1 | **Extra adjacent signs.** `45.50+-` with a minus-sign convention, `45.50--` with a trailing minus, or `-45.50+`. | The sign is unclear: a dispute, never +45.50 or -45.50. `-45.50`, `+45.50` and, with a trailing minus, `45.50-` stay valid. |
| 2 | **Grouped runs after punctuation.** `Refund,1  234.50 GEL` or `Refund '1  234.50 GEL'` for an amount of 234.50, also when only the suffix is cited. | The run is read whole, so 234.50 is not supported. `1,234.50` in a convention that declares the comma stays valid. |
| 3 | **Several words for one role.** `Commission fee 2.00 USD` with only `fee 2.00` cited, or `tax withheld 4.50 GEL` with only `withheld 4.50 GEL` cited. | The fee or withholding is stated once, whichever of its words the excerpt quotes. With the component it is supported, and without it a dispute. |
| 4 | **Payments across lines.** `Effective 01.12.2026`, and on the next line `Interest 20.00 GEL on 01.01.2027`. | A due date and an amount bind only within their own line. A payment due on 1 December is a dispute, and one due on 1 January is supported. |
| 5 | **Income contradicted by its own row.** `Interest gross 50.00 GEL, net 45.50 GEL`, also with `less tax 4.50 GEL`, claimed as a credit of 50.00, with or without a gross component. | The row's net decides the credit: 50.00 is a dispute. 45.50 with a gross of 50.00 and a withholding of 4.50 is supported, and so is a plain credit whose row states no net or deduction. |
| 6 | **Another row's currency.** One text fragment holds `30.11.2026 \| Interest \| 2.15 \| GEL` and, on the next line, `29.11.2026 \| Interest \| 6.00 \| USD`. | The amount's currency is read in its own line, all of it, with LF or CRLF line ends and in either order. The GEL interest is supported. Another currency in the same line stays a dispute. |

**Reference cases.** portled-api tested most of the rules above before it stopped reading text. Read `tests/unit/imports/test_checks.py`, `test_conventions.py` and `test_reconciliation.py` of that repository at commit `a0ab25b`, as cases to cover, in English and Russian. Never import that repository's code, and don't copy its word lists as the way to support a language.

### Bounded retry and reporting

- A disputed fragment gets **one** model retry on that fragment alone, at most 10 per job. Its result is checked like any other.
- A dispute that remains is reported on the item as `model_retry_exhausted`, with the `fields` in dispute and a `detail_code` of the extractor's own that says why, such as `amount_unsupported` or `fee_not_a_component`.
- The API stores the issue as reported, and it blocks a clear decision. It doesn't change what the API counts, so a disputed value must not be sent in a form the API would count. The same holds for a value reported as `ocr_correction_unconfirmed`:

  | In dispute or unconfirmed | Send | What the API then does |
  |---|---|---|
  | An operation's direction | `direction: null` | Leaves the operation uncounted, and its section with insufficient data |
  | An operation's amount | The amount as read, with `direction: null` | The same |
  | A component, or a fee or withholding the row states and no component matches | The components the source supports, with `direction: null`. Leave out one whose currency is unclear, because the contract has no `null` for it. | The same |
  | Whether an operation moves a balance, such as `cash_out` or `restrict` | `type: null` and `direction: null` | The same |
  | A currency | `currency: null` | Raises `currency_ambiguous`, and counts the item in no ledger |
  | A balance's amount | `amount: null` | Leaves the balance uncounted, and its section with insufficient data |
  | A balance's date | `booked_on: null` | Can't tell the balance from another of its role, so two that differ are a conflict |

  The excerpt still shows the owner what the document says.
- An uncertain column meaning is `ambiguous_layout`.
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

- **Unit:** readers on synthetic fixtures (locators, raw values, each failure reason), chunking and carry context, [source validation](#source-validation) with its required cases in English, Russian and Georgian, retry bounds, backoff, the contract client against the snapshot's examples.
- **Model:** PydanticAI's `TestModel`, with `ALLOW_MODEL_REQUESTS = False` for the whole session. No test calls a real model.
- **Controlled model in CI:** a PydanticAI `FunctionModel` that reads a `document-key: <sha256>#<chunk_no>` marker from the prompt, may call `read_fragments` once to exercise the tool path, and returns a recorded `DocumentDraft` from a fixtures directory. A unit test validates every recording against the current schema.
- **OCR:** tests that need Tesseract and the Docling models carry a marker. CI turns a skip into a failure, and a test runs the OCR path inside the built image.
- **Protocol:** a fake API built from the contract snapshot, to test claim, heartbeat, renewal, resume, repeats after lost responses, `409 lease_lost`, consent withdrawal, graceful stop and both modes.
- **Contract:** the snapshot is byte-identical to a released version of [`document-extraction-v1.yaml`](contracts/document-extraction-v1.yaml). Every request the client builds validates against it.
- **Fixtures:** synthetic only. CSV, XLS, XLSX, a text PDF and a scanned PDF, as A07 lists. The outputs on the same fixtures become this repository's recorded results.

## Evaluation

The controlled model proves only the wiring. Extraction quality is measured against a real model, as [spec §8](../portfolio-ledger-spec-en.md#8-acceptance-criteria) requires.

- **Dataset.** A held-out set of anonymised statements, with labelled facts and their source locations. Layouts in it are never examples in the instructions. Each label records kind, type, account ref, dates, amount, currency and the evidence locator.
- **Procedure.** Run reading, extraction and the source validation with the configured model, without the API. Match items to labels on (kind, account, date, amount, currency). Compute the metrics.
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
| [ADR-0019](decisions/0019-document-extraction-service.md) to [ADR-0024](decisions/0024-extractor-owned-source-checks.md) | The service boundary, presigned URLs, the job protocol, service authentication, testing, and the ownership of the source checks |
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
| E5 | [Source validation](#source-validation) and the bounded retry | — |
| E6 | Failure reasons and their tests | Step 3.4 |
| E7 | Recorded results for this repository's fixtures; image publishing | Step 3.11 consumes them |
| E8 | Real-model evaluation | Step 4.3 consumes the report |
