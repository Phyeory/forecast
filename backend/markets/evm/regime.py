"""Live market-condition feed for an EVM DEX market.

The AutoFeed adaptive layer scales every admission threshold from live market
conditions (same market-regime math as the Pump.fun/Solana pipeline).  For an
EVM chain the relevant conditions are that chain's own:

  * native asset USD price + 24h/7d/30d momentum (CoinGecko),
  * total chain DEX volume vs its prior-7-day median (DeFiLlama),
  * live token-creation rate vs its own rolling baseline (Gecko new_pools /
    on-chain v4 Initialize watch; supplied by the adapter).

The 30-day median native price is the price-scale reference, so no single
day's SOL/ETH/BNB level is baked into the thresholds.  A failed condition
fetch returns ``None`` so AutoFeed keeps the previous snapshot (or falls back
to the user's static gates when no snapshot exists).
"""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from typing import Optional

import aiohttp

logger = logging.getLogger("markets.evm.regime")

COINGECKO_CHART_URL = "https://api.coingecko.com/api/v3/coins/{coin_id}/market_chart"
LLAMA_CHAIN_DEX_URL = "https://api.llama.fi/overview/dexs/{chain}"

NATIVE_COINGECKO_IDS = {
    "ETH": "ethereum",
    "WETH": "ethereum",
    "BNB": "binancecoin",
    "WBNB": "binancecoin",
    "MATIC": "matic-network",
    "POL": "polygon-ecosystem-token",
    "AVAX": "avalanche-2",
    "ARB": "arbitrum",
    "OP": "optimism",
}


def _float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _median(vals) -> float:
    xs = sorted(float(x) for x in (vals or []) if _float(x) > 0)
    if not xs:
        return 0.0
    n = len(xs)
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0


async def _get_json(session: aiohttp.ClientSession, url: str,
                    params: dict, *, label: str, retry_delay: float) -> Optional[dict]:
    """GET JSON with up to two staggered retries on rate limits / transients."""
    transient = {429, 500, 502, 503, 504}
    last = ""
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(retry_delay * attempt)
        try:
            async with session.get(url, params=params) as r:
                if r.status == 200:
                    return await r.json(content_type=None)
                last = f"HTTP {r.status}"
                if r.status not in transient:
                    break
        except Exception as e:
            last = str(e)
    logger.debug("[EvmRegime] %s fetch failed: %s", label, last)
    return None


def apply_regime_reference(cond: Optional[dict], cfg) -> dict:
    """Overlay ``cfg.regime_reference`` neutral-condition anchors on a snapshot.

    Branch configs set the market conditions observed during the tuning run
    (native price, 24h momentum, chain-volume ratio, launch ratio) so
    ``compute_regime`` scales thresholds relative to that operating point
    instead of 30-day medians or a fixed zero.  Missing keys keep defaults.
    """
    out = dict(cond or {})
    refs = getattr(cfg, "regime_reference", None) or {}
    if not isinstance(refs, dict) or not refs:
        return out
    ref_native = _float(refs.get("native_usd"))
    if ref_native > 0:
        out["reference_native_usd"] = ref_native
    for src, dst in (("chg_24h_pct", "reference_sol_chg_24h_pct"),
                     ("vol_ratio", "reference_volume_ratio"),
                     ("launch_ratio", "reference_launch_ratio")):
        if src in refs and refs.get(src) is not None:
            try:
                out[dst] = float(refs[src])
            except (TypeError, ValueError):
                pass
    return out


