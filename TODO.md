# TODO

This file tracks tasks, improvements, and features planned for upcoming updates or releases of this repository.  

>[!Note]
> This list is **not exhaustive** and may change over time. Items are not necessarily in priority order.

The work is sequenced in phases. Each has an **exit criterion** — the one thing
that has to be demonstrably true before the phase is done. The order is not
arbitrary: the policy engine is built *before* patch generation, so there is
never a window in which patches can be produced without something inspecting
them.

## Stage 0 — Proof of concept

### Phase 0 — Configuration and CLI ✅

- [x] `mender.yaml` schema, strict validation, unknown keys rejected
- [x] Built-in never-touch globs a repository can add to but never remove
- [x] `mender validate`

**Exit criterion:** a repository can declare how Mender should treat it, and a typo in a safety limit fails loudly.

### Phase 1 — The eval corpus ✅

- [x] Case format: `case.yaml`, a broken `repo/`, and the `logs.txt` CI produced
- [x] Harness that copies each case out, runs the whole loop, and scores it
- [x] Repair rate, **false-fix rate**, abstention rate, mean time, cost
- [x] Twelve cases: six Mender should repair, six it should decline, one of them deliberately flaky
- [x] `mender eval`, wired into CI

**Exit criterion:** every downstream phase is measured against cases with known answers rather than against anecdote.

### Phase 2 — The sandbox ✅

- [x] `Runner` interface; nothing executes outside it
- [x] `DockerRunner`: no network, memory/CPU/PID caps, all capabilities dropped, no privilege escalation
- [x] Guaranteed teardown — on exit, on timeout, on crash
- [x] `LocalRunner` for development, documented for exactly what it gives up
- [x] `setup_command`: a reproducible dependency install, the only command with network access
- [x] A reproduction has to fail the same way CI did, not merely fail
- [x] Reproduction, with the flaky path when a failure will not happen again
- [x] `mender reproduce`

**Exit criterion:** a failure can be made to happen again on purpose, inside something disposable.

### Phase 3 — The classifier ✅

- [x] Ordered pattern rules per failure class, with root-cause precedence
- [x] Confidence scoring, with a penalty when a log is ambiguous
- [x] Failing-test extraction in both pytest output layouts
- [x] Support levels: target, later, report-only, unsupported
- [x] `mender classify`

**Exit criterion:** an unrecognised failure produces `UNKNOWN` and a full stop, not a guess.

### Phase 4 — The policy engine ✅

- [x] Glob matching where `*` never crosses a directory separator
- [x] Blast radius: max files, max lines, path allowlist, never-touch globs
- [x] **Test-weakening detector**, at the AST level
- [x] The adversarial suite — hand-written cheating patches, all rejected, run in CI
- [x] Every rejection names the specific rule that was broken
- [x] Manifests: a declared version may change; nothing may be added, removed, or redirected
- [x] New `# type: ignore` and `# noqa` comments rejected
- [x] `policies/default.yaml`, pinned to the code defaults by a test

**Exit criterion:** the detector rejects every cheat in `tests/policy/test_weakening_adversarial.py`, and weakening it turns Mender's own pipeline red.

### Phase 5 — Diagnosis and patch generation ✅

- [x] `DiagnosisAgent` protocol; no vendor SDK reachable from the loop
- [x] Context assembly, including the diff since the last green run
- [x] Untrusted log content fenced and labelled as data in every prompt
- [x] `HeuristicAgent` — deterministic repairs for incomplete renames, unused imports, formatting, type errors with one correct answer, and dependency pins
- [x] `AnthropicAgent` — Claude-backed, an optional extra, never needed by the test suite
- [x] Whole-file patches, path traversal refused at the model boundary
- [x] Retry within a cost budget, with the rejection reason fed back

**Exit criterion:** a patch reaches the policy engine before it reaches anything else.

### Phase 6 — The proof step ✅

- [x] The failing check passes with the patch applied
- [x] The regression test fails without the fix and passes with it
- [x] The full suite is compared against a pre-patch baseline; no new failures
- [x] Lint, format, and type checks that passed before the patch still pass with it
- [x] Abstention when any of these does not hold

**Exit criterion:** a fix that cannot be demonstrated does not ship.

### Phase 7 — The evidence package ✅

