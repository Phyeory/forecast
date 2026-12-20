"""
AutoFeed market-condition auto-tune unit tests (2026-09-05).

Covers the pure tuning math (_compute_tuned_gates), the effective-gates
fallback ladder (disabled → user gates; stale → user gates), gate application
in _build_cli_args + _to_candidate, snapshot exposure, and the tune_now hook.
No network calls — conditions are injected directly.
Run:  cd backend && python -m pytest test_autofeed_tune.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

import autofeed
from autofeed import AutoFeed, AutofeedConfig, Candidate


def make_feed(**over) -> AutoFeed:
    cfg = AutofeedConfig()
    cfg.min_mcap_usd = 20_000.0
    cfg.min_liquidity_usd = 5_000.0
    cfg.min_volume_usd = 25_000.0
    cfg.min_swaps = 900
    cfg.min_holders = 50
    cfg.tape_quality_enabled = False
    for k, v in over.items():
        setattr(cfg, k, v)
    return AutoFeed(cfg)


# ── _compute_tuned_gates ────────────────────────────────────────────────────

def test_compute_solid_conditions():
    cf = AutofeedConfig()
    cf.min_volume_usd = 25_000.0
    cf.min_swaps = 900
    cond = {"sol_usd": 168.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 1.0}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    # venue neutral, momentum flat → motion scale 1.0 → user gates unchanged
    assert g["min_volume_usd"] == 25_000.0
    assert g["min_swaps"] == 900


def test_mcap_floor_user_only_by_default_and_grad_anchor_optin():
    """2026-11-28: discount 0.0 (production default) = the user's absolute
    floor only — all ages/properties of graduated tokens are in scope.  A
    discount >0 re-anchors the floor to the SOL graduation frontier."""
    cf = AutofeedConfig()          # discount 0.0, min_mcap 10k
    cond = {"sol_usd": 103.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 1.0}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g["min_mcap_usd"] == cf.min_mcap_usd        # no anchoring
    cond["sol_usd"] = 240.0
    g2 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g2["min_mcap_usd"] == cf.min_mcap_usd
    # opt-in anchoring still works
    cf.auto_tune_mcap_grad_discount = 1.0
    g3 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g3["min_mcap_usd"] == 410.7 * 240.0 * 1.0
    cf.min_mcap_usd = 120_000.0
    g4 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g4["min_mcap_usd"] == 120_000.0


def test_compute_cold_venue_lowers_activity_floors_not_liquidity():
    # 2026-12-20 (user directive: thresholds adapt to the market environment):
    # a cold venue eases the activity floors (down to 0.5x the user anchor);
    # liquidity stays a quality floor.
    cf = AutofeedConfig()
    cf.min_volume_usd = 50_000.0
    cf.min_swaps = 1_000
    cf.min_liquidity_usd = 20_000.0
    cond = {"sol_usd": 168.0, "sol_chg_24h_pct": -20.0, "venue_ratio": 0.3}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    # ratio 0.3 x momentum_adj(0.7) = 0.21 -> clamped to 0.5
    assert g["min_volume_usd"] == 25_000.0
    assert g["min_swaps"] == 500
    assert g["min_liquidity_usd"] == 20_000.0


def test_compute_hot_and_cold_scale_swings_both_ways():
    cf = AutofeedConfig()
    cf.min_volume_usd = 25_000.0
    cf.min_swaps = 300
    hot = {"sol_usd": 168.0, "sol_chg_24h_pct": 20.0, "venue_ratio": 1.6}
    cold = {"sol_usd": 168.0, "sol_chg_24h_pct": -20.0, "venue_ratio": 0.6}
    gh = AutoFeed._compute_tuned_gates(hot, cf, now=time.time())
    gc = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    # hot: 1.6 x 1.3 = 2.08 -> 1.5 ; cold: 0.6 x 0.7 = 0.42 -> 0.5
    assert gh["min_volume_usd"] == 37_500.0 and gh["min_swaps"] == 450
    assert gc["min_volume_usd"] == 12_500.0 and gc["min_swaps"] == 150
    assert AutoFeed._motion_scale(hot) == 1.5
    assert AutoFeed._motion_scale(cold) == 0.5


def test_compute_absolute_guards_prevent_dust_floors():
    cf = AutofeedConfig()
    cf.min_volume_usd = 8_000.0
    cf.min_swaps = 80
    cold = {"venue_ratio": 0.5}
    g = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    # raw 4k/40 would be dust -> absolute guards 5k/50 bind
    assert g["min_volume_usd"] == autofeed.AUTO_TUNE_VOL_MIN_USD
    assert g["min_swaps"] == autofeed.AUTO_TUNE_SWAPS_MIN


def test_compute_user_below_guard_is_not_raised():
    cf = AutofeedConfig()
    cf.min_volume_usd = 4_000.0
    cf.min_swaps = 30
    cold = {"venue_ratio": 0.5}
    g = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    # the user explicitly set gates below the guards: respect them
    assert g["min_volume_usd"] == 4_000.0
    assert g["min_swaps"] == 30


def test_compute_hot_venue_tightens_motion_but_caps():
    cf = AutofeedConfig()
    cf.min_volume_usd = 10_000.0
    cf.min_swaps = 100
    cf.min_liquidity_usd = 3_000.0
    cond = {"sol_usd": 168.0, "sol_chg_24h_pct": 40.0, "venue_ratio": 4.0}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    # ratio 4 × momentum_adj(1.3) = 5.2 → clamped to 1.5
    assert g["min_volume_usd"] == 15_000.0                   # 10k × 1.5
    assert g["min_swaps"] == 150
    assert g["min_liquidity_usd"] == 3_000.0


def test_tiny_user_gates_are_not_collapsed_by_cold_venue():
    cf = AutofeedConfig()
    cf.min_volume_usd = 100.0
    cf.min_swaps = 3
    cf.min_liquidity_usd = 10.0
    cond = {"sol_usd": 168.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 0.1}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g["min_volume_usd"] == 100.0
    assert g["min_swaps"] == 3
    assert g["min_liquidity_usd"] == 10.0


def test_compute_partial_conditions():
    cf = AutofeedConfig()
    # venue_ratio present, sol_usd missing → scale clamped to 1.5; user mcap kept
    g = AutoFeed._compute_tuned_gates({"venue_ratio": 2.0}, cf, now=time.time())
    assert g["min_volume_usd"] == cf.min_volume_usd * 1.5
    assert g["min_swaps"] == int(cf.min_swaps * 1.5)
    assert g["min_mcap_usd"] == cf.min_mcap_usd
    # sol_usd present, venue_ratio missing → mcap unchanged at discount 0,
    # motion untouched
    g2 = AutoFeed._compute_tuned_gates({"sol_usd": 200.0}, cf, now=time.time())
    assert g2["min_mcap_usd"] == cf.min_mcap_usd
    assert g2["min_volume_usd"] == cf.min_volume_usd
    # completely empty dict → all user gates
    g3 = AutoFeed._compute_tuned_gates({}, cf, now=time.time())
    assert g3 == {"min_mcap_usd": cf.min_mcap_usd, "min_volume_usd": cf.min_volume_usd,
                  "min_swaps": cf.min_swaps, "min_liquidity_usd": cf.min_liquidity_usd}


# ── effective_gates fallback ladder ──────────────────────────────────────────

def test_effective_gates_disabled_returns_user_gates():
    feed = make_feed(auto_tune_enabled=False)
    feed._market_conditions = {"sol_usd": 300.0, "fetched_at": time.time()}
    g = feed.effective_gates()
    assert g["min_mcap_usd"] == 20_000.0 and g["min_volume_usd"] == 25_000.0


def test_effective_gates_stale_returns_user_gates():
    feed = make_feed()
    feed._market_conditions = {
        "sol_usd": 300.0, "venue_ratio": 3.0,
        "fetched_at": time.time() - (autofeed.AUTO_TUNE_MAX_CONDITION_AGE + 60),
    }
    g = feed.effective_gates()
    assert g["min_mcap_usd"] == 20_000.0 and g["min_swaps"] == 900


def test_effective_gates_fresh_applies_tune():
    feed = make_feed()
    feed._market_conditions = {
        "sol_usd": 240.0, "sol_chg_24h_pct": 5.0, "venue_ratio": 1.5,
        "fetched_at": time.time(),
    }
    g = feed.effective_gates()
    assert g["min_mcap_usd"] == 20_000.0            # user floor, unanchored
    # scale = clamp(1.5 × (1 + 0.3×clamp(5/10)) , 0.5, 1.5) = 1.5
    assert g["min_swaps"] == 1350
    assert g["min_volume_usd"] == 25_000.0 * 1.5


def test_effective_gates_no_conditions_returns_user_gates():
    feed = make_feed()
    assert feed._market_conditions is None
    g = feed.effective_gates()
    assert g["min_mcap_usd"] == 20_000.0 and g["min_swaps"] == 900


# ── pulse market gates use the same effective gates (2026-12-08) ────────────

def _pair(**over):
    now = time.time()
    pair = {
        "dexId": "pumpswap",
        "marketCap": 200_000.0,
        "liquidity": {"usd": 20_000.0},
        "volume": {"h1": 50_000.0, "m5": 25_000.0},
        "txns": {"h1": {"buys": 900, "sells": 600},
                 "m5": {"buys": 500, "sells": 400}},
        "priceChange": {"h1": 10.0, "m5": 2.0},
        "pairCreatedAt": int((now - 600) * 1000),
        "baseToken": {"address": "Mint" + "x" * 32,
                      "name": "Test", "symbol": "TST"},
        "quoteToken": {"address": autofeed._WSOL_MINT, "symbol": "SOL"},
    }
    pair.update(over)
    return pair


def test_pulse_cheap_gate_uses_effective_gates():
    feed = make_feed()
    feed._market_conditions = {
        "sol_usd": 240.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 3.0,
        "fetched_at": time.time(),
    }
    entry = {"created_at": time.time() - 600}
    # hot venue: 25k × 1.5 = 37.5k volume floor
    assert feed._pulse_cheap_ok(_pair(volume={"h1": 40_000.0, "m5": 25_000.0}),
                                entry, time.time()) is True
    assert feed._pulse_cheap_ok(_pair(volume={"h1": 35_000.0, "m5": 25_000.0}),
                                entry, time.time()) is False


def test_pulse_cheap_gate_disabled_matches_user_gates():
    feed = make_feed(auto_tune_enabled=False)
    entry = {"created_at": time.time() - 600}
    assert feed._pulse_cheap_ok(_pair(volume={"h1": 30_000.0, "m5": 25_000.0}),
                                entry, time.time()) is True
    assert feed._pulse_cheap_ok(_pair(volume={"h1": 20_000.0, "m5": 25_000.0}),
                                entry, time.time()) is False


def _row(**over):
    base = {
        "address": "Mint" + "x" * 32,
        "market_cap": 200_000.0, "liquidity": 6_000.0, "holder_count": 60,
        "smart_degen_count": 150, "swaps": 1_000, "volume": 30_000.0,
        "exchange": "pump_amm", "top_10_holder_rate": 0.3, "rug_ratio": 0.1,
        "bundler_rate": 0.1, "insider_rate": 0.1, "rat_trader_amount_rate": 0.1,
        "entrapment_ratio": 0.1, "bot_degen_rate": 0.2,
        "is_wash_trading": False, "is_honeypot": False,
        "renounced_mint": True, "renounced_freeze_account": True,
        "price_change_percent1h": 10.0,   # chase gate (2026-12-06)
        "price_change_percent5m": 2.0,    # blow-off gate (2026-12-06)
        "creation_timestamp": int(time.time()) - 600,
        "open_timestamp": int(time.time()) - 600,
    }
    base.update(over)
    return base


def test_to_candidate_applies_tuned_mcap_floor():
    feed = make_feed()
    # 2026-11-28: unanchored by default — the user floor ($20k here) decides,
    # and the graduation frontier only binds when a discount is configured.
    feed._market_conditions = {"sol_usd": 300.0, "fetched_at": time.time()}
    cand = feed._to_candidate(_row(market_cap=40_000.0))
    assert isinstance(cand, Candidate)
    feed.config.auto_tune_mcap_grad_discount = 1.0
    assert feed._to_candidate(_row(market_cap=40_000.0)) is None   # $123k frontier
    cand = feed._to_candidate(_row(market_cap=130_000.0))
    assert isinstance(cand, Candidate)
    # Same feed, auto-tune off → $40k passes again (escape hatch)
    feed.config.auto_tune_enabled = False
    assert feed._to_candidate(_row(market_cap=40_000.0)) is not None


def test_to_candidate_applies_tuned_motion_gates():
    feed = make_feed()
    # SOL=$103, hot venue ratio 3.0 → motion scale clamped to 1.5 → vol gate 37.5k
    feed._market_conditions = {
        "sol_usd": 103.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 3.0,
        "fetched_at": time.time(),
    }
    assert feed._to_candidate(_row(volume=30_000.0, swaps=1_000)) is None
    assert feed._to_candidate(_row(volume=40_000.0, swaps=1_400, liquidity=8_000.0)) is not None


def test_to_candidate_quality_gates_untouched_by_tune():
    feed = make_feed()
    feed._market_conditions = {
        "sol_usd": 240.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 3.0,
        "fetched_at": time.time(),
    }
    # a rug-y token is rejected no matter how hot the venue is
    assert feed._to_candidate(_row(rug_ratio=0.6)) is None
    assert feed._to_candidate(_row(bundler_rate=0.9)) is None
    assert feed._to_candidate(_row(renounced_mint=False)) is None
    assert feed._to_candidate(_row(is_wash_trading=True)) is None


# ── DeFiLlama breakdown parser quirks ───────────────────────────────────────

def test_llama_parser_ignores_settled_echo():
    # REAL-WORLD regression (2026-09-05): the newest row was a byte-identical
    # echo of the previous SETTLED day ($310.67M on both 09-04 and 09-05,
    # frozen across 3 polls / 29+ min). The echo must NOT be projected (that
    # would fake a 4x hot day) and the pair counts once in the baseline.
    days = [1788307200 + i * 86400 for i in range(10)]       # 08-27 … 09-05
    vols = [1460.5e6, 576.3e6, 584.8e6, 732.1e6, 939.2e6,
            827.4e6, 1021.1e6, 838.7e6, 310.7e6, 310.7e6]   # echo pair
    now = days[-1] + 13 * 3600 + 21 * 60                    # 13:21 UTC 09-05
    out = AutoFeed._parse_llama_breakdown(list(zip(days, vols)), now)
    assert out is not None
    assert out["venue_vol_usd"] == 310.7e6                   # NOT projected
    # baseline = median of the prior 7 settled days (08-28…09-03) = 827.4M;
    # the latest (echo) day is excluded from its own baseline
    assert abs(out["venue_ratio"] - 310.7e6 / 827.4e6) < 0.005


def test_llama_parser_projects_fresh_partial_day():
    # A genuinely FRESH partial day (value ≠ predecessor) IS filling intraday
    # → projected to a full-day estimate.
    days = [1788307200 + i * 86400 for i in range(10)]
    vols = [1460.5e6, 576.3e6, 584.8e6, 732.1e6, 939.2e6,
            827.4e6, 1021.1e6, 838.7e6, 700.0e6, 180.0e6]   # fresh partial
    now = days[-1] + 10 * 3600                              # 10:00 UTC 09-05
    out = AutoFeed._parse_llama_breakdown(list(zip(days, vols)), now)
    assert out is not None
    exp = 180.0e6 * (24 * 3600) / (10 * 3600)               # 180M → 432M
    assert abs(out["venue_vol_usd"] - exp) < 1e6
    assert abs(out["venue_ratio"] - exp / 827.4e6) < 0.01


def test_llama_parser_full_settled_day_no_projection():
    # Latest row 25h old → past projection window (<24h), before settle (≥26h):
    # used as-is and excluded from its own baseline.
    days = [1788307200 + i * 86400 for i in range(9)]       # 08-27 … 09-04
    vols = [1460.5e6, 576.3e6, 584.8e6, 732.1e6, 939.2e6,
            827.4e6, 1021.1e6, 838.7e6, 700.0e6]
    now = days[-1] + 25 * 3600
    out = AutoFeed._parse_llama_breakdown(list(zip(days, vols)), now)
    assert out["venue_vol_usd"] == 700.0e6                  # no projection
    assert abs(out["venue_ratio"] - 700.0e6 / 827.4e6) < 0.005


def test_llama_parser_latest_day_excluded_from_own_baseline():
    # A settled-but-recent latest day must not drag the median toward itself:
    # prior two days 100M / 900M -> median 500M, latest 700M -> ratio 1.4.
    base = 1788307200
    days = [base, base + 86400, base + 2 * 86400]
    vols = [100.0e6, 900.0e6, 700.0e6]
    now = days[-1] + 30 * 3600         # latest is 30 h old = settled
    out = AutoFeed._parse_llama_breakdown(list(zip(days, vols)), now)
    assert abs(out["venue_ratio"] - 1.4) < 1e-6


def test_llama_parser_baseline_uses_prior_7_days_only():
    # 20 ancient days at 1000M + 6 recent days at 100M + latest 200M:
    # a 7-day baseline median is 100M (ratio 2.0); an all-history median
    # would be 1000M (ratio 0.2) and keep the tune blind to the new regime.
    base = 1788307200
    rows = []
    # distinct values: the parser dedupes byte-identical consecutive rows
    # (copy-forward echoes), so give each day a unique volume.
    for i in range(20):
        rows.append((base + i * 86400, (1000.0 + i) * 1e6))
    for j, i in enumerate(range(20, 26)):
        rows.append((base + i * 86400, (100.0 + j) * 1e6))
    latest_ts = base + 26 * 86400
    rows.append((latest_ts, 210.0e6))
    now = latest_ts + 25 * 3600        # 25 h old -> no intraday projection
    out = AutoFeed._parse_llama_breakdown(rows, now)
    assert out["venue_vol_usd"] == 210.0e6
    # prior 7 = one ancient day (1019M) + six recent days (100..105M)
    # -> median 103M -> ratio 2.04 (all-history median would be ~500M)
    assert abs(out["venue_ratio"] - 210.0 / 103.0) < 1e-6


def test_llama_parser_midnight_clamp():
    # 30 min into the UTC day → elapsed clamped to ≥6h (avoid overprojection).
    days = [1788307200 + i * 86400 for i in range(10)]
    vols = [1460.5e6, 576.3e6, 584.8e6, 732.1e6, 939.2e6,
            827.4e6, 1021.1e6, 838.7e6, 310.7e6, 50.0e6]    # fresh partial
    now = days[-1] + 30 * 60
    out = AutoFeed._parse_llama_breakdown(list(zip(days, vols)), now)
    # 50M raw / (0.5h/24h) would be 2400M; clamped to 50M×4=200M
    assert out["venue_vol_usd"] == 50.0e6 * 4.0
    assert abs(out["venue_ratio"] - 200.0e6 / 827.4e6) < 0.01


def test_llama_parser_empty_and_garbage():
    assert AutoFeed._parse_llama_breakdown([], time.time()) is None
    assert AutoFeed._parse_llama_breakdown([(1, 0.0), (2, 0.0)], time.time()) is None
    # only a fresh in-progress row → no settled baseline exists → None
    now = time.time()
    assert AutoFeed._parse_llama_breakdown([(now - 3 * 3600, 100.0)], now) is None
    # single settled row → ratio is exactly 1.0 (neutral, safe default)
    ts = now - 30 * 3600
    out = AutoFeed._parse_llama_breakdown([(ts, 100.0)], now)
    assert out is not None and out["venue_ratio"] == 1.0


# ── tune_now / refresh / snapshot ───────────────────────────────────────────

def test_refresh_market_conditions_disabled_is_noop(monkeypatch):
    feed = make_feed(auto_tune_enabled=False)
    async def boom():
        raise AssertionError("must not fetch when disabled")
    monkeypatch.setattr(feed, "_fetch_market_conditions", boom)
    assert asyncio.run(feed.refresh_market_conditions()) is False


def test_refresh_populates_state_and_history(monkeypatch):
    feed = make_feed()
    cond = {"sol_usd": 150.0, "sol_chg_24h_pct": 2.0, "venue_ratio": 1.2,
            "fetched_at": time.time()}
    async def fake_fetch():
        return dict(cond)
    monkeypatch.setattr(feed, "_fetch_market_conditions", fake_fetch)
    assert asyncio.run(feed.refresh_market_conditions()) is True
    assert feed._market_conditions["sol_usd"] == 150.0
    assert feed._last_tune_at > 0
    assert len(feed._tune_history) == 1
    snap = feed.snapshot()
    assert snap["auto_tune_enabled"] is True
    assert snap["market_conditions"]["sol_usd"] == 150.0
    assert snap["effective_gates"]["min_mcap_usd"] == 20_000.0
    assert len(snap["tune_history"]) == 1
    # tune_now returns the refresh payload
    out = asyncio.run(feed.tune_now())
    assert out["refreshed"] is True
    assert out["effective_gates"]["min_mcap_usd"] == 20_000.0
    assert len(feed._tune_history) == 2


def test_refresh_failure_keeps_previous_conditions(monkeypatch):
    feed = make_feed()
    feed._market_conditions = {"sol_usd": 100.0, "fetched_at": time.time()}
    async def none_fetch():
        return None
    monkeypatch.setattr(feed, "_fetch_market_conditions", none_fetch)
    assert asyncio.run(feed.refresh_market_conditions()) is False
    assert feed._market_conditions["sol_usd"] == 100.0


def test_snapshot_disabled_shape():
    feed = make_feed(auto_tune_enabled=False)
    snap = feed.snapshot()
    assert snap["auto_tune_enabled"] is False
    assert snap["effective_gates"] == {
        "min_mcap_usd": 20_000.0, "min_volume_usd": 25_000.0,
        "min_swaps": 900, "min_liquidity_usd": 5_000.0,
    }
    assert snap["market_conditions"] is None


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
