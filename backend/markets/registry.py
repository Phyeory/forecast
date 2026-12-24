"""Market adapter registry with zero-edit auto-discovery.

Each market branch adds exactly one package::

    backend/markets/<market_id>/__init__.py
    backend/markets/<market_id>/adapter.py   # defines ADAPTER = MyAdapter()

Importing :mod:`markets` discovers every package that exposes ``adapter.py``
with an ``ADAPTER`` attribute.  A broken optional adapter is logged and
skipped so it can never take down the native Pump.fun pipeline.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Optional

from .base import MarketAdapter, MarketPool, MarketSpec

logger = logging.getLogger("markets")

_REGISTRY: dict[str, MarketAdapter] = {}
_DISCOVERED = False

# Packages that are shared infrastructure, not market adapters.
_NON_MARKET_PACKAGES = {"base", "registry", "gecko", "evm"}


def register(adapter: MarketAdapter, *, overwrite: bool = False) -> MarketAdapter:
    mid = str(adapter.spec.id)
    if not mid:
        raise ValueError("market adapter spec.id must be non-empty")
    if mid in _REGISTRY and not overwrite:
        raise ValueError(f"market adapter {mid!r} already registered")
    _REGISTRY[mid] = adapter
    return adapter


def discover(*, force: bool = False) -> dict[str, MarketAdapter]:
    global _DISCOVERED
    if _DISCOVERED and not force:
        return dict(_REGISTRY)
    package = importlib.import_module(__package__)
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        name = info.name
        if not info.ispkg or name.startswith("_") or name in _NON_MARKET_PACKAGES:
            continue
        try:
            mod = importlib.import_module(f"{__package__}.{name}.adapter")
        except ModuleNotFoundError as e:
            # A package without adapter.py is not a market (e.g. helpers).
            if f"{__package__}.{name}.adapter" in str(e):
                continue
            logger.warning("[markets] adapter %s failed to import: %s", name, e)
            continue
        except Exception as e:  # pragma: no cover - defensive isolation
            logger.warning("[markets] adapter %s failed to load: %s", name, e)
            continue
        adapter = getattr(mod, "ADAPTER", None)
        if adapter is None:
            fn = getattr(mod, "create_adapter", None) or getattr(mod, "get_adapter", None)
            if callable(fn):
                try:
                    adapter = fn()
                except Exception as e:
                    logger.warning("[markets] adapter %s factory failed: %s", name, e)
                    adapter = None
        if adapter is None:
            logger.warning("[markets] %s.adapter exports no ADAPTER — skipped", name)
            continue
        try:
            register(adapter, overwrite=True)
        except Exception as e:
            logger.warning("[markets] adapter %s registration failed: %s", name, e)
    _DISCOVERED = True
    return dict(_REGISTRY)


def get_market(market_id: Optional[str]) -> MarketAdapter:
    """Return the adapter for ``market_id`` (default: native pumpfun)."""
    mid = str(market_id or "pumpfun").strip() or "pumpfun"
    discover()
    adapter = _REGISTRY.get(mid)
    if adapter is None:
        raise KeyError(f"unknown market {mid!r} (registered: {sorted(_REGISTRY)})")
    return adapter


def list_markets(kind: Optional[str] = None) -> list[MarketAdapter]:
    discover()
    out = [a for a in _REGISTRY.values() if kind is None or a.spec.kind == kind]
    return sorted(out, key=lambda a: (a.spec.kind != "memecoin", a.spec.id))


def market_specs(kind: Optional[str] = None) -> list[dict]:
    return [a.spec.to_dict() for a in list_markets(kind)]


__all__ = [
    "register", "discover", "get_market", "list_markets", "market_specs",
    "MarketAdapter", "MarketPool", "MarketSpec",
]
