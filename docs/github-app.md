# Running Mender as a GitHub App

How to connect Mender to a repository, so that a failed GitHub Actions run reaches it without anybody pasting a URL.

You do not need any of this to try Mender out. `mender run <run URL>` uses whatever account the `gh` command is signed in as, and writes its result to a file. An App is worth setting up when you want Mender to act on its own, under its own name, with less access than you have.

> **Partly proven.** `mender run` has signed in as a real App and opened [a pull request](https://github.com/dileepadev/mender-experiment/pull/2) and [an issue](https://github.com/dileepadev/mender-experiment/issues/1) on a repository built for the purpose. The webhook route, `mender watch` with `mender work`, has taken a delivery sent by GitHub to a proven fix, as a dry run. That one came from a webhook on the repository, relayed by GitHub's `gh webhook forward`, rather than from the App's own webhook. Start with a repository you do not mind experimenting on, and leave out `--publish github` until the dry runs look right.

## Table of Contents

- [Create the App](#create-the-app)
- [Prepare the repository](#prepare-the-repository)
- [Run it](#run-it)
- [Switch it off](#switch-it-off)
- [What Mender will not act on](#what-mender-will-not-act-on)

## Create the App

Create it from **Settings → Developer settings → GitHub Apps → New GitHub App**.

**Repository permissions.** These five, and no others:

| Permission | Access | Needed for |
| --- | --- | --- |
| Actions | Read | The failed run, its jobs, and their logs |
| Contents | Read and write | Checking out the code, and pushing a branch |
| Issues | Read and write | The report when Mender declines, and the kill-switch label |
| Metadata | Read | Required by GitHub |
| Pull requests | Read and write | Opening the fix |

Do not grant **Workflows**. Without it, GitHub refuses any push that changes a workflow file, whatever Mender does. That is a second lock on a door Mender's own policy already keeps shut.

Mender asks for one token per repository and limits each token to these permissions, even if the App was granted more.

**Webhook.** Set the URL to wherever `mender watch` can be reached, and set a long random secret. Subscribe to **Workflow run** only.

**Private key.** Generate one and store the file where only the Mender process can read it. Browsers save it readable by every account on the machine, so run `chmod 600` on it.

Then install the App on the repositories you choose, rather than on all of them.

## Prepare the repository

A repository opts in by having a `mender.yaml` on its default branch. Without one, Mender ignores it. This is the smallest useful file for a project that uses `pip`:

```yaml
version: 1
test_command: python -m pytest
sandbox:
  setup_command: pip install --user -r requirements.txt
```

For a project that uses `uv`:

```yaml
version: 1
test_command: uv run --no-sync pytest
lint_command: uv run --no-sync ruff check .
sandbox:
  image: ghcr.io/astral-sh/uv:python3.12-bookworm
  setup_command: uv sync --locked --dev
```

`setup_command` is the only command that runs with the network on. Everything after it runs without, so the other commands must not try to install anything.

Check the file with `mender validate`. Every key is explained in [mender.yaml](../mender.yaml).

## Run it

Two processes share one directory. The receiver only records failures, so it can answer GitHub quickly. The worker does everything else, one run at a time.

```bash
export MENDER_WEBHOOK_SECRET=...            # the secret you gave GitHub
uv run mender watch --inbox mender-inbox
```

```bash
export MENDER_APP_ID=123456
export MENDER_APP_PRIVATE_KEY_FILE=/path/to/key.pem
uv run mender work --inbox mender-inbox
```

The receiver listens on `127.0.0.1:8000` and speaks plain HTTP. Put something that terminates TLS in front of it. The worker needs Docker, `git`, `gh`, and `openssl`.

The worker writes its results to `mender-out/` until you add `--publish github`.

The inbox can be read like any directory:

| Path | Holds |
| --- | --- |
| `mender-inbox/` | Runs waiting their turn |
| `mender-inbox/processing/` | The run being worked on |
| `mender-inbox/done/` | Finished runs, with the outcome and the reason |
| `mender-inbox/failed/` | Runs Mender itself could not finish, after three attempts |

## Switch it off

Either of these halts Mender on a repository immediately, including work already in progress:

- set `enabled: false` in `mender.yaml` on the default branch
- put the label `mender:halt` on any open issue or pull request

If Mender cannot reach GitHub to check, it behaves as though it has been switched off.

## What Mender will not act on

- A repository with no `mender.yaml` on its default branch.
- A run whose commit comes from a fork. Mender only pushes to branches of the repository itself.
- A run on one of its own `mender/` branches. It does not repair its own repairs.

It says which of these applied in `mender-inbox/done/`, and says nothing on GitHub.
