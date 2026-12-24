"""DexScreener enrichment, USD/native rate cache and Gecko tape probe for EVM.

All quote conversion rates are cached with a short TTL (60 s) so tape and
execution share the same USD→canonical-native basis without hammering the
public DexScreener endpoints.  Probe results are cached 300 s per pool.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from dataclasses import replace
from typing import Optional

import aiohttp

from ..base import MarketPool

logger = logging.getLogger("markets.evm.discovery")

DS_BASE = "https://api.dexscreener.com/latest/dex"
STABLE_SYMBOLS = frozenset({
    "USDC", "USDT", "USDG", "DAI", "USDS", "FDUSD", "BUSD",
})
ZERO_ADDRESS = "0x" + "00" * 20

PRICE_CACHE_TTL_S = 60.0
PROBE_CACHE_TTL_S = 300.0

# (chain, token_lower) / ("native", chain) -> (fetched_at, usd_price)
_PRICE_CACHE: dict[tuple, tuple[float, float]] = {}
# pool key -> (fetched_at, result)
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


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


async def _get_json(url: str, session=None, timeout: float = 10.0):
    """GET JSON with a short timeout; returns None on any transport/HTTP error."""
    if session is not None:
        try:
            async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status != 200:
                    return None
                try:
                    return await r.json(content_type=None)
                except Exception:
                    return None
        except Exception:
            return None
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url) as r:
                if r.status != 200:
                    return None
                try:
                    return await r.json(content_type=None)
                except Exception:
                    return None
    except Exception:
        return None


def _pairs_from_payload(payload) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    out: list[dict] = []
    if isinstance(payload.get("pair"), dict):
        out.append(payload["pair"])
    for p in payload.get("pairs") or []:
        if isinstance(p, dict):
            out.append(p)
    if not out and payload.get("baseToken") and payload.get("pairAddress"):
        out.append(payload)
    return out


def _pick_pair(cfg, pairs: list[dict]) -> Optional[dict]:
    """Pick the deepest-liquidity pair on the configured chain.

    DexScreener uses generic dex ids ("uniswap", "aero", "pancakeswap")
    while GeckoTerminal uses network-specific ids ("uniswap-v3-base"), so
    requiring cfg.dex_ids here would reject every pair.  Filter by chain only
    and prefer the deepest pool.
    """
    chain = str(getattr(cfg, "chain", "") or "").lower()
    cands = []
    for p in pairs or []:
        if not isinstance(p, dict):
            continue
        if chain and str(p.get("chainId") or "").lower() != chain:
            continue
        cands.append(p)
    if not cands:
        return None
    cands.sort(key=lambda p: _f((p.get("liquidity") or {}).get("usd")), reverse=True)
    return cands[0]


async def fetch_ds_pair(cfg, pool_or_token: str, session=None) -> Optional[dict]:
    """Resolve the best DexScreener pair for a pool or token address."""
    address = str(pool_or_token or "").strip()
    if not address:
        return None
    chain = str(getattr(cfg, "chain", "") or "")
    payload = await _get_json(
        f"{DS_BASE}/pairs/{chain}/{address}", session=session)
    pair = _pick_pair(cfg, _pairs_from_payload(payload))
    if pair is not None:
        return pair
    payload = await _get_json(f"{DS_BASE}/tokens/{address}", session=session)
    return _pick_pair(cfg, _pairs_from_payload(payload))


# Known Uniswap-family fee tiers (hundredths of a basis point).
_KNOWN_FEE_TIERS = (100, 200, 500, 2500, 3000, 10000, 20000)


def fee_tier_from_gecko_pct(raw) -> Optional[int]:
    """GeckoTerminal pool_fee_percentage → Uniswap fee tier units.

    Handles both percentage strings ("0.3" = 0.3% → 3000) and fractional
    strings ("0.003" → 3000), preferring whichever interpretation lands on a
    known fee tier.
    """
    if raw is None or raw == "":
        return None
    try:
        f = float(str(raw).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    if f <= 0:
        return None
    cands = [f * 10_000.0, f * 1_000_000.0]
    for v in cands:
        if any(abs(v - k) <= max(1.0, k * 0.02) for k in _KNOWN_FEE_TIERS):
            return int(round(v))
    return int(round(f * 10_000.0))


def _strip_net_id(token_id: str, network: str) -> str:
    s = str(token_id or "")
    prefix = str(network or "") + "_"
    return s[len(prefix):] if prefix != "_" and s.startswith(prefix) else s


def _parse_gecko_token_pools(payload, cfg) -> list[dict]:
    """Parse GeckoTerminal /tokens/{address}/pools JSON into flat dicts."""
    from pulse import _quote_symbol_from_name, _symbol_from_name, parse_iso_ts
    out: list[dict] = []
    network = str(getattr(cfg, "network", "") or "")
    allowed = {str(d).lower() for d in (getattr(cfg, "dex_ids", ()) or ())}
    for item in (payload or {}).get("data") or []:
        try:
            attrs = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id")
            if not dex:
                continue
            if allowed and str(dex).lower() not in allowed:
                continue
            base = _strip_net_id(
                ((rel.get("base_token") or {}).get("data") or {}).get("id"),
                network)
            quote = _strip_net_id(
                ((rel.get("quote_token") or {}).get("data") or {}).get("id"),
                network)
            address = str(attrs.get("address") or _strip_net_id(
                item.get("id"), network))
            if not address or not base:
                continue
            name = str(attrs.get("name") or "")
            txs = attrs.get("transactions") or {}
            h1 = txs.get("h1") or {}
            m5 = txs.get("m5") or {}
            vol = attrs.get("volume_usd") or {}
            pc = attrs.get("price_change_percentage") or {}
            out.append({
                "pool": address,
                "address": address,
                "dex": str(dex),
                "base_token": base,
                "quote_token": quote,
                "name": name,
                "symbol": _symbol_from_name(name),
                "quote_symbol": _quote_symbol_from_name(name),
                "created_at": parse_iso_ts(attrs.get("pool_created_at")),
                "fdv_usd": _f(attrs.get("fdv_usd")),
                "liquidity_usd": _f(attrs.get("reserve_in_usd")),
                "volume_1h": _f(vol.get("h1")),
                "volume_5m": _f(vol.get("m5")),
                "swaps_1h": _i(h1.get("buys")) + _i(h1.get("sells")),
                "swaps_5m": _i(m5.get("buys")) + _i(m5.get("sells")),
                "unique_traders_1h": _i(h1.get("unique_traders")),
                "price_change_1h": _f(pc.get("h1")),
                "price_change_5m": _f(pc.get("m5")),
                "fee_tier": fee_tier_from_gecko_pct(
                    attrs.get("pool_fee_percentage",
                              attrs.get("fee_percentage"))),
            })
        except Exception as e:
            logger.debug("[EvmDiscovery] skip gecko pool row: %s", e)
    out.sort(key=lambda p: (p.get("liquidity_usd") or 0.0,
                            p.get("fdv_usd") or 0.0), reverse=True)
    return out


async def fetch_gecko_token_pools(cfg, token_address: str, *,
                                  gecko_client=None) -> list[dict]:
    """GeckoTerminal token → pools list (exact Gecko dex ids + fee tiers)."""
    token = str(token_address or "").strip()
    if not token:
        return []
    owned = False
    client = gecko_client
    try:
        if client is None:
            from pulse import GeckoPulseClient
            client = GeckoPulseClient(
                network=cfg.network, dex_ids=cfg.dex_ids or None,
                market=cfg.market_id)
            owned = True
        payload = await client.get(
            f"/networks/{cfg.network}/tokens/{token}/pools", {"page": "1"})
        return _parse_gecko_token_pools(payload, cfg)
    except Exception as e:
        logger.debug("[EvmDiscovery] gecko token pools failed: %s", e)
        return []
    finally:
        if owned and client is not None:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass


def pair_quote_usd(pair: dict) -> float:
    """USD price of the pair's quote token from priceUsd / priceNative."""
    try:
        py = _f(pair.get("priceUsd"))
        pn = _f(pair.get("priceNative"))
        if py > 0 and pn > 0:
            return py / pn
    except Exception:
        pass
    q = pair.get("quoteToken") or {}
    if str(q.get("symbol") or "").upper() in STABLE_SYMBOLS:
        return 1.0
    return 0.0


