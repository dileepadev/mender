"""What the deterministic repairs share: reading, choosing, and changing files."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from typing import NamedTuple

from mender.diagnose.agent import DiagnosisRequest
from mender.policy.globs import matches_any


class UnrepairableError(Exception):
    """Raised by a deterministic repair that has reached the edge of what it knows.

    Not a malfunction. The message is the diagnosis a human will read.
    """


class Replacement(NamedTuple):
    """Swap the text between two columns of one line."""

    line: int
    """One-based."""

    start: int
    end: int
    text: str


def editable(request: DiagnosisRequest, path: str) -> bool:
    """Whether policy would let a patch touch this path.

    The agent checks so that it does not waste an attempt proposing an edit the
    policy engine will reject. The engine still checks independently — this is a
    convenience, never the enforcement.
    """
    if matches_any(request.never_touch, path) is not None:
        return False
    return not request.allow_paths or matches_any(request.allow_paths, path) is not None


def read_editable(request: DiagnosisRequest, path: str) -> str:
    """Read a file this repair needs to change.

    Raises:
        UnrepairableError: If the file is out of bounds or cannot be read.
    """
    if not editable(request, path):
        raise UnrepairableError(
            f"The repair would have to change {path}, which is outside the paths Mender "
            f"is allowed to edit."
        )
    root = request.workspace.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise UnrepairableError(f"{path} is outside the repository.")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UnrepairableError(f"{path} could not be read: {type(exc).__name__}.") from exc


def replace_spans(source: str, replacements: Iterable[Replacement]) -> str:
    """Apply replacements to a source file, last one first.

    Args:
        source: The file's contents.
        replacements: What to change. Exact duplicates are applied once.

    Returns:
        The updated contents.

    Raises:
        UnrepairableError: If two replacements overlap.
    """
    lines = source.splitlines(keepends=True)
    previous: Replacement | None = None
    for item in sorted(set(replacements), reverse=True):
        if previous is not None and item.line == previous.line and item.end > previous.start:
            raise UnrepairableError("Two findings on the same line need conflicting changes.")
        text = lines[item.line - 1]
        lines[item.line - 1] = text[: item.start] + item.text + text[item.end :]
        previous = item
    return "".join(lines)


def column(lines: list[str], line: int, byte_offset: int) -> int:
    """Convert the byte offset :mod:`ast` reports into a character offset."""
    return len(lines[line - 1].encode()[:byte_offset].decode(errors="ignore"))


def renamed_in_diff(diff: str, old: str, new: str) -> bool:
    """Whether a diff removes a definition of one name and adds one of another.

    Two names that look alike are not evidence of a rename. A commit that took
    one away and put the other in its place is.

    Args:
        diff: The diff since the last green commit.
        old: The name that no longer exists.
        new: The name suspected of replacing it.

    Returns:
        Whether both halves of the rename are in the diff.
    """

    def defines(sign: str, name: str) -> bool:
        escaped = re.escape(name)
        return (
            re.search(
                rf"^{sign}(?!{re.escape(sign[-1])}).*(?:\b(?:def|class)\s+{escaped}\b|"
                rf"\b{escaped}\s*(?::[^=\n]+)?=(?!=)|\b{escaped}\s*:)",
                diff,
                re.MULTILINE,
            )
            is not None
        )

    return defines("-", old) and defines(r"\+", new)


def parse(path: str, source: str) -> ast.Module:
    """Parse a file, or give up on it.

    Raises:
        UnrepairableError: If the file is not valid Python.
    """
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        raise UnrepairableError(f"{path} does not parse: {exc}.") from exc
