"""Market adapter registry package.

``from markets import get_market, list_markets, market_specs`` is the single
entry point used by autofeed / recording / live execution / API routes.
Adapters self-register by living in ``backend/markets/<id>/adapter.py``.
"""

from .base import MarketAdapter, MarketPool, MarketSpec
from .registry import (
    discover, get_market, list_markets, market_specs, register,
)

__all__ = [
    "MarketAdapter", "MarketPool", "MarketSpec",
    "register", "discover", "get_market", "list_markets", "market_specs",
]