async def _token_usd_raw(cfg, token: str, session=None) -> float:
    payload = await _get_json(f"{DS_BASE}/tokens/{token}", session=session)
    chain = str(getattr(cfg, "chain", "") or "").lower()
    tok = str(token or "").lower()
    cands = []
    for p in _pairs_from_payload(payload):
        if chain and str(p.get("chainId") or "").lower() != chain:
            continue
        base = str(((p.get("baseToken") or {}).get("address")) or "").lower()
        quote = str(((p.get("quoteToken") or {}).get("address")) or "").lower()
        py = _f(p.get("priceUsd"))
        pn = _f(p.get("priceNative"))
        price = 0.0
        if base == tok and py > 0:
            price = py
        elif quote == tok and py > 0 and pn > 0:
            price = py / pn
        if price > 0:
            cands.append((_f((p.get("liquidity") or {}).get("usd")), price))
    if not cands:
        return 0.0
    cands.sort(key=lambda x: x[0], reverse=True)
    return cands[0][1]


async def token_usd_price(cfg, token: str, symbol: str = "",
                          session=None) -> float:
    """Cached USD price of one token (60 s TTL).  Stables return 1.0."""
    wrapped = str(getattr(cfg, "wrapped_native", "") or "").lower()
    tok = str(token or "").strip().lower()
    if tok == ZERO_ADDRESS or (wrapped and tok == wrapped):
        return await native_usd_price(cfg, session=session)
    sym = str(symbol or "").strip().upper()
    if sym in STABLE_SYMBOLS:
        return 1.0
    if not tok:
        return 0.0
    key = ("token", str(getattr(cfg, "chain", "")), tok)
    now = time.time()
    cached = _PRICE_CACHE.get(key)
    if cached and now - cached[0] < PRICE_CACHE_TTL_S:
        return cached[1]
    try:
        price = await _token_usd_raw(cfg, tok, session=session)
    except Exception:
        price = 0.0
    if price > 0:
        _PRICE_CACHE[key] = (now, price)
        return price
    return cached[1] if cached else 0.0


