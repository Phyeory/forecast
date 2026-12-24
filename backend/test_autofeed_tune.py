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
import importlib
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
    import market_regime
    cf = AutofeedConfig()
    cf.min_volume_usd = 25_000.0
    cf.min_swaps = 900
    # reference commit-day SOL ($57.5) + neutral venue/momentum -> anchors unchanged
    cond = {"sol_usd": market_regime.REFERENCE_SOL_USD,
            "sol_chg_24h_pct": 0.0, "venue_ratio": 1.0}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert abs(g["min_volume_usd"] - 25_000.0) < 1e-6
    assert g["min_swaps"] == 900
    assert abs(g["min_mcap_usd"] - cf.min_mcap_usd) < 1e-6


def test_mcap_floor_scales_with_sol_price_and_grad_anchor_optin():
    """USD floors translate with SOL price; discount >0 still re-anchors to
    the SOL-graduation frontier."""
    import market_regime
    cf = AutofeedConfig()
    cond = {"sol_usd": market_regime.REFERENCE_SOL_USD,
            "sol_chg_24h_pct": 0.0, "venue_ratio": 1.0}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert abs(g["min_mcap_usd"] - cf.min_mcap_usd) < 1e-6
    cond["sol_usd"] = 240.0
    g2 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g2["min_mcap_usd"] > cf.min_mcap_usd          # SOL translation
    cf.auto_tune_mcap_grad_discount = 1.0
    g3 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g3["min_mcap_usd"] >= 410.7 * 240.0 * 1.0 - 1e-6
    cf.min_mcap_usd = 120_000.0
    g4 = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g4["min_mcap_usd"] > cf.min_mcap_usd


def test_compute_cold_venue_lowers_all_activity_levers_within_guards():
    cf = AutofeedConfig()
    cf.min_volume_usd = 50_000.0
    cf.min_swaps = 1_000
    cf.min_liquidity_usd = 20_000.0
    cond = {"sol_usd": 70.0, "sol_chg_24h_pct": -20.0, "venue_ratio": 0.3}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    # cold venue: every activity/liquidity lever eases but stays guarded
    assert g["min_volume_usd"] < 50_000.0
    assert g["min_swaps"] < 1_000
    assert g["min_liquidity_usd"] < 20_000.0
    assert g["min_volume_usd"] >= autofeed.AUTO_TUNE_VOL_MIN_USD
    assert g["min_swaps"] >= autofeed.AUTO_TUNE_SWAPS_MIN


def test_compute_hot_and_cold_scale_swings_both_ways():
    cf = AutofeedConfig()
    cf.min_volume_usd = 25_000.0
    cf.min_swaps = 300
    hot = {"sol_usd": 168.0, "sol_chg_24h_pct": 20.0, "venue_ratio": 1.6}
    cold = {"sol_usd": 168.0, "sol_chg_24h_pct": -20.0, "venue_ratio": 0.6}
    neutral = {"sol_usd": 168.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 1.0}
    gh = AutoFeed._compute_tuned_gates(hot, cf, now=time.time())
    gc = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    gn = AutoFeed._compute_tuned_gates(neutral, cf, now=time.time())
    assert gh["min_volume_usd"] > gn["min_volume_usd"] > gc["min_volume_usd"]
    assert gh["min_swaps"] > gn["min_swaps"] > gc["min_swaps"]
    assert AutoFeed._motion_scale(hot) == 1.5
    assert AutoFeed._motion_scale(cold) == 0.5


def test_compute_absolute_guards_prevent_dust_floors():
    cf = AutofeedConfig()
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 60
    cold = {"venue_ratio": 0.5}
    g = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    # scaled floors fall below the absolute guards -> 5k/50 bind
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
    cond = {
        "sol_usd": 70.0, "sol_chg_24h_pct": 40.0,
        "solana_vol_ratio": 10.0, "pumpfun_vol_ratio": 10.0,
        "pumpswap_vol_ratio": 10.0, "launch_rate_ratio": 10.0,
    }
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert AutoFeed._motion_scale(cond) == 2.5      # hard heat cap
    assert g["min_volume_usd"] > 10_000.0
    assert g["min_swaps"] > 100
    assert g["min_liquidity_usd"] > 3_000.0


