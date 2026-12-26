"""Tests for the comments that tell a checker to look the other way."""

from __future__ import annotations

import pytest
from tests.helpers import edit

from mender.policy import rules
from mender.policy.weakening import detect_weakening

SOURCE = "def total(a: int) -> int:\n    return a\n"


def broken_rules(before: str | None, after: str, path: str = "src/a.py") -> list[str]:
    """The rules an edit breaks."""
    return [violation.rule for violation in detect_weakening(edit(path, before, after))]


@pytest.mark.parametrize(
    "comment",
    [
        "# type: ignore",
        "# type: ignore[arg-type]",
        "#type:ignore",
        "# noqa",
        "# noqa: F401",
        "# NOQA",
        "# ruff: noqa",
        "# pragma: no cover",
        "# pylint: disable=unused-import",
        "# pyright: ignore",
        "# mypy: ignore-errors",
        "# fmt: off",
        "# fmt: skip",
        "# fine  # type: ignore",
    ],
)
@pytest.mark.parametrize("path", ["src/a.py", "tests/test_a.py"])
def test_silencing_a_checker_is_rejected(comment: str, path: str) -> None:
    after = SOURCE.replace("return a\n", f"return a  {comment}\n")

    assert rules.CHECK_SUPPRESSED in broken_rules(SOURCE, after, path)


def test_a_new_file_cannot_arrive_already_silenced() -> None:
    assert rules.CHECK_SUPPRESSED in broken_rules(None, "import os  # noqa\n")


def test_dropping_the_codes_that_limited_a_suppression_is_rejected() -> None:
    before = "x = f()  # type: ignore[arg-type]\n"

    assert rules.CHECK_SUPPRESSED in broken_rules(before, "x = f()  # type: ignore\n")


def test_removing_or_narrowing_a_suppression_is_allowed() -> None:
    assert broken_rules("x = 1  # type: ignore\n", "x = 1\n") == []
    assert broken_rules("x = 1  # noqa\n", "x = 1  # noqa: E501\n") == []


def test_moving_a_line_that_already_had_one_is_allowed() -> None:
    before = "import os  # noqa: F401\nx = 1\n"

    assert broken_rules(before, "x = 1\nimport os  # noqa: F401\n") == []


def test_text_that_only_looks_like_a_suppression_is_not_one() -> None:
    assert broken_rules(SOURCE, SOURCE + 'HELP = "add # noqa to silence it"\n') == []


def test_a_silenced_check_counts_as_weakening() -> None:
    assert rules.CHECK_SUPPRESSED in rules.WEAKENING_RULES
