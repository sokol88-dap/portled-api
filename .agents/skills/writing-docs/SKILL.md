---
name: writing-docs
description: Updates portfolio-ledger's design docs, plan, prompts and ADRs in their house style, in the same change as the code. Use when a change alters anything described in docs/, when recording a decision or a looked-up version, or when editing AGENTS.md, a skill or the README.
---

# Writing docs

The docs are the design. When the code drifts from them, one of the two has a bug.

## When to update

- The design changed while you implemented it: update the affected doc in the same change.
- You looked up a version or a SHA: record it in `docs/operations.md#pinned-tool-versions`.
- A stage passed its Done when in CI: update the status table in `docs/README.md`.
- You made a decision the docs don't cover: list it in your report. If it is architectural, propose an ADR.
- A fact already belongs to another doc: link to its section instead of restating it.

## Sources of truth

The spec beats the docs, and the docs beat your preferences. Don't change the spec unless the user asks you to. If the spec and a doc disagree, fix the doc, or ask.

## ADRs

- Never edit an accepted ADR in `docs/decisions/`.
  - A new decision gets a new ADR with the next number.
  - A reversal gets a new ADR that supersedes the old one, and the old one's entry in the index says so.
- An ADR has the title `# ADR-NNNN: <decision>`, then these sections:
  - Status, with the date
  - Spec reference
  - Context
  - Decision
  - Consequences
  - Alternatives considered, where there were any
- Add the new ADR to the table in `docs/README.md`.

## Style

- Plain English: short sentences, active voice, present tense, one idea per sentence.
- State the rule first, then the reason.
- Use tables for facts that share a shape, bullet lists for steps and rules, and code blocks tagged `bash` for commands.
- Link to the exact section (`file.md#anchor`), and check that the anchor exists.
- Name things exactly as the code does: paths, functions, environment variables and reason codes.
- No marketing words, no filler ("simply", "robust", "seamless"), and no promises about the future.
- A new doc gets a row in the reading-order table in `docs/README.md`.
