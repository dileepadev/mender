"""Shared test doubles and builders.

Imported as ``tests.helpers`` — ``pythonpath = ["."]`` in the pytest
configuration puts the repository root on ``sys.path``.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from mender.github import GitHubClient, GitHubError
from mender.models import FileEdit, Patch
from mender.sandbox.runner import CommandResult


def result(command: str, exit_code: int = 0, stdout: str = "", stderr: str = "") -> CommandResult:
    """Build a command result without running anything."""
    return CommandResult(command=command, exit_code=exit_code, stdout=stdout, stderr=stderr)


class FakeRunner:
    """A runner that answers from a handler and records what it was asked."""

    name = "fake"

    def __init__(self, handler: Callable[[str, Path], CommandResult]) -> None:
        self.handler = handler
        self.calls: list[str] = []

    def run(
        self,
        command: str,
        *,
        workspace: Path,
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Record the command and return whatever the handler decides."""
        del timeout_seconds, env
        self.calls.append(command)
        return self.handler(command, workspace)


def edit(path: str, before: str | None, after: str | None) -> FileEdit:
    """Build a single file edit."""
    return FileEdit(path=path, before=before, after=after)


def patch_of(*edits: FileEdit, summary: str = "test patch") -> Patch:
    """Build a patch from edits."""
    return Patch(edits=list(edits), summary=summary)


class FakeGitHub(GitHubClient):
    """A GitHub client that answers from a dictionary instead of the network."""

    def __init__(self, responses: Mapping[str, object] | None = None) -> None:
        super().__init__()
        self.responses: dict[str, object] = dict(responses or {})
        self.requests: list[str] = []

    def text(self, repository: str, path: str, *, accept: str | None = None) -> str:
        """Return the response whose key the path starts with, longest first."""
        del accept
        self.requests.append(path)
        for key in sorted(self.responses, key=len, reverse=True):
            if path.startswith(key):
                response = self.responses[key]
                if isinstance(response, Exception):
                    raise response
                return response if isinstance(response, str) else json.dumps(response)
        raise GitHubError(f"GitHub refused {repository}/{path}: HTTP 404")


def git(directory: Path, *args: str) -> str:
    """Run git with an identity and none of the developer's configuration."""
    completed = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    )
    return completed.stdout.strip()


def commit_all(directory: Path, message: str = "change") -> str:
    """Commit everything in a directory and return the new commit."""
    git(directory, "add", "--all")
    git(directory, "commit", "--quiet", "--no-gpg-sign", "--allow-empty", "-m", message)
    return git(directory, "rev-parse", "HEAD")
