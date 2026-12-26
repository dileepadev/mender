from __future__ import annotations

from app.stock import remaining


def test_what_is_sold_is_gone() -> None:
    assert remaining(5, 2) == 3
