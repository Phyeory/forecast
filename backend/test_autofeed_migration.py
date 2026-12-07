"""Migration-firehose qualification tests (2026-12-06)."""

from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

import autofeed
import pumpfun_client
from autofeed import AutoFeed, AutofeedConfig

WSOL = "So11111111111111111111111111111111111111112"
MINT = "Mig" + "x" * 41


def _pair(**over):
    pair = {
        "dexId": "pumpswap",
        "marketCap": 120_000.0,
        "liquidity": {"usd": 22_000.0},
        "volume": {"h1": 40_000.0},
        "txns": {"h1": {"buys": 250, "sells": 170}},
        "priceChange": {"h1": 12.0, "m5": 2.0},
        "quoteToken": {"address": WSOL, "symbol": "SOL"},
    }
    pair.update(over)
    return pair


def _feed(**over):
    cfg = AutofeedConfig()
    cfg.organic_screen_enabled = False
    cfg.min_mcap_usd = 75_000.0
    cfg.min_liquidity_usd = 15_000.0
    cfg.min_holders = 750
    cfg.min_swaps = 300
    cfg.tape_quality_enabled = False
    for k, v in over.items():
        setattr(cfg, k, v)
    return AutoFeed(cfg)


def _info(**over):
    info = {
        "mint": MINT, "name": "Migration", "symbol": "MIG",
        "holder_count": 1_100,
        "migrated_timestamp": time.time() - 300,
        "creation_timestamp": time.time() - 1800,
        "price": {"swaps_1h": 420, "price": 2.0, "price_1h": 1.8,
                  "price_5m": 1.98, "volume_1h": 100.0},
        "stat": {"top_bundler_trader_percentage": "0.02",
                 "top_entrapment_trader_percentage": "0.01",
                 "top_bot_degen_percentage": "0.05"},
        "dev": {"top_10_holder_rate": "0.18",
                "creator_address": "Creator111"},
        "pool": {"exchange": "pump_amm"},
        "launchpad_platform": "Pump.fun",
    }
    info.update(over)
    return info


def test_best_pumpswap_prefers_sol_and_keeps_priced_non_sol():
    p1 = _pair(liquidity={"usd": 10_000.0})
    p2 = _pair(liquidity={"usd": 40_000.0})
    non_sol = _pair(liquidity={"usd": 90_000.0},
                    quoteToken={"address": "AMZNx", "symbol": "AMZNx"})
    assert AutoFeed._best_pumpswap([p1, non_sol, p2]) is p2
    assert AutoFeed._best_pumpswap([non_sol]) is non_sol


def test_migration_qualifies_and_enters_pending_queue(monkeypatch):
    feed = _feed()
    now = time.time()
    feed._migration_watch[MINT] = now - 120

    async def fake_pairs(mints):
        return {MINT: [_pair()]}

    async def fake_info(mint):
        return _info()

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(feed, "_token_info", fake_info)
    monkeypatch.setattr(feed, "_drop_blacklisted",
                        lambda cands, pending: cands)
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)

    asyncio.run(feed._migration_sweep())
    cand = feed._pending_screen[MINT]
    assert cand.reason == "migration_discovery"
    assert cand.holders == 1_100
    assert cand.exchange == "pump_amm"
    assert feed.total_migration_queued == 1
    assert MINT not in feed._migration_watch


def test_migration_without_enough_holders_stays_watched(monkeypatch):
    feed = _feed()
    now = time.time()
    feed._migration_watch[MINT] = now - 120

    async def fake_pairs(mints):
        return {MINT: [_pair()]}

    async def fake_info(mint):
        return _info(holder_count=200)

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(feed, "_token_info", fake_info)
    monkeypatch.setattr(feed, "_drop_blacklisted",
                        lambda cands, pending: cands)
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)

    asyncio.run(feed._migration_sweep())
    assert MINT in feed._migration_watch
    assert MINT not in feed._pending_screen
    assert feed._migration_next_check[MINT] > now


