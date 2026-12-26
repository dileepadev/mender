"""Printing what a customer paid."""

from __future__ import annotations

import json


def parse(line: str) -> dict[str, Any]:
    """Read one line of a receipt."""
    item: dict[str, Any] = json.loads(line)
    return item


def title(shop: str, branch: str = None) -> str:
    """Head a receipt with the shop, and the branch when there is one."""
    return f"{shop} ({branch})" if branch else shop


def show(line: str):
    """Print one line of a receipt."""
    item = parse(line)
    print(f"{item['name']}: {item['cents']}")
