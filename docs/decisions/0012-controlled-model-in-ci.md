# ADR-0012: Controlled model responses in CI, real model run separately

- **Status:** Accepted, 2026-11-30
- **Spec:** [§7](../../portfolio-ledger-spec-en.md#image-compose-and-github-actions), which says required checks use a controlled model response, and a separate run uses a real model; [§8](../../portfolio-ledger-spec-en.md#8-acceptance-criteria), which covers extraction quality evaluation

## Context
CI must be reproducible and must not depend on provider credentials, provider uptime or cost. The normal extraction path must still go through PydanticAI, including its tool calls.

## Decision
- Setting `PORTLED_EXTRACTION_MODEL=controlled` selects a PydanticAI **`FunctionModel`**. It:
  - reads a `document-key: <sha256>#<chunk>` marker from the prompt
  - may call `read_fragments` once
  - returns a recorded `DocumentDraft` taken from `PORTLED_CONTROLLED_RESPONSES_DIR`
- Unit tests use `TestModel`, with model requests disabled globally.
- A separate `workflow_dispatch` workflow, `extraction-eval.yml`, runs the real model (Claude Opus 5.5 by default) against a held-out, anonymised dataset. Its report is committed under `docs/reports/`.

## Consequences
- Every required check is deterministic. A unit test validates the recorded responses against the current `DocumentDraft` schema.
- CI proves the wiring: reading, chunking, tools, persistence, checks, review and commit. It does **not** prove extraction quality. The handoff must say which checks used controlled responses and which called the real model ([development-plan.md](../development-plan.md#handoff-checklist)).