async def native_usd_price(cfg, session=None) -> float:
    """Cached USD price of the wrapped native token (60 s TTL)."""
    wrapped = str(getattr(cfg, "wrapped_native", "") or "").lower()
    if not wrapped:
        return 0.0
    key = ("native", str(getattr(cfg, "chain", "")), wrapped)
    now = time.time()
    cached = _PRICE_CACHE.get(key)
    if cached and now - cached[0] < PRICE_CACHE_TTL_S:
        return cached[1]
    try:
        price = await _token_usd_raw(cfg, wrapped, session=session)
    except Exception:
        price = 0.0
    if price > 0:
        _PRICE_CACHE[key] = (now, price)
        return price
    return cached[1] if cached else 0.0


async def enrich_evm_pool(cfg, pool: MarketPool, session=None) -> Optional[MarketPool]:
    """Fill/enrich a MarketPool from its DexScreener pair (None on failure).

    Pools carrying ``extra['_onchain_metrics']`` (on-chain v4 watch candidates)
    are never dropped just because DexScreener has not indexed the fresh pool
    yet: a missing pair returns the pool intact, and zero/absent DexScreener
    fields keep the positive on-chain metrics.
    """
    oc_raw = (pool.extra or {}).get("_onchain_metrics")
    oc = oc_raw if isinstance(oc_raw, dict) else {}
    # On-chain v4 watch rows are already fully priced/measured from the
    # PoolManager logs and DexScreener almost never indexes a brand-new v4
    # pool id yet; hitting DS anyway costs two timeouts per candidate and
    # lets fresh launches die in the enrichment queue before they are fed.
    if oc and str(getattr(pool, "source", "") or "").startswith("onchain_v4"):
        extra = dict(pool.extra or {})
        for src_key, dst_key in (
                ("quote_usd", "quote_usd"), ("native_usd", "native_usd"),
                ("price_usd", "price_usd")):
            if not extra.get(dst_key) and oc.get(src_key):
                extra[dst_key] = float(oc.get(src_key) or 0.0)
        return replace(pool, extra=extra)
    try:
        pair = await fetch_ds_pair(cfg, pool.pool or pool.mint, session=session)
        if pair is None and pool.pool and pool.pool != pool.mint:
            pair = await fetch_ds_pair(cfg, pool.mint, session=session)
        if pair is None:
            if oc:
                extra = dict(pool.extra or {})
                if not extra.get("quote_usd") and oc.get("quote_usd"):
                    extra["quote_usd"] = float(oc.get("quote_usd") or 0.0)
                if not extra.get("native_usd") and oc.get("native_usd"):
                    extra["native_usd"] = float(oc.get("native_usd") or 0.0)
                if not extra.get("price_usd") and oc.get("price_usd"):
                    extra["price_usd"] = float(oc.get("price_usd") or 0.0)
                return replace(pool, extra=extra)
            return None
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        vol = pair.get("volume") or {}
        txns = pair.get("txns") or {}
        pc = pair.get("priceChange") or {}
        h1 = txns.get("h1") or {}
        m5 = txns.get("m5") or {}
        mcap = _f(pair.get("marketCap")) or _f(pair.get("fdv"))
        fdv = _f(pair.get("fdv")) or mcap
        created = _f(pair.get("pairCreatedAt"))
        if created > 1e11:
            created /= 1000.0
        extra = dict(pool.extra or {})
        for key in ("holders", "holdersCount"):
            val = pair.get(key)
            if val is None:
                val = (pair.get("info") or {}).get(key)
            if val is not None:
                extra["holders"] = _i(val)
        quote_sym = str(pool.quote_symbol or quote.get("symbol") or "")
        # Keep the Gecko dex id (used to select cfg.routers on execution/tape);
        # DexScreener's generic dexId is only a fallback when pool.dex is empty.
        dex_val = str(pool.dex or pair.get("dexId") or "")
        # DexScreener can return a stub/wrong pair (liq/volume 0) for a
        # Gecko-discovered v4 pool and erase a valid candidate.  Keep any
        # positive discovery metric when the DS value is missing/zero; pool
        # identity only moves to DS when that pair has liquidity or discovery
        # had no pool address.
        ds_liq = _f((pair.get("liquidity") or {}).get("usd"))
        if ds_liq > 0 or not pool.pool:
            pool_addr = str(pair.get("pairAddress") or pool.pool)
        else:
            pool_addr = str(pool.pool)

        def _pos(ds_val, old_val):
            return float(ds_val) if float(ds_val or 0.0) > 0 \
                else float(old_val or 0.0)

        old_mcap = pool.market_cap_usd or oc.get("market_cap_usd") or 0.0
        old_liq = pool.liquidity_usd or oc.get("liquidity_usd") or 0.0
        old_vol_1h = pool.volume_1h or oc.get("volume_usd_1h") or 0.0
        old_vol_5m = pool.volume_5m or oc.get("volume_usd_5m") or 0.0
        old_swaps_1h = pool.swaps_1h or oc.get("swaps_1h") or 0
        old_swaps_5m = pool.swaps_5m or oc.get("swaps_5m") or 0
        mcap_val = _pos(mcap, old_mcap)
        cand = replace(
            pool,
            mint=str(base.get("address") or pool.mint),
            name=str(base.get("name") or pool.name or ""),
            symbol=str(base.get("symbol") or pool.symbol or ""),
            pool=pool_addr,
            quote_mint=str(quote.get("address") or pool.quote_mint or ""),
            quote_symbol=str(quote_sym or pool.quote_symbol or ""),
            dex=dex_val,
            created_at=float(created if created > 0 else pool.created_at),
            market_cap_usd=mcap_val,
            fdv_usd=_pos(fdv, pool.fdv_usd or mcap_val),
            liquidity_usd=_pos(ds_liq, old_liq),
            volume_1h=_pos(_f(vol.get("h1")), old_vol_1h),
            volume_5m=_pos(_f(vol.get("m5")), old_vol_5m),
            swaps_1h=int(_pos(_i(h1.get("buys")) + _i(h1.get("sells")),
                              old_swaps_1h)),
            swaps_5m=int(_pos(_i(m5.get("buys")) + _i(m5.get("sells")),
                              old_swaps_5m)),
            price_change_1h=_f(pc.get("h1")) if _f(pc.get("h1")) != 0
            else pool.price_change_1h,
            price_change_5m=_f(pc.get("m5")) if _f(pc.get("m5")) != 0
            else pool.price_change_5m,
            extra=extra,
        )
        qusd = pair_quote_usd(pair)
        if qusd > 0:
            cand.extra["quote_usd"] = qusd
            if str(quote.get("symbol") or "").upper() in ("WETH", "WBNB") \
                    or (cfg.wrapped_native
                        and str(quote.get("address") or "").lower()
                        == str(cfg.wrapped_native).lower()):
                cand.extra["native_usd"] = qusd
            cand.extra["price_usd"] = _pos(
                _f(pair.get("priceUsd")),
                (pool.extra or {}).get("price_usd") or oc.get("price_usd")
                or 0.0)
        elif oc:
            if not cand.extra.get("quote_usd") and oc.get("quote_usd"):
                cand.extra["quote_usd"] = float(oc.get("quote_usd") or 0.0)
            if not cand.extra.get("native_usd") and oc.get("native_usd"):
                cand.extra["native_usd"] = float(oc.get("native_usd") or 0.0)
            if not cand.extra.get("price_usd") and oc.get("price_usd"):
                cand.extra["price_usd"] = float(oc.get("price_usd") or 0.0)
        return cand
    except Exception as e:
        logger.debug("[EvmDiscovery] enrich failed: %s", e)
        return None


