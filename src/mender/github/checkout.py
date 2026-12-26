"""Checking a repository out at the commit that failed.

Two copies are made, and the difference between them matters. The sandbox is
given the *workspace* and may do what it likes there. Git only ever runs in the
*source*, which no sandbox sees: a test suite that could write to a checkout's
``.git`` could leave a hook for the host to run when Mender commits its fix.
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from mender.github.client import GitHubClient, GitHubError, valid_commit, valid_repository
from mender.models import FailedRun

CLONE_TIMEOUT_SECONDS = 600
SHA256_LENGTH = 64


class Checkout(NamedTuple):
    """The two copies of a repository at one commit."""

    source: Path
    """Never mounted in a sandbox. Git commands run here."""

    workspace: Path
    """What the sandbox gets."""


@contextmanager
def checkout(
    client: GitHubClient, run: FailedRun, *, remote: str | None = None
) -> Iterator[Checkout]:
    """Check a run's repository out, and delete it again afterwards.

    Only the failing commit is fetched, plus the last green one when it is known
    so that the two can be compared.

    Args:
        client: Lends git its credentials.
        run: The failed run.
        remote: Where to fetch from. Defaults to the repository on GitHub.

    Yields:
        The checkout. Both copies are gone once the block ends.

    Raises:
        GitHubError: If the commit could not be fetched.
    """
    commit = valid_commit(run.commit)
    url = remote or f"https://github.com/{valid_repository(run.repository)}.git"
    with tempfile.TemporaryDirectory(prefix="mender-", ignore_cleanup_errors=True) as temporary:
        source = Path(temporary) / "source"
        source.mkdir()
        environment = client.environment(run.repository)

        def git(*args: str) -> None:
            _git(source, environment, *args)

        object_format = "sha256" if len(commit) == SHA256_LENGTH else "sha1"
        git("init", "--quiet", f"--object-format={object_format}")
        git("remote", "add", "origin", url)
        git("fetch", "--quiet", "--no-tags", "--depth=1", "origin", commit)
        git("checkout", "--quiet", "--detach", commit)
        if run.last_green_commit is not None:
            # History may have been rewritten since. The repair goes on without
            # the diff.
            with contextlib.suppress(GitHubError):
                green = valid_commit(run.last_green_commit)
                git("fetch", "--quiet", "--no-tags", "--depth=1", "origin", green)

        workspace = Path(temporary) / "workspace"
        shutil.copytree(source, workspace, symlinks=True)
        yield Checkout(source, workspace)


def _git(directory: Path, environment: dict[str, str], *args: str) -> None:
    """Run one git command, or say why it failed."""
    try:
        completed = subprocess.run(  # noqa: S603 - argument list, never a shell
            ["git", *args],  # noqa: S607 - git from PATH
            cwd=directory,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=CLONE_TIMEOUT_SECONDS,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitHubError(f"git {args[0]} failed: {exc}") from exc
    if completed.returncode != 0:
        raise GitHubError(f"git {args[0]} failed: {completed.stderr.strip()}")
