"""Tests for turning a job log back into what the failing tool printed."""

from __future__ import annotations

from datetime import UTC, datetime

from mender.classify import FailureClass, classify
from mender.github import clean_log, select_steps
from mender.github.logs import StepWindow

RAW = """\
\ufeff2026-01-01T10:00:00.1000000Z ##[group]Run pip install -r requirements.txt
2026-01-01T10:00:01.0000000Z WARNING: Retrying after connection broken: Read timed out.
2026-01-01T10:00:05.0000000Z ##[group]Run ruff check .
2026-01-01T10:00:05.0000000Z \x1b[36;1mruff check .\x1b[0m
2026-01-01T10:00:05.0000000Z ##[endgroup]
2026-01-01T10:00:06.0000000Z src/a.py:1:8: \x1b[1;31mF401\x1b[0m [*] `os` imported but unused
continued on a line of its own
2026-01-01T10:00:06.5000000Z ##[error]Process completed with exit code 1.
2026-01-01T10:00:09.0000000Z Post job cleanup.
"""


def window(start: int, end: int) -> StepWindow:
    """A step that ran between two seconds of the same minute."""
    return StepWindow(
        "step",
        datetime(2026, 1, 1, 10, 0, start, tzinfo=UTC),
        datetime(2026, 1, 1, 10, 0, end, tzinfo=UTC),
    )


def test_a_cleaned_log_is_what_the_tool_printed() -> None:
    assert clean_log(select_steps(RAW, [window(5, 6)])) == (
        "ruff check .\n"
        "src/a.py:1:8: F401 [*] `os` imported but unused\n"
        "continued on a line of its own\n"
    )


def test_a_retry_in_an_earlier_step_does_not_decide_the_class() -> None:
    """The install recovered. Reading the whole job would blame the network."""
    assert classify(clean_log(RAW)).failure_class is FailureClass.INFRASTRUCTURE

    logs = clean_log(select_steps(RAW, [window(5, 6)]))

    assert classify(logs).failure_class is FailureClass.LINT


def test_a_step_that_matches_nothing_keeps_the_whole_log() -> None:
    assert select_steps(RAW, [window(40, 50)]) == RAW
    assert select_steps(RAW, []) == RAW


def test_the_message_of_an_error_annotation_is_kept() -> None:
    assert clean_log("##[error]Unable to resolve action x\n") == "Unable to resolve action x\n"


def test_terminal_hyperlinks_and_carriage_returns_are_removed() -> None:
    assert clean_log("\x1b]8;;https://x\x1b\\F401\x1b]8;;\x1b\\ here\r\n") == "F401 here\n"


def test_an_empty_log_stays_empty() -> None:
    assert clean_log("") == ""


def test_a_credential_the_runner_did_not_mask_is_taken_out() -> None:
    token = "ghp_" + "a1B2" * 9

    assert clean_log(f"2026-01-01T00:00:00.0Z using {token} now\n") == "using [REDACTED] now\n"
