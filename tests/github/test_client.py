"""Tests for calling ``gh``, driven by small stand-ins for the real binary."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mender.github import GitHubClient, GitHubError, StaticToken
from mender.github.client import valid_commit, valid_repository

REPOSITORY = "owner/repo"


def script(directory: Path, body: str) -> str:
    """Write an executable that stands in for ``gh``."""
    path = directory / "gh"
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


# --- Names that reach a command line -----------------------------------------


@pytest.mark.parametrize("name", ["owner/repo", "o-w/re.po_1", "a/.github"])
def test_a_repository_name_is_accepted(name: str) -> None:
    assert valid_repository(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "repo", "a/b/c", "../b", "a/..", "a/.", "-a/b", "a/b?x=1", "a/b c", "a/b\n", "a b/c"],
)
def test_anything_that_is_not_a_repository_name_is_refused(name: str) -> None:
    with pytest.raises(GitHubError):
        valid_repository(name)


@pytest.mark.parametrize("commit", ["a" * 40, "0123456789abcdef" * 4])
def test_both_kinds_of_full_commit_are_accepted(commit: str) -> None:
    assert valid_commit(commit) == commit


@pytest.mark.parametrize(
    "commit", ["", "main", "a" * 7, "A" * 40, "a" * 41, "--upload-pack=x", "a" * 40 + "\n"]
)
def test_anything_that_is_not_a_full_commit_is_refused(commit: str) -> None:
    with pytest.raises(GitHubError):
        valid_commit(commit)


# --- Requests ----------------------------------------------------------------


def test_a_response_is_decoded(tmp_path: Path) -> None:
    client = GitHubClient(gh_binary=script(tmp_path, """echo '{"path": "'$2'"}'"""))

    assert client.json(REPOSITORY, "actions/runs/1") == {"path": "repos/owner/repo/actions/runs/1"}


def test_a_refusal_carries_what_github_said(tmp_path: Path) -> None:
    client = GitHubClient(gh_binary=script(tmp_path, "echo 'HTTP 403: nope' >&2; exit 1"))

    with pytest.raises(GitHubError, match="HTTP 403: nope"):
        client.text(REPOSITORY, "actions/runs/1")


def test_a_body_that_is_not_json_is_an_error(tmp_path: Path) -> None:
    client = GitHubClient(gh_binary=script(tmp_path, "echo '<html>'"))

    with pytest.raises(GitHubError, match="other than JSON"):
        client.json(REPOSITORY, "actions/runs/1")


def test_a_missing_binary_is_an_actionable_error() -> None:
    with pytest.raises(GitHubError, match="not installed"):
        GitHubClient(gh_binary="definitely-not-installed").text(REPOSITORY, "x")


def test_a_missing_file_is_not_an_error_but_a_refusal_is(tmp_path: Path) -> None:
    missing = GitHubClient(
        gh_binary=script(tmp_path, "echo 'gh: Not Found (HTTP 404)' >&2; exit 1")
    )
    assert missing.file(REPOSITORY, "mender.yaml") is None

    refused = GitHubClient(gh_binary=script(tmp_path, "echo 'HTTP 500' >&2; exit 1"))
    with pytest.raises(GitHubError):
        refused.file(REPOSITORY, "mender.yaml")


def test_a_log_with_colours_in_it_is_asked_for_again(tmp_path: Path) -> None:
    """Newer versions of gh refuse to print one, and nearly every log has some."""
    client = GitHubClient(
        gh_binary=script(
            tmp_path,
            'case "$*" in *--allow-escape-sequences*) echo log;; '
            "*) echo 'use --allow-escape-sequences' >&2; exit 1;; esac",
        )
    )

    assert client.text(REPOSITORY, "actions/jobs/1/logs") == "log\n"


# --- Credentials -------------------------------------------------------------


def test_a_token_goes_in_the_environment_and_nowhere_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "the-operators-own")

    environment = GitHubClient(StaticToken("minted")).environment(REPOSITORY)

    assert environment["GH_TOKEN"] == "minted"
    assert "GITHUB_TOKEN" not in environment
    assert not any(
        "minted" in value for key, value in environment.items() if key.startswith("GIT_CONFIG")
    )


def test_git_is_told_to_ask_gh_and_never_a_person(tmp_path: Path) -> None:
    environment = GitHubClient().environment(REPOSITORY)
    helpers = subprocess.run(
        ["git", "config", "--get-all", "credential.https://github.com.helper"],
        cwd=tmp_path,
        env={**environment, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        capture_output=True,
        text=True,
        check=True,
    )

    # The empty entry discards whatever helper the machine had configured.
    assert helpers.stdout.splitlines() == ["", "!gh auth git-credential"]
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
