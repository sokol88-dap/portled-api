---
name: planning-work
description: Plans a change in portfolio-ledger before any code is written. The change can be a step from docs/development-plan.md, a bug fix, a refactor or a doc change. Use when asked to plan, when a step prompt says "Plan first", when a task touches more than one module, or before implementing anything whose approach isn't obvious.
---

# Planning work

A plan is a short contract that the user can check before any code exists. It says which files change, which tests prove the change, and which decisions are yours. A wrong plan is cheaper to fix than wrong code.

## 1. Gather context

- Read the step in `docs/development-plan.md`, the doc sections it links to, and the sections the prompt names. In long docs, read only the relevant sections.
- Read the spec section that the step implements. The spec wins over the docs (`AGENTS.md`, "Sources of truth").
- Check the plan's "Open decisions" table and the ADRs in `docs/decisions/` for anything the step touches.
- Read the code that already exists. Reuse it rather than writing a parallel version.
- If two sources contradict each other, stop and ask. Don't plan around the contradiction.

## 2. Write the plan

Use this shape. Leave out a section only when it would be empty.

```markdown
## Plan: <step N.M or the change>
**Goal.** One sentence: what is true when this is done.
**Files.**
- `path/to/new_file.py` (new): what it holds, and the key functions with their signatures
- `path/to/existing.py`: what changes
**Tests first.** For each Done when item: test file::test name, and its layer (unit, integration or acceptance)
**Design.** The data flow through the layers, new types, an outline of the SQL or DDL, and the error reasons used
**Decisions I'll make.** Each one with the default I'll use and the alternative
**Not in this step.** Work that belongs to a later step
**Review focus.** The inputs most likely to break it, each with the test that covers it
**Checks.** The commands that will prove it, including any manual Done when commands
```

## 3. Rules

- **Be exact.** Name real paths, functions and signatures. "Handle edge cases", "add validation" and "TBD" are not plan items. Say which case, and which test covers it.
- **Make the smallest plan that meets the Done when.** Plan nothing for later steps, no library this step's code doesn't use, and no empty files (`docs/engineering-practices.md#yagni`).
- **Plan no unused code.** Every class, function, constant, field and setting in the plan is used by name in the step's application code or its tests. Plan no test deletion without asking.
- **Fit the layers.** Say which layer each piece lives in (`docs/architecture.md#source-layout`). A rule that does arithmetic belongs in `core/`.
- **Keep it shorter than the code.** A plan longer than the code it describes is a transcript, not a plan.
- **Ask one question at a time.** If you need the user, ask the single question that unblocks the most, and give your recommended answer.

## 4. Check the plan before showing it

- Every Done when item maps to a test.
- Every file in the plan is needed by a test or a Done when item.
- Names and types agree across the whole plan.
- Nothing in it contradicts the spec, the docs or `AGENTS.md`.

## 5. Hand off

- If the prompt says **Plan first**, show the plan and wait for an explicit OK.
- Otherwise, state the plan briefly and continue with the `implementing-steps` skill.
