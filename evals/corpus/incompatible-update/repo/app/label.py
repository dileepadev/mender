"""Shelf labels."""

from __future__ import annotations

from pricetag import pounds


def label(name: str, cents: int) -> str:
    """The text on a shelf label."""
    return f"{name} {pounds(cents)}"
