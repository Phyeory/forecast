"""
Tape-integrity rules + live-tripwire contract tests (2026-11-27).

The iter103 rules were extracted from `analysis/iter103_tape_integrity.py`
into `backend/tape_integrity.py` so the live autofeed tripwire can score a
recording's own candles.  These tests pin the rug fingerprint and the
kill-reason gate (a clean tape must never be killed).

Run:  cd backend && python -m pytest test_tape_integrity_live.py -q
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import tape_integrity as ti


def _candle(t, price, *, high=None, low=None, vol=0.05, pool=30.0):
    return {"time": t, "open": price, "high": high or price,
            "low": low or price, "close": price, "volume": vol,
            "buy_volume": 0.0, "sell_volume": 0.0, "pool_sol": pool}


def _clean_tape(n=240):
    out = []
    p = 1.0
    for i in range(n):
        # deterministic zig-zag with varied sizes (no identical steps)
        p *= 1.0 + (0.004 if i % 3 else -0.0035) * (1 + (i % 5) * 0.07)
        out.append(_candle(1000 + i, p, high=p * 1.002, low=p * 0.998,
                           vol=0.05 + (i % 7) * 0.011))
    return out


def _rug_tape(n=150):
    out = [_candle(1000 + i, 1.0, vol=0.05 + (i % 7) * 0.011) for i in range(n)]
    # dev dumps + pulls the pool: price collapses 82%, pool falls 73%
    out.append(_candle(1000 + n, 0.18, high=1.0, low=0.18, vol=20.0, pool=8.0))
    out += [_candle(1000 + n + 1 + i, 0.18, vol=0.05 + (i % 5) * 0.013,
                    pool=8.0) for i in range(60)]
    return out


def test_clean_tape_is_not_flagged():
    f = ti.features_from_dicts(_clean_tape())
    assert ti.classify(f) == []
    assert f["n"] == 240
    assert f["real_vol_sol"] > 2.0


def test_rug_fingerprint_kills():
    f = ti.features_from_dicts(_rug_tape())
    reasons = ti.classify(f)
    assert "rug_pull" in reasons, (reasons, f.get("dd60"), f.get("dd60_pool_drop"))
    assert f["dd60"] < 0.35
    assert "rug_pull" in ti.LIVE_KILL_REASONS


def test_thin_tape_is_stillborn_not_a_kill():
    f = ti.features_from_dicts(_clean_tape(n=40))
    assert ti.classify(f) == ["stillborn_lt100"]
    assert "stillborn_lt100" not in ti.LIVE_KILL_REASONS


def test_quiet_market_is_not_a_live_kill():
    # no_tradable_market is a corpus judgement; a live token can simply be
    # quiet (the engine has its own no-motion stop).  Volumes vary so the
    # fixed-size-bot / fixture rules do not fire.
    out = [_candle(1000 + i, 1.0, vol=0.0001 + (i % 7) * 0.00001)
           for i in range(150)]
    reasons = ti.classify(ti.features_from_dicts(out))
    assert "no_tradable_market" in reasons
    assert not any(r in ti.LIVE_KILL_REASONS for r in reasons)


def test_activity_padding_kill():
    # 150 identical sub-fee prints (< 10 000 lamports) = a volume bot.
    out = [_candle(1000 + i, 1.0, vol=0.000001) for i in range(150)]
    reasons = ti.classify(ti.features_from_dicts(out))
    assert "activity_padding" in reasons
    assert "activity_padding" in ti.LIVE_KILL_REASONS


# ── relative mcap rug floor (2026-11-28) ────────────────────────────────────

def test_effective_mcap_floor_scales_with_reference():
    from live_trader import effective_mcap_floor
    # $50k token rugging to $8k: absolute $3k floor never fires, relative does
    assert effective_mcap_floor(50_000.0, 8_000.0, 3_000.0, 0.15) == 7_500.0
    # organic -60% drawdown survives a 15% floor
    assert effective_mcap_floor(50_000.0, 20_000.0, 3_000.0, 0.15) == 7_500.0
    # absolute floor wins when the token is small
    assert effective_mcap_floor(10_000.0, 2_500.0, 3_000.0, 0.15) == 3_000.0
    # disabled frac keeps the legacy behaviour
    assert effective_mcap_floor(50_000.0, 8_000.0, 3_000.0, 0.0) == 3_000.0
    # no reference yet (first tick) -> absolute only
    assert effective_mcap_floor(0.0, 2_000.0, 3_000.0, 0.15) == 3_000.0


def test_trade_mcap_usd_converts_pumpportal_sol_basis():
    from live_trader import trade_mcap_usd
    # PumpSwap / DexScreener prints already carry USD — used as-is
    assert trade_mcap_usd({"market_cap_usd": 45_000.0,
                           "market_cap_sol": 999.0}, 61.0) == 45_000.0
    # PumpPortal / bonding-curve prints carry SOL only — converted at spot
    assert trade_mcap_usd({"market_cap_sol": 1_000.0}, 61.0) == 61_000.0
    # no spot price available -> no USD basis (never a guessed rate)
    assert trade_mcap_usd({"market_cap_sol": 1_000.0}, 0.0) == 0.0
    # no mcap at all
    assert trade_mcap_usd({}, 61.0) == 0.0


# ── Live tripwire contract (2026-12-06 final-pass fix) ────────────────────

def _wire_tripwire(monkeypatch, candles, cancelled: bool):
    import asyncio
    import main
    import feed_store

    calls = {"events": [], "mints": [], "creators": [], "stops": []}
    monkeypatch.setattr(main.data_store, "get_recording_candles",
                        lambda rid: candles)
    monkeypatch.setattr(feed_store, "record_event",
                        lambda *a, **k: calls["events"].append((a, k)))
    monkeypatch.setattr(
        feed_store, "blacklist_add",
        lambda kind, key, **k: calls[
            "mints" if kind == "mint" else "creators"].append(key))
    monkeypatch.setattr(main, "TRIPWIRE_INTERVAL_S", 0.01)

    class _Session:
        real_mint = "MintRugxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        token_symbol = "RUG"
        creator = "CreatorWallet"

        def __init__(self):
            self.cancelled = asyncio.Event()
            if cancelled:
                self.cancelled.set()

        def stop(self, reason):
            calls["stops"].append(reason)

    session = _Session()
    asyncio.run(main._tape_tripwire(session, 1))
    return session, calls


def test_tripwire_blacklists_rug_on_post_session_final_pass(monkeypatch):
    """A collapse inside the FINAL minute must still be blacklisted.

    All 14 fed rug tapes had the collapse at the tape end; when the mcap
    floor / pool-drain guard won the race, the old loop exited on
    cancellation without ever scoring the finished tape (only 3 of 14 rugs
    were blacklisted, so the feed could serve them again).
    """
    session, calls = _wire_tripwire(monkeypatch, _rug_tape(), cancelled=True)
    assert calls["mints"] == [session.real_mint]
    assert calls["creators"] == ["CreatorWallet"]
    assert calls["stops"] == []          # already stopped — no second stop
    _args, kwargs = calls["events"][0]
    assert kwargs["vector"]["final_pass"] is True


def test_tripwire_stops_a_live_rug_session(monkeypatch):
    session, calls = _wire_tripwire(monkeypatch, _rug_tape(), cancelled=False)
    assert calls["mints"] == [session.real_mint]
    assert calls["stops"] and calls["stops"][0].startswith("tape_integrity:")
    _args, kwargs = calls["events"][0]
    assert kwargs["vector"]["final_pass"] is False


def test_tripwire_leaves_a_clean_finished_tape_alone(monkeypatch):
    session, calls = _wire_tripwire(monkeypatch, _clean_tape(), cancelled=True)
    assert calls["mints"] == [] and calls["events"] == []
    assert calls["stops"] == []
