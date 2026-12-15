# ADR-0023: A controlled extractor in this repository's CI; the controlled model and the real-model evaluation move to the extractor

- **Status:** Accepted, 2026-12-15
- **Spec:** [§7 Image, Compose and GitHub Actions](../../portfolio-ledger-spec-en.md#image-compose-and-github-actions) and the extraction quality evaluation in [§8](../../portfolio-ledger-spec-en.md#8-acceptance-criteria), as revised in spec v1.4
- **Supersedes:** [ADR-0012](0012-controlled-model-in-ci.md)

## Context

[ADR-0012](0012-controlled-model-in-ci.md) made CI deterministic with a PydanticAI `FunctionModel` that returned recorded `DocumentDraft`s, and ran the real model in a separate, manual workflow. Both ran inside the worker. With extraction in its own service ([ADR-0019](0019-document-extraction-service.md)), this repository no longer calls a model. It still has to prove, in CI:
- the internal protocol: claim, leases, heartbeats, URLs, chunks, completion, failures and recovery
- that the results become reviewable drafts, and that a reviewed import commits once
- that the real extractor image works with this API, once one is published

It has to do that without the extractor's repository, its image or a model.

## Decision

**A controlled extractor drives the internal API in tests.**
- `tests/support/controlled_extractor.py` is a small client of the internal contract, written in the tests. It signs in with a service token from the stand-in identity provider, claims, heartbeats, downloads the original through the presigned URL from the real object store and checks its SHA-256, then sends recorded results. It can stop at any point, repeat a request, drop a response or let its lease expire, so the tests can inject each failure.
- Recorded results live in `tests/fixtures/extraction_results/<fixture>/`: one JSON file per chunk and one for the completion, each valid against the contract. A unit test validates every file against the contract's schemas.
- Until the extractor produces them, the step that needs a recording writes it by hand from the synthetic fixture. Once the extractor runs, its output on the same fixtures replaces them.
- Integration and acceptance tests use the controlled extractor. Nothing in this repository calls a model.

**The real extractor image is tested end to end.**
- From step 4.2, `deploy/docker/compose.extractor.yaml` adds the extractor's published image, pinned by digest, to the Compose stack. It runs with the extractor's own controlled model and the synthetic fixtures.
- The CI `image` job runs it in drain mode and checks that a synthetic statement reaches `review`. That is the compatibility test between the two repositories.
- The digest is pinned in [operations.md](../operations.md#pinned-tool-versions) and moved by a pull request in this repository.

**The controlled model and the real-model evaluation move to the extractor.**
- The extractor's CI uses its own controlled model, as ADR-0012 described, and its own unit tests with PydanticAI's `TestModel`.
- The extractor runs the evaluation on a held-out, anonymised dataset, in a workflow of its own triggered by hand ([extractor-requirements.md](../extractor-requirements.md#evaluation)).
- This repository keeps the evidence: step 4.3 commits the extractor's report under `docs/reports/`, with the extractor's commit and image digest.

## Consequences

- Every required check in this repository is deterministic, and needs no secret and no model.
- Contract drift is caught twice: by the contract tests here, which validate the recordings and the API's own responses against the YAML, and by the end-to-end run of the pinned image.
- Hand-written recordings can drift from what the real extractor produces. The end-to-end run, and replacing the recordings with real output, close that gap.
- The handoff must still say which checks used controlled responses and which called a real model. Here, none called one. In the extractor, only the evaluation does ([development-plan.md](../development-plan.md#handoff-checklist)).

## Alternatives considered

- **Run the extractor's code inside this repository's tests.** It would need the extractor as a dependency, which [ADR-0019](0019-document-extraction-service.md) rules out.
- **Mock the internal endpoints.** The protocol's guarantees live in PostgreSQL and in the object store. A mock would test neither.
- **Require the real extractor image for every pull request from the start.** Stage 3 would then wait for the extractor. The controlled extractor lets both projects move in parallel.