def evaluate_evm_trades(cfg, rows: list[dict]) -> dict:
    """Pure tape-probe evaluation of Gecko trade rows."""
    trades = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) \
            else row
        vol = _f(attrs.get("volume_in_usd", attrs.get("volume")))
        if vol <= 0:
            continue
        trades.append({
            "trader": str(attrs.get("tx_from_address")
                          or attrs.get("tx_from")
                          or attrs.get("trader") or "").lower(),
            "volume_usd": vol,
            "side": str(attrs.get("kind") or attrs.get("side") or "").lower(),
        })
    n = len(trades)
    features = {
        "swaps": n,
        "distinct_traders": 0,
        "top_wallet_share": 0.0,
        "dust_share": 0.0,
        "median_trade_usd": 0.0,
        "total_usd": 0.0,
        "buy_share": 0.0,
    }
    if n < int(cfg.min_probe_swaps):
        return {"ok": False, "reason": f"thin_tape_{n}", "features": features}
    amounts = [t["volume_usd"] for t in trades]
    total = sum(amounts)
    median = float(statistics.median(amounts))
    dust_share = sum(1 for a in amounts if a < float(cfg.dust_usd)) / n
    known = [t["trader"] for t in trades if t["trader"]]
    unique_traders = len(set(known))
    per_wallet: dict[str, float] = {}
    for t in trades:
        w = t["trader"]
        if w:
            per_wallet[w] = per_wallet.get(w, 0.0) + t["volume_usd"]
    top_share = (max(per_wallet.values(), default=0.0) / total) if total > 0 else 0.0
    sides_seen = any(t["side"] in ("buy", "sell") for t in trades)
    buy_vol = sum(t["volume_usd"] for t in trades if t["side"] == "buy")
    buy_share = (buy_vol / total) if total > 0 else 0.0
    features.update({
        "distinct_traders": unique_traders,
        "top_wallet_share": float(top_share),
        "dust_share": float(dust_share),
        "median_trade_usd": median,
        "total_usd": float(total),
        "buy_share": float(buy_share),
    })
    reason = ""
    if unique_traders < int(cfg.min_probe_unique_traders):
        reason = f"single_actor_tape_{unique_traders}wallets"
    elif top_share > float(cfg.max_probe_top_wallet_share):
        reason = f"wallet_volume_control_{top_share * 100:.0f}pct"
    elif dust_share > float(cfg.max_dust_frac):
        reason = f"dust_farm_{dust_share * 100:.0f}pct"
    elif median < float(cfg.min_median_trade_usd):
        reason = f"median_trade_under_{cfg.min_median_trade_usd}"
    elif sides_seen and (buy_share < 0.05 or buy_share > 0.95):
        reason = ("seller_dominated_tape" if buy_share < 0.05
                  else "buyer_dominated_tape")
    return {"ok": reason == "", "reason": reason, "features": features}


