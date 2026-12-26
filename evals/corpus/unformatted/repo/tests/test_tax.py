from __future__ import annotations

from app.tax import tax


def test_tax_is_charged_at_the_rate_asked_for() -> None:
    assert tax(1000) == 200
    assert tax(1000, "reduced") == 50
