"""Counting what is on the shelf."""

from __future__ import annotations


def remaining(stocked: int, sold: int) -> int:
    """How many are left, or nothing at all when the count is wrong."""
    if sold > stocked:
        return None
    return stocked - sold


def announce(count: int):
    """Say how many are left."""
    print(f"{count} left")
