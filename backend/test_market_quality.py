"""Pre-feed on-chain market-quality rules (2026-12-06)."""

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from market_quality import QualityConfig, evaluate_trades


def _trades(n=60, amount=0.05, wallets=40, side="buy"):
    return [{"time": 1000 + i, "price": 1.0 + i * 0.001,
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


def test_single_actor_tape_is_rejected():
    v = evaluate_trades(_trades(n=60, wallets=4))
    assert v.verdict == "reject"
    assert any(r.startswith("single_actor_tape_") for r in v.reasons)


def test_one_wallet_controlling_volume_is_rejected():
    rows = _trades(n=59, amount=0.01, wallets=59)
    rows.append({"time": 2000, "price": 1.0, "sol": 50.0,
                 "side": "buy", "trader": "WHALE"})
    v = evaluate_trades(rows)
    assert v.verdict == "reject"
    assert any(r.startswith("wallet_volume_control_") for r in v.reasons)


def test_too_little_flow_is_rejected():
    v = evaluate_trades(_trades(n=7))
    assert v.verdict == "reject"
    assert v.reasons == ["thin_tape_7"]


def test_empty_probe_is_unavailable_not_a_rug_verdict():
    v = evaluate_trades([])
    assert v.verdict == "unavailable"
    assert v.reasons == ["no_trade_data"]


def test_thresholds_are_configurable():
    cfg = QualityConfig(max_dust_share=0.90, min_median_trade_sol=0.0001)
    v = evaluate_trades(_trades(n=60, amount=0.0003), cfg=cfg)
    assert v.verdict == "pass"
