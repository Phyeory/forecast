"""
Pulse discovery — the GMGN-free token feed source.

Design (2026-12-08, user directive: "completely ditch gmgn and use the same
style as the pulse features in trading terminal like trade.padre.gg and
axiom.gg — tokens just get fed and filtered"):

    GeckoTerminal new_pools  ─┐
    PumpPortal subscribeMigration ─┼─→  watch buffer  →  DexScreener enrich
    GeckoTerminal trending_pools ─┘        │                →  RugCheck holders
                                           │                →  organic screen
                                           └────────────────→  live session

Two discovery surfaces, no API keys and no per-IP quota shared with the
trading path:

  * ``new_pools`` — every newly created Solana pool, newest-first, ~20-40 s
    indexer lag.  Filtered to PumpSwap (``pumpswap`` DEX).  This is the true
    "Migrat…" pulse: it catches both pump.fun graduations and direct PumpSwap
    pool creations that GMGN's platform filter never listed.
  * ``trending_pools?duration=1h`` — the current hot board.  Polled slowly
    (every ``backfill_poll_seconds``) to recover movers that were created
    while the backend was down/reconnecting, or that were pushed off page 1
    of new_pools by a burst (e.g. a 5-hour-old migration with $1M+ volume).

The module only parses/coalesces third-party JSON; every quality decision
stays in ``autofeed`` (cheap market gates) and ``organic_screen`` (on-chain
holder forensics).  It never trades and never touches engine/calibration code.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import aiohttp

logger = logging.getLogger("pulse")

GECKO_BASE = "https://api.geckoterminal.com/api/v2"
NETWORK = "solana"
PUMPSWAP_DEX = "pumpswap"
SOL_MINT = "So11111111111111111111111111111111111111112"

# GeckoTerminal's public API is rate-limited (~30 calls/min).  Discovery
# spends at most 2 calls per 20 s poll (new_pools pages 1-2) plus one
# trending call every 5 min, i.e. ~7/min — comfortably inside the budget.
GECKO_MIN_INTERVAL_S = 2.0


def _strip_network(token_id: str) -> str:
    """``solana_<addr>`` → ``<addr>`` (dex ids carry no network prefix)."""
    s = str(token_id or "")
    prefix = NETWORK + "_"
    return s[len(prefix):] if s.startswith(prefix) else s


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def parse_iso_ts(value: str) -> float:
    """ISO-8601 (``2026-12-08T20:09:07Z``) → unix seconds; 0 on failure."""
    try:
        s = str(value or "").strip()
        if not s:
            return 0.0
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


@dataclass
class PulsePool:
    """One PumpSwap pool seen on a discovery surface."""

    mint: str
    pool: str = ""
    quote_mint: str = ""
    created_at: float = 0.0
    name: str = ""
    symbol: str = ""
    source: str = "new_pools"
    first_seen: float = field(default_factory=time.time)
    # Gecko aggregate snapshot (fast path; DexScreener is authoritative later)
    fdv_usd: float = 0.0
    volume_1h: float = 0.0
    swaps_1h: int = 0
    unique_traders_1h: int = 0
    price_change_1h: float = 0.0
    price_change_5m: float = 0.0

    def to_dict(self) -> dict:
        return {
            "mint": self.mint, "pool": self.pool,
            "quote_mint": self.quote_mint, "created_at": self.created_at,
            "name": self.name, "symbol": self.symbol, "source": self.source,
            "first_seen": self.first_seen, "fdv_usd": self.fdv_usd,
            "volume_1h": self.volume_1h, "swaps_1h": self.swaps_1h,
            "unique_traders_1h": self.unique_traders_1h,
            "price_change_1h": self.price_change_1h,
            "price_change_5m": self.price_change_5m,
        }


def _symbol_from_name(name: str) -> str:
    """``QUBIX / SOL`` → ``QUBIX`` (display fallback only)."""
    s = str(name or "").strip()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    return s


def parse_creation_stats(payload: dict, now: Optional[float] = None) -> dict:
    """Measure the Solana / pump.fun token-creation pulse in a new_pools page.

    GeckoTerminal's ``new_pools`` page is newest-first across all Solana DEXes
    and carries ``pool_created_at`` on every row.  Counting rows over the
    span between the oldest and newest pool creation gives a direct
    ``tokens created per second`` estimate (including the ``pumpfun`` bonding
    curve launches that never reach PumpSwap).  The AutoFeed market-regime
    layer uses this as a live demand/froth input alongside DEX volumes.
    """
    now = now if now is not None else time.time()
    total = pumpfun = pumpswap = 0
    created_ts: list[float] = []
    for item in payload.get("data") or []:
        try:
            attrs = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            dex = str(((rel.get("dex") or {}).get("data") or {}).get("id") or "")
            total += 1
            if dex in ("pumpfun", "pump-fun"):
                pumpfun += 1
            elif dex == PUMPSWAP_DEX:
                pumpswap += 1
            ts = parse_iso_ts(attrs.get("pool_created_at"))
            if ts > 0:
                created_ts.append(ts)
        except Exception:
            continue
    span = 0.0
    if len(created_ts) >= 2:
        span = max(created_ts) - min(created_ts)
    tps = None
    if span >= 2.0 and total > 0:
        tps = total / span
    pf_tps = None
    if span >= 2.0 and pumpfun > 0:
        pf_tps = pumpfun / span
    return {
        "ts": now,
        "total_pools": total,
        "pumpfun_pools": pumpfun,
        "pumpswap_pools": pumpswap,
        "span_seconds": round(span, 3),
        "tokens_per_second": tps,
        "pumpfun_tokens_per_second": pf_tps,
        "oldest_created_at": min(created_ts) if created_ts else 0.0,
        "newest_created_at": max(created_ts) if created_ts else 0.0,
        "samples": len(created_ts),
    }


def parse_pools_payload(payload: dict, source: str,
                        max_age_seconds: float = 0.0,
                        now: Optional[float] = None) -> list[PulsePool]:
    """GeckoTerminal pools JSON → PumpSwap ``PulsePool`` rows.

    Only ``dex = pumpswap`` pools with a parseable base/quote token and a
    positive creation timestamp survive.  ``max_age_seconds`` (0 = no cap)
    drops rows older than the watch window (the trending backfill uses it).
    """
    now = now if now is not None else time.time()
    out: list[PulsePool] = []
    for item in payload.get("data") or []:
        try:
            attrs = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id")
            if str(dex) != PUMPSWAP_DEX:
                continue
            base = _strip_network(
                ((rel.get("base_token") or {}).get("data") or {}).get("id"))
            quote = _strip_network(
                ((rel.get("quote_token") or {}).get("data") or {}).get("id"))
            if not base:
                continue
            created = parse_iso_ts(attrs.get("pool_created_at"))
            if created <= 0:
                continue
            if max_age_seconds > 0 and now - created > max_age_seconds:
                continue
            tx1h = (attrs.get("transactions") or {}).get("h1") or {}
            swaps = _i(tx1h.get("buys")) + _i(tx1h.get("sells"))
            vol = attrs.get("volume_usd") or {}
            pc = attrs.get("price_change_percentage") or {}
            out.append(PulsePool(
                mint=base,
                pool=str(attrs.get("address") or ""),
                quote_mint=quote,
                created_at=created,
                name=str(attrs.get("name") or ""),
                symbol=_symbol_from_name(attrs.get("name") or ""),
                source=source,
                first_seen=now,
                fdv_usd=_f(attrs.get("fdv_usd")),
                volume_1h=_f(vol.get("h1")),
                swaps_1h=swaps,
                unique_traders_1h=_i(tx1h.get("unique_traders")),
                price_change_1h=_f(pc.get("h1")),
                price_change_5m=_f(pc.get("m5")),
            ))
        except Exception as e:      # one malformed row must never kill a poll
            logger.debug(f"[Pulse] skip malformed pool row: {e}")
            continue
    return out


class GeckoPulseClient:
    """Minimal GeckoTerminal client (public API, no key, polite rate limit)."""

    def __init__(self, min_interval_s: float = GECKO_MIN_INTERVAL_S,
                 timeout_s: float = 15.0):
        self._min_interval = max(0.0, float(min_interval_s))
        self._timeout = float(timeout_s)
        self._last_call = 0.0
        self._lock = asyncio.Lock()
        self.last_error = ""
        self.last_status = 0
        self.last_new_pool_stats: dict = {}
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        async with self._lock:
            wait = self._min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()
            try:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=self._timeout))
                async with self._session.get(
                        GECKO_BASE + path,
                        params=params or {},
                        headers={"Accept": "application/json"}) as r:
                    self.last_status = r.status
                    if r.status != 200:
                        self.last_error = f"HTTP {r.status}"
                        logger.info(f"[Pulse] geckoterminal {path} -> {r.status}")
                        return None
                    data = await r.json(content_type=None)
                    if isinstance(data, dict):
                        return data
                    return None
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                logger.debug(f"[Pulse] geckoterminal {path} failed: {e}")
                return None

    async def new_pools(self, pages: int = 2, page: int = 0) -> list[PulsePool]:
        """Newest pools across Solana, PumpSwap rows only.

        Page 1 covers ~75 s of chain time (≈20 pools/page and pump.fun
        launches dominate); page 2 catches a burst that pushed a PumpSwap
        creation off page 1 between polls.  Also records creation-rate stats
        for all DEXes (``last_new_pool_stats``) for the market-regime layer.
        """
        out: list[PulsePool] = []
        seen: set[str] = set()
        _page = int(page or 0)
        _pages = ([_page] if _page > 0
                  else list(range(1, max(1, int(pages)) + 1)))
        stats = {"total_pools": 0, "pumpfun_pools": 0, "pumpswap_pools": 0,
                 "samples": 0, "_min_created": 0.0, "_max_created": 0.0}
        for page in _pages:
            payload = await self._get(
                f"/networks/{NETWORK}/new_pools", {"page": str(page)})
            if not payload:
                continue
            st = parse_creation_stats(payload)
            stats["total_pools"] += st["total_pools"]
            stats["pumpfun_pools"] += st["pumpfun_pools"]
            stats["pumpswap_pools"] += st["pumpswap_pools"]
            stats["samples"] += st["samples"]
            for key, agg in (("oldest_created_at", min), ("newest_created_at", max)):
                v = st.get(key) or 0.0
                if v > 0:
                    cur = stats.get("_min_created" if agg is min else "_max_created", 0.0)
                    stats["_min_created" if agg is min else "_max_created"] = (
                        agg(cur, v) if cur > 0 else v)
            for p in parse_pools_payload(payload, source="gecko_new_pool"):
                if p.mint in seen:
                    continue
                seen.add(p.mint)
                out.append(p)
        min_c = stats.pop("_min_created", 0.0)
        max_c = stats.pop("_max_created", 0.0)
        span = max(0.0, max_c - min_c) if min_c and max_c else 0.0
        stats["oldest_created_at"] = min_c
        stats["newest_created_at"] = max_c
        stats["span_seconds"] = round(span, 3)
        stats["tokens_per_second"] = (
            stats["total_pools"] / span
            if span >= 2.0 and stats["total_pools"] > 0 else None)
        stats["pumpfun_tokens_per_second"] = (
            stats["pumpfun_pools"] / span
            if span >= 2.0 and stats["pumpfun_pools"] > 0 else None)
        stats["ts"] = time.time()
        self.last_new_pool_stats = stats
        return out

    async def trending_pools(self, duration: str = "1h",
                             max_age_seconds: float = 6 * 3600.0,
                             page: int = 1) -> list[PulsePool]:
        """Hot-board backfill (recovers movers missed by the live pulse)."""
        payload = await self._get(
            f"/networks/{NETWORK}/trending_pools",
            {"duration": duration, "page": str(max(1, int(page)))})
        if not payload:
            return []
        return parse_pools_payload(
            payload,
            source=f"gecko_trending_{duration}_p{max(1, int(page))}",
            max_age_seconds=max_age_seconds)

    async def top_pools(self, sort: str = "h24_volume_usd_desc",
                        max_age_seconds: float = 6 * 3600.0,
                        page: int = 1) -> list[PulsePool]:
        """Volume-ranked board — the broad "movers" universe.

        ``/pools?sort=h24_volume_usd_desc`` lists the highest-24h-volume pools
        across Solana (GeckoTerminal rejects h1/h6 volume sorts with 400).
        Filtering by current pool age keeps the feed on recent migrations.
        """
        payload = await self._get(
            f"/networks/{NETWORK}/pools",
            {"sort": sort, "page": str(max(1, int(page)))})
        if not payload:
            return []
        return parse_pools_payload(
            payload,
            source=f"gecko_top_{sort}_p{max(1, int(page))}",
            max_age_seconds=max_age_seconds)

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
