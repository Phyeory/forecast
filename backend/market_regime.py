"""Market-regime adaptive thresholds for AutoFeed and the organic screen.

Neutral anchors are the OG feed-policy operating point restored from commit
1bb6033 (2026-12-22 "revert:"): 20k/5k/400/25k/300 discovery floors,
300%/25% chase caps, insider <=10%, bundle-holder share >=80% membership
gate (no supply floor), single-fingerprint caps 22%, union 35% (aged
25%/25%/40%).  Reference conditions are that commit day: SOL ~$57.5, 24h
change ~-1.5%, Solana DEX ~$1.0B/24h, pump.fun ~$78M/24h, PumpSwap ~$110M/24h,
~0.75 tokens/s -- so at commit-day conditions the regime scales ~= 1 and the
effective thresholds equal the commit-day ones.  Live conditions -- SOL price,
Solana DEX / pump.fun / PumpSwap volume, tokens created per second -- scale
those anchors continuously: hotter/launch-burst days (e.g. 2026-12-24:
SOL $60.6, Solana vol 1.63x, heat 1.23) tighten the caps; cold days ease
within absolute guards.  No day-specific manual overrides.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Optional

# Neutral market reference = the restored-policy commit day (1bb6033,
# 2026-12-22): SOL ~$57.5, Solana DEX ~$1.0B/24h, pump.fun ~$78M/24h,
# PumpSwap ~$110M/24h, ~0.75 pump.fun tokens/sec.  Live ratios ~1.0 at
# commit-day conditions -> effective thresholds equal the commit-day anchors.
REFERENCE_SOL_USD = 57.5
REFERENCE_TOKENS_PER_SECOND = 0.75
REFERENCE_SOLANA_DEX_VOL_USD = 1.0e9
REFERENCE_PUMPFUN_VOL_USD = 78e6
REFERENCE_PUMPSWAP_VOL_USD = 110e6
REFERENCE_PROFILE_PATH = Path(__file__).with_name("autofeed_reference_profile.json")

_DEFAULT_PROFILE = {
    "cohorts": {
        "combined_fed_reference": {
            "candidate_metrics": {
                "market_cap": {"p10": 24583.7, "p90": 441581.0},
                "liquidity": {"p10": 9489.14, "p90": 58032.05},
                "holders": {"p10": 638.0, "p90": 7318.0},
                "volume": {"p10": 26703.48, "p90": 397728.99},
                "swaps": {"p10": 681.0, "p90": 10936.0},
                "volume_5m": {"p10": 3642.35, "p90": 58577.47},
                "swaps_5m": {"p10": 88.0, "p90": 1771.0},
                "price_change_1h": {"p90": 261.0},
                "price_change_5m": {"p90": 17.35, "p95": 20.87},
                "age_hours": {"p90": 46.74, "p95": 102.24},
            },
            "screen": {
                "top1_pct": {"p90": 0.041, "p95": 0.044},
                "top10_pct": {"p90": 0.264, "p95": 0.283},
                "dominant_cluster_supply": {"p90": 0.149, "p95": 0.172},
                "fresh_supply": {"p90": 0.149, "p95": 0.172},
                "insider_supply": {"p90": 0.067, "p95": 0.078},
                "launch_window_supply": {"p90": 0.068, "p95": 0.084},
                "union_cluster_supply": {"p90": 0.174, "p95": 0.191},
                "bundle_holder_share": {"p90": 0.70, "p95": 0.70},
                "funder_cluster_supply": {"p90": 0.014, "p95": 0.051},
                "identical_supply": {"p90": 0.052, "p95": 0.073},
                "dev_pct": {"p90": 0.0, "p95": 0.014},
                "risk_score": {"p90": 46.0, "p95": 49.8},
            },
        }
    }
}

_PROFILE: Optional[dict] = None


def reference_profile() -> dict:
    global _PROFILE
    if _PROFILE is None:
        try:
            _PROFILE = json.loads(REFERENCE_PROFILE_PATH.read_text())
        except Exception:
            _PROFILE = _DEFAULT_PROFILE
    return _PROFILE


def _metric(cohort: str, section: str, key: str, q: str, default: float) -> float:
    try:
        v = reference_profile()["cohorts"][cohort][section][key][q]
        return float(v) if v is not None else float(default)
    except Exception:
        return float(default)


# Neutral anchor thresholds = the restored OG feed-policy operating point
# (Dec 20-22 commits: 20k/5k/400/25k/300, 300%/25% chase caps).  The reference
# profile is kept for audit: its fed-only p10/p95 quantiles are survivor-
# conditioned (they describe winners, not the pre-filter admission boundary)
# and using them directly as hard caps cut the live candidate pass rate from
# ~80/83 to ~35/83.  Live market conditions continuously scale THESE anchors
# up in hot/launch-burst regimes and down in cold ones, within the absolute
# guards below.
DISCOVERY_ANCHORS = {
    "min_mcap_usd": 20_000.0,
    "min_liquidity_usd": 5_000.0,
    "min_holders": 400,
    "min_volume_usd": 25_000.0,
    "min_swaps": 300,
    "min_volume_5m_usd": round(25_000.0 / 12.0, 2),
    "min_swaps_5m": 25,
    "max_price_change_1h_pct": 300.0,
    "max_price_change_5m_pct": 25.0,
    "pulse_max_token_age_hours": 168.0,
    "pulse_min_unique_traders_1h": 40,
}

# Restored OG feed-policy operating point (commit 1bb6033, 2026-12-22) —
# the 2026-12-24 relaxation (insider 10%→15%, fingerprints 22%→28%, union
# 35%→42%, bundle_holder_min_supply 0.22) admitted 10/10 bundle-holder rows
# whose union was dust, and the live feed became mostly rugs/bundles.
# bundle_holder_min_supply is anchored at 0.0 (membership-only gate, the
# pre-relaxation behavior); zero knobs are left unscaled by compute_screen_config.
SCREEN_ANCHORS = {
    "max_top1_pct": 0.10,
    "max_top10_pct": 0.50,
    "dominant_cluster_supply": 0.22,
    "fresh_max_supply": 0.22,
    "max_insider_supply_pct": 0.10,
    "launch_bundle_max_supply": 0.22,
    "union_cluster_max_supply": 0.35,
    "max_bundle_holder_share": 0.80,
    "bundle_holder_min_supply": 0.0,
    "funder_cluster_max_supply": 0.22,
    "max_dev_hold_pct": 0.12,
    "aged_top1_pct": 0.10,
    "aged_top10_pct": 0.65,
    "aged_dominant_cluster_supply": 0.25,
    "aged_fresh_max_supply": 0.25,
    "aged_union_cluster_max_supply": 0.40,
}


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _keys(*groups) -> tuple:
    out = []
    for g in groups:
        if isinstance(g, (tuple, list)):
            out.extend(str(x) for x in g)
        elif g:
            out.append(str(g))
    return tuple(out)


def _num(c: dict, *keys, default: Optional[float] = None) -> Optional[float]:
    for k in _keys(*keys):
        try:
            v = c.get(k)
            if v is not None and v != "":
                x = float(v)
                if x == x:
                    return x
        except (TypeError, ValueError):
            continue
    return default


def _ratio(value: Optional[float], baseline: Optional[float],
           default: float = 1.0) -> float:
    try:
        if value is not None and baseline is not None \
                and float(value) > 0 and float(baseline) > 0:
            return float(value) / float(baseline)
    except (TypeError, ValueError):
        pass
    return float(default)


def _vol_ratio(c: dict, ratio_keys, vol_keys, baseline_keys,
               default: float = 1.0,
               ref_baseline: Optional[float] = None) -> float:
    explicit = _num(c, ratio_keys)
    if explicit is not None and explicit > 0:
        return _clamp(explicit, 0.2, 4.0)
    vol = _num(c, vol_keys)
    base = _num(c, baseline_keys)
    if base is None and ref_baseline is not None:
        base = ref_baseline
    if vol is not None and base is not None and vol > 0 and base > 0:
        return _clamp(vol / base, 0.2, 4.0)
    return default


def parse_llama_series(rows: list, now: float,
                       baseline_days: int = 7,
                       project_partial: bool = True) -> Optional[dict]:
    """(ts, volume) daily series → latest projected volume + prior-Nd ratio.

    Shared by the Solana and EVM condition fetchers.  DeFiLlama quirks
    compensated (measured 2026-09-05): the newest row can be an exact echo of
    the previous settled day (copy-forward placeholder) — used as-is, never
    projected; a genuinely fresh partial day is projected to a full day with
    a ≥6 h elapsed clamp; the baseline is the median of the prior settled
    days excluding the latest day itself; consecutive echoed values count
    once.
    """
    pts = sorted(((ts, v) for ts, v in rows if v > 0), key=lambda p: p[0])
    if not pts:
        return None
    latest_ts, latest = pts[-1]
    prev_val = pts[-2][1] if len(pts) >= 2 else None
    is_echo = prev_val is not None and prev_val == latest
    # EVM passes project_partial=False: DeFiLlama's new-day row is a
    # copy-forward/partial placeholder in the first hours (e.g. 1.9 h
    # elapsed with the prior day's volume), so projecting it to 24 h
    # inflated a 1.1x chain ratio to 4.7x.  Using it as-is keeps ratios
    # comparable across the day boundary; main/Pump.fun keeps projection.
    if project_partial and latest_ts > now - 24 * 3600.0 and not is_echo:
        day_span = 24 * 3600.0
        elapsed = min(max(now - latest_ts, 0.25 * day_span), day_span)
        latest = latest * day_span / elapsed
    if latest <= 0:
        return None
    prior: list[float] = []
    for ts, v in pts:
        if ts >= latest_ts:
            continue                  # the latest day never votes on itself
        if prior and prior[-1] == v:
            continue                  # echoed day already counted
        prior.append(v)
    prior = prior[-max(1, int(baseline_days)):]
    if not prior:
        if project_partial and latest_ts > now - 24 * 3600.0 and not is_echo:
            return None
        return {"vol_usd": latest, "baseline_usd": None, "ratio": 1.0}
    prior_sorted = sorted(prior)
    n = len(prior_sorted)
    mid = n // 2
    median = (prior_sorted[mid] if n % 2
              else (prior_sorted[mid - 1] + prior_sorted[mid]) / 2.0)
    if median <= 0:
        return None
    return {"vol_usd": latest, "baseline_usd": median,
            "ratio": latest / median}


def compute_regime(conditions: Optional[dict], *,
                   now: Optional[float] = None) -> dict:
    """Normalize raw market conditions into continuous regime scales.

    Components (all 1.0 = reference/neutral, clamped against outliers):
      * volume ratios: Solana DEX, pump.fun, PumpSwap latest volume vs the
        median of the prior 7 settled days,
      * launch-rate ratio: tokens created per second vs the rolling baseline,
      * SOL price ratio (USD denomination of every USD floor/cap),
      * SOL 24h momentum tilt.

    The returned ``heat`` is the main activity multiplier (used for counts,
    min-holders/swaps, tape-probe strictness); ``sol_price_scale`` is kept
    separate because USD thresholds translate linearly with SOL price.
    """
    c = conditions or {}
    sol_usd = _num(c, ("sol_usd", "sol_price", "solana_price",
                       "solana_price_usd"))
    # USD floors translate with the SOL price but with a square-root
    # elasticity: the reference cohorts' USD p10 mcap/volume are nearly flat
    # across SOL $57-$105, so linear scaling would over-tighten high-SOL
    # regimes.  sqrt keeps the SOL-flow class comparable without a cliff.
    # Neutral reference price: Solana uses the fixed reference; EVM adapters
    # pass their tuning-run native-price reference (or fall back to a rolling
    # 30-day baseline) so the same math adapts per-chain without hard-coding a
    # single market environment.
    _ref_usd = _num(c, ("reference_native_usd", "reference_usd")) or REFERENCE_SOL_USD
    sol_price_scale = _clamp(
        math.sqrt((sol_usd / _ref_usd)
                  if sol_usd and sol_usd > 0 else 1.0),
        0.60, 1.80)

    # SOL momentum: 24h change is the primary signal; 7d is a fallback tilt.
    # Optional market-specific neutral momentum reference (EVM tuning-run
    # calibration): deviations from the reference condition drive the tilt.
    # Default 0 preserves Pump.fun/main behaviour exactly; a missing momentum
    # reading is neutral relative to the reference (not automatically cold).
    _ref_chg = _num(c, (
        "reference_sol_chg_24h_pct", "reference_native_chg_24h_pct",
        "reference_chg_24h_pct"), default=0.0) or 0.0
    chg24 = _num(c, ("sol_chg_24h_pct", "sol_24h_change_pct",
                     "sol_change_24h_pct"))
    chg7 = _num(c, "sol_chg_7d_pct")
    if chg24 is not None:
        chg = chg24
    elif chg7 is not None:
        chg = chg7 / 3.0
    else:
        chg = _ref_chg
    chg_rel = chg - _ref_chg
    momentum_adj = _clamp(1.0 + 0.3 * _clamp(chg_rel / 10.0, -1.0, 1.0),
                          0.7, 1.3)

    # Legacy callers/tests only supply `venue_ratio` (PumpSwap): preserve the
    # original two-sided 0.5..1.5 clamp for that shape.
    new_keys = ("solana_vol_ratio", "solana_volume_ratio",
                "pumpfun_vol_ratio", "pumpfun_volume_ratio",
                "launch_rate_ratio", "tokens_created_ratio",
                "tokens_per_second", "tokens_created_per_second",
                "tokens_created_per_sec", "tokens_per_sec",
                "token_creation_rate", "new_tokens_per_second",
                "solana_dex_vol_24h_usd", "solana_volume",
                "solana_volume_usd", "solana_vol_24h",
                "solana_volume_24h_usd", "pumpfun_vol_24h_usd",
                "pumpfun_vol_usd", "pumpfun_volume", "pumpfun_volume_usd",
                "pump_fun_vol_24h_usd", "pump_fun_volume")
    has_new = any(k in c for k in new_keys)
    _venue_ratio = _num(c, "venue_ratio", default=1.0) or 1.0
    pumpswap_ratio = _vol_ratio(
        c, ("pumpswap_vol_ratio", "pumpswap_volume_ratio"),
        ("pumpswap_vol_24h_usd", "pumpswap_volume_usd",
         "pumpswap_volume"),
        ("pumpswap_vol_baseline_usd", "pumpswap_vol_baseline"),
        _venue_ratio, REFERENCE_PUMPSWAP_VOL_USD)

    if not has_new:
        scale = _clamp(pumpswap_ratio * momentum_adj, 0.5, 1.5)
        return {
            "heat": scale,
            "activity_scale": scale,
            "bundle_pressure": scale,
            "solana_vol_ratio": 1.0,
            "pumpfun_vol_ratio": 1.0,
            "pumpswap_vol_ratio": pumpswap_ratio,
            "launch_rate_ratio": 1.0,
            "sol_price_scale": sol_price_scale,
            "momentum_adj": momentum_adj,
            "sol_usd": sol_usd,
            "sol_chg_24h_pct": chg24,
            "tokens_per_second": _num(c, (
                "tokens_per_second", "tokens_created_per_second",
                "tokens_created_per_sec", "tokens_per_sec",
                "token_creation_rate", "new_tokens_per_second")),
            "tokens_per_second_baseline": _num(c, (
                "tokens_per_second_baseline", "tokens_created_per_second_baseline",
                "baseline_tokens_per_second", "token_creation_rate_baseline"),
                default=REFERENCE_TOKENS_PER_SECOND),
            "regime": _regime_label(scale, chg24),
        }

    solana_ratio = _vol_ratio(
        c, ("solana_vol_ratio", "solana_volume_ratio"),
        ("solana_dex_vol_24h_usd", "solana_volume", "solana_volume_usd",
         "solana_vol_24h", "solana_volume_24h_usd",
         "solana_dex_volume_24h_usd"),
        ("solana_dex_vol_baseline_usd", "solana_vol_baseline_usd",
         "solana_volume_baseline_usd", "solana_volume_baseline"),
        1.0, REFERENCE_SOLANA_DEX_VOL_USD)
    pumpfun_ratio = _vol_ratio(
        c, ("pumpfun_vol_ratio", "pumpfun_volume_ratio"),
        ("pumpfun_vol_24h_usd", "pumpfun_vol_usd", "pumpfun_volume",
         "pumpfun_volume_usd", "pumpfun_volume_24h_usd",
         "pump_fun_vol_24h_usd", "pump_fun_volume",
         "pump_fun_volume_24h_usd"),
        ("pumpfun_vol_baseline_usd", "pumpfun_vol_baseline",
         "pumpfun_volume_baseline_usd"),
        1.0, REFERENCE_PUMPFUN_VOL_USD)
    launch_rate = _num(c, (
        "tokens_per_second", "tokens_created_per_second",
        "tokens_created_per_sec", "tokens_per_sec", "token_creation_rate",
        "new_tokens_per_second", "launches_per_second"))
    launch_baseline = _num(c, (
        "tokens_per_second_baseline", "tokens_created_per_second_baseline",
        "baseline_tokens_per_second", "token_creation_rate_baseline"),
        default=REFERENCE_TOKENS_PER_SECOND)
    _explicit_launch = _num(c, ("launch_rate_ratio", "tokens_created_ratio",
                                "token_creation_ratio"))
    if _explicit_launch is not None and _explicit_launch > 0:
        launch_ratio = _clamp(_explicit_launch, 0.2, 4.0)
    else:
        launch_ratio = _clamp(_ratio(launch_rate, launch_baseline, 1.0),
                              0.2, 4.0)

    # Optional market-specific neutral volume/launch references (EVM
    # tuning-run calibration).  Ratios are measured relative to the tuning
    # condition; defaults 1.0 leave main/Pump.fun behaviour byte-identical.
    _vol_ref = _num(c, (
        "reference_volume_ratio", "reference_venue_volume_ratio"),
        default=1.0) or 1.0
    _vol_ref = _clamp(_vol_ref, 0.2, 4.0)
    _launch_ref = _num(c, ("reference_launch_ratio",),
                       default=1.0) or 1.0
    _launch_ref = _clamp(_launch_ref, 0.2, 4.0)
    # describe_conditions() stores these already-normalized ratios alongside
    # the reference keys; don't divide them a second time when the same
    # condition dict is re-evaluated (status/regime_snapshot after refresh).
    if not c.get("_regime_ratios_normalized"):
        solana_ratio = _clamp(solana_ratio / _vol_ref, 0.2, 4.0)
        pumpfun_ratio = _clamp(pumpfun_ratio / _vol_ref, 0.2, 4.0)
        pumpswap_ratio = _clamp(pumpswap_ratio / _vol_ref, 0.2, 4.0)
        launch_ratio = _clamp(launch_ratio / _launch_ref, 0.2, 4.0)

    # Geometric mean keeps one noisy series from dominating; weights favour
    # broad Solana + venue volumes, then pump.fun and launch rate.
    logs = (
        0.30 * math.log(max(1e-6, solana_ratio))
        + 0.22 * math.log(max(1e-6, pumpfun_ratio))
        + 0.23 * math.log(max(1e-6, pumpswap_ratio))
        + 0.25 * math.log(max(1e-6, launch_ratio))
    )
    activity = _clamp(math.exp(logs), 0.35, 2.5)
    heat = _clamp(activity * (momentum_adj ** 0.5), 0.35, 2.5)
    # Bundled-launch pressure: launch bursts tighten the organic screen
    # faster than plain volume does.
    bundle_pressure = _clamp(
        (heat ** 0.35) * (launch_ratio ** 0.15), 0.55, 2.2)
    return {
        "heat": heat,
        "activity_scale": activity,
        "bundle_pressure": bundle_pressure,
        "solana_vol_ratio": solana_ratio,
        "pumpfun_vol_ratio": pumpfun_ratio,
        "pumpswap_vol_ratio": pumpswap_ratio,
        "launch_rate_ratio": launch_ratio,
        "sol_price_scale": sol_price_scale,
        "momentum_adj": momentum_adj,
        "sol_usd": sol_usd,
        "sol_chg_24h_pct": chg24,
        "tokens_per_second": launch_rate,
        "tokens_per_second_baseline": launch_baseline,
        "regime": _regime_label(heat, chg24),
    }


def _regime_label(heat: float, chg24: Optional[float]) -> str:
    if heat < 0.75:
        temp = "cold"
    elif heat > 1.30:
        temp = "hot"
    else:
        temp = "neutral"
    if chg24 is not None and chg24 <= -5.0:
        trend = "bearish"
    elif chg24 is not None and chg24 >= 5.0:
        trend = "bullish"
    else:
        trend = "flat"
    return f"{trend}_{temp}"


def _floor(base: float, mult: float, guard_lo: float,
           guard_hi: Optional[float] = None) -> float:
    """Scale a floor by `mult`; never raise a user value below its guard."""
    lo = min(float(base), float(guard_lo))
    val = float(base) * float(mult)
    if guard_hi is not None and guard_hi > 0:
        val = min(val, max(float(base), float(guard_hi)))
    return max(lo, val)


def _cap(base: float, mult: float, guard_lo: float,
         guard_hi: Optional[float] = None) -> float:
    """Scale a cap by `mult` (mult > 1 loosens, < 1 tightens)."""
    lo = min(float(base), float(guard_lo))
    val = float(base) * float(mult)
    if guard_hi is not None and guard_hi > 0:
        val = min(val, max(float(base), float(guard_hi)))
    return max(lo, val)


def _int(x: float) -> int:
    return int(round(float(x)))


def user_discovery_gates(cf: Any) -> dict:
    """Static user gates for every adaptive discovery threshold."""
    return {
        "min_mcap_usd": float(cf.min_mcap_usd),
        "max_mcap_usd": float(cf.max_mcap_usd),
        "min_liquidity_usd": float(cf.min_liquidity_usd),
        "min_holders": int(cf.min_holders),
        "max_holders": int(cf.max_holders),
        "min_smart_degen_count": int(cf.min_smart_degen_count),
        "min_volume_usd": float(cf.min_volume_usd),
        "min_swaps": int(cf.min_swaps),
        "min_live_volume_5m_usd": float(getattr(cf, "min_live_volume_5m_usd", 0.0) or 0.0),
        "min_live_swaps_5m": int(getattr(cf, "min_live_swaps_5m", 0) or 0),
        "live_min_volume_usd": float(cf.live_min_volume_usd),
        "live_min_swaps": int(cf.live_min_swaps),
        "spike_ratio_max": float(cf.spike_ratio_max),
        "max_price_change_1h_pct": float(cf.max_price_change_1h_pct or 0.0),
        "max_price_change_5m_pct": float(cf.max_price_change_5m_pct or 0.0),
        "min_price_change_1h_pct": getattr(cf, "min_price_change_1h_pct", None),
        "min_price_change_5m_pct": getattr(cf, "min_price_change_5m_pct", None),
        "min_migrated_age_minutes": float(cf.min_migrated_age_minutes),
        "max_migrated_age_minutes": float(cf.max_migrated_age_minutes),
        "pulse_max_token_age_hours": float(
            getattr(cf, "pulse_max_token_age_hours", 0.0) or 0.0),
        "pulse_backfill_max_age_hours": float(
            getattr(cf, "pulse_backfill_max_age_hours", 0.0) or 0.0),
        "pulse_direct_pool_min_age_hours": float(
            getattr(cf, "pulse_direct_pool_min_age_hours", 0.0) or 0.0),
        "pulse_min_unique_traders_1h": int(
            getattr(cf, "pulse_min_unique_traders_1h", 0) or 0),
        "pulse_watch_hours": float(cf.pulse_watch_hours),
        "pulse_max_watch": int(cf.pulse_max_watch),
        "feed_candidate_ttl_seconds": float(cf.feed_candidate_ttl_seconds),
        "cooldown_after_feed_minutes": float(cf.cooldown_after_feed_minutes),
        "max_concurrent_feed": int(cf.max_concurrent_feed),
        "max_feeds_per_tick": int(cf.max_feeds_per_tick),
    }


DEFAULT_DISCOVERY_GUARDS = {
    "min_mcap_usd": (10_000.0, 400_000.0),
    "min_liquidity_usd": (2_500.0, 200_000.0),
    "min_volume_usd": (5_000.0, 1_000_000.0),
    "min_swaps": (50.0, 20_000.0),
    "min_holders": (150.0, 10_000.0),
    "live_min_volume_usd": (100.0, 100_000.0),
    "live_min_swaps": (5.0, 5_000.0),
    "min_live_volume_5m_usd": (50.0, 200_000.0),
    "min_live_swaps_5m": (1.0, 2_000.0),
    "max_price_change_1h_pct": (60.0, 1_500.0),
    "max_price_change_5m_pct": (8.0, 100.0),
    "spike_ratio_max": (1.5, 8.0),
    "min_migrated_age_minutes": (0.5, 30.0),
    "max_migrated_age_minutes": (15.0, 1440.0),
    "pulse_max_token_age_hours": (24.0, 336.0),
    "pulse_backfill_max_age_hours": (24.0, 336.0),
    "pulse_direct_pool_min_age_hours": (1.0, 24.0),
    "pulse_min_unique_traders_1h": (10.0, 500.0),
    "pulse_watch_hours": (0.5, 12.0),
    "pulse_max_watch": (100.0, 1_000.0),
    "feed_candidate_ttl_seconds": (300.0, 1_800.0),
    "cooldown_after_feed_minutes": (0.0, 10.0),
    "max_holders": (1.0, 50_000.0),
    "max_feeds_per_tick": (1.0, 12.0),
}

# Shared neutral EVM operating point = the tuning-run effective thresholds
# (2026-12-24 14:28-16:28 UTC, static config before adaptive tuning):
# 10k mcap / 3k liq / 50 holders / 5k vol / 30 swaps, 300/5 five-minute
# floors, 1000%/350% chase caps.  Identical across Base / Robinhood / BSC;
# per-market chain conditions scale these continuously between the guard
# rails below, and each branch's regime_reference anchors "neutral" to the
# market conditions measured during that same tuning window.
EVM_DISCOVERY_ANCHORS = {
    "min_mcap_usd": 10_000.0,
    "max_mcap_usd": 10_000_000.0,
    "min_liquidity_usd": 3_000.0,
    "min_holders": 50,
    "min_volume_usd": 5_000.0,
    "min_swaps": 30,
    "min_live_volume_5m_usd": 300.0,
    "min_live_swaps_5m": 5,
    "max_price_change_1h_pct": 1_000.0,
    "max_price_change_5m_pct": 350.0,
    "min_price_change_1h_pct": 0.0,
    "min_price_change_5m_pct": -5.0,
    "pulse_max_token_age_hours": 720.0,
    "feed_candidate_ttl_seconds": 900.0,
    "max_feeds_per_tick": 3,
}

# EVM venues have thinner absolute flow than graduated PumpSwap pools and
# trade in ETH/BNB rather than SOL; the guard rails are wider on the lower
# side so cold EVM regimes can ease below the neutral anchor, while hot
# regimes tighten on the same formulas.  Anchors remain the user's configured
# gates (market-neutral); nothing here is fitted to one chain or one day.
EVM_DISCOVERY_GUARDS = {
    "min_mcap_usd": (2_500.0, 300_000.0),
    "min_liquidity_usd": (750.0, 200_000.0),
    "min_volume_usd": (1_500.0, 1_000_000.0),
    "min_swaps": (10.0, 20_000.0),
    "min_holders": (10.0, 5_000.0),
    "live_min_volume_usd": (50.0, 100_000.0),
    "live_min_swaps": (2.0, 5_000.0),
    "min_live_volume_5m_usd": (25.0, 200_000.0),
    "min_live_swaps_5m": (1.0, 2_000.0),
    "max_price_change_1h_pct": (60.0, 2_000.0),
    "max_price_change_5m_pct": (20.0, 800.0),
    "spike_ratio_max": (1.5, 8.0),
    "min_migrated_age_minutes": (0.5, 30.0),
    "max_migrated_age_minutes": (15.0, 1_440.0),
    "pulse_max_token_age_hours": (24.0, 8_760.0),
    "pulse_backfill_max_age_hours": (24.0, 8_760.0),
    "pulse_direct_pool_min_age_hours": (1.0, 24.0),
    "pulse_min_unique_traders_1h": (5.0, 500.0),
    "pulse_watch_hours": (0.5, 12.0),
    "pulse_max_watch": (100.0, 2_000.0),
    "feed_candidate_ttl_seconds": (300.0, 1_800.0),
    "cooldown_after_feed_minutes": (0.0, 10.0),
    "max_holders": (1.0, 50_000.0),
    "max_feeds_per_tick": (1.0, 12.0),
}


def _scale_momentum_floor(val, heat: float):
    """Scale optional min price-change floors (None / <= -99 = disabled)."""
    if val is None:
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if v <= -99.0:
        return v
    if v > 0:
        return _floor(v, heat ** 0.15, guard_lo=0.0, guard_hi=500.0)
    if v < 0:
        # Negative values allow a small pullback; hot regimes tighten the
        # allowed dip toward zero, cold regimes allow a deeper dip.
        return _clamp(v * (heat ** -0.15), -95.0, 0.0)
    return 0.0


def compute_discovery_gates(conditions: Optional[dict], cf: Any,
                            *, now: Optional[float] = None,
                            guards: Optional[dict] = None) -> dict:
    """Scale every discovery threshold from live market conditions.

    Pure: missing/empty conditions return the user's static gates exactly
    (the auto-tune-off / offline fallback contract).  USD-denominated levers
    follow the square-root native-price scale (the reference cohorts' USD p10
    levels are near-flat across SOL $57-$105); count levers follow ``heat``;
    chase caps tighten in hot/frothy regimes.

    ``guards`` selects the absolute clamp ranges for a market profile
    (``DEFAULT_DISCOVERY_GUARDS`` for Pump.fun/Solana; EVM adapters pass
    ``EVM_DISCOVERY_GUARDS``).  The scaling exponents are shared so every
    venue adapts with the same market-regime physics.
    """
    gates = user_discovery_gates(cf)
    if not conditions:
        return gates
    g = guards or DEFAULT_DISCOVERY_GUARDS

    def _g(name: str, idx: int) -> float:
        return float(g[name][idx])

    r = compute_regime(conditions, now=now)
    heat = float(r["heat"])
    sol_s = float(r["sol_price_scale"])
    launch = float(r["launch_rate_ratio"])
    activity = float(r["activity_scale"])

    # ── USD floors: native price translation × market activity ──────────
    gates["min_mcap_usd"] = _floor(
        gates["min_mcap_usd"], sol_s * (heat ** 0.15),
        guard_lo=_g("min_mcap_usd", 0), guard_hi=_g("min_mcap_usd", 1))
    if getattr(cf, "auto_tune_mcap_grad_discount", 0.0) and             conditions.get("sol_usd"):
        grad = 410.7 * float(conditions["sol_usd"]) * float(
            cf.auto_tune_mcap_grad_discount)
        gates["min_mcap_usd"] = max(gates["min_mcap_usd"], grad)
    # The upper cap is a user safety bound: let it rise with native price in
    # a high-price regime but never tighten below the user's configured
    # ceiling just because the native price is cheap.
    gates["max_mcap_usd"] = _cap(
        gates["max_mcap_usd"], sol_s,
        guard_lo=float(gates["max_mcap_usd"])) if cf.max_mcap_usd else 0.0

    gates["min_liquidity_usd"] = _floor(
        gates["min_liquidity_usd"], sol_s * (heat ** 0.30),
        guard_lo=_g("min_liquidity_usd", 0), guard_hi=_g("min_liquidity_usd", 1))
    gates["min_volume_usd"] = _floor(
        gates["min_volume_usd"], sol_s * (heat ** 0.55),
        guard_lo=_g("min_volume_usd", 0), guard_hi=_g("min_volume_usd", 1))

    # ── Counts: activity + launch pressure (not USD) ─────────────────────
    gates["min_swaps"] = _int(_floor(
        gates["min_swaps"], heat ** 0.50,
        guard_lo=_g("min_swaps", 0), guard_hi=_g("min_swaps", 1)))
    gates["min_holders"] = _int(_floor(
        gates["min_holders"], (heat ** 0.35) * (launch ** 0.08),
        guard_lo=_g("min_holders", 0), guard_hi=_g("min_holders", 1)))
    gates["live_min_volume_usd"] = _floor(
        gates["live_min_volume_usd"], sol_s * (heat ** 0.60),
        guard_lo=_g("live_min_volume_usd", 0),
        guard_hi=_g("live_min_volume_usd", 1))
    gates["live_min_swaps"] = _int(_floor(
        gates["live_min_swaps"], heat ** 0.60,
        guard_lo=_g("live_min_swaps", 0), guard_hi=_g("live_min_swaps", 1)))
    if gates["min_smart_degen_count"] > 0:
        gates["min_smart_degen_count"] = _int(_floor(
            gates["min_smart_degen_count"], heat ** 0.5,
            guard_lo=1.0, guard_hi=5_000.0))

    # Resolve current-flow (5 m) floors.  Explicit dashboard values scale with
    # the same regime; 0 = derive as the 1 h pace (÷12), so the unchanged
    # policy cannot drift from the 1 h gates.
    if gates["min_live_volume_5m_usd"] > 0:
        gates["min_live_volume_5m_usd"] = _floor(
            gates["min_live_volume_5m_usd"], sol_s * heat,
            guard_lo=_g("min_live_volume_5m_usd", 0),
            guard_hi=_g("min_live_volume_5m_usd", 1))
    else:
        gates["min_live_volume_5m_usd"] = gates["min_volume_usd"] / 12.0
    if gates["min_live_swaps_5m"] > 0:
        gates["min_live_swaps_5m"] = _int(_floor(
            gates["min_live_swaps_5m"], heat,
            guard_lo=_g("min_live_swaps_5m", 0),
            guard_hi=_g("min_live_swaps_5m", 1)))
    else:
        gates["min_live_swaps_5m"] = max(1, gates["min_swaps"] // 12)

    # ── Chase caps: tighten when the regime is hot/frothy ────────────────
    if gates["max_price_change_1h_pct"] > 0:
        gates["max_price_change_1h_pct"] = _cap(
            gates["max_price_change_1h_pct"], heat ** -0.12,
            guard_lo=_g("max_price_change_1h_pct", 0),
            guard_hi=_g("max_price_change_1h_pct", 1))
    if gates["max_price_change_5m_pct"] > 0:
        gates["max_price_change_5m_pct"] = _cap(
            gates["max_price_change_5m_pct"], heat ** -0.12,
            guard_lo=_g("max_price_change_5m_pct", 0),
            guard_hi=_g("max_price_change_5m_pct", 1))
    if gates["spike_ratio_max"] > 0:
        gates["spike_ratio_max"] = _cap(
            gates["spike_ratio_max"], heat ** -0.08,
            guard_lo=_g("spike_ratio_max", 0), guard_hi=_g("spike_ratio_max", 1))
    # Optional minimum momentum floors (plugin/EVM markets).
    gates["min_price_change_1h_pct"] = _scale_momentum_floor(
        gates.get("min_price_change_1h_pct"), heat)
    gates["min_price_change_5m_pct"] = _scale_momentum_floor(
        gates.get("min_price_change_5m_pct"), heat)

    # ── Lifecycle / discovery windows ────────────────────────────────────
    if gates["min_migrated_age_minutes"] > 0:
        gates["min_migrated_age_minutes"] = _cap(
            gates["min_migrated_age_minutes"], heat ** -0.15,
            guard_lo=_g("min_migrated_age_minutes", 0),
            guard_hi=_g("min_migrated_age_minutes", 1))
    if gates["max_migrated_age_minutes"] > 0:
        gates["max_migrated_age_minutes"] = _cap(
            gates["max_migrated_age_minutes"], heat ** -0.15,
            guard_lo=_g("max_migrated_age_minutes", 0),
            guard_hi=_g("max_migrated_age_minutes", 1))
    if gates["pulse_max_token_age_hours"] > 0:
        gates["pulse_max_token_age_hours"] = _cap(
            gates["pulse_max_token_age_hours"], heat ** -0.15,
            guard_lo=_g("pulse_max_token_age_hours", 0),
            guard_hi=_g("pulse_max_token_age_hours", 1))
    if gates["pulse_backfill_max_age_hours"] > 0:
        gates["pulse_backfill_max_age_hours"] = _cap(
            gates["pulse_backfill_max_age_hours"], heat ** -0.15,
            guard_lo=_g("pulse_backfill_max_age_hours", 0),
            guard_hi=_g("pulse_backfill_max_age_hours", 1))
    if gates["pulse_direct_pool_min_age_hours"] > 0:
        gates["pulse_direct_pool_min_age_hours"] = _cap(
            gates["pulse_direct_pool_min_age_hours"], heat ** 0.20,
            guard_lo=_g("pulse_direct_pool_min_age_hours", 0),
            guard_hi=_g("pulse_direct_pool_min_age_hours", 1))
    if gates["pulse_min_unique_traders_1h"] > 0:
        gates["pulse_min_unique_traders_1h"] = _int(_floor(
            gates["pulse_min_unique_traders_1h"], heat ** 0.25,
            guard_lo=_g("pulse_min_unique_traders_1h", 0),
            guard_hi=_g("pulse_min_unique_traders_1h", 1)))
    if gates["pulse_watch_hours"] > 0:
        gates["pulse_watch_hours"] = _cap(
            gates["pulse_watch_hours"], heat ** -0.10,
            guard_lo=_g("pulse_watch_hours", 0),
            guard_hi=_g("pulse_watch_hours", 1))
    gates["pulse_max_watch"] = _int(_floor(
        gates["pulse_max_watch"], activity ** 0.30,
        guard_lo=_g("pulse_max_watch", 0), guard_hi=_g("pulse_max_watch", 1)))
    if gates["feed_candidate_ttl_seconds"] > 0:
        gates["feed_candidate_ttl_seconds"] = _cap(
            gates["feed_candidate_ttl_seconds"], heat ** -0.15,
            guard_lo=_g("feed_candidate_ttl_seconds", 0),
            guard_hi=_g("feed_candidate_ttl_seconds", 1))
    if gates["cooldown_after_feed_minutes"] > 0:
        gates["cooldown_after_feed_minutes"] = _cap(
            gates["cooldown_after_feed_minutes"], heat ** -0.10,
            guard_lo=_g("cooldown_after_feed_minutes", 0),
            guard_hi=_g("cooldown_after_feed_minutes", 1))
    if gates["max_holders"] > 0:
        gates["max_holders"] = _int(_cap(
            gates["max_holders"], heat ** 0.20,
            guard_lo=_g("max_holders", 0), guard_hi=_g("max_holders", 1)))
    # Throughput scales with activity (more live movers in hot regimes);
    # max_concurrent_feed stays a hard WS/resource safety cap (never raised
    # above the user ceiling).
    gates["max_feeds_per_tick"] = _int(_floor(
        gates["max_feeds_per_tick"], activity ** 0.25,
        guard_lo=_g("max_feeds_per_tick", 0),
        guard_hi=_g("max_feeds_per_tick", 1)))

    return gates


def compute_evm_discovery_gates(conditions: Optional[dict], cf: Any,
                                *, now: Optional[float] = None) -> dict:
    """EVM wrapper: same regime physics, EVM guard rails."""
    return compute_discovery_gates(conditions, cf, now=now,
                                   guards=EVM_DISCOVERY_GUARDS)

def reference_screen_config():
    """ScreenConfig anchored to the reference cohorts (neutral regime)."""
    from organic_screen import ScreenConfig
    a = SCREEN_ANCHORS
    return ScreenConfig(
        max_top1_pct=float(a["max_top1_pct"]),
        max_top10_pct=float(a["max_top10_pct"]),
        dominant_cluster_supply=float(a["dominant_cluster_supply"]),
        max_dev_hold_pct=float(a["max_dev_hold_pct"]),
        max_insider_supply_pct=float(a["max_insider_supply_pct"]),
        max_bundle_holder_share=float(a["max_bundle_holder_share"]),
        bundle_holder_min_supply=float(a["bundle_holder_min_supply"]),
        funder_cluster_max_supply=float(a["funder_cluster_max_supply"]),
        launch_bundle_max_supply=float(a["launch_bundle_max_supply"]),
        fresh_max_supply=float(a["fresh_max_supply"]),
        union_cluster_max_supply=float(a["union_cluster_max_supply"]),
        aged_top1_pct=float(a["aged_top1_pct"]),
        aged_top10_pct=float(a["aged_top10_pct"]),
        aged_dominant_cluster_supply=float(a["aged_dominant_cluster_supply"]),
        aged_fresh_max_supply=float(a["aged_fresh_max_supply"]),
        aged_union_cluster_max_supply=float(a["aged_union_cluster_max_supply"]),
    )


def compute_screen_config(conditions: Optional[dict], base_cfg: Any,
                          *, now: Optional[float] = None):
    """Scale organic-screen thresholds around the reference anchors.

    Hot / launch-burst regimes tighten dominance, insider, bundle-share and
    union caps and make the coordination fingerprints slightly more sensitive;
    cold regimes relax them back toward the permitted band.  Disabled knobs
    (0 / None) stay disabled.
    """
    if not conditions:
        return base_cfg
    r = compute_regime(conditions, now=now)
    heat = float(r["heat"])
    pressure = float(r["bundle_pressure"])
    sol_s = float(r["sol_price_scale"])
    updates: dict = {}

    def cap(name: str, strength: float, lo: float, hi: float):
        v = getattr(base_cfg, name, None)
        if v is None or v <= 0:
            return
        updates[name] = _clamp(float(v) / (pressure ** strength), lo, hi)

    cap("max_top1_pct", 0.35, 0.020, 0.25)
    cap("max_top10_pct", 0.30, 0.15, 0.75)
    cap("dominant_cluster_supply", 0.40, 0.08, 0.45)
    cap("max_dev_hold_pct", 0.20, 0.015, 0.30)
    cap("max_insider_supply_pct", 0.40, 0.03, 0.25)
    cap("max_bundle_holder_share", 0.12, 0.40, 0.95)
    cap("bundle_holder_min_supply", 0.35, 0.05, 0.45)
    cap("funder_cluster_max_supply", 0.35, 0.04, 0.35)
    cap("launch_bundle_max_supply", 0.40, 0.04, 0.35)
    cap("fresh_max_supply", 0.40, 0.08, 0.45)
    cap("union_cluster_max_supply", 0.35, 0.10, 0.55)
    cap("aged_top1_pct", 0.30, 0.025, 0.30)
    cap("aged_top10_pct", 0.25, 0.18, 0.85)
    cap("aged_dominant_cluster_supply", 0.35, 0.10, 0.50)
    cap("aged_fresh_max_supply", 0.35, 0.10, 0.50)
    cap("aged_union_cluster_max_supply", 0.30, 0.12, 0.60)

    # Detection sensitivity: like a cap, lower counts/percentages mean
    # stricter detection.  Tighten modestly when launches/bundles are hot.
    inv = _clamp(heat ** -0.15, 0.7, 1.3)
    int_fields = (
        ("fresh_min_count", 2, 10),
        ("identical_min_holders", 2, 8),
        ("funder_cluster_min", 2, 8),
        ("funding_burst_min", 2, 8),
        ("balance_cluster_min", 2, 8),
        ("launch_bundle_min", 2, 8),
        ("aged_fresh_min_count", 4, 12),
        ("young_bundle_min_holders", 200, 5000),
    )
    for name, lo, hi in int_fields:
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = int(round(_clamp(v * inv, lo, hi)))
    v = getattr(base_cfg, "uniform_bag_min_holders", 0)
    if v and v > 0:
        updates["uniform_bag_min_holders"] = int(round(
            _clamp(v * inv, 3, 12)))
    for name, lo, hi in (("fresh_min_pct", 0.006, 0.04),
                         ("identical_rel_tol", 0.008, 0.05),
                         ("balance_rel_tol", 0.01, 0.05),
                         ("uniform_bag_rel_tol", 0.20, 0.60),
                         ("uniform_bag_min_pct", 0.0005, 0.006),
                         ("uniform_bag_max_pct", 0.008, 0.05)):
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = _clamp(float(v) * inv, lo, hi)
    # Time windows shorten in hot regimes (same-slot/same-funding bursts are
    # tighter) and widen in cold ones; role/age windows follow activity.
    for name, lo, hi in (("funding_burst_window_s", 300.0, 1200.0),
                         ("launch_window_s", 30.0, 120.0)):
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = _clamp(float(v) * inv, lo, hi)
    v = getattr(base_cfg, "young_bundle_max_age_hours", 0.0)
    if v and v > 0:
        updates["young_bundle_max_age_hours"] = _clamp(
            float(v) * (pressure ** 0.15), 0.5, 12.0)
    v = getattr(base_cfg, "union_cluster_window", 0)
    if v and v > 0:
        updates["union_cluster_window"] = int(round(_clamp(
            float(v) * (heat ** 0.10), 10.0, 30.0)))
    v = getattr(base_cfg, "aged_token_hours", 0.0)
    if v and v > 0:
        updates["aged_token_hours"] = _clamp(
            float(v) * (heat ** 0.10), 6.0, 48.0)
    v = getattr(base_cfg, "reject_memory_hours", 0.0)
    if v and v > 0:
        updates["reject_memory_hours"] = _clamp(
            float(v) * (pressure ** 0.20), 6.0, 48.0)
    v = getattr(base_cfg, "balance_max_sol", 0.0)
    if v and v > 0:
        updates["balance_max_sol"] = _clamp(
            float(v) * _clamp((1.0 / sol_s) ** 0.5, 0.6, 1.6), 5.0, 100.0)
    if getattr(base_cfg, "young_bundle_top10_max", 0.0):
        updates["young_bundle_top10_max"] = _clamp(
            float(base_cfg.young_bundle_top10_max) * inv, 0.02, 0.12)
    if getattr(base_cfg, "score_threshold", 0.0):
        updates["score_threshold"] = _clamp(
            float(base_cfg.score_threshold) / (heat ** 0.15), 45.0, 90.0)
    return replace(base_cfg, **updates)


def compute_quality_config(conditions: Optional[dict], base_cfg: Any,
                           *, now: Optional[float] = None):
    """Scale the pre-feed tape-probe thresholds with the market regime.

    Hotter conditions demand more continuous/independent two-sided flow
    (higher trade/wallet floors, tighter buyer-share and continuity rules);
    colder conditions ease them without disabling the mechanical dust /
    single-actor / seller-dominated rejections.
    """
    if not conditions:
        return base_cfg
    r = compute_regime(conditions, now=now)
    heat = float(r["heat"])
    sol_s = float(r["sol_price_scale"])
    momentum = float(r["momentum_adj"])
    updates: dict = {}

    # Flow floors follow activity.
    for name, exp, lo, hi in (("min_swaps", 0.45, 6.0, 80.0),
                              ("min_unique_traders", 0.45, 4.0, 60.0)):
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = int(round(_clamp(v * (heat ** exp), lo, hi)))

    # Per-ticket SOL size: translate mildly with SOL price (a $1k ticket is
    # fewer SOL when SOL is expensive) and with heat (hotter regimes demand
    # slightly larger tickets); only true micro-dust is rejected.
    for name in ("min_median_trade_sol", "dust_threshold_sol"):
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = _clamp(
                float(v) * _clamp((1.0 / sol_s) ** 0.30, 0.5, 1.7)
                * (heat ** 0.10),
                0.0002, 0.02)

    for name, exp, lo, hi in (("max_dust_share", -0.12, 0.30, 0.85),
                              ("max_top_wallet_volume_share", -0.20, 0.35, 0.85)):
        v = getattr(base_cfg, name, None)
        if v and v > 0:
            updates[name] = _clamp(float(v) * (heat ** exp), lo, hi)

    v = getattr(base_cfg, "min_buy_volume_share", 0.0)
    if v and v > 0:
        # Relative strength: demand more buy-side share in bullish regimes
        # and allow slightly more seller pressure in bearish ones.
        updates["min_buy_volume_share"] = _clamp(
            float(v) * (0.90 + 0.10 * momentum), 0.30, 0.65)

    if getattr(base_cfg, "lookback_seconds", 0.0):
        updates["lookback_seconds"] = _clamp(
            float(base_cfg.lookback_seconds) * (heat ** -0.15), 600.0, 3600.0)
    if getattr(base_cfg, "max_swaps", 0):
        updates["max_swaps"] = int(_clamp(
            float(base_cfg.max_swaps) * (heat ** 0.15), 250.0, 1500.0))
    if getattr(base_cfg, "motion_bucket_seconds", 0):
        updates["motion_bucket_seconds"] = int(_clamp(
            float(base_cfg.motion_bucket_seconds) * (heat ** -0.15), 45.0, 180.0))
    if getattr(base_cfg, "motion_min_bucket_coverage", 0.0):
        updates["motion_min_bucket_coverage"] = _clamp(
            float(base_cfg.motion_min_bucket_coverage) * (heat ** 0.15),
            0.30, 0.80)
    if getattr(base_cfg, "motion_max_quiet_bucket_run", 0):
        updates["motion_max_quiet_bucket_run"] = int(round(_clamp(
            float(base_cfg.motion_max_quiet_bucket_run) / (heat ** 0.20),
            1.0, 6.0)))
    if getattr(base_cfg, "motion_max_recency_seconds", 0.0):
        updates["motion_max_recency_seconds"] = _clamp(
            float(base_cfg.motion_max_recency_seconds) / (heat ** 0.20),
            60.0, 360.0)
    if getattr(base_cfg, "motion_min_span_seconds", 0.0):
        updates["motion_min_span_seconds"] = _clamp(
            float(base_cfg.motion_min_span_seconds) / (heat ** 0.10),
            300.0, 1800.0)
    return replace(base_cfg, **updates)


def describe_conditions(conditions: Optional[dict], *,
                        now: Optional[float] = None) -> dict:
    """Augment raw conditions with normalized ratios/scales for telemetry."""
    out = dict(conditions or {})
    if not out:
        return out
    r = compute_regime(out, now=now)
    for k in ("heat", "activity_scale", "bundle_pressure",
              "solana_vol_ratio", "pumpfun_vol_ratio", "pumpswap_vol_ratio",
              "launch_rate_ratio", "sol_price_scale", "momentum_adj",
              "regime"):
        out[k] = r[k]
    if out.get("pumpswap_vol_ratio") is not None:
        out.setdefault("venue_ratio", r["pumpswap_vol_ratio"])
    # Ratio keys above are now reference-normalized; mark the snapshot so
    # compute_regime() does not apply the reference divisor again.
    out["_regime_ratios_normalized"] = True
    return out

# ── EVM venue adaptive thresholds ───────────────────────────────────────────
# EVM DEX probes/screens read their own venue-neutral thresholds from
# EvmMarketConfig / AutofeedConfig.  These helpers scale every one of them
# from the same live market-regime inputs (native price/momentum, chain DEX
# volume ratio, launch rate) using shared exponents and EVM guard rails.
# Neutral anchors are the caller's configured values (no single-chain fit).
EVM_PROBE_GUARDS = {
    "min_probe_swaps": (6.0, 120.0),
    "min_probe_unique_traders": (4.0, 100.0),
    "max_probe_top_wallet_share": (0.35, 0.85),
    "dust_usd": (0.25, 10.0),
    "max_dust_frac": (0.25, 0.85),
    "min_median_trade_usd": (1.0, 250.0),
    "max_probe_staleness_seconds": (60.0, 900.0),
    "min_lp_burn_pct": (0.20, 0.95),
}
EVM_SCREEN_GUARDS = {
    "max_top10_holder_rate": (0.05, 0.90),
    "organic_screen_max_dev_hold_pct": (0.03, 0.30),
    "max_buy_sell_tax_pct": (0.50, 20.0),
}


def compute_evm_market_configs(conditions: Optional[dict], evm_cfg: Any,
                               adapter_cfg: Any = None, *,
                               now: Optional[float] = None):
    """Return ``(effective_evm_cfg, effective_adapter_cfg)`` for an EVM market.

    ``evm_cfg`` is a frozen :class:`EvmMarketConfig`; ``adapter_cfg`` is the
    AutoFeed config whose screen knobs (min_holders / holder caps / dev cap /
    tax cap) are consumed by ``screen_evm_token``.  Both are copies with only
    the admission thresholds replaced.  Empty/stale conditions are handled by
    the caller (it should return the originals).
    """
    import copy
    if not conditions:
        return evm_cfg, adapter_cfg
    r = compute_regime(conditions, now=now)
    heat = float(r["heat"])
    pressure = float(r["bundle_pressure"])
    sol_s = float(r["sol_price_scale"])
    g = EVM_PROBE_GUARDS

    def _floor_v(name: str, exp: float, integer: bool = False):
        base = float(getattr(evm_cfg, name, 0.0) or 0.0)
        if base <= 0:
            return base
        lo, hi = g[name]
        val = _clamp(_floor(base, heat ** exp, guard_lo=lo, guard_hi=hi),
                     lo, hi)
        return int(round(val)) if integer else float(val)

    def _cap_v(name: str, exp: float):
        base = float(getattr(evm_cfg, name, 0.0) or 0.0)
        if base <= 0:
            return base
        lo, hi = g[name]
        val = _clamp(_cap(base, heat ** exp, guard_lo=lo, guard_hi=hi),
                     lo, hi)
        return float(val)

    ev_updates = {
        "min_probe_swaps": _floor_v("min_probe_swaps", 0.45, True),
        "min_probe_unique_traders": _floor_v("min_probe_unique_traders", 0.45, True),
        "max_probe_top_wallet_share": _cap_v("max_probe_top_wallet_share", -0.20),
        "max_dust_frac": _cap_v("max_dust_frac", -0.12),
        "min_median_trade_usd": _clamp(
            float(getattr(evm_cfg, "min_median_trade_usd", 0.0) or 0.0)
            * (heat ** 0.15), 1.0, 250.0)
        if float(getattr(evm_cfg, "min_median_trade_usd", 0.0) or 0.0) > 0
        else float(getattr(evm_cfg, "min_median_trade_usd", 0.0) or 0.0),
        "dust_usd": _floor_v("dust_usd", 0.10) * _clamp(sol_s ** 0.5, 0.5, 1.6),
        "max_probe_staleness_seconds": _clamp(
            _cap(float(getattr(evm_cfg, "max_probe_staleness_seconds", 0.0) or 0.0),
                 heat ** -0.20,
                 guard_lo=g["max_probe_staleness_seconds"][0],
                 guard_hi=g["max_probe_staleness_seconds"][1]),
            g["max_probe_staleness_seconds"][0],
            g["max_probe_staleness_seconds"][1])
        if float(getattr(evm_cfg, "max_probe_staleness_seconds", 0.0) or 0.0) > 0
        else float(getattr(evm_cfg, "max_probe_staleness_seconds", 0.0) or 0.0),
        "min_lp_burn_pct": _clamp(
            float(getattr(evm_cfg, "min_lp_burn_pct", 0.0) or 0.0)
            * (pressure ** 0.15),
            g["min_lp_burn_pct"][0], g["min_lp_burn_pct"][1])
        if float(getattr(evm_cfg, "min_lp_burn_pct", 0.0) or 0.0) > 0
        else 0.0,
    }
    try:
        eff_evm = replace(evm_cfg, **ev_updates)
    except Exception:
        eff_evm = evm_cfg

    eff_adapter = adapter_cfg
    if adapter_cfg is not None:
        try:
            eff_adapter = copy.copy(adapter_cfg)
            # Discovery-derived holder floors are already regime-scaled.
            try:
                gates = compute_evm_discovery_gates(conditions, adapter_cfg,
                                                    now=now)
                eff_adapter.min_holders = int(gates["min_holders"])
                eff_adapter.max_holders = int(gates["max_holders"])
            except Exception:
                pass
            top10 = getattr(adapter_cfg, "max_top10_holder_rate", None)
            if top10 is not None and float(top10) > 0:
                lo, hi = EVM_SCREEN_GUARDS["max_top10_holder_rate"]
                eff_adapter.max_top10_holder_rate = _clamp(
                    float(top10) / (pressure ** 0.30), lo, hi)
            dev = getattr(adapter_cfg, "organic_screen_max_dev_hold_pct", None)
            if dev is not None and float(dev) > 0:
                lo, hi = EVM_SCREEN_GUARDS["organic_screen_max_dev_hold_pct"]
                eff_adapter.organic_screen_max_dev_hold_pct = _clamp(
                    float(dev) / (pressure ** 0.20), lo, hi)
            tax = getattr(adapter_cfg, "max_buy_sell_tax_pct", None)
            base_tax = 5.0 if tax is None else float(tax)
            if base_tax > 0:
                lo, hi = EVM_SCREEN_GUARDS["max_buy_sell_tax_pct"]
                eff_adapter.max_buy_sell_tax_pct = _clamp(
                    base_tax / (pressure ** 0.10), lo, hi)
        except Exception:
            eff_adapter = adapter_cfg
    return eff_evm, eff_adapter