def test_unindexed_pool_backs_off_without_dropping(monkeypatch):
    feed = _feed()
    now = time.time()
    feed._migration_watch[MINT] = now - 120

    async def fake_pairs(mints):
        return {MINT: []}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    asyncio.run(feed._migration_sweep())
    assert MINT in feed._migration_watch
    assert feed._migration_next_check[MINT] >= now + 25


def _trench_row(**over):
    now = time.time()
    row = {
        "address": MINT, "name": "Completed", "symbol": "DONE",
        "market_cap": 140_000.0, "liquidity": 25_000.0,
        "holder_count": 1_200, "smart_degen_count": 30,
        "swaps_24h": 9_600, "volume_24h": 720_000.0,
        "exchange": "pump_amm", "quote_address": WSOL,
        "top_10_holder_rate": 0.22, "rug_ratio": 0.02,
        "bundler_trader_amount_rate": 0.08, "entrapment_ratio": 0.03,
        "bot_degen_rate": 0.1, "is_wash_trading": False,
        "renounced_mint": "1", "renounced_freeze_account": "1",
        "created_timestamp": now - 3600, "open_timestamp": now - 600,
        "complete_timestamp": now - 600, "creator": "Creator222",
        "launchpad_platform": "Pump.fun",
    }
    row.update(over)
    return row


def test_completed_trenches_row_normalises_to_per_hour_floor():
    row = AutoFeed._completed_row(_trench_row())
    assert row["swaps"] == 400          # 9,600 / 24
    assert row["volume"] == 30_000.0    # 720,000 / 24
    assert row["market_cap"] == 140_000.0
    assert row["_quote"] == WSOL


def test_completed_trenches_ingest_uses_current_tape(monkeypatch):
    feed = _feed(completed_trenches_enabled=True)
    feed._last_trenches_at = 0.0

    async def fake_cli(args):
        return {"completed": [_trench_row()]}

    async def fake_pairs(mints):
        return {MINT: [_pair()]}

    monkeypatch.setattr(feed, "_run_cli", fake_cli)
    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(feed, "_drop_blacklisted",
                        lambda cands, pending: cands)
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)

    asyncio.run(feed._ingest_completed_trenches())
    cand = feed._pending_screen[MINT]
    assert cand.reason == "completed_trenches"
    assert cand.holders == 1_200
    assert cand.volume == 40_000.0      # live h1, not volume_24h / 24
    assert cand.swaps == 420
    assert feed.total_trenches_queued == 1


def test_completed_trenches_drops_stale_24h_volume(monkeypatch):
    """A big 24h row whose current hour is dead must not reach the queue."""
    feed = _feed(completed_trenches_enabled=True)
    feed._last_trenches_at = 0.0

    async def fake_cli(args):
        return {"completed": [_trench_row(volume_24h=7_200_000.0,
                                          swaps_24h=24_000)]}

    async def fake_pairs(mints):
        return {MINT: [_pair(volume={"h1": 1_000.0},
                             txns={"h1": {"buys": 5, "sells": 3}})]}

    monkeypatch.setattr(feed, "_run_cli", fake_cli)
    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)
    asyncio.run(feed._ingest_completed_trenches())
    assert MINT not in feed._pending_screen


def test_completed_trenches_accepts_priced_non_sol_quote(monkeypatch):
    feed = _feed(completed_trenches_enabled=True)
    feed._last_trenches_at = 0.0

    async def fake_cli(args):
        return {"completed": [_trench_row(quote_address="WBTC")]}

    async def fake_pairs(mints):
        return {MINT: [_pair(quoteToken={"address": "WBTC",
                                         "symbol": "WBTC"})]}

    monkeypatch.setattr(feed, "_run_cli", fake_cli)
    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(feed, "_drop_blacklisted",
                        lambda cands, pending: cands)
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)
    asyncio.run(feed._ingest_completed_trenches())
    assert MINT in feed._pending_screen