- [x] Pull request body: diagnosis, patch, regression test, proof, before/after logs, policy limits, cost
- [x] Issue body for every abstention, including what Mender *would* have changed
- [x] Flaky reports that say why the test is not edited

**Exit criterion:** a reviewer can judge a Mender pull request in a few minutes without opening the repository.

### Phase 8 — Webhook ingestion ✅

- [x] Signature verification before the payload is read
- [x] `workflow_run`, `check_run`, and `check_suite` events
- [x] Anything that is not a completed, failed run is discarded
- [x] `mender watch`

**Exit criterion:** a hostile payload cannot get past the signature check or crash the receiver.

### Phase 9 — Shipping ✅

- [x] `Publisher` interface
- [x] `DryRunPublisher` — the default; nothing reaches a repository by accident
- [x] `GitHubPublisher` — branch, commit, push, pull request, or an issue on abstention
- [x] Mender never merges its own work

**Exit criterion:** `mender repair` runs the whole loop and produces something a human can act on.

### Phase 10 — From a real pipeline to the loop ✅

- [x] Log fetching, with secrets redacted before anything else reads them
- [x] Checkout at the failing commit; git never runs in the copy the sandbox can write to
- [x] The diff since the last run that passed *before* the failure
- [x] GitHub App authentication: one repository and five permissions per token, never `workflows`
- [x] The inbox is a queue. One failure enters once, however often GitHub announces it
- [x] Opt-in by `mender.yaml`, read from the default branch; forks and Mender's own branches skipped
- [x] Kill switch: `enabled: false`, or the label `mender:halt`. Not being able to check counts as on
- [x] `mender run` and `mender work`

**Exit criterion:** a run URL or a webhook goes in, and a pull request, an issue, or a stated reason for doing nothing comes out.

### Phase 11 — Measurement ✅

- [x] Replay harness: `mender capture` records a real failed run, `mender eval --corpus evals/historical` replays it at its commit
- [x] Optional tracing to Langfuse: a trace per repair, a span per stage, cost per model call
- [x] Results published in [docs/benchmark.md](docs/benchmark.md)
- [x] Logs of 498 failed jobs from 80 public projects classified, to see how often a failure is of a class Mender works on

**Exit criterion:** the numbers are published, and they say which of them come from failures that nobody built for the purpose. The first criterion here was that all of them do. They do not, so that moved to [After v0.1.0](#after-v010--evidence-from-real-repositories).

## What is left in Stage 0

- [x] Create the GitHub App and install it on one repository — [docs/github-app.md](docs/github-app.md)
- [x] First pull request and first issue opened by the App, on [mender-experiment](https://github.com/dileepadev/mender-experiment)
- [x] A webhook sent by GitHub itself taken through `mender watch` and `mender work`
- [x] That pull request merged by a person, unchanged, with CI passing on the branch it repaired
- [x] Tag `v0.1.0`

## After v0.1.0 — Evidence from real repositories

- [ ] A Mender-authored pull request merged into a repository that was not built for testing it
- [ ] Real failures of a class Mender repairs. All four captured so far are ones it should decline. [Three candidates](docs/benchmark.md#a-wider-look) are found and have no result yet
- [ ] Results for the Claude-backed agent. Only the deterministic one has been measured
- [ ] A pull request acceptance rate. One merged pull request is not a rate
- [ ] Failures announced by the App's own webhook. The delivery that has been proven came from a webhook on the repository

## Stage 1 — Installable

- [ ] Installable app any repository can add
- [ ] A language adapter interface — test command, log parsers, patch conventions
- [ ] Multi-language support beyond Python
- [ ] Hosted runner with per-repository isolation

## Stage 2 — Fleet

- [ ] Recurring-failure analytics, mean time to repair, fix acceptance
- [ ] Per-repository learned patterns
- [ ] Team policy controls

## Deliberately out of scope

Recorded here so they do not quietly creep back in. The reasoning is in
[docs/safety-and-limits.md](docs/safety-and-limits.md).

- **Logic bugs.** Confident wrongness on subtle bugs is the fastest way to lose trust.
- **Auto-merging.** A human approves every change, without exception.
- **Editing CI configuration.** The one place an agent could disable its own guardrails.
- **"Fixing" flaky tests.** There is usually nothing in the test to fix; editing it hides the problem.
- **Infrastructure and network flakes.** Detect and report only.
- **Self-hosted runners.** The sandbox threat model differs materially and needs separate work.
