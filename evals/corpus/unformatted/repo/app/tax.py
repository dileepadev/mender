"""Working out tax."""

from __future__ import annotations

RATES = { 'standard':20,'reduced':5 }


def tax(cents: int,rate: str='standard') -> int:
    """Tax due on an amount, rounded down."""
    return cents*RATES[ rate ]//100
