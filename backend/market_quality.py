"""Pre-feed market-quality probe for AutoFeed candidates.

GMGN's trending aggregates cannot distinguish a real two-sided market from
wash churn, dust activity or a single actor manufacturing volume.  This module
reads the candidate's recent PumpSwap transactions directly and evaluates the
trade flow BEFORE a live session is opened.

The expensive I/O is bounded (newest 600 in-window transactions over a
30 min lookback, 20 s) and uses the same endpoint failover as tick-0
calibration.  ``evaluate_trades`` is pure and unit-tested offline;
``probe_market_quality`` is the network wrapper.  Since 2026-12-13 the
verdict is continuity-based: pace floors are gone, and the probe rejects a
tape whose motion is a burst followed by ages of silence (bucket coverage /
quiet-run / recency), while a slow tape with recurring prints passes.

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
    max_swaps: int = 600
    # 2026-12-13 (continuous-motion directive): the probe window widens
    # 600 s → 1800 s so a tape trading every ~30 s (a few dozen prints in
    # 10 min) is measured over ~60+ trades.  The verdict is about CONTINUITY
    # (inter-trade gaps), not pace: a steady slow tape passes, a burst-then-
    # silence tape fails however much cumulative volume it did an hour ago.
    lookback_seconds: float = 1800.0
    timeout_seconds: float = 20.0
    min_swaps: int = 12
    min_unique_traders: int = 6
    # 2026-12-19 (coverage directive): 0.005 rejected active high-volume
    # tapes whose median ticket was 0.002-0.004 SOL (130+ unique traders,
    # continuous motion) — normal small retail tickets, not the SOL2.0
    # sub-dust farm (median ~0.0003).  Only true micro-dust is rejected now.
    min_median_trade_sol: float = 0.001
    dust_threshold_sol: float = 0.001
    max_dust_share: float = 0.60
    max_top_wallet_volume_share: float = 0.65
    # Continuity gate (2026-12-13).  Trades are bucketed into 90 s buckets
    # over the window actually spanned by the sample (first→last trade, so a
    # hot tape's 600-trade sample spanning seconds is judged on its real
    # span, not the full lookback).  A token "has motion" when motion recurs
    # through the span: at least half the buckets traded, no single silent
    # stretch longer than 6 min (three quiet buckets ≈ four missed motions
    # at the bucket size), and at least one trade in the last 3 min (the
    # tape is moving NOW, not just earlier in the window).
    motion_bucket_seconds: int = 90
    motion_min_bucket_coverage: float = 0.50
    motion_max_quiet_bucket_run: int = 3
    motion_max_recency_seconds: float = 180.0
    # Samples spanning less than this are a truncated burst (hot pool outran
    # the fetch cap): continuity cannot be judged, so the gap rules are
    # skipped and the two-sided/dust/wallet rules decide (the 1h aggregates
    # upstream already proved heavy flow).
    motion_min_span_seconds: float = 600.0
    # Order-flow admission (2026-12-19): the V2 engine is long-only and trades
    # oscillatory post-migration tapes; seller-dominated tapes (buy volume
    # below 45% of probe volume) were the losing cohort (recent losses 528
    # 0.39, 523 0.49, 522 0.27; buyshare>=0.45 kept 9/9 larger winners and
    # raised unseen-corpus PnL from +0.5967 to +0.6683).  This is volume
    # composition, not a price-direction/chase gate; 0 disables.
    min_buy_volume_share: float = 0.45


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
      * one wallet supplying most of the volume;
      * seller-dominated order flow (buy volume share below the configured
        floor — order-flow composition, not price direction);
      * no CONTINUOUS motion (2026-12-13): motion that happened once then
        stopped for ages — judged by 90 s bucket coverage / longest quiet
        run / recency of the last print, never by pace.  A slow but steady
        tape (a print every ~30 s with ordinary pauses) passes.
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
    t_first = float(first.get("time") or 0)
    t_last = float(last.get("time") or 0)
    p0 = float(first.get("price") or 0)
    p1 = float(last.get("price") or 0)

    # ── Continuity of motion (2026-12-13) ─────────────────────────────────
    # Bucket the sampled trades (90 s buckets over first→last).  "Motion"
    # means prints recurring through the span: coverage of traded buckets,
    # the longest run of silent buckets, and how long ago the last print
    # was.  Gaps are measured between TRADES (bucket runs), so one long
    # silence — the burst-then-dead fingerprint — fails even when the
    # token's cumulative 1h volume looks fine.
    span = max(0.0, t_last - t_first)
    bucket_s = max(10, int(cfg.motion_bucket_seconds))
    n_buckets = int(span // bucket_s) + 1 if span > 0 else 1
    traded_buckets = {int((float(t.get("time") or t_first) - t_first)
                           // bucket_s) for t in valid}
    coverage = len(traded_buckets) / n_buckets if n_buckets else 0.0
    longest_quiet_run = 0
    run = 0
    for b in range(n_buckets):
        if b in traded_buckets:
            run = 0
        else:
            run += 1
            longest_quiet_run = max(longest_quiet_run, run)
    times_sorted = sorted(float(t.get("time") or 0) for t in valid)
    max_gap = (max(b - a for a, b in zip(times_sorted, times_sorted[1:]))
               if len(times_sorted) > 1 else span)
    recency = max(0.0, time.time() - t_last) if t_last > 0 else None
    motion_judged = span >= float(cfg.motion_min_span_seconds)

    v.metrics.update({
        "volume_sol": round(total, 6),
        "buy_volume_sol": round(buy, 6),
        "sell_volume_sol": round(sell, 6),
        "buy_volume_share": round(buy / total, 6) if total > 0 else None,
        "median_trade_sol": round(median, 8),
        "dust_share": round(dust, 6),
        "unique_traders": unique_traders,
        "top_wallet_volume_share": round(top_wallet, 6),
        "window_seconds": max(0, int(span)),
        "price_change_pct": round((p1 / p0 - 1.0) * 100.0, 4) if p0 > 0 else None,
        "motion_span_seconds": round(span, 1),
        "motion_buckets": n_buckets,
        "motion_bucket_coverage": round(coverage, 4),
        "motion_longest_quiet_run": longest_quiet_run,
        "motion_max_gap_seconds": round(max_gap, 1),
        "motion_recency_seconds": (round(recency, 1)
                                   if recency is not None else None),
        "motion_judged": motion_judged,
    })

    if dust > cfg.max_dust_share and median < cfg.min_median_trade_sol:
        v.reasons.append(f"dust_farm_{dust*100:.0f}pct_med{median:.5f}")
    if unique_traders < cfg.min_unique_traders:
        v.reasons.append(f"single_actor_tape_{unique_traders}wallets")
    if top_wallet > cfg.max_top_wallet_volume_share:
        v.reasons.append(f"wallet_volume_control_{top_wallet*100:.0f}pct")
    buy_share = buy / total if total > 0 else 0.0
    min_buy_share = float(getattr(cfg, "min_buy_volume_share", 0.0) or 0.0)
    if total > 0 and min_buy_share > 0 and buy_share < min_buy_share:
        v.reasons.append(f"seller_dominated_tape_{buy_share*100:.0f}pct")
    if motion_judged:
        if coverage < float(cfg.motion_min_bucket_coverage):
            v.reasons.append(
                f"no_motion_coverage_{coverage*100:.0f}pct"
                f"_{n_buckets}buckets")
        elif longest_quiet_run > int(cfg.motion_max_quiet_bucket_run):
            v.reasons.append(
                f"no_motion_gap_{longest_quiet_run}quiet_buckets")
        elif (recency is not None
              and recency > float(cfg.motion_max_recency_seconds)):
            v.reasons.append(f"no_motion_stale_{recency:.0f}s")
    elif (recency is not None
          and recency > float(cfg.motion_max_recency_seconds)
          and float(cfg.motion_max_recency_seconds) > 0):
        # Short-span samples (truncated burst) skip the coverage rules but
        # never the recency rule: the last print must still be recent.
        v.reasons.append(f"no_motion_stale_{recency:.0f}s")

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
    from pumpfun_client import (get_ds_pairs_by_mints, pick_best_pair,
                                _sol_usd_spot)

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
            # Deepest WSOL PumpSwap pool (pick_best_pair), not DexScreener's
            # first pair: a sibling dust pool must not be mistaken for the
            # token's tape (TENEO 2026-12-20).
            pair = pick_best_pair(pumps) or pumps[0]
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
