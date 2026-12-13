"""Pre-feed market-quality probe for AutoFeed candidates.

GMGN's trending aggregates cannot distinguish a real two-sided market from
wash churn, dust activity or a single actor manufacturing volume.  This module
reads the candidate's recent PumpSwap transactions directly and evaluates the
trade flow BEFORE a live session is opened.

The expensive I/O is bounded (newest 200 in-window transactions, 20 s) and
uses the same endpoint failover as tick-0 calibration.  ``evaluate_trades`` is
pure and unit-tested offline; ``probe_market_quality`` is the network wrapper.

Screen-phase persistence (2026-12-13): probed trades are ALSO aggregated to
1 s candles and persisted with ``source='watch'`` so tick-0 calibration can
union the probe tail instead of refetching it.  Persistence is best-effort
and never affects the verdict; causality is preserved because calibration
only ever reads rows with ``time < session_anchor``.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from dataclasses import asdict, dataclass, field
from typing import Optional

logger = logging.getLogger("market_quality")


@dataclass
class QualityConfig:
    enabled: bool = True
    max_swaps: int = 200
    lookback_seconds: float = 600.0
    timeout_seconds: float = 20.0
    min_swaps: int = 20
    min_unique_traders: int = 15
    min_median_trade_sol: float = 0.005
    dust_threshold_sol: float = 0.005
    max_dust_share: float = 0.60
    max_top_wallet_volume_share: float = 0.65


@dataclass
class QualityVerdict:
    mint: str
    verdict: str = "unavailable"       # pass | reject | unavailable
    reasons: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    source: str = "chain"

    def to_dict(self) -> dict:
        return asdict(self)


def evaluate_trades(trades: list[dict], cfg: Optional[QualityConfig] = None,
                    mint: str = "") -> QualityVerdict:
    """Classify normalized pool swaps (time/price/sol/side/trader).

    A candidate is rejected only for mechanical, observable properties:
      * too little verifiable flow to support the discovery claim;
      * dust farming (tiny prints dominating the tape);
      * too few independent actors;
      * one wallet supplying most of the volume.
    Price direction is deliberately NOT a rejection reason here; the feed's
    chase gates handle entry timing separately.
    """
    cfg = cfg or QualityConfig()
    v = QualityVerdict(mint=mint)
    if not trades:
        v.reasons = ["no_trade_data"]
        return v

    valid = [t for t in trades if float(t.get("sol") or 0) > 0]
    n = len(valid)
    v.metrics["swaps"] = n
    if n < cfg.min_swaps:
        v.verdict = "reject"
        v.reasons = [f"thin_tape_{n}"]
        return v

    amounts = [float(t["sol"]) for t in valid]
    total = sum(amounts)
    median = statistics.median(amounts)
    dust = sum(1 for a in amounts if a < cfg.dust_threshold_sol) / n
    traders = [str(t.get("trader") or "") for t in valid]
    known = [w for w in traders if w]
    unique_traders = len(set(known))
    per_wallet: dict[str, float] = {}
    for w, a in zip(traders, amounts):
        if w:
            per_wallet[w] = per_wallet.get(w, 0.0) + a
    top_wallet = max(per_wallet.values(), default=0.0) / total if total > 0 else 0.0
    buy = sum(a for t, a in zip(valid, amounts) if t.get("side") == "buy")
    sell = total - buy
    first = min(valid, key=lambda t: t.get("time") or 0)
    last = max(valid, key=lambda t: t.get("time") or 0)
    p0 = float(first.get("price") or 0)
    p1 = float(last.get("price") or 0)

    v.metrics.update({
        "volume_sol": round(total, 6),
        "buy_volume_sol": round(buy, 6),
        "sell_volume_sol": round(sell, 6),
        "median_trade_sol": round(median, 8),
        "dust_share": round(dust, 6),
        "unique_traders": unique_traders,
        "top_wallet_volume_share": round(top_wallet, 6),
        "window_seconds": max(0, int((last.get("time") or 0) - (first.get("time") or 0))),
        "price_change_pct": round((p1 / p0 - 1.0) * 100.0, 4) if p0 > 0 else None,
    })

    if dust > cfg.max_dust_share and median < cfg.min_median_trade_sol:
        v.reasons.append(f"dust_farm_{dust*100:.0f}pct_med{median:.5f}")
    if unique_traders < cfg.min_unique_traders:
        v.reasons.append(f"single_actor_tape_{unique_traders}wallets")
    if top_wallet > cfg.max_top_wallet_volume_share:
        v.reasons.append(f"wallet_volume_control_{top_wallet*100:.0f}pct")

    v.verdict = "reject" if v.reasons else "pass"
    return v


def _signer(tx: dict) -> str:
    """First transaction signer (the taker for normal PumpSwap swaps)."""
    try:
        keys = tx["transaction"]["message"]["accountKeys"]
        signers = [(k.get("pubkey") if isinstance(k, dict) else k)
                   for k in keys if isinstance(k, dict) and k.get("signer")]
        return sorted(s for s in signers if s)[0] if signers else ""
    except Exception:
        return ""


async def probe_market_quality(mint: str,
                               cfg: Optional[QualityConfig] = None) -> QualityVerdict:
    """Read recent pool swaps and return a flow-quality verdict.

    Probed trades are persisted as ``source='watch'`` 1 s candles (2026-12-13)
    so tick-0 calibration unions this tail instead of refetching it; the
    verdict itself is computed from the in-memory trades exactly as before.
    Persistence failure never changes the verdict.
    """
    cfg = cfg or QualityConfig()
    if not cfg.enabled:
        return QualityVerdict(mint=mint, verdict="pass", source="disabled")

    import aiohttp
    import mint_chain_history as mch
    from pumpfun_client import (get_ds_pairs_by_mints, _sol_usd_spot)

    t0 = time.time()
    pool = mch._EndpointPool(mch._SOLANA_RPCS, min_interval=0.08)
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12)) as session:
            pairs = (await get_ds_pairs_by_mints([mint])).get(mint) or []
            pumps = [p for p in pairs
                     if p.get("dexId") == "pumpswap" and p.get("pairAddress")]
            if not pumps:
                return QualityVerdict(mint=mint, reasons=["no_pumpswap_pair"])
            wsol = [p for p in pumps
                    if (p.get("quoteToken") or {}).get("address") == mch._WSOL_MINT]
            pair = (wsol[0] if wsol else max(pumps, key=lambda p: float(
                (p.get("liquidity") or {}).get("usd") or 0.0)))
            quote_mint = str((pair.get("quoteToken") or {}).get("address") or "")
            quote_to_sol = 1.0
            if quote_mint != mch._WSOL_MINT:
                try:
                    pn = float(pair.get("priceNative") or 0)
                    pu = float(pair.get("priceUsd") or 0)
                    quote_usd = pu / pn if pn > 0 and pu > 0 else 0.0
                except (TypeError, ValueError):
                    quote_usd = 0.0
                sol_usd = await _sol_usd_spot(session)
                quote_to_sol = (quote_usd / sol_usd
                                if quote_usd > 0 and sol_usd > 0 else 0.0)
                if quote_to_sol <= 0:
                    return QualityVerdict(mint=mint,
                                          reasons=["no_quote_sol_price"])
            if not quote_mint:
                return QualityVerdict(mint=mint, reasons=["no_pumpswap_pair"])

            def parse(tx):
                trade = mch._parse_pool_swap_tx(
                    tx, mint, quote_mint, quote_to_sol)
                if trade is not None:
                    trade["trader"] = _signer(tx)
                return trade

            trades, usable = await mch._fetch_account_history(
                session, pool, pair["pairAddress"], parse,
                cfg.max_swaps, t0, cfg.timeout_seconds, "quality",
                before_unix=time.time(), lookback_seconds=cfg.lookback_seconds,
            )
        if not trades:
            return QualityVerdict(mint=mint, reasons=["no_trade_data"])
        # Persist the probe tail for tick-0 calibration (best-effort; the
        # verdict below is computed from `trades` regardless).
        try:
            _candles = mch._candles_from_trades(
                [{k: v for k, v in t.items() if k != "trader"} for t in trades])
            if _candles:
                mch.persist_mint_history(mint, _candles, source="watch")
        except Exception as _persist_exc:
            logger.debug("[MarketQuality] %s… watch persist failed: %s",
                         mint[:8], _persist_exc)
        return evaluate_trades(trades, cfg=cfg, mint=mint)
    except Exception as e:
        logger.debug(f"[MarketQuality] {mint[:8]}… probe failed: {e}")
        return QualityVerdict(mint=mint, reasons=["probe_unavailable"])