async def _probe_onchain(cfg, pool: MarketPool, rpc,
                         range_blocks: int = 3000,
                         max_span_blocks: int = 12000,
                         max_logs: int = 300) -> dict:
    """Tape probe from on-chain swap logs (no GeckoTerminal quota).

    Decodes recent pool swaps into {trader, volume_usd, side} rows and feeds
    the same ``evaluate_evm_trades`` verdict as the Gecko probe.  Trader
    identity comes from a bounded eth_getTransactionByHash batch; failure to
    resolve senders falls back to the swap's sender/tx hash.
    """
    from .dex import decode_swap_log, resolve_pool_meta, swap_log_filter
    pool_addr = str(pool.pool or "")
    base = str(pool.mint or "")
    quote = str(pool.quote_mint or "")
    if not pool_addr or not base:
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    # A 20-byte pool address must be a deployed contract before probing; an
    # empty code surface is an unavailable/not-yet-indexed pool (Gecko
    # fallback allowed), not a venue whose Swap ABI we cannot decode.
    if len(pool_addr) == 42:
        try:
            _code = await rpc.get_code(pool_addr)
            if not _code or _code.lower() in ("0x", "0x0"):
                return {"ok": False, "reason": "probe_unavailable",
                        "features": {}}
        except Exception:
            pass
    try:
        oc = (pool.extra or {}).get("_onchain_metrics")
        oc = oc if isinstance(oc, dict) else {}
        meta = await resolve_pool_meta(
            rpc, cfg, pool_addr, str(pool.dex or ""), base, quote,
            base_symbol=pool.symbol or "", quote_symbol=pool.quote_symbol or "",
            fee_tier=oc.get("fee_tier"),
            base_is_token0=(oc.get("base_is_token0")
                            if oc.get("base_is_token0") is not None else None))
        latest = int(await rpc.block_number())
    except Exception as e:
        msg = str(e)
        logger.debug("[EvmProbe] onchain meta failed: %s", e)
        # Non-V2/V3/V4 venues (Metric, Pancake Infinity, launchpad curves)
        # revert on token0()/token1(); fail closed instead of falling back to
        # Gecko trades and later selecting a pool the tape cannot decode.
        if ("pool_token_resolution_failed" in msg
                or "execution reverted" in msg
                or "not_v2" in msg or "base_quote_not_in_pool" in msg):
            return {"ok": False, "reason": "unsupported_pool_interface",
                    "features": {}}
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    if meta.kind == "v4" and not getattr(cfg, "pool_manager", ""):
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    address, topics = swap_log_filter(cfg, meta)
    decoded = []
    cap = int(getattr(cfg, "max_log_range_blocks", 0) or 0)
    spans = [min(int(range_blocks), int(max_span_blocks))]
    if int(max_span_blocks) > spans[0]:
        spans.append(int(max_span_blocks))
    for span in spans:
        logs: list[dict] = []
        cur = max(0, latest - span)
        step = cap if cap > 0 else (latest - cur + 1)
        step = max(1, step)
        while cur <= latest:
            end = min(cur + step - 1, latest)
            try:
                logs.extend(await rpc.get_logs(address, topics, cur, end) or [])
            except Exception as e:
                logger.debug("[EvmProbe] onchain getLogs failed: %s", e)
                break
            cur = end + 1
        decoded = []
        for lg in logs[-max_logs:]:
            try:
                tr = decode_swap_log(meta, lg)
            except Exception:
                tr = None
            if tr:
                decoded.append(tr)
        if len(decoded) >= int(cfg.min_probe_swaps) or span >= int(max_span_blocks):
            break
    if not decoded:
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    _stale_max = float(getattr(cfg, "max_probe_staleness_seconds", 0.0) or 0.0)
    if _stale_max > 0.0:
        try:
            _last_bn = max(int(tr.get("block_number") or 0) for tr in decoded)
            if _last_bn > 0 and int(latest) > _last_bn:
                _ts_now = float(await rpc.block_timestamp(int(latest)))
                _ts_last = float(await rpc.block_timestamp(_last_bn))
                if _ts_now > 0 and _ts_last > 0 and (_ts_now - _ts_last) > _stale_max:
                    return {"ok": False, "reason": "stale_tape",
                            "features": {"age_s": _ts_now - _ts_last}}
        except Exception:
            pass
    q_sym = str(meta.quote_symbol or pool.quote_symbol or "")
    q_usd = float((pool.extra or {}).get("quote_usd") or 0.0)
    if q_usd <= 0 and q_sym.upper() in STABLE_SYMBOLS:
        q_usd = 1.0
    if q_usd <= 0 and meta.quote_token:
        try:
            q_usd = float(await token_usd_price(cfg, meta.quote_token, q_sym))
        except Exception:
            q_usd = 0.0
    if q_usd <= 0:
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    hashes: list[str] = []
    for tr in decoded:
        h = str(tr.get("tx_hash") or "").lower()
        if h and h not in hashes:
            hashes.append(h)
    sender_by_hash: dict[str, str] = {}
    if hashes:
        sample = hashes[-120:]
        # V4/V3 Swap event ``sender`` is the router contract, not the trader.
        # Resolve the transaction origin in small batches with backoff — a
        # single 120-item batch intermittently 429s on Robinhood and the
        # fallback made every v4 tape look like a 2-wallet router tape.
        chunks = [sample[i:i + 15] for i in range(0, len(sample), 15)]
        for part in chunks:
            for attempt in range(3):
                try:
                    txs = await rpc.batch(
                        [("eth_getTransactionByHash", [h]) for h in part])
                    for h, tx in zip(part, txs or []):
                        if isinstance(tx, dict) and tx.get("from"):
                            sender_by_hash[h] = str(tx["from"]).lower()
                    break
                except Exception:
                    if attempt < 2:
                        await asyncio.sleep(0.6 * (attempt + 1))
    if hashes:
        resolved = sum(1 for h in set(hashes) if h in sender_by_hash)
        if resolved == 0 or resolved < max(1, int(0.5 * len(set(hashes)))):
            return {"ok": False, "reason": "probe_unavailable", "features": {}}
    rows = []
    for tr in decoded:
        h = str(tr.get("tx_hash") or "").lower()
        sender = sender_by_hash.get(h)
        if not sender:
            continue
        rows.append({"attributes": {
            "tx_from_address": sender,
            "volume_in_usd": float(tr.get("quote_amount") or 0.0) * q_usd,
            "kind": "buy" if tr.get("tx_type") == "buy" else "sell",
        }})
    min_probe = int(getattr(cfg, "min_probe_swaps", 20) or 20)
    if len(rows) < min_probe and len(decoded) >= min_probe:
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    result = evaluate_evm_trades(cfg, rows)
    if isinstance(result, dict):
        result.setdefault("features", {})["source"] = "rpc_logs"
    return result


