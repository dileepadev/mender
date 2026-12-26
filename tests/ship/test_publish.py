"""Tests for publishing the evidence package."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from tests.helpers import commit_all, edit, git, patch_of

from mender.github import GitHubClient, StaticToken
from mender.models import FailedRun
from mender.report import Outcome, RepairReport, Stage
from mender.ship.evidence import Evidence
from mender.ship.publish import DryRunPublisher, GitHubPublisher, Publisher, ShipError

RUN = FailedRun(repository="owner/repo", commit="a1b2c3d4")
EVIDENCE = Evidence(title="Fix: a thing", body="the body", labels=["mender"])
PATCH = patch_of(edit("src/a.py", "one\n", "two\n"))


def report(outcome: Outcome = Outcome.SHIPPED) -> RepairReport:
    """A minimal report in the given outcome."""
    return RepairReport(
        run=RUN,
        outcome=outcome,
        stopped_at=Stage.SHIP,
        reason="done",
        patch=PATCH,
    )


def checkout_of(root: Path, content: str = "one\n") -> Path:
    """A checkout holding the file the patch changes."""
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(content, encoding="utf-8")
    return root


def test_both_publishers_satisfy_the_protocol(tmp_path: Path) -> None:
    assert isinstance(DryRunPublisher(tmp_path), Publisher)
    assert isinstance(GitHubPublisher(), Publisher)


def test_the_dry_run_publisher_writes_a_pull_request_file(tmp_path: Path) -> None:
    target = DryRunPublisher(tmp_path / "out").publish(report(), EVIDENCE, workspace=tmp_path)

    assert Path(target).name == "pull-request-a1b2c3d.md"
    assert "the body" in Path(target).read_text()


def test_the_dry_run_publisher_names_abstentions_differently(tmp_path: Path) -> None:
    target = DryRunPublisher(tmp_path / "out").publish(
        report(Outcome.ABSTAINED), EVIDENCE, workspace=tmp_path
    )

    assert Path(target).name == "issue-a1b2c3d.md"


def test_the_dry_run_publisher_creates_its_output_directory(tmp_path: Path) -> None:
    DryRunPublisher(tmp_path / "deep" / "out").publish(report(), EVIDENCE, workspace=tmp_path)

    assert (tmp_path / "deep" / "out").is_dir()


# --- GitHub ------------------------------------------------------------------


class FakeProcess:
    """Records every command instead of running it."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.returncode = 0

    def __call__(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record the command and pretend it succeeded."""
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.returncode, "https://example/pr/1\n", "")


def test_a_shipped_report_branches_commits_pushes_and_opens_a_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)
    checkout_of(tmp_path)

    url = GitHubPublisher().publish(report(), EVIDENCE, workspace=tmp_path)

    verbs = [call[1] for call in fake.calls]
    assert verbs == ["checkout", "add", "commit", "push", "pr"]
    assert url == "https://example/pr/1"


def test_the_branch_name_is_derived_from_the_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)
    checkout_of(tmp_path)

    GitHubPublisher().publish(report(), EVIDENCE, workspace=tmp_path)

    assert fake.calls[0][-1] == "mender/fix-a-thing-a1b2c3d"


def test_the_patch_is_written_before_it_is_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", FakeProcess())
    checkout_of(tmp_path)

    GitHubPublisher().publish(report(), EVIDENCE, workspace=tmp_path)

    assert (tmp_path / "src" / "a.py").read_text() == "two\n"


def test_an_abstention_opens_an_issue_instead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)

    GitHubPublisher().publish(report(Outcome.ABSTAINED), EVIDENCE, workspace=tmp_path)

    assert [call[1] for call in fake.calls] == ["issue"]
    assert "--label" in fake.calls[0]


def test_a_failing_command_is_reported_with_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "not a git repository")

    monkeypatch.setattr(subprocess, "run", failing)

    with pytest.raises(ShipError, match="not a git repository"):
        GitHubPublisher().publish(report(Outcome.ABSTAINED), EVIDENCE, workspace=tmp_path)


def test_a_missing_binary_is_an_actionable_error(tmp_path: Path) -> None:
    publisher = GitHubPublisher(gh_binary="definitely-not-installed")

    with pytest.raises(ShipError, match="not installed"):
        publisher.publish(report(Outcome.ABSTAINED), EVIDENCE, workspace=tmp_path)


# --- Doing it once, and as itself --------------------------------------------


def from_a_run(outcome: Outcome = Outcome.SHIPPED, **fields: Any) -> RepairReport:
    """A report for a run GitHub knows by number."""
    return report(outcome).model_copy(
        update={"run": RUN.model_copy(update={"run_id": 9, **fields})}
    )


@pytest.mark.parametrize("outcome", [Outcome.SHIPPED, Outcome.ABSTAINED])
def test_the_same_run_is_never_published_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Outcome
) -> None:
    """A worker can die after opening a pull request and before recording it."""
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)

    url = GitHubPublisher().publish(from_a_run(outcome), EVIDENCE, workspace=checkout_of(tmp_path))

    assert url == "https://example/pr/1"
    assert [call[2] for call in fake.calls] == ["list"]
    assert "mender-run:owner/repo:" in fake.calls[0][-1]  # not the title, which may be reworded
    assert (tmp_path / "src" / "a.py").read_text() == "one\n"


def test_the_fix_goes_to_the_branch_that_broke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)
    on_a_branch = report().model_copy(
        update={"run": RUN.model_copy(update={"branch": "release/2"})}
    )

    GitHubPublisher().publish(on_a_branch, EVIDENCE, workspace=checkout_of(tmp_path))

    created = fake.calls[-1]
    assert created[created.index("--base") + 1] == "release/2"


def test_a_patch_against_code_that_was_never_committed_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProcess()
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(ShipError, match="changed while the repair was running"):
        GitHubPublisher().publish(
            report(), EVIDENCE, workspace=checkout_of(tmp_path, "something else\n")
        )

    assert fake.calls == []


def test_labels_are_created_the_first_time_they_are_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def gh(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        known = any(call[1] == "label" for call in calls)
        if args[1] == "issue" and not known:
            return subprocess.CompletedProcess(
                args, 1, "", "could not add label: 'mender' not found"
            )
        return subprocess.CompletedProcess(args, 0, "https://example/issues/1\n", "")

    monkeypatch.setattr(subprocess, "run", gh)

    url = GitHubPublisher().publish(report(Outcome.ABSTAINED), EVIDENCE, workspace=tmp_path)

    assert url == "https://example/issues/1"
    assert [call[1] for call in calls] == ["issue", "label", "issue"]


def test_a_real_commit_is_mender_s_and_leaves_no_credential_behind(tmp_path: Path) -> None:
    """Everything but ``gh`` is real here: git, the remote, and the push."""
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    remote.mkdir()
    work.mkdir()
    git(remote, "init", "--quiet", "--bare")
    git(work, "init", "--quiet", "--initial-branch=main")
    git(work, "remote", "add", "origin", str(remote))
    checkout_of(work)
    commit_all(work)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\necho https://example/pr/1\n", encoding="utf-8")
    gh.chmod(0o755)

    GitHubPublisher(client=GitHubClient(StaticToken("minted")), gh_binary=str(gh)).publish(
        report(), EVIDENCE, workspace=work
    )

    pushed = git(remote, "log", "-1", "--format=%an <%ae>|%cn|%s", "mender/fix-a-thing-a1b2c3d")
    assert pushed == "Mender <mender@bot.invalid>|Mender|fix(mender): a thing"
    assert git(remote, "show", "mender/fix-a-thing-a1b2c3d:src/a.py") == "two"
    assert "minted" not in (work / ".git" / "config").read_text()
