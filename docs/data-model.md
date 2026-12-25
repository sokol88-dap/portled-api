# Data model and isolation

This document defines the physical PostgreSQL schema that implements the logical entities in [spec §3](../portfolio-ledger-spec-en.md#3-data-model). It also defines the owner isolation required by [How PostgreSQL separates portfolios](../portfolio-ledger-spec-en.md#how-postgresql-separates-portfolios).

## Conventions

| Topic | Rule |
|---|---|
| Schema | Every table lives in schema `portled`, which the migrator owns. SQLAlchemy uses schema-qualified names, so runtime roles need no `search_path`. |
| IDs | `uuid` values in UUIDv7 format, generated in Python with `uuid.uuid7()`. The column default is `uuidv7()`. They are time-ordered, so they also work as the cursor tie-breaker ([ADR-0003](decisions/0003-uuidv7-ids.md)). |
| Ownership | Every table that holds private data has `owner_id uuid NOT NULL REFERENCES users(id)`, `UNIQUE (owner_id, id)`, and row policies. |
| References | References between private tables are **composite**. For example, `FOREIGN KEY (owner_id, account_id) REFERENCES accounts (owner_id, id)`. This applies to both legs of a transfer, to lot allocations and to evidence links. `tests/integration/db/test_schema_conventions.py` reads every foreign key between two tables with an `owner_id` from the catalog, and fails on one that leaves `owner_id` out. |
| Indexes | Secondary indexes start with `owner_id`. The documented exceptions find rows before any owner context exists: the unique index on `users (identity_issuer, identity_subject)`, the claim index on `import_jobs (job_type, next_claim_at, id)`, and the unique index on `job_leases (token_sha256)`. |
| Quantities, amounts, prices | `NUMERIC(38,18)`: 20 integer digits and 18 decimals, which covers ETH down to wei. The API rejects input that would need more precision (`422 scale_exceeded`). Without that check, PostgreSQL would silently round it. `tests/integration/db/test_schema_conventions.py` lists every `NUMERIC` column with its precision. |
| Rates | `NUMERIC(12,8)` together with an explicit `rate_unit`. |
| Dates | Business dates are `date`, the calendar date stated in the source. Timestamps are `timestamptz`, stored in UTC. A `recorded_at` or `created_at` defaults to `now()`, the start of the transaction, so the rows one command writes share it. A balance snapshot's `recorded_at` is the exception: it is the time the row is written ([ledger](#ledger)). |
| Immutability | Ledger history is append-only. Revisions, movements and balance snapshots are never updated in place, except for the `is_current` flag on movements. The API role has no `DELETE` on ledger tables. One migration rewrote history once: revision 0013 set `lot_status` on the legs posted before lots existed ([operations.md](operations.md#upgrading-to-lots)). |
| Unknown values | Stored as `NULL`, together with a status column (for example `cost_status = 'unknown'`). A known zero is stored as `0`. |

Two shared reference tables carry no owner and no RLS. Runtime roles can only read them:
- `ref_currencies (code, name, minor_units)`
- `ref_countries (code, name)`

The baseline migration seeds both from CSV files shipped inside the package (`src/migrations/data/`), so a migration never needs the network:

| Table | Source | Rows |
|---|---|---|
| `ref_currencies` | ISO 4217 list one, published 2026-09-17 by SIX Group, the maintenance agency. `minor_units` is `NULL` where the list says "N.A.", as for gold (`XAU`). | 178 |
| `ref_countries` | ISO 3166-1 alpha-2 codes and short names from Debian `iso-codes` v4.20.1 (`data/iso_3166-1.json`). | 249 |

These files belong to the baseline revision. A newer list arrives in a new revision; the files are never edited in place.

## Tables

The tables below show the full design. A table is created with only the columns its first step uses. Each later step adds the columns it needs in its own migration ([development-plan.md](development-plan.md)).

### Users

Credentials, sessions and tokens live in Keycloak's own database, which Portled never reads ([ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)). Portled keeps one table about people:

| Table | Key columns | Notes |
|---|---|---|
| `users` | `id`, `identity_issuer`, `identity_subject`, `legacy_login` UNIQUE, `status` (`active` \| `disabled`), `created_at`, `disabled_at` | `id` is the `owner_id`. The RLS policy compares `id`. `(identity_issuer, identity_subject)` is UNIQUE across all owners, and a CHECK keeps both set or both `NULL`. A user from before revision 0006 has no identity until an administrator links one, and keeps its old normalised login in `legacy_login` only to be told apart ([operations.md](operations.md#upgrading-to-keycloak)). No credential of any kind is stored. |

### Catalog

| Table | Key columns | Notes |
|---|---|---|
| `owner_settings` | `owner_id` PK, `display_currency`, `goal_currency`, `spending_currency`, `spending_country`, `allow_cloud_processing`, `updated_at` | One row per owner, created with the user on its identity's first request ([security.md](security.md#local-users)). Currency columns reference `ref_currencies`, and `spending_country` references `ref_countries`. `allow_cloud_processing` defaults to `false`. Each change sets `updated_at` to the database's clock when it writes the row (`clock_timestamp()`), so the latest change has the latest time. |
| `institutions` | `owner_id`, `id`, `name`, `type` (`bank` \| `broker` \| `exchange` \| `pension_provider` \| `other`), `country_code` | `country_code` references `ref_countries`. The API calls it `country`. |
| `accounts` | `owner_id`, `id`, `institution_id` NULL, `kind` (`bank` \| `term_deposit` \| `wallet` \| `exchange` \| `brokerage` \| `pension`), `label`, `tracking_mode` (`ledger` \| `snapshot`), `custody_country` NULL, `opened_on` NULL, `closed_on` NULL, `allow_negative` | `institution_id` may be NULL only for a self-custody wallet, or for a pension account whose provider is unknown: a CHECK refuses it for any other kind. Another CHECK keeps `closed_on ≥ opened_on`. `(owner_id, institution_id)` references `institutions (owner_id, id)`. `custody_country` references `ref_countries`. Renaming changes only `label`. `allow_negative` defaults to `false` ([accounting.md](accounting.md#invariants)). |
| `account_currencies` | `owner_id`, `id`, `account_id`, `currency_code` | Holds the currencies of a multicurrency account, one row each, unique on `(owner_id, account_id, currency_code)`. `(owner_id, account_id)` references `accounts (owner_id, id)`, and `currency_code` references `ref_currencies`. |
| `assets` | `owner_id`, `id`, `asset_class` (`fiat` \| `security` \| `crypto`), `name`, `fiat_code` NULL, `display_scale` | A CHECK keeps `fiat_code` set exactly for a fiat asset, and it references `ref_currencies`. A partial unique index on `(owner_id, fiat_code)` means each owner gets one fiat asset per currency, which `ensure_fiat_assets` creates on first use ([api.md](api.md#assets)). |
| `asset_identifiers` | `owner_id`, `id`, `asset_id`, `scheme` (`isin` \| `ticker` \| `contract`), `value_normalized`, `exchange` NULL, `network` NULL | A CHECK keeps `exchange` set exactly for a ticker and `network` exactly for a contract. Unique per owner on `(scheme, value_normalized, exchange, network)`, with `NULLS NOT DISTINCT`, so an ISIN is unique too. Values are in canonical form (`catalog/core/identifiers.py`). `(owner_id, asset_id)` references `assets (owner_id, id)`. A display name is never used to merge assets. |
| `deposit_terms` | `owner_id`, `id`, `account_id`, `effective_on`, `maturity_on` NULL, `rate`, `rate_unit` (`percent_per_year`), `compounding` NULL (`none` \| `daily` \| `monthly` \| `quarterly` \| `annually`), `top_ups` NULL, `renewal` NULL (`none` \| `automatic`), `early_withdrawal` NULL (`allowed` \| `with_penalty` \| `not_allowed`), `notes` NULL, `source_kind` | Only a `term_deposit` account has terms, which the service checks under the account's lock: a CHECK can't see the account's kind. Unique on `(owner_id, account_id, effective_on)`, which also finds an account's versions. The version in effect on date D is the latest one with `effective_on ≤ D` (`catalog/core/deposit_terms.py`). Terms sent again for a date replace that version in place. `(owner_id, account_id)` references `accounts (owner_id, id)`. `source_kind` (`manual` \| `import`) says whether the owner or an import stored the version last: a later change by hand sets it back to `manual`. Revision 0024 added it, and gives every earlier version `manual`. |
| `deposit_expected_payments` | `owner_id`, `id`, `terms_id`, `due_on`, `amount`, `currency_code`, `kind` (`interest` \| `principal`), `source` | Expected payments stated in the contract, such as A01's 80 GEL. **These never create movements.** `(owner_id, terms_id)` references `deposit_terms (owner_id, id)`, and `currency_code` references `ref_currencies`. A replaced version's payments are deleted with it and the new ones inserted. `source` is the ID of the import that stated the payment, as text, or `manual`. Revision 0024 added it, and it is replaced with its version. |

### Ledger

| Table | Key columns | Notes |
|---|---|---|
| `operations` | `owner_id`, `id`, `type`, `current_revision`, `status` (`active` \| `voided`), `occurred_on` | `occurred_on` is the chronological sort key, with `id` as the tie-breaker. It is the date of the current revision's earliest leg (`PostingPlan.occurred_on`). The row follows its current revision: a replace updates `type` and `occurred_on` together with `current_revision`. A void sets `status` to `voided` and keeps `type` and `occurred_on`, because it has no leg. A deferred foreign key on `(owner_id, id, current_revision)` makes that revision exist by `COMMIT`. Indexed on `(owner_id, occurred_on, id)` since revision 0026: `GET /operations` reads it in both directions, one for each [order](api.md#pagination). |
| `operation_revisions` | `owner_id`, `id`, `operation_id`, `revision`, `kind` (`original` \| `replace` \| `void`), `type`, `payload jsonb`, `reason`, `document_date`, `recorded_at timestamptz`, `source_kind` (`manual` \| `import`), `import_job_id` NULL | Unique on `(owner_id, operation_id, revision)`. The original revision is never altered. `reason` is the correction's, and `NULL` on the original. A void's `type` is the type it voids, and its `payload` is `{}`. `document_date` is the imported document's, if it states one. `source_kind` and `import_job_id` say which import wrote the revision, and a CHECK sets `import_job_id` exactly for `import`. Revision 0024 added both, and gives every earlier revision `manual`. |
| `movements` | `owner_id`, `id`, `operation_id`, `revision_id`, `leg_no`, `holder_kind` (`account` \| `transit`), `account_id` NULL, `asset_id`, `bucket` (`available` \| `blocked` \| `in_transit`), `quantity` (signed), `effective_on`, `role` ([leg roles](accounting.md#leg-roles)), `is_current`, `lot_status` (`unresolved` \| NULL) | `lot_status` is `unresolved` on a leg that carries non-fiat units no lot was named for, and a CHECK allows no other value ([accounting.md](accounting.md#lots-and-cost-lineage)). Revision 0013 marked the legs written before lots existed. CHECK `(holder_kind = 'account') = (account_id IS NOT NULL)`. Partial index on `(owner_id, account_id, asset_id, effective_on) WHERE is_current`. Indexed on `(owner_id, operation_id)` since revision 0024. Has composite FKs to accounts, assets and revisions. The revision key includes `operation_id`, so a leg can't name another operation's revision. |
| `operation_components` | `owner_id`, `id`, `revision_id`, `component` (`gross` \| `withholding` \| `fee`), `amount`, `asset_id`, `account_id` NULL, `booked_movement_id` NULL | The disclosed breakdown of income, kept alongside the single net posting. A component is never rewritten: a later booking of it is recorded in `operation_links`. Indexed on `(owner_id, booked_movement_id)` since revision 0026, as a leg's components are read. |
| `operation_links` | `owner_id`, `id`, `operation_id`, `revision_id`, `related_operation_id`, `component_id` NULL, `relation` (`booked_separately`) | Links a separately booked `fee` or `tax_withheld` to its related operation. `component_id` names the related operation's component that the booking matches. Each revision of the charge that names a related operation has its own link, and a link counts while its revision is the charge's current one ([accounting.md](accounting.md#related-operations)). The revision key includes `operation_id`, so a link can't name another operation's revision. A CHECK allows only the `relation` values listed. Revision 0015 added `revision_id` and the CHECK, and gives a link kept through its downgrade its operation's current revision. |
| `operation_sources` | `owner_id`, `id`, `operation_id`, `account_id`, `source_system`, `external_id` | Unique on `(owner_id, account_id, source_system, external_id)`. Indexed on `(owner_id, operation_id)` since revision 0024. These stable external IDs drive matching. The first operation to have an ID at an account keeps it. |
| `lots` | `owner_id`, `id`, `asset_id`, `origin_operation_id`, `acquired_on`, `original_quantity`, `cost_amount` NULL, `cost_currency` NULL, `fee_amount` NULL, `cost_status` (`known` \| `unknown` \| `partial`) | A lot is never split. See [ADR-0007](decisions/0007-unsplit-lots-with-allocations.md). `cost_currency` references `ref_currencies`. The cost columns are the only ones the API may update, when later evidence fills in an unknown cost. |
| `lot_allocations` | `owner_id`, `id`, `movement_id`, `lot_id`, `asset_id`, `quantity` (signed), `basis` (`explicit` \| `single_candidate` \| `import`) | Moves part of a lot between holders. Composite FKs point to the movement and to the lot, and each includes `asset_id`, so the movement and the lot hold the same asset. Indexed on `(owner_id, movement_id)` and `(owner_id, lot_id)`, as a leg's lots and a lot's portions are read. |
| `balance_snapshots` | `owner_id`, `id`, `account_id`, `asset_id`, `observed_on`, `quantity`, `available`, `blocked`, `restricted`, `in_transit` (each NULL when not stated), `purpose` (`opening` \| `statement`), `document_date`, `source`, `source_kind`, `supersedes_id` NULL UNIQUE, `reason`, `recorded_at`, `import_job_id` NULL | Immutable. A row counts as *active* while no other row supersedes it. At most one active `opening` may exist per (account, asset). A partial unique index can't enforce that, because activeness depends on other rows. Instead, recording a snapshot locks its account, so the writers of an account's snapshots take turns ([accounting.md](accounting.md#recording-snapshots)). `UNIQUE (owner_id, supersedes_id)` lets a row be superseded once, and only by a row of the same account and asset. `source` is the text that says where the figure comes from, such as the statement; revision 0014 added it, and gives a row kept through its downgrade the source `unknown`. `recorded_at` is set as the row is written, under its account's lock (`clock_timestamp()`), not at the start of the transaction, so it follows the order observations are written in. A demoted opening's copy keeps the opening's `recorded_at`. Revision 0014 also indexes `(owner_id, account_id, asset_id)`, which every posting reads its holdings' active openings by. `source_kind` and `import_job_id` are as on `operation_revisions`. A demoted opening's copy keeps the opening's, and gets a copy of each of its `evidence_links`. |
| `quotes` | `owner_id`, `id`, `asset_id`, `quote_currency`, `quoted_on`, `price`, `source`, `recorded_at` | `price` is the price of one unit of `asset_id`, expressed in `quote_currency`. FX rates follow the same direction. `quote_currency` references `ref_currencies`. |
| `idempotency_keys` | PK `(owner_id, method, resource, key)`, `id`, `fingerprint bytea`, `status_code` NULL, `response jsonb` NULL, `created_at` | Written in the same transaction as the command ([ADR-0013](decisions/0013-idempotency-in-write-transaction.md)). `status_code` and `response` stay `NULL` until the command has run, and a CHECK sets them together. `id` carries the `UNIQUE (owner_id, id)` every private table has. |

### Imports

These tables arrive in Stage 3, each with the step that first uses it ([development-plan.md](development-plan.md#stage-3--documents)), and so do their columns. Every one of them is private, with `owner_id`, `UNIQUE (owner_id, id)`, composite foreign keys and the row policy.

- **Step 3.3** adds `import_jobs.current_lease_id` and `current_attempt_id`, the claim index, `job_leases` without `progressed`, `end_digest` and `end_response`, and `import_attempts` with `owner_id`, `id`, `job_id`, `attempt_no`, `file_id`, `status` and `started_at`.
- **Step 3.4** adds `technical_failures` and `last_failure_code`, the lease's `duration_seconds`, `progressed`, `end_digest` and `end_response`, and the attempt's `inference_location`, which a heartbeat and a URL renewal check consent by. Attempts made before it are taken as `external`.
- **Step 3.5** adds the rest of the attempt's versions, `checkpoint_key`, `finished_at`, `coverage`, `usage` and `sections`, `stored_files.detected_format`, and the tables `import_chunks`, `document_fragments`, `import_account_refs`, `evidence_refs` and `draft_items` with `owner_id`, `id`, `job_id`, `attempt_id`, `seq`, `chunk_no`, `section_ref`, `kind`, `type`, `account_ref` and `fields`. The versions and the key are NULL for attempts made before it, which no claim resumes. The runtime role may only read and insert the five tables. The attempt's `status` and `finished_at` are its outcome, and a failed one's reason is the job's `failure_reason`, so the attempt keeps no `outcome` or `reason_code` of its own.
- **Step 3.6** adds `draft_items.issues`, a JSON array ([import-pipeline.md](import-pipeline.md#validation-checks)). Revision 0021 gives the items written before it an empty one, and a job that step 3.5 left at `checking` stays there. The column has no default, so every completion writes its items' issues itself.
- **Step 3.7** adds `draft_items.candidates`, a JSON array, and `proposed_decision`, a JSON object or `NULL` ([import-pipeline.md](import-pipeline.md#what-is-stored)), and `evidence_links`, with the targets matching reads: `operation_id`, `balance_snapshot_id` and `deposit_terms_id`. Revision 0022 gives the items written before it no candidate and no proposal, and `candidates` has no default either. The runtime role may update only those two columns of `draft_items`, and only read and insert `evidence_links`, which the import commit of step 3.9 writes.
- **Step 3.8** adds `import_jobs.revision`, and to `draft_items` the owner's `edits`, `status` and decision: `decision`, `decision_target_id`, `decision_with_item_id`, `decision_reason`, `decided_revision` and `adopt_as_opening` ([import-pipeline.md](import-pipeline.md#review)). Revision 0023 puts the imports written before it at revision 1, and leaves their items without edits or a decision. Their defaults say the same of a new item, so only review writes these columns, and from step 3.9 the commit, which stores the decision of each item whose proposal it accepts. The runtime role may update them, `draft_items.issues` and `import_account_refs.mapped_account_id`, and no other column more than before. `result_target_id` arrives with the step that uses it.
- **Step 3.9** adds `import_jobs.committed_at` and `commit_result`, the counts of the items created, linked and skipped. A CHECK keeps the two set together, and only on a committed import. Revision 0024 also adds the source columns of the ledger and the deposit terms, and indexes on `evidence_links (owner_id, operation_id)` and `(owner_id, balance_snapshot_id)`, which an operation's and a balance snapshot's evidence is read by. The runtime role's grants on these tables cover the new columns.
- **Step 3.10** adds `draft_items.changed_since_revision`, and the status `withdrawn` ([import-pipeline.md](import-pipeline.md#re-extraction)). Revision 0025 changes no row, because no import was extracted again before it. Its downgrade gives a withdrawn item the status its decision says. The completion writes `changed_since_revision` as it inserts an item, so the runtime role may insert it, as the grant on the table already says, and not update it.

| Table | Key columns | Notes |
|---|---|---|
| `stored_files` | `owner_id`, `id`, `sha256 bytea`, `size_bytes`, `storage_key`, `storage_state` (`pending` \| `stored` \| `missing` \| `corrupt`), `original_filename`, `declared_content_type`, `detected_format` NULL (`csv` \| `xls` \| `xlsx` \| `pdf`), `created_at`, `updated_at`, `verified_at` NULL | Unique on `(owner_id, sha256)`, so two owners who upload identical bytes get independent rows. `storage_key` is `owners/<owner_id>/originals/<id>`, unique, and a CHECK refuses any other key. A row is `pending` until its object is written in full ([import-pipeline.md](import-pipeline.md#intake-and-object-storage)). `updated_at` is set with `clock_timestamp()` on every touch, and the sweep deletes only rows it hasn't touched since its grace period began. `detected_format` comes from the extractor at completion. |
| `import_jobs` | `owner_id`, `id`, `job_type` (`document_extraction`), `file_id`, `account_hint_id` NULL, `language` NULL, `stage`, `revision`, `queued_at`, `next_claim_at`, `current_lease_id` NULL, `current_attempt_id` NULL, `technical_failures`, `last_failure_code` NULL, `failure_reason` NULL, `failure_detail` NULL, `duplicate_of_id` NULL, `committed_at` NULL, `commit_result jsonb` NULL | `(owner_id, file_id)` references `stored_files`, and is indexed: a reupload looks for the file's earliest import, and a missing original fails the file's open imports. Indexed on `(owner_id, queued_at, id)` since revision 0026, which `GET /imports` reads in both directions. A CHECK keeps `failure_reason` set exactly when `stage` is `failed`, and `language` two lowercase letters. The claim index, `(job_type, next_claim_at, id) WHERE stage IN ('queued', 'reading', 'extracting', 'checking')`, doesn't start with `owner_id`, because a claim looks across owners. |
| `job_leases` | `owner_id`, `id`, `job_id`, `attempt_id` NULL, `token_sha256 bytea`, `holder`, `claimed_at`, `expires_at`, `duration_seconds`, `progressed`, `ended_at` NULL, `end_reason` NULL (`completed` \| `failed` \| `released` \| `expired` \| `superseded`), `end_digest bytea` NULL, `end_response jsonb` NULL | One row per claim, never deleted, so lease history gives the queue's metrics ([operations.md](operations.md#job-queue-metrics-and-scaling)). `token_sha256` is unique across all owners, which finds a lease before any owner context exists. The token itself is never stored. `attempt_id` is set in the owner's transaction after the claim. A lease refused for consent never gets one. `holder` is the extractor's `instance_id`. `end_digest` and `end_response` let a repeated `complete`, `fail` or `release` get the stored answer. |
| `import_attempts` | `owner_id`, `id`, `job_id`, `attempt_no`, `file_id`, `status` (`open` \| `completed` \| `superseded` \| `failed`), `checkpoint_key bytea`, `extractor_version`, `reader_version`, `chunking_version`, `schema_version`, `instruction_version`, `model_identifier`, `inference_location` (`local` \| `external`), `started_at`, `finished_at` NULL, `coverage jsonb` NULL, `usage jsonb` NULL, `sections jsonb` NULL | Records what [spec §6](../portfolio-ledger-spec-en.md#failure-recovery-revisions-and-privacy) requires for every attempt. Unique on `(owner_id, job_id, attempt_no)`. At most one `open` attempt per job. `checkpoint_key` is the SHA-256 of the versions and `inference_location` ([import-pipeline.md](import-pipeline.md#extraction-results-and-checkpoints)). `sections` holds the merged sections of a completed attempt. |
| `import_chunks` | `owner_id`, `id`, `attempt_id`, `chunk_no`, `digest bytea`, `locator`, `result jsonb`, `lease_id`, `saved_at` | Unique on `(owner_id, attempt_id, chunk_no)`. The checkpoint: what lets an extractor resume after a crash. `result` is the chunk as the contract's `ChunkResult` defines it, validated before it is stored, and as it was sent, which `digest` is the SHA-256 of. |
| `document_fragments` | `owner_id`, `id`, `attempt_id`, `chunk_no`, `ref`, `kind`, `locator`, `page`, `bbox jsonb`, `sheet`, `cell_range`, `row_start`, `row_end`, `text`, `cells jsonb`, `ocr`, `ocr_confidence_pct` | Unique on `(owner_id, attempt_id, ref)`. The citable units of the source document. `(owner_id, attempt_id, chunk_no)` references the chunk that sent it. |
| `import_account_refs` | `owner_id`, `id`, `job_id`, `attempt_id`, `ref`, `label`, `inferred jsonb`, `mapped_account_id` NULL | Unique on `(owner_id, attempt_id, ref)`. Maps an `account_ref` in the document to a real account. `inferred` holds what the document states of it: `number_tail`, `currency` and `institution_hint`. The completion fills `mapped_account_id` with the extractor's suggestion only if it is the owner's account, and the owner maps it at review. A row with an empty `inferred` is an account the owner added ([import-pipeline.md](import-pipeline.md#accounts-at-review)). |
| `draft_items` | `owner_id`, `id`, `job_id`, `attempt_id`, `seq`, `chunk_no`, `section_ref`, `kind`, `type`, `account_ref`, `fields jsonb`, `edits jsonb`, `issues jsonb`, `candidates jsonb`, `proposed_decision jsonb`, `decision` NULL (`create` \| `link` \| `skip`), `decision_target_id` NULL, `decision_with_item_id` NULL, `decision_reason` NULL, `decided_revision` NULL, `adopt_as_opening`, `status` (`pending` \| `decided` \| `withdrawn`), `changed_since_revision` NULL, `result_target_id` | Unique on `(owner_id, attempt_id, seq)`. `issues` holds the API's issues and the extractor's, each with its `source`. `edits` holds the fields the owner edited, and a `null` for one they cleared. `decision_with_item_id` references the other leg of a pair, and is unique, checked at commit, so no leg is in two pairs. `decision_target_id` is a record of the item's kind, so it has no foreign key: review checks that it is the owner's. CHECKs keep a target only on a `link`, a reason only on a `skip`, `adopt_as_opening` only on a `create`, and `status` in step with `decision`, except on a `withdrawn` item, which keeps the decision it had. A re-extraction withdraws the items of the attempt before it that it no longer finds, and sets `changed_since_revision` on those of its own that changed, or that may be withdrawn ones that are back ([import-pipeline.md](import-pipeline.md#re-extraction)). Their fingerprint isn't stored: a mapping changes it. |
| `evidence_refs` | `owner_id`, `id`, `file_id`, `job_id`, `attempt_id`, `draft_item_id`, `fragment_id`, `fields text[]`, `excerpt` | Unique on `(owner_id, draft_item_id, fragment_id)`. Several evidence refs can support one item. The locator comes from the fragment. The excerpt is the extractor's, or the fragment's whole text when the item cited the fragment with different excerpts for different fields ([import-pipeline.md](import-pipeline.md#extraction-results-and-checkpoints)). |
| `evidence_links` | `owner_id`, `id`, `evidence_ref_id`, `target_kind` (`operation` \| `balance_snapshot` \| `deposit_terms`), `operation_id` NULL, `balance_snapshot_id` NULL, `deposit_terms_id` NULL | Connects committed facts to their evidence. Has composite FKs to every possible target. CHECKs keep the target in the column of its kind, and in no other. Unique on `(owner_id, evidence_ref_id, operation_id, balance_snapshot_id, deposit_terms_id)`, with `NULLS NOT DISTINCT`. |

### Core relationships

```mermaid
erDiagram
    users ||--o{ accounts : owns
    institutions |o--o{ accounts : "provides (optional)"
    accounts ||--o{ movements : "holds legs"
    assets ||--o{ movements : "denominates"
    operations ||--|{ operation_revisions : "has revisions"
    operation_revisions ||--o{ movements : "produces"
    movements ||--o{ lot_allocations : "allocates"
    lots ||--o{ lot_allocations : "is allocated by"
    accounts ||--o{ balance_snapshots : "observed in"
    accounts ||--o{ deposit_terms : "versioned terms"
    stored_files ||--o{ import_jobs : "is imported by"
    import_jobs ||--o{ job_leases : "is leased by"
    import_jobs ||--o{ import_attempts : "is extracted by"
    import_attempts ||--o{ import_chunks : "saves"
    import_attempts ||--o{ draft_items : "drafts"
    draft_items ||--o{ evidence_refs : "cites"
    evidence_refs ||--o{ evidence_links : "supports"
    evidence_links }o--o| operations : "links to"
```

## Row-level security

Each private table gets the same policy. The migration helper `migrations/helpers/rls.py::enable_owner_rls(table)` generates it from the `Table` that `op.create_table` returns:

```sql
CREATE FUNCTION portled.current_owner_id() RETURNS uuid
  LANGUAGE sql STABLE PARALLEL SAFE
  AS $$ SELECT nullif(current_setting('app.owner_id', true), '')::uuid $$;

ALTER TABLE portled.movements ENABLE ROW LEVEL SECURITY;
ALTER TABLE portled.movements FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_isolation ON portled.movements FOR ALL TO PUBLIC
  USING (owner_id = portled.current_owner_id())
  WITH CHECK (owner_id = portled.current_owner_id());
```

- When the context is absent or empty, `current_owner_id()` returns `NULL`. `owner_id = NULL` is never true, so the session sees **zero private rows** and **every write fails**. The spec requires exactly this.
- The `users` table compares `id` instead of `owner_id`: `enable_owner_rls(users, owner_column="id")`.
- Before it runs any DDL, the helper refuses a table outside schema `portled`, a table without the owner column, and an owner column that may be `NULL`.
- `tests/integration/db/test_rls_coverage.py` finds every table that has an `owner_id` column in the catalog. Each one must have `relrowsecurity`, `relforcerowsecurity`, and exactly one permissive policy that reaches `PUBLIC` or a runtime role: `owner_isolation`, with the expression above in both `USING` and `WITH CHECK`. A new table cannot skip this by accident, and a second, looser policy cannot open it. The test checks the `users` policy the same way.

## Roles, bootstrap and grants

Login roles are global to the cluster and have passwords, so they are created **outside** Alembic. They are created by `deploy/postgres/bootstrap-roles.sql`, which is idempotent and runs as superuser. It runs in three places:
- the Compose `db` initdb script, on the first start only
- the pytest session fixture
- by hand on an existing cluster ([operations.md](operations.md#database-roles))

| Role | Attributes | Purpose |
|---|---|---|
| `portled_migrator` | LOGIN, NOSUPERUSER, NOCREATEROLE, NOBYPASSRLS. Owns database `portled` and schema `portled`. | Runs Alembic, `users list` and the `storage` commands. It is the only role that owns tables. |
| `portled_api` | LOGIN, NOSUPERUSER, NOBYPASSRLS, owns nothing | The API process, its internal job API, `users disable` and `users link`. |
| `portled_worker` | NOLOGIN since step 3.1, NOSUPERUSER, NOBYPASSRLS, owns nothing, holds nothing | Retired with the bundled worker ([ADR-0019](decisions/0019-document-extraction-service.md)). It stays because revisions 0001 to 0015 grant to it, and a clean database replays them. Revision 0016 revokes every grant it had. |
| `portled_auth_lookup` | NOLOGIN | Owns the `auth_*` definer functions. |
| `portled_job_dispatch` | NOLOGIN | Owns `claim_extraction_job` and `job_lease_for_token`. |

Keycloak has a role and a database of its own on the same server, made by `deploy/postgres/bootstrap-keycloak.sql`: the role `keycloak` (LOGIN, no other attributes) owns database `keycloak`, which revokes `CONNECT` from `PUBLIC`. Database `portled` grants `CONNECT` only to its own roles, so neither side can connect to the other's database. `tests/integration/db/test_role_privileges.py` checks this.

The two function-owner roles are granted to the migrator with `WITH INHERIT FALSE, SET TRUE`. That lets the migrator run `ALTER FUNCTION … OWNER TO` without inheriting their privileges. The bootstrap also runs `REVOKE ALL ON DATABASE portled FROM PUBLIC` and grants `CONNECT` to `portled_api`. From step 3.1 it also makes `portled_worker` NOLOGIN, with no password, and revokes its `CONNECT`.

What the bootstrap does on each run:
- It stops before changing anything if `migrator_password` or `api_password` is missing or empty. The passwords arrive only as psql variables, never as literals in the file. Until step 3.1 it also took `worker_password`.
- It creates each role only if it is missing. Attributes are given once, at creation, except `portled_worker`'s below. A non-superuser admin on managed PostgreSQL cannot re-assert `NOSUPERUSER` or `NOBYPASSRLS`, and the baseline migration catches a role that has them.
- It sets the two passwords.
- It makes `portled_worker` NOLOGIN with no password and revokes its `CONNECT` on `portled`, so a cluster bootstrapped before step 3.1 loses what the bootstrap gave the worker. On managed PostgreSQL this needs the admin option on that role, as setting a password does.
- It creates database `portled` if it is missing, then makes `portled_migrator` its owner. Compose creates the database as the superuser, so the owner is set either way.

The first migration checks that the runtime roles exist and have neither `rolsuper` nor `rolbypassrls`. If either check fails, the migration stops with an error.

**Grant matrix.** Every grant is listed explicitly in the migrations, through `migrations/helpers/grants.py::grant_runtime(table, api=[...], worker=[...])`. Both roles are named on every call. Revisions 0001 to 0015 gave the worker the `SELECT`s in the right-hand column. Revision 0016 revokes them all, its downgrade grants them back, and every later revision passes `worker=[]`, so the helper and the old revisions stay as they are. `UpdateOf("col", …)` grants `UPDATE` on the named columns only. `tests/integration/db/test_role_privileges.py` compares each runtime role's effective privileges on schemas, tables, columns, sequences and functions against this matrix, so a grant through `PUBLIC` or an inherited role counts too. That adds what `PUBLIC` has by default: `USAGE` on schema `public` and `EXECUTE` on `current_owner_id()`:

| Object group | `portled_api` | `portled_worker` before revision 0016 (nothing since) |
|---|---|---|
| Schema `portled` | USAGE | USAGE |
| `ref_*` | SELECT | SELECT |
| `users`, `owner_settings` | SELECT, INSERT, UPDATE | — |
| Catalog tables | SELECT, INSERT, UPDATE, and DELETE on `asset_identifiers`, because a change replaces an asset's identifiers. `deposit_expected_payments` gets SELECT, INSERT and DELETE, because a replaced version's payments are replaced, and never UPDATE. | SELECT (for matching and catalog search) |
| Ledger tables (`operations` … `quotes`) | SELECT, INSERT. UPDATE only on the columns `operations.type`, `current_revision`, `status` and `occurred_on`, `movements.is_current`, and the cost columns of `lots` (`cost_amount`, `cost_currency`, `fee_amount`, `cost_status`). A row lock (`FOR NO KEY UPDATE`) needs UPDATE on a column, so the [lock order](accounting.md#concurrency-and-locking) depends on these. | SELECT (for matching) |
| `idempotency_keys` | SELECT, INSERT, UPDATE | — |
| Import tables (`stored_files`, `import_jobs`, `job_leases`, `import_attempts`) | SELECT, INSERT, UPDATE. The storage sweep deletes rows as `portled_migrator`, which owns the tables. | — |
| Extraction results (`import_chunks`, `document_fragments`, `import_account_refs`, `evidence_refs`, `draft_items`) and `evidence_links` | SELECT, INSERT. UPDATE only on `draft_items.candidates` and `proposed_decision`, which matching writes once every item is in, and on what review writes: `draft_items.issues`, `edits`, `status`, `decision`, `decision_target_id`, `decision_with_item_id`, `decision_reason`, `decided_revision` and `adopt_as_opening`, and `import_account_refs.mapped_account_id`. | — |
| `alembic_version` (schema `public`) | SELECT (readiness) | — |
| `auth_find_identity` | EXECUTE | — |
| `claim_extraction_job`, `job_lease_for_token` | EXECUTE | — |

Neither runtime role may execute `auth_list_users`. Only `portled_migrator` may ([ADR-0015](decisions/0015-user-administration-lookups.md)).

## SECURITY DEFINER functions

Some lookups have to happen before an owner context exists: finding the user of a token's identity, claiming the next job, finding the job of a lease token, and the administrator's `users disable` and `users list`. They are done through narrow definer functions, not through a role with `BYPASSRLS` ([ADR-0004](decisions/0004-rls-roles-and-definer-functions.md), [ADR-0015](decisions/0015-user-administration-lookups.md), [ADR-0017](decisions/0017-keycloak-oidc-local-authorization.md)).

| Function | Returns | Rules inside |
|---|---|---|
| `auth_find_identity(issuer text, subject text)` | `user_id, status` | Exact match on both, so it cannot be used to list users. Every authenticated request and `users disable` use it. The API checks `status` itself, so a disabled user gets `403 account_disabled` rather than a new user. |
| `auth_list_users()` | `user_id, identity_issuer, identity_subject, legacy_login, status, created_at, disabled_at` | Every user, oldest first, for `users list`. Only `portled_migrator` may call it: the API never needs to list users. |
| `claim_extraction_job(job_types text[], holder text, claimed_at timestamptz, expires_at timestamptz, token_sha256 bytea, max_technical_failures int)` | `job_id, owner_id, lease_id, expired_lease_id`: one row for the job it leased, if any, after one for each job it failed at the limit, whose `lease_id` is NULL | Takes the oldest claimable job with `FOR UPDATE SKIP LOCKED`, ends an expired lease, counts a lease that expired without progress as a technical failure, fails a job and its open attempt at the limit, and creates the new lease ([import-pipeline.md](import-pipeline.md#jobs-leases-and-retries)). Its policies let it read and write `import_jobs` and `job_leases`, and only the `status` of `import_attempts`. Revision 0018 created it without `max_technical_failures`, claiming only jobs without a lease. Revision 0019 replaced it with the takeover. |
| `job_lease_for_token(token_sha256 bytea)` | `job_id, owner_id, lease_id` | Exact match on a 256-bit hash, so it cannot list jobs. Every job-scoped internal request uses it. It says nothing about whether the lease is still valid: the API checks that under the owner's context. |

Every definer function is hardened the same way:
- `SET search_path = pg_catalog, portled`.
- `EXECUTE` is revoked from `PUBLIC` and granted only to the calling role. The owner role grants it after the hand-over: a grant the migrator gave itself would pass to the new owner along with the function.
- Its owner role has column-level `SELECT`, plus a permissive policy that names only that role. For example, `CREATE POLICY auth_lookup ON users FOR SELECT TO portled_auth_lookup USING (true)`.
  - `portled_job_dispatch` works column by column, so it never reads a whole job, a lease's holder or an attempt's versions:
    - `import_jobs`: reads `id`, `owner_id`, `job_type`, `stage`, `next_claim_at`, `current_lease_id`, `current_attempt_id` and `technical_failures`; updates `stage`, `current_lease_id`, `technical_failures`, `last_failure_code`, `failure_reason` and `failure_detail`
    - `job_leases`: inserts leases; reads `owner_id`, `id`, `job_id`, `token_sha256`, `expires_at`, `progressed` and `ended_at`; updates `ended_at` and `end_reason`
    - `import_attempts`: reads `owner_id`, `id` and `status`; updates `status`

    Its policies are `job_dispatch_read` and `job_dispatch_claim` on `import_jobs`, `job_dispatch_lease`, `job_dispatch_find` and `job_dispatch_expire` on `job_leases`, and `job_dispatch_attempt_read` and `job_dispatch_attempt_fail` on `import_attempts`. `tests/integration/db/test_definer_functions.py` compares its privileges with this list.
- Its owner role holds `CREATE` on schema `portled` only while the migration hands it the function. PostgreSQL requires that for `ALTER FUNCTION … OWNER TO`, and the migration revokes it in the same transaction.

`tests/integration/db/test_definer_functions.py` finds every definer function in the catalog by its full signature, so an overload counts as a function of its own. It checks each one's owner, `search_path` and `EXECUTE` grants.

Only `auth_list_users` lists users, and only `portled_migrator` may call it, so SQL that runs as `portled_api`, for example through an injection, needs an exact issuer and subject to find a user. The `users.status` the lookup returns is what makes **disabling a user end its access** at the next request.

Only `auth/repository.py` calls the auth functions, which keeps all pre-authentication lookups inside the authentication module. Only `imports/jobs.py` calls the job functions. The architecture test enforces both.

## Owner context per transaction

```python
@asynccontextmanager
async def owner_transaction(
    self, owner_id: OwnerId, *, isolation: Isolation = "READ COMMITTED"
) -> AsyncIterator[AsyncSession]:
    async with self._transaction(str(owner_id), isolation) as session:
        yield session

@asynccontextmanager
async def system_transaction(self) -> AsyncIterator[AsyncSession]:
    async with self._transaction("", "READ COMMITTED") as session:
        yield session

@asynccontextmanager
async def _transaction(self, owner: str, isolation: Isolation) -> AsyncIterator[AsyncSession]:
    async with self._sessionmaker() as session, session.begin():
        await session.connection(execution_options={"isolation_level": isolation})
        await session.execute(select(func.set_config("app.owner_id", owner, True)))
        yield session
```

`isolation="REPEATABLE READ"` is for a read that takes several statements, which then all see one committed state ([accounting.md](accounting.md#concurrency-and-locking)). SQLAlchemy sets it on the connection before the transaction begins, and resets it when the connection goes back to the pool.

The sessions are async, through either driver ([ADR-0018](decisions/0018-async-sqlalchemy-with-asyncpg.md)).

- Because `is_local = true`, the setting disappears at `COMMIT` or `ROLLBACK`. A pooled connection that is reused cannot carry one owner's context into the next transaction. This also stays correct behind PgBouncer in transaction mode.
- These two context managers, on `db/uow.py::UnitOfWork`, are the only way to get a session. There is no global session and no `SET` (session-level) anywhere. `tests/unit/test_architecture.py` enforces this: only `db/uow.py` opens sessions or names `app.owner_id`.
- `tests/integration/db/test_pool_context_reuse.py` runs with `pool_size=1`. On the same connection it runs a transaction as Alice, then one as Boris, then one with no owner. It checks what each one can see, and that the one with no owner cannot write. It also checks that a connection back in the pool has no owner.

## Migration conventions

- Alembic scripts ship inside the package (`src/migrations`). This lets the readiness check compare the database head with the packaged head.
  - `alembic.ini` at the repository root sets `script_location = src:migrations`, so Alembic loads the scripts from the installed package.
  - `migrations/env.py` connects with `MigrationSettings`: the `PORTLED_DATABASE__*` variables, given the user and password of `portled_migrator`. No connection setting is written in `alembic.ini`.
- `alembic_version` stays in schema `public`. Alembic creates it before the first revision runs, so it cannot live in schema `portled`, which the baseline creates and its downgrade drops. The migrator can create it there: since PostgreSQL 15, `public` belongs to `pg_database_owner`, and the migrator owns the database.
- Revision IDs are sequential four-digit numbers. Create the next one with `alembic revision --rev-id 0002 -m "<what it adds>"`. The file is then `versions/0002_<slug>.py`.
- Constraint and index names come from the naming convention in `db/base.py`, for example `uq_accounts_owner_id_id` and `fk_movements_owner_id_account_id_accounts`.
- RLS, policies, functions and grants are written as hand-written DDL in the migration that creates each table. Autogenerate is used only as a starting point.
- Every new private table calls `enable_owner_rls(...)` and `grant_runtime(...)` in the same migration ([row-level security](#row-level-security), [grants](#roles-bootstrap-and-grants)).
- A feature's `tables.py` lists the columns that queries use. The migration owns the constraints, the defaults and the row policy.
- Downgrades are supported for development. Production upgrades are forward-only ([operations.md](operations.md#upgrading-an-existing-database)).

## Legacy data procedure

A new installation has no legacy data. If a database ever holds records without an owner, [spec §3.5](../portfolio-ledger-spec-en.md#how-postgresql-separates-portfolios) requires this procedure:

1. Add `owner_id` as a nullable column. Do not enforce RLS yet.
2. Fill it in from an explicitly designated user, or from a verified mapping, such as account → owner.
3. **Reconcile** before enforcing anything. Compare row counts per table, and balances per (account, asset), before and after.
4. If a mapping is ambiguous, keep the rows, set `owner_id` to a quarantine user, and list the items that need an owner in a report.
5. Only then add `NOT NULL`, the composite keys and the policies, all in one migration.
