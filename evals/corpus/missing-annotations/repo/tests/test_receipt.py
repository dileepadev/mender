from __future__ import annotations

import pytest

from app.receipt import show, title


def test_the_branch_is_optional() -> None:
    assert title("Corner Shop") == "Corner Shop"
    assert title("Corner Shop", "North") == "Corner Shop (North)"


def test_a_line_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    show('{"name": "tea", "cents": 250}')

    assert capsys.readouterr().out == "tea: 250\n"
