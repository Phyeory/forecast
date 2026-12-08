"""
Pulse discovery tests (2026-12-08, GMGN retirement).

The feed no longer polls gmgn-cli.  Discovery is a watch buffer fed by
GeckoTerminal new pools / PumpPortal migrations / a hot-board backfill; a
watch entry reaches the candidate parser only after DexScreener stats and a
RugCheck report (totalHolders + mint/freeze authority + creator) both land.
Every gate decision is still local (market floors + chase caps + organic
screen + tape probe).

Run:  cd backend && python -m pytest test_pulse_discovery.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

import autofeed
import organic_screen
import pumpfun_client
from autofeed import AutoFeed, AutofeedConfig, Candidate
from pulse import PulsePool, parse_pools_payload

WSOL = autofeed._WSOL_MINT
MINT = "Pulse" + "x" * 39


def _feed(**over) -> AutoFeed:
    cfg = AutofeedConfig()
    cfg.organic_screen_enabled = False
    cfg.tape_quality_enabled = False
    cfg.min_mcap_usd = 20_000.0
    cfg.min_liquidity_usd = 5_000.0
    cfg.min_holders = 400
    cfg.min_volume_usd = 25_000.0
    cfg.min_swaps = 300
    cfg.cooldown_after_feed_minutes = 0.0
    cfg.dedupe_recent_hours = 0.0
    for k, v in over.items():
        setattr(cfg, k, v)
    return AutoFeed(cfg)


def _pair(**over) -> dict:
    now = time.time()
    pair = {
        "dexId": "pumpswap",
        "pairAddress": "Pool" + "p" * 40,
        "marketCap": 60_000.0,
        "liquidity": {"usd": 12_000.0},
        "volume": {"h1": 90_000.0},
        "txns": {"h1": {"buys": 800, "sells": 600}},
        "priceChange": {"h1": 40.0, "m5": 3.0},
        "pairCreatedAt": int((now - 300) * 1000),
        "baseToken": {"address": MINT, "name": "Pulse Token",
                      "symbol": "PULSE"},
        "quoteToken": {"address": WSOL, "symbol": "SOL"},
    }
    pair.update(over)
    return pair


def _rug(**over) -> dict:
    rug = {
        "total_holders": 1_800,
        "creator": "Creator" + "c" * 37,
        "mint_authority": None,
        "freeze_authority": None,
    }
    rug.update(over)
    return rug


def _raw(**over) -> dict:
    raw = {
        "_source": "pulse",
        "address": MINT,
        "mint": MINT,
        "_pair": _pair(),
        "_rug": _rug(),
        "_gecko": {"source": "gecko_new_pool"},
        "_pool_owners": ["Pool" + "p" * 40],
    }
    raw.update(over)
    return raw


# ── Gecko payload parsing ───────────────────────────────────────────────────

def _gecko_pool(mint=MINT, dex="pumpswap", created=None, name="PULSE / SOL"):
    created = created or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "attributes": {
            "address": "Pool" + "p" * 40,
            "name": name,
            "pool_created_at": created,
            "fdv_usd": "65000",
            "volume_usd": {"h1": "12345"},
            "transactions": {"h1": {"buys": 120, "sells": 80}},
            "price_change_percentage": {"h1": "12", "m5": "1.5"},
        },
        "relationships": {
            "base_token": {"data": {"id": f"solana_{mint}", "type": "token"}},
            "quote_token": {"data": {"id": f"solana_{WSOL}", "type": "token"}},
            "dex": {"data": {"id": dex, "type": "dex"}},
        },
    }


def test_parse_new_pools_keeps_pumpswap_only():
    payload = {"data": [
        _gecko_pool(),
        _gecko_pool(mint="Other" + "y" * 38, dex="meteora"),
    ]}
    rows = parse_pools_payload(payload, source="gecko_new_pool")
    assert len(rows) == 1
    assert rows[0].mint == MINT
    assert rows[0].quote_mint == WSOL
    assert rows[0].symbol == "PULSE"
    assert rows[0].volume_1h == 12_345.0
    assert rows[0].swaps_1h == 200


def test_parse_backfill_honours_age_cap():
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7 * 3600))
    payload = {"data": [_gecko_pool(created=old)]}
    assert parse_pools_payload(payload, "gecko_trending",
                               max_age_seconds=6 * 3600, now=now) == []
    assert len(parse_pools_payload(payload, "gecko_trending",
                                   max_age_seconds=8 * 3600, now=now)) == 1


# ── watch buffer ────────────────────────────────────────────────────────────

def test_watch_dedupes_by_mint_and_merges_later_facts():
    feed = _feed()
    p1 = PulsePool(mint=MINT, pool="", created_at=0.0,
                   source="pumpportal_migration")
    p2 = PulsePool(mint=MINT, pool="Pool" + "p" * 40,
                   created_at=time.time() - 120, source="gecko_new_pool")
    assert feed._pulse_add(p1) is True
    assert feed._pulse_add(p2) is False
    e = feed._pulse_watch[MINT]
    assert e["pool"] == "Pool" + "p" * 40
    assert e["created_at"] > 0


def test_prune_drops_expired_and_fed_entries():
    feed = _feed()
    now = time.time()
    old = "Old" + "z" * 40
    new = "New" + "z" * 40
    feed._pulse_add(PulsePool(mint=old, created_at=now - 3 * 3600,
                              source="gecko_new_pool"))
    feed._pulse_add(PulsePool(mint=new, created_at=now - 60,
                              source="gecko_new_pool"))
    feed._fed_mints[MINT] = now
    feed._pulse_add(PulsePool(mint=MINT, created_at=now - 60,
                              source="gecko_new_pool"))
    # Watch expiry is OUR watch age, not token age: an old backfill mover
    # (created 5 h ago) stays watched as long as it was just discovered.
    feed._pulse_watch[old]["first_seen"] = now - 3 * 3600
    feed._pulse_prune(now)
    assert old not in feed._pulse_watch
    assert new in feed._pulse_watch
    assert MINT not in feed._pulse_watch


# ── pulse candidate gates / parse ──────────────────────────────────────────

def test_pulse_candidate_builds_from_dexscreener_and_rugcheck():
    feed = _feed()
    cand = feed._to_candidate(_raw())
    assert isinstance(cand, Candidate)
    assert cand.mint == MINT
    assert cand.market_cap == 60_000.0
    assert cand.holders == 1_800
    assert cand.creator == "Creator" + "c" * 37
    assert cand.renounced_mint is True
    assert cand.renounced_freeze is True
    assert cand.exchange == "pump_amm"
    assert cand.pool_owners == ["Pool" + "p" * 40]
    assert cand.discovery_source == "pulse_gecko_new_pool"


def test_pulse_rejects_low_mcap_liq_volume_swaps_and_holders():
    feed = _feed()
    for over, reason in (
        ({"_pair": _pair(marketCap=10_000.0)}, "mcap_window"),
        ({"_pair": _pair(liquidity={"usd": 1_000.0})}, "min_liquidity_usd"),
        ({"_pair": _pair(volume={"h1": 1_000.0})}, "min_volume_usd"),
        ({"_pair": _pair(txns={"h1": {"buys": 10, "sells": 5}})}, "min_swaps"),
        ({"_rug": _rug(total_holders=100)}, "min_holders"),
    ):
        tally = {}
        assert feed._to_candidate(_raw(**over), tally) is None
        assert reason in tally, (reason, tally)


def test_pulse_rejects_unrenounced_authorities_and_chase_gates():
    feed = _feed()
    tally = {}
    assert feed._to_candidate(
        _raw(_rug=_rug(mint_authority="Auth")), tally) is None
    assert "not_renounced_mint" in tally
    tally = {}
    assert feed._to_candidate(
        _raw(_pair=_pair(priceChange={"h1": 500.0, "m5": 2.0})), tally) is None
    assert "already_pumped" in tally
    tally = {}
    assert feed._to_candidate(
        _raw(_pair=_pair(priceChange={"h1": 10.0, "m5": 40.0})), tally) is None
    assert "already_pumping_5m" in tally


def test_pulse_missing_pair_created_at_is_fail_closed():
    feed = _feed()
    tally = {}
    pair = _pair()
    pair.pop("pairCreatedAt", None)
    assert feed._to_candidate(_raw(_pair=pair), tally) is None
    assert "shape_missing:pairCreatedAt" in tally


# ── refresh + emission end to end (no network) ─────────────────────────────

def test_refresh_stores_pair_and_rug_then_emits(monkeypatch):
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, pool="Pool" + "p" * 40,
                              created_at=time.time() - 300,
                              source="gecko_new_pool"))

    async def fake_pairs(mints):
        assert MINT in mints
        return {MINT: [_pair()]}

    async def fake_rug(mint, **kwargs):
        assert mint == MINT
        return {"totalHolders": 1_800,
                "creator": "Creator" + "c" * 37,
                "mintAuthority": None,
                "freezeAuthority": None}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(organic_screen, "rugcheck_report", fake_rug)
    asyncio.run(feed._pulse_refresh())
    entry = feed._pulse_watch[MINT]
    assert entry["pair"]["dexId"] == "pumpswap"
    assert entry["rug"]["total_holders"] == 1_800
    rows = feed._pulse_rows()
    assert [r["address"] for r in rows] == [MINT]
    assert rows[0]["_source"] == "pulse"


def test_refresh_keeps_unindexed_pool_watched(monkeypatch):
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))

    async def fake_pairs(mints):
        return {}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    asyncio.run(feed._pulse_refresh())
    entry = feed._pulse_watch[MINT]
    assert entry["pair"] == {}
    assert entry["attempts"] == 1
    assert feed._pulse_rows() == []


def test_refresh_does_not_emit_without_rugcheck(monkeypatch):
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))

    async def fake_pairs(mints):
        return {MINT: [_pair()]}

    async def no_rug(mint, **kwargs):
        return None

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(organic_screen, "rugcheck_report", no_rug)
    asyncio.run(feed._pulse_refresh())
    assert feed._pulse_watch[MINT]["rug"] == {}
    assert feed._pulse_rows() == []


# ── async spawn failure release (mintcal refusal) ──────────────────────────

def test_note_spawn_failure_releases_mint_with_backoff(monkeypatch):
    feed = _feed()
    feed._fed_mints[MINT] = time.time()
    feed._seen[MINT] = Candidate(mint=MINT)
    feed.total_fed = 1
    feed._last_fed_at = time.time()
    events = []
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: events.append((a, k)))
    feed.note_spawn_refused(MINT, "mint_history_required source=population")
    assert MINT not in feed._fed_mints
    assert MINT not in feed._seen
    assert feed.total_fed == 0
    assert feed._feed_retry_after[MINT] > time.time()
    assert feed._fed_not_started_tally.get("mint_history_required") == 1
    assert feed._last_fed_at == 0.0
    assert any("fed_not_started" in str(e) for e in events)


def test_released_mint_is_not_reemitted_during_backoff(monkeypatch):
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))
    feed._pulse_watch[MINT]["pair"] = _pair()
    feed._pulse_watch[MINT]["rug"] = _rug()
    assert feed._pulse_rows()
    feed.note_spawn_refused(MINT, "mint_history_required")
    assert feed._pulse_rows() == []
