from __future__ import annotations


def test_the_search_plugin_loads() -> None:
    from app.plugins import ready

    assert ready() == ["search"]
