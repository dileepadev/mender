# Changelog

All notable changes to this project are documented in this file.

Changes are organized into the following categories:

- **Added:** New features or functionality introduced to the project.
- **Changed:** Modifications to existing functionality that do not add new features.
- **Fixed:** Bug fixes that resolve issues or correct unintended behavior.
- **Removed:** Features or components that have been removed from the project.

## [Unreleased]

- Changes for the next release are available in development branches.

## [v0.1.0] - 2026-12-31

The first release: a failed GitHub Actions run goes in, and a proven fix or an honest refusal comes out.

### Added - v0.1.0

- **The repair loop, end to end.** `mender repair` takes a failed run from logs to a pull request or an abstention, with an exit at every stage.
- **Sandbox.** A `Runner` interface with a Docker backend — no network, memory, CPU and process caps, all capabilities dropped, guaranteed teardown — and a local backend for development that documents exactly what it gives up. Reproduction distinguishes a real failure from a flaky one and never repairs the latter.
- **Classifier.** Ordered pattern rules covering dependency drift, broken imports, lint, format, type errors, missing configuration, assertions, and infrastructure, with confidence scoring and an ambiguity penalty. An unrecognised failure produces `UNKNOWN` and a full stop.
- **Policy engine.** Blast-radius limits, path allowlists, never-touch globs, and an AST-level test-weakening detector that rejects deleted tests, skip and xfail markers, removed or relaxed assertions, widened tolerances, dropped parametrised cases, and lowered coverage thresholds. Backed by an adversarial suite of deliberately cheating patches that runs in CI.
- **Agent layer.** A provider-agnostic `DiagnosisAgent` protocol, a deterministic agent for the failure classes with one correct repair, and a Claude-backed agent behind an optional `agent` extra. Log content is fenced and labelled as untrusted data in every prompt.
- **Proof step.** The failing check passes, a test demonstrably catches the bug, and the full suite is compared against a pre-patch baseline. Anything less is an abstention.
- **Evidence package.** Pull requests and issues carrying the diagnosis, patch, regression test, proof, before and after logs, the policy limits that applied, and the cost.
- **Webhook receiver.** `mender watch` verifies signatures before reading a payload and records failed runs.
- **From a failed run to the loop.** `mender run` takes the URL of a failed GitHub Actions run, fetches its logs, checks the code out at the failing commit, finds the last run that passed before it, and repairs it or declines to.
- **A queue and a worker.** `mender watch` queues each failure once, however often GitHub announces it, and `mender work` takes the queue through the loop. A run Mender could not finish is retried, then set aside with the reason.
- **GitHub App authentication.** Each token covers one repository and five permissions, and never `workflows`. Commits and pull requests carry the App's own bot identity. See `docs/github-app.md`.
- **Opt-in and kill switch.** `mender.yaml` is read from the default branch, so a pull request cannot change how Mender treats the repository. `enabled: false` or the label `mender:halt` stops Mender immediately, including work in progress, and not being able to check counts as stopped. Runs from forks and from Mender's own branches are skipped.
- **Dependency install in the sandbox.** `sandbox.setup_command` runs once, before anything is reproduced, and is the only command with network access.
- **More repairs.** Formatting, using the repository's own formatter; type errors that have one correct answer; dependency pins that do not exist or that a new release broke, using the version the lockfile records.
- **Policy for manifests and suppressions.** A patch may change the version of a declared package where a repository allows it, and may never add, remove, or redirect one, or edit a lockfile. New `# type: ignore` and `# noqa` comments are rejected.
- **Redaction.** Anything shaped like a credential is taken out of logs before they are classified, sent to a model, traced, or quoted in an issue or pull request.
- **Tracing.** `--trace langfuse` records a trace per repair, a span per stage, and the cost of each model call, with secrets redacted. Behind an optional `tracing` extra, and off by default.
- **Replay harness.** `mender capture` records a real failed run as an eval case, and `mender eval` replays it at the commit it happened on. Results are published in `docs/benchmark.md`.
- **Eval corpus and harness.** `mender eval` runs twelve broken repositories with known correct outcomes and reports repair rate, false-fix rate, abstention rate, mean time, and cost.
- CLI commands: `classify`, `reproduce`, `repair`, `run`, `watch`, `work`, `capture`, and `eval`.
- `policies/default.yaml`, pinned to the code defaults by a test.

### Changed - v0.1.0

- A failure only counts as reproduced when it fails the same way CI did. Before, any non-zero exit was enough, so a sandbox with no test runner installed looked like a successful reproduction.
- A patch also has to leave every lint, format, and type check that passed before it still passing.
- `mender.yaml` for this repository installs its dependencies in the sandbox, which it could not do before.
- `README.md`, `docs/development.md`, `docs/how-it-works.md`, `docs/safety-and-limits.md`, and `policies/README.md` now describe what exists rather than what is planned.
- `TODO.md` records the build plan phase by phase, each with an exit criterion.

### Fixed - v0.1.0

- A failing test could swap a source file for a symbolic link to a file on the host, whose contents could then have ended up in a proposed patch. Links that leave the checkout are refused.
- The regression test Mender writes for an incomplete rename could break the repository's own line-length or formatting check, which made Mender turn down its own correct fix.
- When a patch breaks another check, the issue now shows what that check said.
- An agent that proposes the same patch twice is not asked a third time.
- Pull requests link to the failing run, and long titles are no longer cut off inside a word.
- An earlier pull request for the same run is found by the run it names, not by its title, so rewording a diagnosis cannot open a second one.
- Every command now removes its container when it is told to stop. Before, only `mender work` did.
- The Claude-backed agent could not send a request with its default settings: the SDK refuses to wait for an answer that long unless it is streamed. It streams now. An answer that is cut off, or a missing sign-in, now ends the repair with a reason instead of a crash.

<!-- e.g., -->
<!-- Unreleased -->
<!-- v2.0.0 -->
<!-- v0.1.0 -->
<!-- v0.0.1 -->

[Unreleased]: https://github.com/dileepadev/mender/branches
[v0.1.0]: https://github.com/dileepadev/mender/releases/tag/v0.1.0
