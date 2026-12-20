"""Pre-feed on-chain market-quality rules (2026-12-06)."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from market_quality import QualityConfig, evaluate_trades


def _trades(n=60, amount=0.05, wallets=40, side="buy", t0=None, step=1):
    # Default tape ends "now" so the recency rule sees a live tape; pass an
    # explicit t0 for synthetic gap shapes.
    t0 = (time.time() - n * step) if t0 is None else t0
    return [{"time": t0 + i * step, "price": 1.0 + i * 0.001,
             "sol": amount, "side": side if i % 3 else "sell",
             "trader": f"W{i % wallets}"} for i in range(n)]


def test_real_two_sided_flow_passes():
    v = evaluate_trades(_trades())
    assert v.verdict == "pass"
    assert v.metrics["unique_traders"] == 40
    assert v.metrics["dust_share"] == 0.0


def test_dust_farm_is_rejected_even_with_many_wallets():
    # This is the measured SOL2.0 fingerprint: hundreds of unique addresses,
    # but 85% sub-dust prints and a 0.0003 SOL median trade.
    v = evaluate_trades(_trades(n=260, amount=0.0003, wallets=258))
    assert v.verdict == "reject"
    assert any(r.startswith("dust_farm_") for r in v.reasons)


def test_normal_small_retail_tickets_are_not_a_dust_farm():
    """2026-12-19 coverage: 0.002-0.004 SOL median tickets with 100+ unique
    wallets and continuous motion are normal small retail flow, not the
    sub-dust wash fingerprint; only micro-dust (<0.001 SOL) is rejected."""
    v = evaluate_trades(_trades(n=140, amount=0.0025, wallets=130, step=10))
    assert v.verdict == "pass", v.reasons
    assert v.metrics["median_trade_sol"] >= 0.001


def test_single_actor_tape_is_rejected():
    v = evaluate_trades(_trades(n=60, wallets=4))
    assert v.verdict == "reject"
    assert any(r.startswith("single_actor_tape_") for r in v.reasons)


def test_one_wallet_controlling_volume_is_rejected():
    rows = _trades(n=59, amount=0.01, wallets=59)
    rows.append({"time": rows[-1]["time"] + 1, "price": 1.0, "sol": 50.0,
                 "side": "buy", "trader": "WHALE"})
    v = evaluate_trades(rows)
    assert v.verdict == "reject"
    assert any(r.startswith("wallet_volume_control_") for r in v.reasons)


def test_too_little_flow_is_rejected():
    v = evaluate_trades(_trades(n=7))
    assert v.verdict == "reject"
    assert v.reasons == ["thin_tape_7"]


# ── Continuity of motion (2026-12-13) ────────────────────────────────────────

def test_slow_but_continuous_tape_passes():
    """The user's motion definition: a print every ~30 s with ordinary
    pauses — continuous, not hyperactive — must pass."""
    now = time.time()
    rows = _trades(n=40, wallets=30, t0=now - 40 * 30, step=30)
    v = evaluate_trades(rows)
    assert v.verdict == "pass", v.reasons
    assert v.metrics["motion_bucket_coverage"] == 1.0


def test_burst_then_silence_is_rejected():
    """A burst long ago then ages of waiting for another motion: cumulative
    prints are plenty, continuity is not there."""
    now = time.time()
    burst = _trades(n=30, wallets=25, t0=now - 1800, step=5)
    tail = _trades(n=3, wallets=3, t0=now - 60, step=30)
    rows = burst + tail
    v = evaluate_trades(rows)
    assert v.verdict == "reject"
    assert any(r.startswith("no_motion_") for r in v.reasons), v.reasons


def test_stale_last_print_is_rejected():
    """Motion existed through the window but stopped: recency rule."""
    now = time.time()
    rows = _trades(n=40, wallets=30, t0=now - 1800, step=30)  # ends ~10m ago
    v = evaluate_trades(rows)
    assert v.verdict == "reject"
    assert any(r.startswith("no_motion_stale_") for r in v.reasons), v.reasons


def test_truncated_burst_sample_skips_coverage_rules():
    """A hot pool's capped sample spans seconds: no span to judge, so the
    coverage rule is skipped (recency still applies)."""
    now = time.time()
    rows = _trades(n=60, wallets=40, t0=now - 120, step=2)
    v = evaluate_trades(rows)
    assert v.metrics["motion_judged"] is False
    assert v.verdict == "pass", v.reasons


def test_empty_probe_is_unavailable_not_a_rug_verdict():
    v = evaluate_trades([])
    assert v.verdict == "unavailable"
    assert v.reasons == ["no_trade_data"]


def test_seller_dominated_tape_is_rejected():
    """Order-flow composition (not price direction): a tape whose traded
    volume is mostly sells is the losing cohort for the long-only engine."""
    rows = _trades(n=60, amount=0.05, wallets=40)
    for i, t in enumerate(rows):
        t["side"] = "buy" if i % 3 == 0 else "sell"   # buy share = 1/3
    v = evaluate_trades(rows)
    assert v.verdict == "reject"
    assert any(r.startswith("seller_dominated_tape_") for r in v.reasons)
    assert v.metrics["buy_volume_share"] < 0.45


def test_thresholds_are_configurable():
    cfg = QualityConfig(max_dust_share=0.90, min_median_trade_sol=0.0001)
    v = evaluate_trades(_trades(n=60, amount=0.0003), cfg=cfg)
    assert v.verdict == "pass"
