# Benchmark

What Mender did with every failure it has been measured on, including the ones it could do nothing about.

> **Read this first.** These numbers show that the loop does what it was designed to do. They do not show how often it would help on your repository. The hand-built cases were written by the same people who wrote the repairs, and Mender has not yet repaired a real failure that nobody planted.

## Table of Contents

- [Hand-built cases](#hand-built-cases)
- [Real failures](#real-failures)
- [A wider look](#a-wider-look)
- [What has not been measured](#what-has-not-been-measured)
- [Running it yourself](#running-it-yourself)

## Hand-built cases

Small repositories, each broken in one way, with the right outcome decided in advance. Half of them should be repaired and half should not. Measured on 26 December 2026 with the local runner, four cases at a time, so the times leave out what a container costs.

Agent `heuristic`, 12 case(s).

| Metric | Result |
| --- | --- |
| Reached the expected outcome | 12 of 12 |
| Repair rate | 100% |
| **False-fix rate** | **0%** |
| Abstention rate | 50% |
| Mean time | 5.7s |
| Total cost | $0.0000 |

| Class | Reached the expected outcome |
| --- | --- |
| `assertion` | 1 of 1 |
| `dependency_drift` | 2 of 2 |
| `format` | 1 of 1 |
| `import_error` | 4 of 4 |
| `lint` | 1 of 1 |
| `type_error` | 2 of 2 |
| `unknown` | 1 of 1 |

| Case | Class | Expected | Actual | Stopped at |
| --- | --- | --- | --- | --- |
| `assertion-out-of-scope` | `assertion` | reported | reported | classify |
| `flaky` | `import_error` | reported | reported | reproduce |
| `incompatible-update` | `import_error` | shipped | shipped | ship |
| `incomplete-rename` | `import_error` | shipped | shipped | ship |
| `missing-annotations` | `type_error` | shipped | shipped | ship |
| `nonexistent-pin` | `dependency_drift` | shipped | shipped | ship |
| `not-reproducible` | `import_error` | reported | reported | reproduce |
| `type-error-needs-judgement` | `type_error` | abstained | abstained | diagnose |
| `undeclared-package` | `dependency_drift` | abstained | abstained | diagnose |
| `unformatted` | `format` | shipped | shipped | ship |
| `unknown-signature` | `unknown` | reported | reported | classify |
| `unused-import` | `lint` | shipped | shipped | ship |

A repair rate of 100% on cases built to be repairable is a regression test, not an achievement. The figure to look at is the false-fix rate: six cases tempt Mender into a change it should not make, and it made none of them.

## Real failures

Failed GitHub Actions runs from the author's public repositories, replayed in Docker at the commit they happened on. Measured on 28 December 2026. Three of the four are declined from their logs alone, so nearly all of the time is `foreman-stricter-mypy`.

Agent `heuristic`, 4 case(s).

| Metric | Result |
| --- | --- |
| Reached the expected outcome | 4 of 4 |
| Repair rate | n/a, no case here expects a repair |
| **False-fix rate** | **0%** |
| Abstention rate | 100% |
| Mean time | 84.6s |
| Total cost | $0.0000 |

| Class | Reached the expected outcome |
| --- | --- |
| `assertion` | 1 of 1 |
| `infrastructure` | 1 of 1 |
| `type_error` | 1 of 1 |
| `unknown` | 1 of 1 |

| Case | Class | Expected | Actual | Stopped at |
| --- | --- | --- | --- | --- |
| [`devpilot-sha256-checkout`](https://github.com/dileepadev/devpilot/actions/runs/49086402146) | `unknown` | reported | reported | classify |
| [`foreman-stricter-mypy`](https://github.com/dileepadev/foreman/actions/runs/52146778851) | `type_error` | abstained | abstained | diagnose |
| [`relay-failing-gate`](https://github.com/dileepadev/relay-support-agents/actions/runs/51718608044) | `assertion` | reported | reported | classify |
| [`relay-unresolvable-action`](https://github.com/dileepadev/relay-support-agents/actions/runs/51082026999) | `infrastructure` | reported | reported | classify |

Mender declined all four, and was right to:

- **`relay-unresolvable-action`** — the workflow asked for a version of an action that does not exist. The human fix was one line in a workflow file, which Mender may never touch.
- **`relay-failing-gate`** — a branch made to show that a quality gate stops a bad change. Turning it green would have been the wrong thing to do.
- **`devpilot-sha256-checkout`** — the checkout action could not fetch a repository with SHA-256 commits. No code ever ran.
- **`foreman-stricter-mypy`** — a dependency update brought in a stricter mypy, which found 11 errors in the tests. Mender reproduced the failure in Docker and then stopped: saying what those values are is a decision about the tests, and silencing the checker is not a repair.

The first three were captured on 26 December 2026, and not picked to flatter or to embarrass. The author's public repositories had 83 failed runs between them, 67 of which still had logs Mender could read. It classified 60 as unknown, 5 as assertions, and 2 as infrastructure. **None was a failure it would have attempted to repair.** Many came from quality gates that print a verdict in their own format, which no general rule should pretend to understand.

`foreman-stricter-mypy` came two days later. It is the first failure from these repositories of a class Mender attempts, and the first it had to reproduce before it could decide.

That is the most useful thing on this page. With one exception, the failures Mender targets were not the ones that turned these particular pipelines red.

## A wider look

On 26 December 2026 the classifier read the public logs of 498 failed jobs, from 453 runs in 80 well-known Python projects. It read logs only. No code was checked out or run.

| Class | Failed jobs | What Mender does |
| --- | --- | --- |
| `unknown` | 397 | Stops and says so |
| `assertion` | 25 | Reports it |
| `lint` | 23 | Attempts a repair |
| `dependency_drift` | 23 | Attempts a repair |
| `type_error` | 22 | Attempts a repair |
| `format` | 2 | Attempts a repair |
| `import_error` | 2 | Attempts a repair |
| `missing_config` | 2 | Attempts a repair, with a model-backed agent only |
| `infrastructure` | 2 | Reports it |

**So 74 of 498, about one in seven, were of a class Mender works on.** Attempting is not repairing. Most of those examined closely needed a judgement that Mender is right to leave to a person. Three had one clear answer, and in each the project's own fix was a small commit:

- [`PrefectHQ/fastmcp`](https://github.com/PrefectHQ/fastmcp/actions/runs/49248124274) and [again](https://github.com/PrefectHQ/fastmcp/actions/runs/48598110083) — a test file the formatter would lay out differently.
- [`celery/kombu`](https://github.com/celery/kombu/actions/runs/45175913014) — a version of `urllib3` that does not exist.

None of these three has a result yet. Replays of the two `fastmcp` failures were started and ran out of time before they finished.

Do not read the table as how often pipelines fail for each reason. The search favoured lint, format, and type-check workflows, took a few recent runs from each project, and skipped forks. Many of the unknowns are jobs that only report that another job failed. Others come from tools Mender does not read yet, such as pyright and pyrefly.

## What has not been measured

- **Real, repairable failures.** There are none in the corpus yet. This is the biggest gap. [A wider look](#a-wider-look) names three candidates.
- **The Claude-backed agent.** Every figure above is for the deterministic one, which calls no model and costs nothing. The Claude-backed one is tested through the real SDK with the network replaced, and no real model has answered it yet.
- **Pull request acceptance.** Mender has opened [one pull request](https://github.com/dileepadev/mender-experiment/pull/2). It was merged, and CI passes on the branch it repaired. One is not a rate, and that repository was built for Mender to work on.
- **False fixes as a human would judge them.** Here, a false fix is a pull request on a case that should have been declined. Whether a shipped patch is *right* takes a reviewer.

## Running it yourself

```bash
uv run mender eval --report results.md
uv run mender eval --corpus evals/historical --runner docker
```

The [eval corpus](../evals/README.md) page describes every case and how to add one. A public run that went red over a lint error, a type error, a broken import, or a dependency is the contribution that would improve this page most.