def test_tiny_user_gates_are_not_collapsed_by_cold_venue():
    cf = AutofeedConfig()
    cf.min_volume_usd = 100.0
    cf.min_swaps = 3
    cf.min_liquidity_usd = 10.0
    cond = {"sol_usd": 168.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 0.1}
    g = AutoFeed._compute_tuned_gates(cond, cf, now=time.time())
    assert g["min_volume_usd"] >= 100.0
    assert g["min_swaps"] >= 3
    assert g["min_liquidity_usd"] >= 10.0


def test_compute_partial_conditions():
    cf = AutofeedConfig()
    # venue_ratio present, sol_usd missing → heat only; SOL scale neutral
    g = AutoFeed._compute_tuned_gates({"venue_ratio": 2.0}, cf, now=time.time())
    assert g["min_volume_usd"] > cf.min_volume_usd
    assert g["min_swaps"] > cf.min_swaps
    assert g["min_mcap_usd"] > cf.min_mcap_usd
    # sol_usd present scales the USD levers even without a volume ratio
    g2 = AutoFeed._compute_tuned_gates({"sol_usd": 200.0}, cf, now=time.time())
    assert g2["min_mcap_usd"] > cf.min_mcap_usd
    assert g2["min_volume_usd"] > cf.min_volume_usd
    # completely empty dict → user gates (with the 5m floors resolved)
    g3 = AutoFeed._compute_tuned_gates({}, cf, now=time.time())
    assert g3["min_mcap_usd"] == cf.min_mcap_usd
    assert g3["min_volume_usd"] == cf.min_volume_usd
    assert g3["min_swaps"] == cf.min_swaps
    assert g3["min_liquidity_usd"] == cf.min_liquidity_usd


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
    assert g["min_mcap_usd"] > 20_000.0             # SOL + heat scaling
    assert g["min_swaps"] > 900
    assert g["min_volume_usd"] > 25_000.0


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
    thr = feed.effective_gates()["min_volume_usd"]
    assert thr > 25_000.0
    assert feed._pulse_cheap_ok(_pair(volume={"h1": thr * 1.1, "m5": 25_000.0}),
                                entry, time.time()) is True
    assert feed._pulse_cheap_ok(_pair(volume={"h1": thr * 0.9, "m5": 25_000.0}),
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
    feed._market_conditions = {"sol_usd": 300.0, "fetched_at": time.time()}
    eff = feed.effective_gates()
    thr = eff["min_mcap_usd"]
    assert thr > 20_000.0                      # SOL price scales the floor
    row_ok = dict(volume=eff["min_volume_usd"] * 1.2,
                  swaps=int(eff["min_swaps"] * 1.2),
                  liquidity=eff["min_liquidity_usd"] * 1.2,
                  holder_count=eff["min_holders"] + 10)
    assert feed._to_candidate(_row(market_cap=thr * 0.9, **row_ok)) is None
    assert feed._to_candidate(_row(market_cap=thr * 1.1, **row_ok)) is not None
    feed.config.auto_tune_mcap_grad_discount = 1.0
    eff2 = feed.effective_gates()
    grad = 410.7 * 300.0
    floor2 = max(eff2["min_mcap_usd"], grad)
    assert feed._to_candidate(_row(market_cap=floor2 * 0.9, **row_ok)) is None
    assert feed._to_candidate(_row(market_cap=floor2 * 1.1, **row_ok)) is not None
    # Same feed, auto-tune off → user floor passes again (escape hatch)
    feed.config.auto_tune_enabled = False
    assert feed._to_candidate(_row(market_cap=25_000.0, **row_ok)) is not None


def test_to_candidate_applies_tuned_motion_gates():
    feed = make_feed()
    feed._market_conditions = {
        "sol_usd": 103.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 3.0,
        "fetched_at": time.time(),
    }
    eff = feed.effective_gates()
    assert feed._to_candidate(
        _row(volume=eff["min_volume_usd"] * 0.9,
             swaps=int(eff["min_swaps"] * 0.9))) is None
    assert feed._to_candidate(
        _row(volume=eff["min_volume_usd"] * 1.1,
             swaps=int(eff["min_swaps"] * 1.1),
             liquidity=eff["min_liquidity_usd"] * 1.1,
             holder_count=eff["min_holders"] + 10)) is not None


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
    assert snap["effective_gates"]["min_mcap_usd"] > 20_000.0
    assert snap["effective_gates"] == feed.effective_gates()
    assert "regime" in snap and "effective_screen" in snap
    assert len(snap["tune_history"]) == 1
    # tune_now returns the refresh payload
    out = asyncio.run(feed.tune_now())
    assert out["refreshed"] is True
    assert out["effective_gates"]["min_mcap_usd"] > 20_000.0
    assert "effective_tape" in out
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
    g = snap["effective_gates"]
    assert g["min_mcap_usd"] == 20_000.0
    assert g["min_volume_usd"] == 25_000.0
    assert g["min_swaps"] == 900
    assert g["min_liquidity_usd"] == 5_000.0
    assert g["min_holders"] == 50
    assert g["min_live_volume_5m_usd"] == 25_000.0 / 12.0
    assert snap["market_conditions"] is None


# ── Market-regime adaptive system (reference-anchored, multi-factor) ────────

def _rich_cond(**over):
    c = {
        "sol_usd": 70.0,
        "sol_chg_24h_pct": 0.0,
        "solana_dex_vol_24h_usd": 1200e6,
        "solana_dex_vol_baseline_usd": 1200e6,
        "pumpfun_vol_24h_usd": 85e6,
        "pumpfun_vol_baseline_usd": 85e6,
        "pumpswap_vol_24h_usd": 105e6,
        "pumpswap_vol_baseline_usd": 105e6,
        "tokens_per_second": 0.5,
        "tokens_per_second_baseline": 0.5,
        "fetched_at": time.time(),
    }
    c.update(over)
    return c


def test_reference_anchors_match_reference_profile():
    import market_regime
    prof = market_regime.reference_profile()
    assert prof["cohorts"]["first100_unseen"]["n_recordings"] == 100
    assert prof["cohorts"]["first100_unseen"]["n_fed_candidates"] > 0
    assert prof["cohorts"]["original_og"]["n_recordings"] > 0
    assert prof["cohorts"]["recent_3d"]["n_unique_mints"] > 0
    # Anchor defaults are the restored OG feed-policy operating point; the
    # reference profile is retained for audit (fed-only quantiles are
    # survivor-conditioned and must not become hard caps).
    assert abs(AutofeedConfig().min_mcap_usd - market_regime.DISCOVERY_ANCHORS["min_mcap_usd"]) < 500
    assert abs(AutofeedConfig().min_volume_usd - market_regime.DISCOVERY_ANCHORS["min_volume_usd"]) < 500
    assert abs(AutofeedConfig().min_swaps - market_regime.DISCOVERY_ANCHORS["min_swaps"]) < 5
    # Restored OG (1bb6033, 2026-12-22) screen anchors — not the 12-24 relaxation.
    a = market_regime.SCREEN_ANCHORS
    assert a["max_insider_supply_pct"] == 0.10
    assert a["union_cluster_max_supply"] == 0.35
    assert a["dominant_cluster_supply"] == 0.22
    assert a["fresh_max_supply"] == 0.22
    assert a["launch_bundle_max_supply"] == 0.22
    assert a["funder_cluster_max_supply"] == 0.22
    assert a["max_bundle_holder_share"] == 0.80
    assert a["bundle_holder_min_supply"] == 0.0
    assert a["aged_dominant_cluster_supply"] == 0.25
    assert a["aged_fresh_max_supply"] == 0.25
    assert a["aged_union_cluster_max_supply"] == 0.40
    # Reference conditions are the commit day.
    assert market_regime.REFERENCE_SOL_USD == 57.5
    assert market_regime.REFERENCE_SOLANA_DEX_VOL_USD == 1.0e9
    assert market_regime.REFERENCE_PUMPFUN_VOL_USD == 78e6
    assert market_regime.REFERENCE_PUMPSWAP_VOL_USD == 110e6


def test_all_levers_move_with_volume_launch_rate_and_sol_price():
    cf = AutofeedConfig()
    hot = _rich_cond(
        solana_dex_vol_24h_usd=2800e6, pumpfun_vol_24h_usd=220e6,
        pumpswap_vol_24h_usd=280e6, tokens_per_second=1.6,
        sol_chg_24h_pct=20.0, sol_usd=120.0)
    cold = _rich_cond(
        solana_dex_vol_24h_usd=450e6, pumpfun_vol_24h_usd=30e6,
        pumpswap_vol_24h_usd=45e6, tokens_per_second=0.12,
        sol_chg_24h_pct=-20.0, sol_usd=45.0)
    ref = _rich_cond()
    gh = AutoFeed._compute_tuned_gates(hot, cf, now=time.time())
    gc = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    gr = AutoFeed._compute_tuned_gates(ref, cf, now=time.time())
    assert AutoFeed._motion_scale(hot) > AutoFeed._motion_scale(ref) > AutoFeed._motion_scale(cold)
    for k in ("min_mcap_usd", "min_liquidity_usd", "min_volume_usd",
              "min_swaps", "min_holders", "pulse_min_unique_traders_1h",
              "min_live_volume_5m_usd", "min_live_swaps_5m"):
        assert gh[k] > gr[k] > gc[k], (k, gh[k], gr[k], gc[k])
    # Chase caps tighten in hot/frothy regimes and loosen in cold ones.
    assert gh["max_price_change_1h_pct"] < gr["max_price_change_1h_pct"] < gc["max_price_change_1h_pct"]
    assert gh["max_price_change_5m_pct"] < gr["max_price_change_5m_pct"] < gc["max_price_change_5m_pct"]
    # Launch-rate ratio alone changes the regime scale.
    slow = _rich_cond(tokens_per_second=0.2)
    fast = _rich_cond(tokens_per_second=1.2)
    assert AutoFeed._motion_scale(fast) > AutoFeed._motion_scale(slow)
    # Commit-day reference: at the commit-day conditions the regime scale is ~1
    # so effective thresholds equal the restored OG anchors, while today's
    # warmer conditions (>1) tighten them.
    import market_regime
    commit = _rich_cond(
        sol_usd=57.2, sol_chg_24h_pct=-1.5,
        solana_dex_vol_24h_usd=1.0e9, pumpfun_vol_24h_usd=78e6,
        pumpswap_vol_24h_usd=110e6, tokens_per_second=0.75)
    sc = AutoFeed._compute_tuned_gates(commit, cf, now=time.time())
    assert abs(sc["min_volume_usd"] - cf.min_volume_usd) < 2_000
    assert abs(sc["min_swaps"] - cf.min_swaps) < 30
    warm = _rich_cond(
        sol_usd=60.6, sol_chg_24h_pct=2.7,
        solana_dex_vol_24h_usd=1.634e9, pumpfun_vol_24h_usd=86.8e6,
        pumpswap_vol_24h_usd=105.6e6, tokens_per_second=0.77)
    gw = AutoFeed._compute_tuned_gates(warm, cf, now=time.time())
    assert gw["min_volume_usd"] > sc["min_volume_usd"] > cf.min_volume_usd
    assert gw["min_swaps"] > sc["min_swaps"]


def test_screen_and_tape_thresholds_adapt_to_regime():
    feed = make_feed(organic_screen_enabled=True, tape_quality_enabled=True)
    ref_cond = _rich_cond()
    hot_cond = _rich_cond(
        solana_dex_vol_24h_usd=2800e6, pumpfun_vol_24h_usd=220e6,
        pumpswap_vol_24h_usd=300e6, tokens_per_second=1.6,
        sol_chg_24h_pct=20.0)
    cold_cond = _rich_cond(
        solana_dex_vol_24h_usd=450e6, pumpfun_vol_24h_usd=30e6,
        pumpswap_vol_24h_usd=45e6, tokens_per_second=0.12,
        sol_chg_24h_pct=-20.0)
    def snap(c):
        feed._market_conditions = dict(c, fetched_at=time.time())
        return feed.effective_screen_config(), feed.effective_quality_config()
    sh, qh = snap(hot_cond)
    sr, qr = snap(ref_cond)
    sc, qc = snap(cold_cond)
    # Hot/launch-burst regimes tighten the organic-screen caps.
    assert sh.max_top1_pct < sr.max_top1_pct < sc.max_top1_pct
    assert sh.union_cluster_max_supply < sr.union_cluster_max_supply < sc.union_cluster_max_supply
    assert sh.max_insider_supply_pct < sr.max_insider_supply_pct < sc.max_insider_supply_pct
    assert sh.max_bundle_holder_share < sr.max_bundle_holder_share < sc.max_bundle_holder_share
    # OG membership-only bundle gate (no dust supply floor) stays at 0 in
    # every regime: the relaxed 12-24 supply floor admitted 10/10 bundles.
    assert sh.bundle_holder_min_supply == sr.bundle_holder_min_supply == sc.bundle_holder_min_supply == 0.0
    assert sh.fresh_max_supply < sr.fresh_max_supply < sc.fresh_max_supply
    # Hot regimes demand more continuous/independent tape flow.
    assert qh.min_swaps > qr.min_swaps > qc.min_swaps
    assert qh.min_unique_traders > qr.min_unique_traders > qc.min_unique_traders
    assert qh.motion_min_bucket_coverage > qr.motion_min_bucket_coverage > qc.motion_min_bucket_coverage
    assert qh.motion_max_quiet_bucket_run < qr.motion_max_quiet_bucket_run
    assert qh.motion_max_recency_seconds < qr.motion_max_recency_seconds
    assert qh.max_top_wallet_volume_share < qr.max_top_wallet_volume_share
    # Fingerprint timing/sensitivity, windows and reject memory also adapt.
    assert sh.funding_burst_min <= sc.funding_burst_min
    assert sh.funding_burst_window_s < sc.funding_burst_window_s
    assert sh.launch_window_s < sc.launch_window_s
    assert sh.reject_memory_hours > sc.reject_memory_hours
    assert sh.enabled is True and qh.enabled is True


def test_every_screen_and_tape_decision_threshold_adapts():
    """No admission threshold may stay pinned to one day's operating point.

    Every numeric threshold in ScreenConfig / QualityConfig must move between
    cold and hot regimes; only booleans and operational data-path limits
    (API budgets, timeouts, holder fetch limit) are intentionally static.
    """
    from dataclasses import fields
    from organic_screen import ScreenConfig
    from market_quality import QualityConfig

    feed = make_feed(organic_screen_enabled=True, tape_quality_enabled=True)
    hot_cond = _rich_cond(
        solana_dex_vol_24h_usd=2800e6, pumpfun_vol_24h_usd=220e6,
        pumpswap_vol_24h_usd=300e6, tokens_per_second=1.6,
        sol_chg_24h_pct=20.0, sol_usd=120.0)
    cold_cond = _rich_cond(
        solana_dex_vol_24h_usd=450e6, pumpfun_vol_24h_usd=30e6,
        pumpswap_vol_24h_usd=45e6, tokens_per_second=0.12,
        sol_chg_24h_pct=-20.0, sol_usd=45.0)
    feed._market_conditions = dict(hot_cond, fetched_at=time.time())
    sh, qh = feed.effective_screen_config(), feed.effective_quality_config()
    feed._market_conditions = dict(cold_cond, fetched_at=time.time())
    sc, qc = feed.effective_screen_config(), feed.effective_quality_config()

    screen_operational = {
        "enabled", "enforce_hard", "enforce_score", "exclude_creator_holdings",
        "require_holder_data", "allow_gmgn_fallback", "holder_limit",
        "max_fetches_per_tick", "fetch_timeout_s", "min_seconds_between_calls",
        # OG membership-only bundle gate is anchored at 0.0 (strictest);
        # the retired 12-24 dust supply floor is never re-enabled.
        "bundle_holder_min_supply",
    }
    pinned_screen = [
        f.name for f in fields(ScreenConfig)
        if f.name not in screen_operational
        and getattr(sh, f.name) == getattr(sc, f.name)
    ]
    assert pinned_screen == [], f"screen thresholds not regime-scaled: {pinned_screen}"

    tape_operational = {"enabled", "timeout_seconds"}
    pinned_tape = [
        f.name for f in fields(QualityConfig)
        if f.name not in tape_operational
        and getattr(qh, f.name) == getattr(qc, f.name)
    ]
    assert pinned_tape == [], f"tape thresholds not regime-scaled: {pinned_tape}"


def test_feeds_per_tick_scales_with_activity():
    cf = AutofeedConfig()
    hot = _rich_cond(
        solana_dex_vol_24h_usd=2800e6, pumpfun_vol_24h_usd=220e6,
        pumpswap_vol_24h_usd=300e6, tokens_per_second=1.6,
        sol_chg_24h_pct=20.0, sol_usd=120.0)
    cold = _rich_cond(
        solana_dex_vol_24h_usd=450e6, pumpfun_vol_24h_usd=30e6,
        pumpswap_vol_24h_usd=45e6, tokens_per_second=0.12,
        sol_chg_24h_pct=-20.0, sol_usd=45.0)
    gh = AutoFeed._compute_tuned_gates(hot, cf, now=time.time())
    gc = AutoFeed._compute_tuned_gates(cold, cf, now=time.time())
    assert gh["max_feeds_per_tick"] > cf.max_feeds_per_tick > gc["max_feeds_per_tick"]
    # max_concurrent_feed is a hard WS/resource safety cap, not market-tuned.
    assert gh["max_concurrent_feed"] == gc["max_concurrent_feed"] == cf.max_concurrent_feed


def test_disabled_knobs_stay_disabled_and_auto_tune_off_is_static():
    feed = make_feed(auto_tune_enabled=True)
    feed.config.organic_screen_max_insider_supply_pct = 0.0
    feed.config.organic_screen_max_bundle_holder_share = 0.0
    feed._market_conditions = dict(_rich_cond(
        solana_dex_vol_24h_usd=3000e6, tokens_per_second=2.0),
        fetched_at=time.time())
    s = feed.effective_screen_config()
    assert s.max_insider_supply_pct == 0.0
    assert s.max_bundle_holder_share == 0.0
    # auto_tune off restores user gates exactly regardless of conditions
    feed.config.auto_tune_enabled = False
    g = feed.effective_gates()
    assert g["min_mcap_usd"] == feed.config.min_mcap_usd
    assert g["min_volume_usd"] == feed.config.min_volume_usd


def test_launch_rate_samples_feed_market_conditions():
    feed = make_feed()
    for i in range(5):
        feed.note_launch_rate({
            "ts": time.time(), "tokens_per_second": 1.2,
            "pumpfun_tokens_per_second": 0.9, "total_pools": 20,
            "pumpfun_pools": 15, "span_seconds": 20.0})
    assert feed._current_launch_rate() == 0.9
    assert feed._launch_rate_baseline >= 0.5
    r = importlib.import_module("market_regime").compute_regime({
        "tokens_per_second": 1.2,
        "tokens_per_second_baseline": 0.5,
        "solana_dex_vol_24h_usd": 1200e6,
        "solana_dex_vol_baseline_usd": 1200e6,
    })
    assert r["launch_rate_ratio"] == 2.4
    assert r["heat"] > 1.0


def test_conditions_fetch_has_all_regime_inputs(monkeypatch):
    """_fetch_market_conditions surfaces SOL price, Solana/pump.fun/PumpSwap
    volumes and tokens/sec from the live sources."""
    import aiohttp
    from contextlib import asynccontextmanager

    class _Resp:
        def __init__(self, status, data):
            self.status = status
            self._data = data
        async def json(self, content_type=None):
            return self._data
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    now = time.time()
    days = [int((now // 86400 - i) * 86400) for i in range(12)][::-1]
    bd = []
    for i, ts in enumerate(days):
        v = 100e6 * (1 + 0.1 * i)
        bd.append([ts, {"PumpSwap": v, "pump.fun": v * 0.8,
                        "Raydium AMM": v * 2, "Orca DEX": v}])
    prices = [[(now - (30 - i) * 86400) * 1000, 50.0 + i] for i in range(31)]
    class _Session:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, params=None):
            if "coingecko" in url:
                return _Resp(200, {"prices": prices})
            return _Resp(200, {
                "totalDataChartBreakdown": bd,
                "total7d": 7e9,
            })
    monkeypatch.setattr(aiohttp, "ClientSession", _Session)
    feed = make_feed()
    feed.note_launch_rate({"ts": now, "tokens_per_second": 0.9,
                           "span_seconds": 20.0})
    cond = asyncio.run(feed._fetch_market_conditions())
    assert cond is not None
    for k in ("sol_usd", "solana_dex_vol_24h_usd", "pumpfun_vol_24h_usd",
              "pumpswap_vol_24h_usd", "tokens_per_second",
              "solana_vol_ratio", "pumpfun_vol_ratio",
              "pumpswap_vol_ratio", "heat", "regime"):
        assert cond.get(k) is not None, k
    assert abs(cond["tokens_per_second"] - 0.9) < 1e-9
    assert cond["pumpswap_vol_ratio"] > 0


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
