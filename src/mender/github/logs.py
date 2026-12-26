"""Turning a GitHub Actions job log back into what the tool printed.

The log API returns a whole job — checkout, installs, caches, teardown — with a
timestamp glued to the front of every line. The classifier's patterns are
anchored to the start of a line, and a warning from an install step that
recovered is not evidence of anything. So the timestamps come off, and the lines
outside the step that failed are dropped.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from mender.redaction import redact

_TIMESTAMP = re.compile(r"^\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ERROR_MARKER = re.compile(r"^##\[error\]")
_RUNNER_MARKER = re.compile(
    r"^##\[(?:group|endgroup|debug|command|section)\]|^\[command\]"
    r"|^##\[error\]Process completed with exit code \d+\.$"
)


class StepWindow(NamedTuple):
    """When a failed step started and finished, to the second."""

    name: str
    started: datetime
    finished: datetime


def parse_time(text: str) -> datetime:
    """Parse a GitHub timestamp, which is always UTC."""
    return datetime.fromisoformat(text.removesuffix("Z")).replace(tzinfo=UTC)


def select_steps(raw: str, steps: Iterable[StepWindow]) -> str:
    """Keep the lines printed while a failed step was running.

    Args:
        raw: The job log, timestamps included.
        steps: The steps that failed.

    Returns:
        The matching lines, or the whole log when nothing matched. An empty log
        would be classified as unknown, which hides more than noise does.
    """
    windows = [(step.started, step.finished + timedelta(seconds=1)) for step in steps]
    if not windows:
        return raw
    kept: list[str] = []
    inside = False
    for line in raw.splitlines():
        stamp = _TIMESTAMP.match(line)
        if stamp is not None:
            moment = parse_time(stamp.group(1))
            inside = any(start <= moment <= end for start, end in windows)
        if inside:
            kept.append(line)
    return "\n".join(kept) + "\n" if kept else raw


def clean_log(raw: str) -> str:
    """Strip what the runner added, and any credential it did not mask.

    What it adds is timestamps, colours, and its own markers.

    Args:
        raw: Log text as GitHub serves it.

    Returns:
        The text as the failing tool wrote it, less anything secret.
    """
    lines: list[str] = []
    for line in raw.splitlines():
        text = _ANSI.sub("", _TIMESTAMP.sub("", line)).rstrip("\r")
        if _RUNNER_MARKER.match(text):
            continue
        lines.append(_ERROR_MARKER.sub("", text))
    return str(redact("\n".join(lines) + "\n")) if lines else ""