async def fetch_market_conditions(cfg, *, launch_rate: Optional[float] = None,
                                  launch_baseline: Optional[float] = None,
                                  timeout_s: float = 10.0,
                                  now: Optional[float] = None) -> Optional[dict]:
    """Fetch native-price/momentum + chain DEX volume conditions for ``cfg``.

    Never raises; returns None when neither price nor volume data is usable.
    Launch-rate inputs are supplied by the adapter (it owns the Gecko client
    and on-chain v4 watcher state).  ``cfg.regime_reference`` overrides the
    neutral reference condition (tuning-run calibration).
    """
    now = float(now if now is not None else time.time())
    out: dict = {
        "fetched_at": now,
        "source": "evm_market_conditions",
        "market_id": str(getattr(cfg, "market_id", "") or ""),
        "chain": str(getattr(cfg, "chain", "") or ""),
        "network": str(getattr(cfg, "network", "") or ""),
        "native_symbol": str(getattr(cfg, "native_symbol", "") or ""),
    }
    have_price = False
    have_volume = False
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=float(timeout_s))) as s:
            # -- native asset spot + momentum + 30 d reference ------------
            native_sym = str(getattr(cfg, "native_symbol", "") or "").upper()
            coin_id = (str(getattr(cfg, "coingecko_id", "") or "").strip()
                       or NATIVE_COINGECKO_IDS.get(native_sym, ""))
            if coin_id:
                # Desynchronise retry backoff per market so simultaneous
                # server starts do not collide on CoinGecko's public quota.
                _seed = zlib.crc32(str(
                    getattr(cfg, "market_id", "") or "").encode("utf-8"))
                jitter = 0.35 + (_seed % 6) * 0.15
                payload = await _get_json(
                    s, COINGECKO_CHART_URL.format(coin_id=coin_id),
                    {"vs_currency": "usd", "days": "31"},
                    label="native price", retry_delay=jitter)
                if payload:
                    prices = payload.get("prices") or []
                    vals = []
                    for pt in prices:
                        try:
                            ts = float(pt[0]) / 1000.0
                            px = float(pt[1])
                        except (TypeError, ValueError, IndexError):
                            continue
                        if px > 0 and ts > 0:
                            vals.append((ts, px))
                    if vals:
                        vals.sort(key=lambda x: x[0])
                        px_now = vals[-1][1]
                        out["native_usd"] = px_now
                        out["sol_usd"] = px_now     # shared math key
                        ref = _median([p for t, p in vals
                                       if t >= now - 30 * 86400.0]
                                      or [p for _, p in vals])
                        if ref > 0:
                            out["reference_native_usd"] = ref

                        def _before(secs: float) -> Optional[float]:
                            cutoff = now - secs
                            prior = [p for t, p in vals if t <= cutoff]
                            return prior[-1] if prior else None

                        for label, secs in (("24h", 86_400),
                                            ("7d", 7 * 86_400),
                                            ("30d", 30 * 86_400)):
                            p0 = _before(secs)
                            if p0 and p0 > 0:
                                chg = (px_now / p0 - 1.0) * 100.0
                                out[f"sol_chg_{label}_pct"] = chg
                                out[f"native_chg_{label}_pct"] = chg
                        have_price = True

            # -- chain DEX volume vs prior-7-day median (DeFiLlama) --------
            llama_chain = (str(getattr(cfg, "llama_chain", "") or "").strip()
                           or str(getattr(cfg, "chain", "") or "").strip())
            if llama_chain:
                url = LLAMA_CHAIN_DEX_URL.format(chain=llama_chain)
                _seed = zlib.crc32(str(
                    getattr(cfg, "market_id", "") or "").encode("utf-8"))
                retry_delay = 0.35 + (_seed % 6) * 0.15
                data = await _get_json(
                    s, url,
                    {"excludeTotalDataChart": "false",
                     "excludeTotalDataChartBreakdown": "true"},
                    label="chain volume", retry_delay=retry_delay)
                if data:
                    import market_regime
                    rows = data.get("totalDataChart") or []
                    # No partial-day projection for EVM: DeFiLlama's new-day
                    # copy-forward row otherwise multiplies ratios ~4x at
                    # 00:00-06:00 UTC and slams thresholds into hot mode.
                    parsed = market_regime.parse_llama_series(
                        rows, now, project_partial=False)
                    if parsed is None and _float(data.get("total24h")) > 0:
                        vol = _float(data.get("total24h"))
                        base = _float(data.get("total7d")) / 7.0
                        ratio = (vol / base) if base > 0 else 1.0
                        parsed = {"vol_usd": vol,
                                  "baseline_usd": base or None,
                                  "ratio": ratio}
                    if parsed:
                        vol = _float(parsed.get("vol_usd"))
                        base = parsed.get("baseline_usd")
                        ratio = _float(parsed.get("ratio"), 1.0)
                        if vol > 0:
                            have_volume = True
                            out.update({
                                "chain_dex_vol_24h_usd": vol,
                                "chain_dex_vol_baseline_usd": base,
                                "chain_vol_ratio": ratio,
                                # generic regime slots (shared math)
                                "solana_dex_vol_24h_usd": vol,
                                "solana_dex_vol_baseline_usd": base,
                                "solana_vol_ratio": ratio,
                                "pumpfun_vol_24h_usd": vol,
                                "pumpfun_vol_baseline_usd": base,
                                "pumpfun_vol_ratio": ratio,
                                "pumpfun_vol_usd": vol,
                                "pumpswap_vol_24h_usd": vol,
                                "pumpswap_vol_baseline_usd": base,
                                "pumpswap_vol_ratio": ratio,
                                "venue_vol_usd": vol,
                                "venue_ratio": ratio,
                            })
    except Exception as e:
        logger.debug("[EvmRegime] condition fetch error: %s", e)

    try:
        lr = float(launch_rate) if launch_rate is not None else 0.0
    except (TypeError, ValueError):
        lr = 0.0
    if lr > 0:
        out["tokens_per_second"] = lr
        out["tokens_created_per_second"] = lr
        out["launch_rate_ratio"] = (
            lr / float(launch_baseline)
            if launch_baseline and float(launch_baseline) > 0 else 1.0)
    if launch_baseline and float(launch_baseline) > 0:
        out["tokens_per_second_baseline"] = float(launch_baseline)

    if not (have_price or have_volume or lr > 0):
        return None
    return apply_regime_reference(out, cfg)


__all__ = ["fetch_market_conditions", "apply_regime_reference",
           "NATIVE_COINGECKO_IDS"]
