# ADR-0019: Document extraction runs as a separate service, portled-doc-extractor

- **Status:** Accepted, 2026-12-15
- **Spec:** [§2 Architecture and local runtime](../../portfolio-ledger-spec-en.md#2-architecture-and-local-runtime) and [§6 Document import](../../portfolio-ledger-spec-en.md#6-document-import-with-pydanticai), as revised in spec v1.4
- **Supersedes:** [ADR-0010](0010-docling-tesseract-cpu-torch.md) for this repository. Its decision moves to portled-doc-extractor.
- **Amends:**
  - [ADR-0004](0004-rls-roles-and-definer-functions.md): `portled_worker` is retired, and `claim_import_job` is replaced by the API's own claim function ([ADR-0021](0021-internal-job-api-over-postgresql-queue.md)).
  - [ADR-0014](0014-modules-directly-in-src.md): the console script `document-import-worker` goes. `portfolio-ledger` stays.
  - [ADR-0016](0016-settings-groups.md): the `jobs` group moves from the worker's settings to `ApiSettings`. The `extraction` group and `ANTHROPIC_API_KEY` move to the extractor.
  - [ADR-0018](0018-async-sqlalchemy-with-asyncpg.md): there is no asyncio worker in this repository. Its last consequence no longer applies.

## Context

Spec v1.3 put a `document-import-worker` process beside the API: the same package, the same image, and a database role of its own. Up to step 2.11 only its stub was built: `src/worker/main.py` exits at once, `WorkerSettings` holds one field, and Compose runs the `worker` service as `sleep infinity`.

Reading and extraction need Docling, Tesseract, CPU-only torch and a model provider's SDK. That is about 2 GB of image ([ADR-0010](0010-docling-tesseract-cpu-torch.md)). It also brings a release cadence driven by models and OCR, and a host with more CPU and memory than the API needs.

The product owner has decided:
- Extraction runs as its own service, **portled-doc-extractor**.
- It can stay off for months without affecting accounting.
- It runs on the same PC as the API for now. Later it may run on another PC, without changes to the architecture.

## Decision

**Five components.**

| Component | Owns | Reaches |
|---|---|---|
| portled-api (this repository) | Identity mapping and authorization, the ledger, PostgreSQL and every migration, owner isolation, uploads, object storage management, the job queue, results, final validation, matching, review, commit, downloads, storage cleanup | PostgreSQL, the object store, Keycloak's discovery document and JWKS |
| portled-doc-extractor | Downloading an original, format detection, CSV, XLS and XLSX parsing, PDF reading, OCR, the PydanticAI agent, chunking and carry context, evidence, preliminary source-based checks, structured results | The API's internal endpoints, the object store through presigned URLs only, Keycloak's token endpoint, the model provider when the owner allows it |
| PostgreSQL | All durable state of the API, including the job queue | Nothing |
| Keycloak | People, the extractor's service client, credentials and tokens | Its own database |
| S3-compatible object store | Original documents, in one private bucket | Nothing |

```mermaid
flowchart LR
    U["Browser or API client"] -->|"OIDC sign-in"| KC["Keycloak"]
    U -->|"Bearer token (person)"| API["portled-api"]
    API -->|"portled_api role"| DB[("PostgreSQL<br/>ledger + job queue")]
    API -->|"API's own credentials:<br/>put, get, head, delete, list"| S3[("S3-compatible store<br/>private bucket")]
    API -.->|"discovery + JWKS"| KC
    X["portled-doc-extractor"] -->|"client credentials"| KC
    X -->|"Bearer token (service)<br/>/internal/v1"| API
    X -->|"presigned GET, one object"| S3
    X -->|"fragments, with consent"| LLM["Model provider"]
```

**Responsibilities** are those in the table. Two rules hold across them:
- The extractor never decides anything financial. It never creates operations, changes portfolio data, approves an import or decides a posting. Its preliminary checks only flag issues and may trigger a bounded model retry. The API repeats the source checks on the stored excerpts and alone decides what goes to review.
- Every ledger posting still goes through `ledger/posting_handler.py`.

**Independence.** The two services have separate Git repositories, Python projects, dependencies and lockfiles, Docker images, configuration, CI workflows, releases, deployment lifecycles and development plans.
- No shared Python package, and no import across repositories.
- The one shared artefact is the internal contract, [`docs/contracts/document-extraction-v1.yaml`](../contracts/document-extraction-v1.yaml). This repository owns it. The extractor keeps a pinned snapshot of it.
- Each service can be deployed, restarted, upgraded or stopped without the other.

**Communication.**
- The extractor starts every exchange. It needs no incoming connection.
- Job coordination and results go over a versioned internal HTTP API, `/internal/v1`, backed by a PostgreSQL job queue that only the API touches ([ADR-0021](0021-internal-job-api-over-postgresql-queue.md)).
- Original bytes never travel over that API. The extractor downloads them straight from object storage with a short-lived presigned URL ([ADR-0020](0020-originals-in-s3-object-storage.md)).
- The extractor signs in with client credentials of its own Keycloak client ([ADR-0022](0022-service-authentication-for-internal-endpoints.md)).

**The extractor is stateless between jobs.**
- It has no database and no durable state. Its progress lives in the API's checkpoints.
- It may write temporary files for the job it holds. It keeps them in a private directory, deletes them when the job ends, and clears the directory when it starts.

**Deployment.**
- Today both services run on one PC, as two Compose projects that share one Docker network ([architecture.md](../architecture.md#one-pc)).
- Separate PCs need only configuration: URLs, TLS and secrets ([architecture.md](../architecture.md#separate-pcs)). How the two PCs are connected is an [open decision](../development-plan.md#open-decisions-and-additions-to-the-spec).

**Future workers.** A job has a `job_type`, today only `document_extraction`, and each type has its own Keycloak role. Another specialised service would get a new job type, a role and a contract of its own. No generic worker framework is built now.

**What this repository loses** (step 3.1): `src/worker/`, the `document-import-worker` script, `WorkerSettings`, the Compose `worker` service, the `originals` volume, and every privilege and the login of `portled_worker`.

## Consequences

- The API image needs no torch, OCR or model SDK. It stays near its size at step 2.11.
- The extractor can be stopped for months. The API stays ready, accepts uploads, serves originals and keeps jobs queued. Readiness never depends on the extractor.
- Validation runs twice by design. The extractor checks the source to find mistakes while it can still ask the model again. The API checks again, because it never trusts the extractor's verdicts. A few excerpt checks therefore exist in both repositories.
- A contract change needs coordination. Within v1 a change is additive only, and the API ships first. A breaking change is v2, with a new ADR ([ADR-0021](0021-internal-job-api-over-postgresql-queue.md)).
- This repository's CI cannot run the real extractor until its image is published. It uses a controlled extractor until then, and the image pinned by digest after that ([ADR-0023](0023-controlled-extractor-in-ci.md)).
- `portled_worker` stays in the cluster as a role with no login and no privilege, so revisions 0001 to 0015 still replay on a clean database. Revision 0016 removes its grants ([operations.md](../operations.md#upgrading-past-the-bundled-worker)).
- [ADR-0010](0010-docling-tesseract-cpu-torch.md)'s choices stay the recommendation for the extractor: Docling, Tesseract with `eng+rus+kat`, CPU-only torch and models downloaded at build time. The extractor's planning agent records them as its own ADR ([extractor-requirements.md](../extractor-requirements.md#decisions-to-adopt)).

## Alternatives considered

- **Keep the bundled worker.** One image is simpler to ship. But it ties the API's releases and image size to OCR and models, and the worker would need database credentials on any PC it runs on.
- **An extractor with its own database role.** It would need PostgreSQL reachable from another PC, and it would set the owner context itself. The API's row policies would then depend on a second codebase.
- **A shared Python package for the wire models.** Both sides would get the same types, but every release of one would force a release of the other. A contract file with contract tests on both sides keeps them independent.
- **The API pushes jobs to the extractor.** The extractor would need incoming connections, and the API would have to track whether it is running.