async def probe_evm_pool(cfg, pool: MarketPool, adapter_cfg=None,
                         gecko_client=None, rpc=None) -> dict:
    """Pre-feed tape probe (fail-closed; 300 s cache per pool).

    When an RPC is supplied, the on-chain swap-log probe runs first (no
    Gecko quota); the Gecko trades endpoint is the fallback.
    """
    pool_addr = str(pool.pool or pool.mint or "")
    if not pool_addr:
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    # Include the adaptive thresholds in the pass-cache key: a regime change
    # that tightens/eases the probe must re-evaluate a cached verdict.
    cache_key = (
        f"{cfg.network}:{pool_addr.lower()}:"
        f"{int(getattr(cfg, 'min_probe_swaps', 0))}:"
        f"{int(getattr(cfg, 'min_probe_unique_traders', 0))}:"
        f"{float(getattr(cfg, 'max_probe_top_wallet_share', 0.0)):.3f}:"
        f"{float(getattr(cfg, 'max_dust_frac', 0.0)):.3f}:"
        f"{float(getattr(cfg, 'min_median_trade_usd', 0.0)):.2f}:"
        f"{float(getattr(cfg, 'dust_usd', 0.0)):.3f}:"
        f"{float(getattr(cfg, 'max_probe_staleness_seconds', 0.0)):.0f}")
    now = time.time()
    cached = _PROBE_CACHE.get(cache_key)
    if cached and now - cached[0] < PROBE_CACHE_TTL_S:
        res = dict(cached[1])
        res["features"] = dict(res.get("features") or {})
        return res
    if rpc is not None:
        result = await _probe_onchain(cfg, pool, rpc)
        if result.get("reason") != "probe_unavailable":
            _PROBE_CACHE[cache_key] = (now, result)
            return result
    owned = gecko_client is None
    client = gecko_client
    if client is None:
        try:
            from pulse import GeckoPulseClient
            client = GeckoPulseClient(
                network=cfg.network, dex_ids=cfg.dex_ids or None,
                market=cfg.market_id)
        except Exception as e:
            logger.warning("[EvmProbe] gecko client init failed: %s", e)
            return {"ok": False, "reason": "probe_unavailable", "features": {}}
    try:
        rows = await client.pool_trades(pool_addr, 0, 300)
        if not rows:
            status = getattr(client, "last_status", 200)
            if status not in (0, 200):
                return {"ok": False, "reason": "probe_unavailable",
                        "features": {}}
        result = evaluate_evm_trades(cfg, rows)
    except Exception as e:
        logger.info("[EvmProbe] pool_trades failed: %s", e)
        return {"ok": False, "reason": "probe_unavailable", "features": {}}
    finally:
        if owned and client is not None:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass
    if result.get("reason") != "probe_unavailable":
        _PROBE_CACHE[cache_key] = (now, result)
    return result


__all__ = [
    "fetch_ds_pair", "pair_quote_usd", "token_usd_price",
    "native_usd_price", "enrich_evm_pool", "evaluate_evm_trades",
    "probe_evm_pool", "STABLE_SYMBOLS", "PRICE_CACHE_TTL_S",
    "PROBE_CACHE_TTL_S", "fetch_gecko_token_pools", "fee_tier_from_gecko_pct",
]
