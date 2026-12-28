# Mender

<!-- markdownlint-disable-next-line MD033 -->
<img src="docs/assets/logo.svg" alt="Mender logo: an M whose middle stroke is a check mark" width="112" align="right">

**CI that fixes itself, and proves the fix.**

Mender watches your pipeline, reproduces failures in a sandbox, diagnoses the root cause, and opens a pull request containing both the fix and the regression test that proves it. When it cannot prove a fix, it opens an issue with its diagnosis instead of guessing.

> **Status: early development.** Mender takes a failed GitHub Actions run from its URL, or from a webhook, through the whole loop, and the safety model below is enforced in code. Its first pull request has been merged, in a repository built for testing it. Until it has done the same in a repository that was not, run it dry, which is the default. See [TODO.md](TODO.md) for the current state and [docs/benchmark.md](docs/benchmark.md) for the numbers.

[Website](https://dileepadev.github.io/mender/) · [How it works](docs/how-it-works.md) · [Safety and limits](docs/safety-and-limits.md) · [Benchmark](docs/benchmark.md) · [All docs](docs/README.md)

---

## What it has done

Two branches of [mender-experiment](https://github.com/dileepadev/mender-experiment) were broken on purpose, and Mender took each failed run from there.

| What broke | What Mender did |
| --- | --- |
| A function was renamed and one caller was missed | [Opened a pull request](https://github.com/dileepadev/mender-experiment/pull/2) with the fix and a test that fails without it. A person merged it. |
| A discount was applied after tax instead of before it | [Opened an issue](https://github.com/dileepadev/mender-experiment/issues/1) saying why it would not attempt a fix |

---

## Why this exists

Coding agents are everywhere. Agents that **close the loop** are not.

Existing tools suggest fixes to a human at a keyboard, or report failures to a channel. The gap is everything between detection and a verified fix: reproducing the failure in isolation, finding the cause, authoring a minimal patch, writing the test that catches the regression, and confirming the suite still passes.

The distinction that matters is **suggestion versus verified outcome**. Wiring a model to a stack trace is easy. Proving the fix works — and declining to open a PR when it doesn't — is the engineering.

---

## The loop

```text
1. WATCH      pipeline webhook → failed run
2. CLASSIFY   parse logs → failure class + confidence
              └── unknown class → stop, report
3. REPRODUCE  sandbox: check out commit, run the failing test
              └── cannot reproduce → flaky path (re-run N times)
4. DIAGNOSE   agent receives failing test, trace, diff since last green, file context
5. FIX        minimal patch, constrained by blast-radius policy
6. PROVE      failing test must pass; full suite must not regress
              └── cannot prove → open an issue with the diagnosis, not a PR
7. SHIP       PR containing diagnosis, patch, regression test, before/after logs
```

Steps **3** and **6** are the product. The rest is plumbing.

---

## Safety model

An autonomous agent editing code needs hard limits, not prompt instructions.

**Never weakens a test to make CI green.** Patches that relax assertions, skip tests, or loosen thresholds are rejected by policy before they reach a PR. This is the failure mode that would make the whole idea dangerous, so it is enforced in code rather than requested in a prompt.

**Blast radius is declarative.** A policy file sets maximum files touched, maximum lines changed, path allowlists, and never-touch globs — CI configuration, secrets, migrations, workflow definitions. The agent proposes; policy disposes.

**Sandboxed reproduction.** Ephemeral containers, no network by default, hard timeouts, resource caps. One command, the one that installs dependencies, runs with the network on.

**A kill switch.** `enabled: false` in `mender.yaml`, or the label `mender:halt` on any open issue or pull request. It is checked before anything runs and again before anything is published.

**Abstention is a feature.** A system that knows when to stop is worth more than one with a higher raw fix rate.

---

## Failure classes

What the default agent, which calls no model, does with each kind of failure.

| Class | What Mender does |
| --- | --- |
| Broken imports and unfinished renames | Repairs |
| Unused imports | Repairs. It is the only lint rule the default agent fixes so far |
| Formatting | Repairs, with the repository's own formatter |
| Type errors | Repairs when there is one clear answer, otherwise opens an issue |
| Dependency drift and version breaks | Repairs, by changing versions only, and only where a repository opts in |
| Missing config keys | Attempts a repair with the Claude-backed agent only |
| Flaky tests | Reports them for quarantine, and never edits the test |
| Failing assertions | Reports them. Repairing them is for later |
| Logic bugs | Out of scope for now |
| Infrastructure and network failures | Reports them |

Logic bugs are deliberately excluded early. Confident wrongness on subtle bugs is the fastest way to lose trust in an autonomous tool.

---

## Measurement

Mender is measured against a corpus of failures with known correct outcomes, and the results are published in [docs/benchmark.md](docs/benchmark.md), including the unflattering ones. Most of the corpus is hand-built so far. The part taken from real CI history is small, and says so.

All 12 hand-built cases end the way they should: six repaired, six declined, and no false fixes. That shows the loop does what it was designed to do, not how often it would help on your repository.

What is tracked, or will be once there is enough to count:

- Repair rate by failure class
- **False-fix rate** — patches that passed CI but were wrong on human review
- PR acceptance rate (merged without modification), which one merged pull request is too few to give
- Mean time from failure to PR
- Cost per repair
- Abstention rate

The false-fix rate is published deliberately. It is the number that makes the others believable.

---

## Architecture

```text
mender/
├── mender.yaml                # repo configuration
├── src/mender/
│   ├── cli.py                 # one command per stage, plus `repair`
│   ├── config.py              # mender.yaml schema and the built-in protections
│   ├── models.py              # the values each stage hands the next
│   ├── repair.py              # the loop, and every exit from it
│   ├── report.py              # the record of one trip through the loop
│   ├── evals.py               # the corpus and replay harness
│   ├── intake.py              # is this failure Mender's business at all?
│   ├── worker.py              # works through the queue, one run at a time
│   ├── dependencies.py        # reads manifests and lockfiles
│   ├── redaction.py           # takes anything that looks like a credential out of logs
│   ├── tracing.py             # optional tracing to Langfuse
│   ├── watch/                 # CI webhook and the queue behind it
│   ├── github/                # App tokens, logs, runs, and checkout
│   ├── classify/              # log parsers per language and framework
│   ├── sandbox/               # containerised reproduction
│   ├── policy/                # blast radius and the test-weakening detector
│   ├── diagnose/              # provider-agnostic agent layer
│   ├── patch/                 # applying and reverting under policy
│   ├── verify/                # the proof step
│   └── ship/                  # PR authoring with evidence
├── policies/                  # the default policy shipped with Mender
└── evals/
    ├── corpus/                # broken repositories with known outcomes
    └── historical/            # real failed runs, replayed at their commit
```

Nothing in `diagnose/` can reach a repository without passing through
`policy/`, and `policy/` never sees the logs. An injection that successfully
confuses the agent still has to get a forbidden patch past code that was never
exposed to the text that did the confusing.

---

## Using it

You need [uv](https://docs.astral.sh/uv/), Git, Docker, and [gh](https://cli.github.com/), signed in.

```bash
git clone https://github.com/dileepadev/mender.git
cd mender
uv sync --dev
```

Then take a failed run through the whole loop. Nothing is posted to GitHub:

```bash
uv run mender run https://github.com/OWNER/NAME/actions/runs/ID
```

Each stage is also a command of its own:

```bash
uv run mender validate                              # check a mender.yaml
uv run mender classify build.log                    # what kind of failure is this?
uv run mender reproduce build.log -w /path/to/repo  # can it be made to happen again?
uv run mender repair build.log -w /path/to/repo     # the whole loop, on a checkout you have
uv run mender eval                                  # run the corpus and print the numbers
```

`run` reads the logs through `gh`, checks the code out at the failing commit, and
repairs it or declines to. To try it on a repository that has no `mender.yaml`
yet, pass one with `--config`. That works for dry runs only.

To handle failures as they happen, run the receiver and the worker side by side:

```bash
uv run mender watch   # receives webhooks and queues failed runs
uv run mender work    # takes them through the loop
```

[docs/github-app.md](docs/github-app.md) covers the GitHub App behind them.

Every command writes its evidence package to a file by default. Add
`--publish github` to open a real pull request or issue, and `--agent anthropic`
to use a Claude-backed agent instead of the deterministic one. That needs the
optional extra (`uv sync --extra agent`), and `ant auth login` or an
`ANTHROPIC_API_KEY`. No real model has answered it yet, so treat it as untried. Add
`--trace langfuse` to record each stage (`uv sync --extra tracing`, and the usual
`LANGFUSE_*` variables).

`run` and `work` only run fetched code in Docker, unless you pass
`--runner local`. `repair` and `reproduce` default to Docker too, but fall back
to running commands directly, with a warning, when no daemon is available. The
local runner has no container, no network isolation, and no resource caps. Only
point it at code you would run yourself.

---

## Roadmap

### Stage 0 — Proof of concept

- [x] Webhook ingestion of failed runs
- [x] Sandbox reproduction of a failing test at a given commit
- [x] Log classifier for the first three failure classes
- [x] Policy engine and the test-weakening detector, with an adversarial suite
- [x] Diagnosis and minimal patch generation under policy
- [x] Verification step and PR authoring with evidence
- [x] Issue-instead-of-PR path when confidence is low
- [x] Eval corpus and harness, run in CI
- [x] Log fetching and checkout at the failing commit
- [x] A queue, a kill switch, and GitHub App authentication
- [x] Format, type-error, and dependency-drift repairs
- [x] Replay harness for real failures, and published results
- [x] First Mender-authored PR merged, in a repository built for testing it

The phase-by-phase plan, with exit criteria, is in [TODO.md](TODO.md).

### After v0.1.0 — Evidence from real repositories

- [ ] A Mender-authored PR merged into a repository that was not built for testing it
- [ ] Enough real, repairable failures in the corpus for its numbers to mean something
- [ ] Results for the Claude-backed agent

### Stage 1 — Installable

- [ ] Installable app any repository can add
- [ ] Configurable languages, test commands, and blast-radius limits
- [ ] Multi-language support

### Stage 2 — Fleet

- [ ] Recurring-failure analytics, mean time to repair, fix acceptance
- [ ] Per-repository learned patterns
- [ ] Team policy controls

---

## Author

Built by [Dileepa Bandara](https://dileepa.dev) — AI Engineer working on agents, MCP, and retrieval systems.

---

## Contributing and license

[CONTRIBUTING.md](CONTRIBUTING.md) explains how to help, and [SECURITY.md](SECURITY.md) how to report a vulnerability. Mender is released under the [MIT License](LICENSE).
