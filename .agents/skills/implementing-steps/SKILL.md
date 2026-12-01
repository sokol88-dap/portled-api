---
name: implementing-steps
description: Implements one step of docs/development-plan.md in portfolio-ledger end to end. That covers the checks, the reading, tests first, the smallest implementation, doc updates and the report. Use when asked to implement, continue or resume step N.M, or when a step prompt from docs/build-prompts.md is pasted.
---

# Implementing a plan step

Do one step per session, and one pull request per step. The step's **Done when** is the definition of done.

## Procedure

1. **Name the branch first.** Run `git branch --show-current` before anything else. If the name isn't `s<NM>-<short-slug>`, rename it now with `git branch -m s<NM>-<short-slug>`. A Claude Code worktree session starts on `claude/<slug>-<hash>`, which is always wrong here ("Branches" in `AGENTS.md`).
2. **Run the checks.** From step 0.2 on, run the checks in `AGENTS.md` before changing any file. If they fail, stop and report, because you would be building on a broken base.
3. **Read.** Read the step in `docs/development-plan.md`, the doc sections it links to, and the sections the prompt names. In long docs, read only the relevant sections.
4. **Plan.** Use the `planning-work` skill. If the prompt says **Plan first**, wait for an OK.
5. **Write the tests first.** Write the tests from the step's **Done when**, run them, and see them fail for the reason you expect. A missing name or a failing assertion is the right reason. A typo or an import error in the test is not. See the `writing-tests` skill.
6. **Implement.** Write the smallest code that makes the tests pass, following the `writing-python` skill. Run the tests after each change. Once they pass, refactor and keep them passing.
7. **Stay in scope.** Build only what this step lists. If work from a later step seems necessary, stop and say so instead of building it. Add no placeholder files, and no library that only a later step needs. Everything you add is used by application code or a test. Never delete a test, or code a test uses, without asking first ("No unused code" in `AGENTS.md`).
8. **Verify.** Use the `verifying-work` skill. Run every check and every manual Done when command (Compose, curl, hadolint), fresh.
9. **Update the docs.** If the design changed while you implemented it, update the affected doc in the same change (`writing-docs`). Record every version you looked up in `docs/operations.md#pinned-tool-versions`.
10. **Review your own diff.** Run the `reviewing-code` checklist over it, and fix what it finds.
11. **Stop and report.** Don't start the next step. Don't commit, push or open a pull request unless asked.

## Report

```markdown
**Files changed:** grouped as new, changed and removed
**Done when**
| Item | Command | Result |
|---|---|---|
**Decisions I made:** each one with the alternative I didn't take
**Deviations from the docs:** or "none"
**Follow-ups:** work for later steps, and things only the user can do
```

Quote the real command output for each Done when item. "Should pass" is not a result.

## When things go wrong

- A check or test fails and you don't understand why: use the `debugging-issues` skill.
- The spec and the docs disagree, or the step can't be done as written: stop and ask. Don't pick one silently.
- An earlier session left the step half done: compare `git status` and `git diff` with the step. Report what is done and what is left, then finish it.
