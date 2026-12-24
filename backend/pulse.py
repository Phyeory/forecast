"""
Pulse discovery — the GMGN-free token feed source (shared by all DEX markets).

Design (2026-12-08, user directive: "completely ditch gmgn and use the same
style as the pulse features in trading terminal like trade.padre.gg and
axiom.gg — tokens just get fed and filtered"):

    GeckoTerminal new_pools  ─┐
    PumpPortal subscribeMigration ─┼─→  watch buffer  →  DexScreener enrich
    GeckoTerminal trending_pools ─┘        │                →  RugCheck holders
                                           │                →  organic screen
                                           └────────────────→  live session

The parser/client are network-parameterised (defaults = Solana / PumpSwap so
the native pipeline is byte-identical).  Market adapters (Base, Robinhood
Chain, BSC, …) reuse the same client with their own network + dex allow-list.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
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


def _global_gecko_gate() -> None:
    """Cross-process Gecko call spacing (opt-in via env).

    GeckoTerminal's public quota is shared across every process on the host
    (main Pump.fun server + each market-pipeline server).  When
    ``PUMPCHART_GECKO_LOCK_FILE`` is set, callers serialize on that file and
    space requests by ``PUMPCHART_GECKO_MIN_GLOBAL_INTERVAL_S`` seconds so
    parallel market servers cannot 429 each other.
    """
    path = os.environ.get("PUMPCHART_GECKO_LOCK_FILE")
    if not path:
        return
    try:
        interval = float(
            os.environ.get("PUMPCHART_GECKO_MIN_GLOBAL_INTERVAL_S") or 12.0)
    except ValueError:
        interval = 12.0
    try:
        with open(path, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                fh.seek(0)
                raw = fh.read().strip()
                last = float(raw) if raw else 0.0
            except Exception:
                last = 0.0
            wait = interval - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{time.time():.3f}")
            fh.flush()
    except Exception as e:
        logger.debug("[Pulse] global gate error: %s", e)


def _strip_network(token_id: str, network: str = NETWORK) -> str:
    """``solana_<addr>`` → ``<addr>`` (dex ids carry no network prefix)."""
    s = str(token_id or "")
    prefix = str(network or NETWORK) + "_"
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
    """One DEX pool seen on a discovery surface (venue-neutral fields)."""

    mint: str
    pool: str = ""
    quote_mint: str = ""
    created_at: float = 0.0
    name: str = ""
    symbol: str = ""
    source: str = "new_pools"
    first_seen: float = field(default_factory=time.time)
    # Gecko aggregate snapshot (fast path; venue enrichment is authoritative later)
    fdv_usd: float = 0.0
    volume_1h: float = 0.0
    swaps_1h: int = 0
    unique_traders_1h: int = 0
    price_change_1h: float = 0.0
    price_change_5m: float = 0.0
    # ── Multi-market extensions (defaults preserve PumpSwap behaviour) ────
    market: str = "pumpfun"
    network: str = NETWORK
    dex: str = PUMPSWAP_DEX
    quote_symbol: str = ""
    liquidity_usd: float = 0.0
    volume_5m: float = 0.0
    swaps_5m: int = 0
    extra: dict = field(default_factory=dict)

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
            "market": self.market, "network": self.network, "dex": self.dex,
            "quote_symbol": self.quote_symbol,
            "liquidity_usd": self.liquidity_usd,
            "volume_5m": self.volume_5m, "swaps_5m": self.swaps_5m,
            "extra": dict(self.extra or {}),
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


def _quote_symbol_from_name(name: str) -> str:
    """``QUBIX / SOL`` → ``SOL``; ``X / WETH 0.3%`` → ``WETH``."""
    s = str(name or "").strip()
    if "/" not in s:
        return ""
    q = s.split("/", 1)[1].strip()
    # Gecko appends the fee tier to the quote side ("WETH 0.3%").
    q = q.split()[0] if q.split() else q
    return q


def parse_pools_payload(payload: dict, source: str,
                        max_age_seconds: float = 0.0,
                        now: Optional[float] = None,
                        *, network: str = NETWORK,
                        dex_ids=None,
                        market: str = "pumpfun") -> list[PulsePool]:
    """GeckoTerminal pools JSON → ``PulsePool`` rows.

    ``dex_ids`` (default: PumpSwap) restricts which DEX rows survive;
    ``network`` strips the ``<network>_`` relationship prefix; ``market``
    stamps the owning market id.  ``max_age_seconds`` (0 = no cap) drops rows
    older than the watch window (the trending backfill uses it).
    """
    now = now if now is not None else time.time()
    allowed = {str(d) for d in (dex_ids or (PUMPSWAP_DEX,))}
    out: list[PulsePool] = []
    for item in payload.get("data") or []:
        try:
            attrs = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id")
            if str(dex) not in allowed:
                continue
            base = _strip_network(
                ((rel.get("base_token") or {}).get("data") or {}).get("id"), network)
            quote = _strip_network(
                ((rel.get("quote_token") or {}).get("data") or {}).get("id"), network)
            if not base:
                continue
            created = parse_iso_ts(attrs.get("pool_created_at"))
            if created <= 0:
                continue
            if max_age_seconds > 0 and now - created > max_age_seconds:
                continue
            txs = attrs.get("transactions") or {}
            tx1h = txs.get("h1") or {}
            tx5m = txs.get("m5") or {}
            swaps = _i(tx1h.get("buys")) + _i(tx1h.get("sells"))
            swaps_5m = _i(tx5m.get("buys")) + _i(tx5m.get("sells"))
            vol = attrs.get("volume_usd") or {}
            pc = attrs.get("price_change_percentage") or {}
            name = str(attrs.get("name") or "")
            out.append(PulsePool(
                mint=base,
                pool=str(attrs.get("address") or ""),
                quote_mint=quote,
                created_at=created,
                name=name,
                symbol=_symbol_from_name(name),
                source=source,
                first_seen=now,
                fdv_usd=_f(attrs.get("fdv_usd")),
                volume_1h=_f(vol.get("h1")),
                swaps_1h=swaps,
                unique_traders_1h=_i(tx1h.get("unique_traders")),
                price_change_1h=_f(pc.get("h1")),
                price_change_5m=_f(pc.get("m5")),
                market=str(market),
                network=str(network),
                dex=str(dex),
                quote_symbol=_quote_symbol_from_name(name),
                liquidity_usd=_f(attrs.get("reserve_in_usd")),
                volume_5m=_f(vol.get("m5")),
                swaps_5m=swaps_5m,
            ))
        except Exception as e:      # one malformed row must never kill a poll
            logger.debug(f"[Pulse] skip malformed pool row: {e}")
            continue
    return out


class GeckoPulseClient:
    """Minimal GeckoTerminal client (public API, no key, polite rate limit)."""

    def __init__(self, min_interval_s: float = GECKO_MIN_INTERVAL_S,
                 timeout_s: float = 15.0,
                 *, network: str = NETWORK, dex_ids=None,
                 market: str = "pumpfun"):
        self._min_interval = max(0.0, float(min_interval_s))
        self._timeout = float(timeout_s)
        self.network = str(network or NETWORK)
        self.dex_ids = tuple(str(d) for d in (dex_ids or (PUMPSWAP_DEX,)))
        self.market = str(market or "pumpfun")
        self._last_call = 0.0
        self._backoff_until = 0.0
        self._lock = asyncio.Lock()
        self.last_error = ""
        self.last_status = 0
        self.last_new_pool_stats: dict = {}
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        async with self._lock:
            if time.monotonic() < self._backoff_until:
                self.last_status = 429
                self.last_error = "backoff"
                return None
            _global_gecko_gate()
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
                    if r.status == 429:
                        # Shared-IP public quota is bursty; back off so a
                        # 30-60 s poll loop cannot turn one 429 into a storm.
                        self._backoff_until = time.monotonic() + 45.0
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

    # Public alias for venue adapters that need raw Gecko endpoints
    # (trades / ohlcv / token metadata) with the same polite rate-limit slot.
    async def get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        return await self._get(path, params)

    async def new_pools(self, pages: int = 2, page: int = 0) -> list[PulsePool]:
        """Newest pools across this network, filtered to the adapter DEX ids.

        Page 1 covers ~75 s of chain time (≈20 pools/page and launches
        dominate); page 2 catches a burst that pushed a creation off page 1
        between polls.  Also records creation-rate stats for all DEXes
        (``last_new_pool_stats``) for the market-regime layer.
        """
        out: list[PulsePool] = []
        seen: set[str] = set()
        _page = int(page or 0)
        _pages = ([_page] if _page > 0
                  else list(range(1, max(1, int(pages)) + 1)))
        stats = {"total_pools": 0, "pumpfun_pools": 0, "pumpswap_pools": 0,
                 "samples": 0, "_min_created": 0.0, "_max_created": 0.0}
        for pg in _pages:
            payload = await self._get(
                f"/networks/{self.network}/new_pools", {"page": str(pg)})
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
            for p in parse_pools_payload(
                    payload, source="gecko_new_pool",
                    network=self.network, dex_ids=self.dex_ids,
                    market=self.market):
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
            f"/networks/{self.network}/trending_pools",
            {"duration": duration, "page": str(max(1, int(page)))})
        if not payload:
            return []
        return parse_pools_payload(
            payload,
            source=f"gecko_trending_{duration}_p{max(1, int(page))}",
            max_age_seconds=max_age_seconds,
            network=self.network, dex_ids=self.dex_ids, market=self.market)

    async def top_pools(self, sort: str = "h24_volume_usd_desc",
                        max_age_seconds: float = 6 * 3600.0,
                        page: int = 1) -> list[PulsePool]:
        """Volume-ranked board — the broad "movers" universe."""
        payload = await self._get(
            f"/networks/{self.network}/pools",
            {"sort": sort, "page": str(max(1, int(page)))})
        if not payload:
            return []
        return parse_pools_payload(
            payload,
            source=f"gecko_top_{sort}_p{max(1, int(page))}",
            max_age_seconds=max_age_seconds,
            network=self.network, dex_ids=self.dex_ids, market=self.market)

    async def pool_trades(self, pool_address: str, min_volume_usd: float = 0.0,
                          limit: int = 300) -> list[dict]:
        """Recent trades for one pool (newest-first rows with side/volume/tx)."""
        payload = await self._get(
            f"/networks/{self.network}/pools/{pool_address}/trades",
            {"trade_volume_in_usd_greater_than": str(min_volume_usd),
             "limit": str(int(limit))})
        if not payload:
            return []
        return list(payload.get("data") or [])

    async def pool_ohlcv(self, pool_address: str, timeframe: str = "minute",
                         aggregate: int = 1, limit: int = 1000,
                         before_timestamp: Optional[int] = None) -> list[list]:
        """OHLCV bars for one pool (oldest → newest on return)."""
        params = {"aggregate": str(int(aggregate)), "limit": str(int(limit))}
        if before_timestamp is not None:
            params["before_timestamp"] = str(int(before_timestamp))
        payload = await self._get(
            f"/networks/{self.network}/pools/{pool_address}/ohlcv/{timeframe}",
            params)
        if not payload:
            return []
        rows = ((payload.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        return sorted(rows, key=lambda r: int(r[0]))

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
