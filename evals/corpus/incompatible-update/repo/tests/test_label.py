from __future__ import annotations

from app.label import label


def test_a_label_shows_the_price() -> None:
    assert label("Tea", 250) == "Tea £2.50"
