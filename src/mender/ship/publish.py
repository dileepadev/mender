"""Step 7 of the loop: put the evidence where a human will see it.

Two publishers ship. The dry-run one writes the package to a file and is the
default, because opening pull requests on somebody's repository is not a thing
to do by accident. The GitHub one does the real work, and only when asked.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Protocol, runtime_checkable

from mender.github.client import GitHubClient, GitHubError
from mender.models import FailedRun, Patch
from mender.patch.workspace import apply_patch, resolve_within
from mender.report import Outcome, RepairReport
from mender.ship.evidence import Evidence, run_marker

GIT_TIMEOUT_SECONDS = 300

BRANCH_NAMESPACE = "mender/"
"""Every branch Mender pushes starts with this, which is how it knows its own."""

LABELS = {
    "mender": ("5319e7", "Opened by Mender"),
    "mender:abstained": ("d4c5f9", "Mender diagnosed this and declined to ship a fix"),
}


class ShipError(RuntimeError):
    """Raised when the evidence package could not be published."""


@runtime_checkable
class Publisher(Protocol):
    """Delivers a rendered evidence package somewhere a human will read it."""

    name: str

    def publish(self, report: RepairReport, evidence: Evidence, *, workspace: Path) -> str:
        """Publish the package and return a reference to it."""
        ...


class DryRunPublisher:
    """Writes the evidence package to a local file instead of publishing it.

    The default. Mender's output is reviewable before anything reaches a
    repository, which is also what makes the eval corpus runnable without a
    GitHub account.
    """

    name = "dry-run"

    def __init__(self, output_dir: Path) -> None:
        """Store the directory packages are written to."""
        self.output_dir = output_dir

    def publish(self, report: RepairReport, evidence: Evidence, *, workspace: Path) -> str:
        """Write the package to a markdown file.

        Args:
            report: The finished repair report.
            evidence: The rendered title and body.
            workspace: Unused; kept to satisfy the publisher interface.

        Returns:
            The path the package was written to.
        """
        del workspace
        self.output_dir.mkdir(parents=True, exist_ok=True)
        kind = "pull-request" if report.outcome is Outcome.SHIPPED else "issue"
        target = self.output_dir / f"{kind}-{report.run.short_commit or 'run'}.md"
        target.write_text(f"# {evidence.title}\n\n{evidence.body}\n", encoding="utf-8")
        return str(target)


class GitHubPublisher:
    """Opens a real pull request, or a real issue, through the ``gh`` CLI.

    A shipped fix becomes a branch, a commit, and a pull request. Everything
    else becomes an issue carrying the diagnosis. Mender never merges either,
    and never force-pushes.

    Publishing the same run twice returns what the first time opened. A worker
    that dies between opening a pull request and recording that it did will be
    asked to do it again.
    """

    name = "github"

    def __init__(
        self,
        *,
        base_branch: str = "main",
        branch_prefix: str = f"{BRANCH_NAMESPACE}fix",
        remote: str = "origin",
        client: GitHubClient | None = None,
        git_binary: str = "git",
        gh_binary: str = "gh",
    ) -> None:
        """Configure how the branch and pull request are created.

        Args:
            base_branch: The branch the pull request targets when the run does
                not say which branch it was on.
            branch_prefix: Prefix for the branch Mender pushes.
            remote: Git remote to push to.
            client: Supplies credentials and the identity commits are made
                under. Defaults to the account ``gh`` is signed in as.
            git_binary: Git executable.
            gh_binary: GitHub CLI executable.
        """
        self.base_branch = base_branch
        self.branch_prefix = branch_prefix
        self.remote = remote
        self.git_binary = git_binary
        self.gh_binary = gh_binary
        self.client = client or GitHubClient(gh_binary=gh_binary)

    def publish(self, report: RepairReport, evidence: Evidence, *, workspace: Path) -> str:
        """Open a pull request for a proven fix, or an issue for anything else.

        Args:
            report: The finished repair report.
            evidence: The rendered title and body.
            workspace: The git checkout the patch applies to.

        Returns:
            The URL of the pull request or issue.

        Raises:
            ShipError: If git or the GitHub CLI failed.
        """
        try:
            environment = self._environment(report.run)
        except GitHubError as exc:
            raise ShipError(str(exc)) from exc
        if report.outcome is Outcome.SHIPPED and report.patch is not None:
            return self._open_pull_request(
                report.run, report.patch, evidence, workspace, environment
            )
        return self._open_issue(report.run, evidence, workspace, environment)

    def _environment(self, run: FailedRun) -> dict[str, str]:
        """Credentials and identity for every command one publication runs."""
        bot = self.client.tokens.identity(run.repository)
        return {
            **self.client.environment(run.repository),
            "GIT_AUTHOR_NAME": bot.name,
            "GIT_AUTHOR_EMAIL": bot.email,
            "GIT_COMMITTER_NAME": bot.name,
            "GIT_COMMITTER_EMAIL": bot.email,
        }

    def _open_pull_request(
        self,
        run: FailedRun,
        patch: Patch,
        evidence: Evidence,
        workspace: Path,
        environment: dict[str, str],
    ) -> str:
        """Branch, commit, push, and open the pull request."""
        branch = f"{self.branch_prefix}-{_slug(evidence.title)}-{run.short_commit}"
        existing = self._published("pr", run, workspace, environment)
        if existing:
            return existing
        _require_unmodified(workspace, patch)

        def git(*args: str) -> None:
            _run([self.git_binary, *args], workspace, environment)

        git("checkout", "-b", branch)
        apply_patch(workspace, patch)
        git("add", "--", *patch.paths)
        git(
            "commit",
            # Signing would use the operator's key for a commit they did not make.
            "--no-gpg-sign",
            "-m",
            f"fix(mender): {evidence.title.removeprefix('Fix: ')}",
            "-m",
            "Authored by Mender. The regression test and proof are in the pull request.",
        )
        git("push", "--set-upstream", self.remote, branch)
        return self._create(
            "pr",
            # The fix belongs on the branch that broke. Aimed anywhere else, the
            # pull request would carry that branch's other commits with it.
            ["--base", run.branch or self.base_branch, "--head", branch],
            evidence,
            workspace,
            environment,
        )

    def _open_issue(
        self,
        run: FailedRun,
        evidence: Evidence,
        workspace: Path,
        environment: dict[str, str],
    ) -> str:
        """Open the abstention issue."""
        existing = self._published("issue", run, workspace, environment)
        if existing:
            return existing
        return self._create("issue", [], evidence, workspace, environment)

    def _published(
        self, kind: str, run: FailedRun, workspace: Path, environment: dict[str, str]
    ) -> str:
        """Find what an earlier attempt at this run opened, if anything.

        Matched on the marker in the body. The title and the branch are named
        after the diagnosis, and a newer Mender may word that differently.
        """
        if run.run_id is None:
            return ""
        return _run(
            [
                self.gh_binary,
                *(kind, "list", "--label", "mender", "--state", "all"),
                *("--limit", "100", "--json", "url,body"),
                "--jq",
                f'[.[] | select(.body | contains("{run_marker(run)}"))][0].url // empty',
            ],
            workspace,
            environment,
        )

    def _create(
        self,
        kind: str,
        extra: list[str],
        evidence: Evidence,
        workspace: Path,
        environment: dict[str, str],
    ) -> str:
        """Open an issue or a pull request, creating Mender's labels if needed."""
        args = [self.gh_binary, kind, "create", *extra]
        args += ["--title", evidence.title, "--body", evidence.body]
        for label in evidence.labels:
            args += ["--label", label]
        try:
            return _run(args, workspace, environment)
        except ShipError as exc:
            # A repository Mender has never published to does not have its
            # labels yet, and gh refuses to guess.
            if "not found" not in str(exc) or "label" not in str(exc):
                raise
        for label in evidence.labels:
            colour, description = LABELS.get(label, ("ededed", ""))
            _run(
                [
                    *(self.gh_binary, "label", "create", label, "--force"),
                    *("--color", colour, "--description", description),
                ],
                workspace,
                environment,
            )
        return _run(args, workspace, environment)


