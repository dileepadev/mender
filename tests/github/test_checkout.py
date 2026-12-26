"""Tests for checking out a failing commit, against real local repositories."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.helpers import commit_all, git

from mender.diagnose.context import diff_since_last_green
from mender.github import GitHubClient, GitHubError, checkout
from mender.models import FailedRun


@pytest.fixture(params=["sha1", "sha256"])
def remote(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, str, str]:
    """A repository with a green commit, a red one, and work after it."""
    root = tmp_path / "remote"
    root.mkdir()
    git(root, "init", "--quiet", f"--object-format={request.param}", "--initial-branch=main")
    git(root, "config", "uploadpack.allowAnySHA1InWant", "true")
    commits = []
    for content in ("green", "red", "later"):
        (root / "a.py").write_text(f"STATE = '{content}'\n", encoding="utf-8")
        commits.append(commit_all(root, content))
    return root, commits[0], commits[1]


def run_at(commit: str, *, last_green: str | None = None) -> FailedRun:
    """A failed run at a commit."""
    return FailedRun(repository="owner/repo", commit=commit, last_green_commit=last_green)


def test_the_code_is_what_it_was_when_it_failed(remote: tuple[Path, str, str]) -> None:
    root, _, red = remote

    with checkout(GitHubClient(), run_at(red), remote=str(root)) as tree:
        assert (tree.workspace / "a.py").read_text() == "STATE = 'red'\n"
        assert (tree.source / "a.py").read_text() == "STATE = 'red'\n"


def test_the_last_green_commit_can_be_compared_with(remote: tuple[Path, str, str]) -> None:
    root, green, red = remote

    with checkout(GitHubClient(), run_at(red, last_green=green), remote=str(root)) as tree:
        diff = diff_since_last_green(tree.source, red, green)

    assert "-STATE = 'green'" in diff
    assert "+STATE = 'red'" in diff


def test_a_last_green_commit_that_is_gone_is_done_without(remote: tuple[Path, str, str]) -> None:
    root, _, red = remote

    with checkout(GitHubClient(), run_at(red, last_green="f" * len(red)), remote=str(root)) as tree:
        assert (tree.workspace / "a.py").is_file()


def test_what_the_sandbox_does_to_its_copy_does_not_reach_git(
    remote: tuple[Path, str, str],
) -> None:
    """A hook left in the workspace must never be one the host would run."""
    root, _, red = remote

    with checkout(GitHubClient(), run_at(red), remote=str(root)) as tree:
        hook = tree.workspace / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch /tmp/owned\n", encoding="utf-8")
        (tree.workspace / "a.py").write_text("changed", encoding="utf-8")

        assert not (tree.source / ".git" / "hooks" / "pre-commit").exists()
        assert git(tree.source, "status", "--porcelain") == ""


def test_both_copies_are_deleted_afterwards(remote: tuple[Path, str, str]) -> None:
    root, _, red = remote

    with (
        pytest.raises(RuntimeError),
        checkout(GitHubClient(), run_at(red), remote=str(root)) as tree,
    ):
        raise RuntimeError("the repair crashed")

    assert not tree.source.exists()
    assert not tree.workspace.exists()


def test_a_commit_that_does_not_exist_is_an_error(remote: tuple[Path, str, str]) -> None:
    root, _, red = remote

    with (
        pytest.raises(GitHubError, match="git fetch failed"),
        checkout(GitHubClient(), run_at("f" * len(red)), remote=str(root)),
    ):
        pass


@pytest.mark.parametrize("commit", ["main", "a1b2c3d", "--upload-pack=touch /tmp/owned"])
def test_only_a_full_commit_is_ever_fetched(commit: str) -> None:
    with (
        pytest.raises(GitHubError, match="not a full commit"),
        checkout(GitHubClient(), run_at(commit)),
    ):
        pass
