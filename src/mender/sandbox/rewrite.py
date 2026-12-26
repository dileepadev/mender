"""Running a repository's own formatter, and capturing what it would change.

A formatting failure has exactly one correct repair and the repository already
owns the tool that produces it. Mender runs that tool in the sandbox, reads the
result, and puts the workspace back, so what comes out is a proposal like any
other: it still has to get past policy and proof.
"""

from __future__ import annotations

from pathlib import Path

from mender.patch.workspace import resolve_within
from mender.sandbox.runner import CommandResult, Runner

SKIP_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
        ".tox",
    }
)
MAX_SCANNED_FILES = 2000


def python_files(workspace: Path) -> list[str]:
    """List a repository's Python files, skipping environments and caches.

    Args:
        workspace: The repository root.

    Returns:
        Repository-relative POSIX paths in name order, capped at
        ``MAX_SCANNED_FILES``.
    """
    found: list[str] = []
    for path in sorted(workspace.rglob("*.py")):
        if len(found) >= MAX_SCANNED_FILES:
            break
        relative = path.relative_to(workspace)
        if any(part in SKIP_DIRECTORIES for part in relative.parts) or path.is_symlink():
            continue
        if path.is_file():
            found.append(relative.as_posix())
    return found


def capture_rewrites(
    runner: Runner, command: str, workspace: Path, *, timeout_seconds: int
) -> tuple[dict[str, str], CommandResult]:
    """Run a command that rewrites files, and return what it wrote.

    The workspace is restored before this returns, whether or not the command
    succeeded.

    Args:
        runner: The sandbox backend.
        command: The rewriting command, from the repository's configuration.
        workspace: The repository root.
        timeout_seconds: Hard wall-clock limit.

    Returns:
        New content by path for every Python file that changed, and the
        command's result.

    Raises:
        WorkspaceError: If the command left a symlink where a file was, and
            following it would lead out of the workspace.
    """
    before: dict[str, bytes] = {
        path: (workspace / path).read_bytes() for path in python_files(workspace)
    }
    rewritten: dict[str, str] = {}
    try:
        outcome = runner.run(command, workspace=workspace, timeout_seconds=timeout_seconds)
        for path, original in before.items():
            target = resolve_within(workspace, path)
            if not target.is_file():
                continue
            current = target.read_bytes()
            if current != original:
                rewritten[path] = current.decode("utf-8", errors="replace")
    finally:
        for path, original in before.items():
            target = resolve_within(workspace, path)
            if not target.is_file() or target.read_bytes() != original:
                target.write_bytes(original)
    return rewritten, outcome