def _require_unmodified(workspace: Path, patch: Patch) -> None:
    """Check that a patch starts from the code that is actually committed.

    The patch was built against a directory a repository's own test suite could
    write to. If a file there no longer matched the commit, the pull request
    would carry changes that nobody proposed and the evidence never mentions.
    """
    for edit in patch.effective_edits:
        target = resolve_within(workspace, edit.path)
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if edit.before != current:
            raise ShipError(
                f"{edit.path} changed while the repair was running, so the patch no "
                f"longer describes what would be committed. Nothing was published."
            )


def _run(args: list[str], workspace: Path, environment: dict[str, str]) -> str:
    """Run a command and return its trimmed output, or raise."""
    try:
        completed = subprocess.run(  # noqa: S603 - argument list, never a shell
            args,
            cwd=workspace,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env=environment,
        )
    except FileNotFoundError as exc:
        raise ShipError(f"{args[0]!r} is not installed or not on PATH.") from exc
    except subprocess.SubprocessError as exc:
        raise ShipError(f"{' '.join(args[:2])} failed: {exc}") from exc
    if completed.returncode != 0:
        raise ShipError(
            f"{' '.join(args[:2])} exited {completed.returncode}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    return completed.stdout.strip()


def _slug(text: str) -> str:
    """Turn a title into a branch-safe slug."""
    allowed = [
        char.lower() if char.isalnum() else "-" for char in text.removeprefix("Fix: ").strip()
    ]
    slug = "".join(allowed)
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-")[:60] or "repair"
