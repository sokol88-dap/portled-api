# ADR-0027: The controlled extractor runs from this checkout against a throwaway stack

- **Status:** Accepted, 2026-12-24
- **Impact:** routine
- **Decided by:** architect

## Context

portled-doc-extractor doesn't exist yet. The web interface's review of a statement has to be built, tested in its CI and tried out before it does. [ADR-0023](0023-controlled-extractor-in-ci.md) gave this repository a controlled extractor, but it works only inside the tests, and never against a running stack.

Two facts shape the design:
- **A presigned URL names `http://portled-objectstore:3900`,** and its signature covers the host. That name exists only on the stack's shared Docker network.
- **A claim can't choose its job.** It gets the oldest one, whoever owns it. A stand-in run against a stack with real statements would take them, and a wrong result or a `fail` would spoil them for good.

The user of the command may be the CI of a TypeScript project, or a person who has only Docker.

## Decision

**One command, from a checkout of this repository, with the name of the Compose project as its only argument:**

```bash
tests/support/controlled-extractor <compose-project>
```

- It is a short shell script that needs only Docker. It finds the project's containers by their Compose labels, builds a small image from `tests/support/`, and runs it once on the shared network of the project's API.
- The image holds the controlled extractor, the recordings and the statements they belong to. Nothing of it is in the API's image.
- It reads the client secret of `portled-doc-extractor` with the temporary administrator that the `keycloak` container was started with, and hands it over on standard input. From there on it speaks only the internal contract.
- It claims until the queue is empty, then stops. It never polls and never runs as a service.

**It refuses any project but a throwaway one, before it claims anything:**
1. The project must be named. `portled`, the usual stack's name, is refused, as the restart smoke test refuses it.
2. The project's API must be running, and no other project may answer to `portled-api`, `portled-keycloak` or `portled-objectstore` on its network. Otherwise a claim could reach another stack.
3. The temporary administrator must still work. A stack that is kept has replaced it ([operations.md](../operations.md#first-administrator)).

**It can't spoil a file it doesn't know,** should all of that fail:
- It matches a claimed job by the document's SHA-256, which the claim states. It downloads only a file that it has a recording for.
- A job of any other file is kept leased until the queue is empty, so that the claims reach the files behind it, and is then **released**. A release counts no failure, saves nothing and leaves the job at its place in the queue.
- It sends `fail` only when the file's own recording is a failure. Any other trouble ends the run with a release.
- It declares `inference_location: local`, which is true. With `external`, a claim would fail the jobs of owners who didn't consent.

**It is no second extractor.** It never reads a document. The one thing it adds to a recording is the account the person named at upload, as `suggested_account_id`, and only when the recording names exactly one account. The job's context gives it that ID.

## Consequences

- The interface's review can be built, tested and tried out now, with statements in five formats.
- Another repository depends on this command. Its arguments, exit status and output are an interface: `docs/testing.md` documents them, and a change to them is announced in the pull request. The other repository pins a commit, so nothing breaks unannounced.
- A person's own statement, uploaded to a throwaway stack, stays `queued`. Only the real extractor reads it.
- If the command is killed without a chance to release, the leases expire. That counts one technical failure for each job it held.
- The recordings are written by hand until the extractor exists ([open decision 19](../development-plan.md#open-decisions-and-additions-to-the-spec)).

## Alternatives considered

- **A service in a second Compose file.** Compose names the project, so a file could refuse `portled`. But a caller has to repeat every `-f` file and the env file of the running stack, and nothing would check which stack answers on the shared network.
- **Run it on the host with uv.** It needs uv and Python 3.14 on machines that need neither, and the object store's name doesn't resolve there.
- **Presign for `127.0.0.1:3900` on such a stack.** The API would be configured in a way that no real deployment is, and CI would test that instead.
- **Stop at the first unknown file.** One such file at the head of the queue would block every statement behind it, on every run.
- **Fail an unknown file with `unsupported_format`.** It would end a real statement's import for good.
- **Wait for the extractor's image** ([step 4.2](../development-plan.md#42-integration-smoke-tests-and-restart-persistence)). It has no design yet, and the interface would wait with it.
