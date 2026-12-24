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
from pulse import GeckoPulseClient, PulsePool, parse_pools_payload

WSOL = autofeed._WSOL_MINT
MINT = "Pulse" + "x" * 35 + "pump"


def _feed(**over) -> AutoFeed:
    cfg = AutofeedConfig()
    cfg.pulse_watch_persist = False   # tests never touch the real watch file
    cfg.organic_screen_enabled = False
    cfg.tape_quality_enabled = False
    cfg.min_mcap_usd = 20_000.0
    cfg.min_liquidity_usd = 5_000.0
    cfg.min_holders = 150
    cfg.min_volume_usd = 2_500.0
    cfg.min_swaps = 60
    cfg.pulse_min_unique_traders_1h = 12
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
        "volume": {"h1": 90_000.0, "m5": 30_000.0},
        "txns": {"h1": {"buys": 800, "sells": 600},
                 "m5": {"buys": 400, "sells": 300}},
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
        "total_holders": 1_200,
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


def test_prune_drops_direct_pools_that_can_never_reach_age_floor():
    """Non-pump.fun pools need 6 h but caps/watch expire at 2 h."""
    feed = _feed(pulse_direct_pool_min_age_hours=6.0,
                 max_migrated_age_minutes=120.0,
                 pulse_max_token_age_hours=2.0,
                 pulse_watch_hours=2.0)
    now = time.time()
    direct = "Direct" + "d" * 35
    pump = "Pump" + "d" * 35 + "pump"
    feed._pulse_add(PulsePool(mint=direct, created_at=now - 600,
                              source="gecko_new_pool"))
    feed._pulse_watch[direct]["pumpfun_origin"] = False
    feed._pulse_add(PulsePool(mint=pump, created_at=now - 600,
                              source="gecko_new_pool"))
    feed._pulse_watch[pump]["pumpfun_origin"] = True
    feed._pulse_prune(now)
    assert direct not in feed._pulse_watch
    assert pump in feed._pulse_watch


def test_prune_keeps_direct_pool_when_age_floor_is_reachable():
    feed = _feed(pulse_direct_pool_min_age_hours=0.5,
                 max_migrated_age_minutes=120.0,
                 pulse_max_token_age_hours=2.0,
                 pulse_watch_hours=2.0)
    now = time.time()
    direct = "Direct" + "e" * 35
    feed._pulse_add(PulsePool(mint=direct, created_at=now - 600,
                              source="gecko_new_pool"))
    feed._pulse_watch[direct]["pumpfun_origin"] = False
    feed._pulse_prune(now)
    assert direct in feed._pulse_watch


# ── Watch persistence across restarts (2026-12-13) ────────────────────────

def test_watch_persists_and_restores_after_restart(tmp_path):
    """A restart must not lose queued candidates (67f88ZPK loss)."""
    path = str(tmp_path / "pulse_watch.json")
    feed = _feed(pulse_watch_persist=True)
    feed._pulse_watch_path = path
    feed._pulse_add(PulsePool(mint=MINT, pool="Pool" + "p" * 40,
                              created_at=time.time() - 300,
                              source="gecko_new_pool"))
    # Simulate a refreshed entry (pair/rug landed before the restart).
    feed._pulse_watch[MINT]["pair"] = {"dexId": "pumpswap"}
    feed._pulse_watch[MINT]["rug"] = {"total_holders": 5}
    feed._pulse_watch_persist(force=True)

    feed2 = _feed(pulse_watch_persist=True)
    feed2._pulse_watch_path = path
    assert feed2._pulse_watch_restore() == 1
    e = feed2._pulse_watch[MINT]
    assert e["first_seen"] <= time.time()      # watch age preserved
    assert e["pair"] == {} and e["rug"] == {}  # must refresh live first
    assert e["next_refresh"] == 0.0


def test_watch_restore_drops_expired_entries(tmp_path):
    """Entries whose watch window expired offline are not resurrected."""
    path = str(tmp_path / "pulse_watch.json")
    feed = _feed(pulse_watch_persist=True, pulse_watch_hours=2.0)
    feed._pulse_watch_path = path
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))
    feed._pulse_watch[MINT]["first_seen"] = time.time() - 3 * 3600
    feed._pulse_watch_persist(force=True)

    feed2 = _feed(pulse_watch_persist=True, pulse_watch_hours=2.0)
    feed2._pulse_watch_path = path
    assert feed2._pulse_watch_restore() == 0
    assert MINT not in feed2._pulse_watch


def test_watch_persist_disabled_is_noop(tmp_path):
    feed = _feed()   # persist off by default in tests
    feed._pulse_watch_path = str(tmp_path / "pulse_watch.json")
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 10,
                              source="gecko_new_pool"))
    feed._pulse_watch_persist(force=True)
    assert not (tmp_path / "pulse_watch.json").exists()


# ── pulse candidate gates / parse ──────────────────────────────────────────

def test_pulse_candidate_builds_from_dexscreener_and_rugcheck():
    feed = _feed()
    cand = feed._to_candidate(_raw())
    assert isinstance(cand, Candidate)
    assert cand.mint == MINT
    assert cand.market_cap == 60_000.0
    assert cand.holders == 1_200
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
        ({"_pair": _pair(volume={"h1": 1_000.0, "m5": 30_000.0})},
         "min_volume_usd"),
        ({"_pair": _pair(txns={"h1": {"buys": 10, "sells": 5},
                               "m5": {"buys": 400, "sells": 300}})},
         "min_swaps"),
        ({"_rug": _rug(total_holders=100)}, "min_holders"),
    ):
        tally = {}
        assert feed._to_candidate(_raw(**over), tally) is None
        assert reason in tally, (reason, tally)
    # Coverage directive 2026-12-19: broad holder bases are active movers, so
    # the cap is disabled by default but still binds when explicitly set.
    assert feed._to_candidate(
        _raw(_rug=_rug(total_holders=1_800))) is not None
    capped = _feed(max_holders=1_500)
    tally = {}
    assert capped._to_candidate(
        _raw(_rug=_rug(total_holders=1_800)), tally) is None
    assert "max_holders" in tally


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


def test_pulse_zero_activity_omitted_m5_is_floor_reject_not_shape():
    # DexScreener omits `volume.m5` / `priceChange.m5` entirely when the
    # window has zero activity (live MUSK1000 2026-12-20: volume only h6/h24,
    # txns.m5 {0,0}).  That is zero current flow, not shape drift: the
    # positive 5 m floors must do the rejecting so the gate tally names the
    # real reason.
    feed = _feed()
    pair = _pair(volume={"h1": 90_000.0},
                 priceChange={"h1": 10.0},
                 txns={"h1": {"buys": 800, "sells": 600},
                       "m5": {"buys": 0, "sells": 0}})
    now = time.time()
    reasons = feed._pulse_gate_reasons(
        pair, {"created_at": now - 3000, "gecko": {}}, now)
    assert "pair_shape" not in reasons
    assert any(r.startswith("vol5m") for r in reasons), reasons
    assert any(r.startswith("swaps5m") for r in reasons), reasons
    tally = {}
    assert feed._to_candidate(_raw(_pair=pair), tally) is None
    assert "min_volume_5m" in tally and "shape_missing" not in str(tally)
    # Non-numeric garbage is still a fail-closed shape failure.
    bad = _pair(volume={"h1": 90_000.0, "m5": "not-a-number"})
    assert feed._pulse_gate_reasons(
        bad, {"created_at": now - 3000, "gecko": {}}, now) == ["pair_shape"]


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
        return {"totalHolders": 1_200,
                "creator": "Creator" + "c" * 37,
                "mintAuthority": None,
                "freezeAuthority": None}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(organic_screen, "rugcheck_report", fake_rug)
    asyncio.run(feed._pulse_refresh())
    entry = feed._pulse_watch[MINT]
    assert entry["pair"]["dexId"] == "pumpswap"
    assert entry["rug"]["total_holders"] == 1_200
    rows = feed._pulse_rows()
    assert [r["address"] for r in rows] == [MINT]
    assert rows[0]["_source"] == "pulse"


def test_decided_watch_mint_is_not_reemitted():
    """A settled candidate (tape/screen reject, recorded duplicate) stays in
    the watch + `_seen` negative cache but must not be re-emitted every tick:
    the `_seen` dedup swallowed the row (`ready=N parsed=N new=0` forever)."""
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))
    feed._pulse_watch[MINT]["pair"] = _pair()
    feed._pulse_watch[MINT]["rug"] = _rug()
    assert feed._pulse_rows()
    feed._seen[MINT] = Candidate(mint=MINT, verdict="rejected:tape")
    assert feed._pulse_rows() == []
    # Still emitted while waiting in the pending queue (metrics refresh).
    feed._pending_screen[MINT] = feed._seen[MINT]
    assert feed._pulse_rows()


def test_refresh_skips_settled_watch_entries(monkeypatch):
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))
    feed._seen[MINT] = Candidate(mint=MINT, verdict="rejected:tape")
    calls = []

    async def fake_pairs(mints):
        calls.append(list(mints))
        return {MINT: [_pair()]}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    asyncio.run(feed._pulse_refresh())
    assert calls == []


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
    monkeypatch.setattr(autofeed.feed_store, "record_event",
                        lambda *a, **k: None)
    feed = _feed()
    feed._pulse_add(PulsePool(mint=MINT, created_at=time.time() - 300,
                              source="gecko_new_pool"))
    feed._pulse_watch[MINT]["pair"] = _pair()
    feed._pulse_watch[MINT]["rug"] = _rug()
    assert feed._pulse_rows()
    feed.note_spawn_refused(MINT, "mint_history_required")
    assert feed._pulse_rows() == []


# ── broadened backfill (2026-12-08 live audit) ─────────────────────────────

def test_backfill_rotates_through_multiple_boards(monkeypatch):
    """The old code fetched ONLY trending?duration=1h page 1 (20 pools) and
    starved after the first burst. One board per poll must rotate across the
    six boards so the candidate universe is ~6x larger."""
    feed = _feed()
    calls = []

    class FakeClient:
        last_status = 200

        async def new_pools(self, pages=1, page=0):
            return []

        async def trending_pools(self, duration="1h", max_age_seconds=0,
                                 page=1):
            calls.append(("trending", duration, page))
            return []

        async def top_pools(self, sort="h24_volume_usd_desc",
                            max_age_seconds=0, page=1):
            calls.append(("top", sort, page))
            return []

    feed._pulse_client = FakeClient()
    feed.config.pulse_backfill_poll_seconds = 0.0
    for _ in range(len(feed._PULSE_BACKFILL_SOURCES)):
        asyncio.run(feed._pulse_poll())
    assert calls == list(feed._PULSE_BACKFILL_SOURCES)


def test_new_pools_page_fetch_is_single_page(monkeypatch):
    """One explicit page per poll keeps the Gecko budget at 2 calls/30 s."""
    client = GeckoPulseClient(min_interval_s=0.0)
    calls = []

    async def fake_get(path, params=None):
        calls.append(int((params or {}).get("page") or 0))
        return {"data": []}

    monkeypatch.setattr(client, "_get", fake_get)
    asyncio.run(client.new_pools(pages=1, page=2))
    assert calls == [2]
    calls.clear()
    asyncio.run(client.new_pools(pages=2))
    assert calls == [1, 2]


def test_backfill_boards_are_all_geckoterminal_paths():
    srcs = autofeed.AutoFeed._PULSE_BACKFILL_SOURCES
    assert ("trending", "1h", 1) in srcs
    assert ("trending", "1h", 2) in srcs
    assert ("trending", "5m", 1) in srcs          # fresh-mover board
    assert ("trending", "5m", 3) in srcs          # widened fresh coverage
    # 2026-12-20 restore: the old 6h/24h boards carry the high-quality >6 h
    # gecko cohort from the og / first-100-unseen baseline.
    assert ("trending", "6h", 1) in srcs
    assert ("trending", "6h", 2) in srcs
    assert ("trending", "24h", 1) in srcs
    assert ("trending", "24h", 2) in srcs
    assert ("top", "h24_volume_usd_desc", 1) in srcs
    assert ("top", "h24_volume_usd_desc", 2) in srcs
    assert len(srcs) >= 12
    assert len(set(srcs)) == len(srcs)


def test_defaults_active_flow_and_legacy_window():
    """2026-12-20 restore: active-flow floors stay; no lifecycle age cap."""
    cfg = AutofeedConfig()
    assert cfg.min_volume_usd >= 25_000.0
    assert cfg.min_swaps >= 300
    assert cfg.max_migrated_age_minutes == 0.0
    assert cfg.pulse_max_token_age_hours == 168.0
    assert cfg.pulse_backfill_max_age_hours == 168.0
    assert cfg.max_holders == 0          # disabled: active movers have holders


def test_default_config_accepts_old_active_pool_but_rejects_absurd_age():
    """2026-12-20: the 2 h cap is gone; 168 h is the data-sanity cap only."""
    feed = _feed()
    now = time.time()
    old = _pair(pairCreatedAt=int((now - 3 * 3600) * 1000))
    entry = {"created_at": now - 3 * 3600}
    reasons = feed._pulse_gate_reasons(old, entry, now)
    assert not any(r.startswith(("age_old", "age_cap")) for r in reasons)
    assert feed._pulse_cheap_ok(old, entry, now) is True
    absurd = _pair(pairCreatedAt=int((now - 200 * 3600) * 1000))
    entry2 = {"created_at": now - 200 * 3600}
    reasons2 = feed._pulse_gate_reasons(absurd, entry2, now)
    assert any(r.startswith("age_cap") for r in reasons2)
    # an explicit lifecycle cap still binds
    feed.config.max_migrated_age_minutes = 60.0
    reasons3 = feed._pulse_gate_reasons(old, entry, now)
    assert any(r.startswith("age_old") for r in reasons3)


def test_absurd_created_at_is_rejected_as_bad_data():
    """A malformed pairCreatedAt once produced a 1970 age (688k minutes)."""
    feed = _feed()
    feed.config.max_migrated_age_minutes = 0   # isolate the data-sanity cap
    old = _pair(pairCreatedAt=12345)              # 1970
    entry = {"created_at": 12.3}
    assert feed._pulse_cheap_ok(old, entry, time.time()) is False
    tally = {}
    assert feed._to_candidate(_raw(_pair=old), tally) is None
    assert "bad_created_at" in tally


# ── Current-flow (5 m) gate: dead-after-pump tokens (2026-12-09) ───────────
# 2026-12-20: the 5m floors are again the effective 1h floors as a 5-minute
# pace (÷12).  The intermediate absolute 150/8 floor (2026-12-13) admitted
# flat, near-dead tapes once the OG 25k/300 floors returned (DRKT/Achi:
# $931-1129 and 26-36 swaps in the last 5m, price flat, engine idle).  Burst-
# then-silence continuity is still the tape probe's gap test.

def test_dead_current_flow_is_rejected_despite_1h_volume():
    """1 h volume is cumulative: a token that pumped 30-40 min ago and has
    since gone quiet must still fail the current-flow floor."""
    feed = _feed()
    entry = {"created_at": time.time() - 600}
    pair = _pair(volume={"h1": 90_000.0, "m5": 40.0},
                 txns={"h1": {"buys": 800, "sells": 600},
                       "m5": {"buys": 1, "sells": 1}})
    assert feed._pulse_cheap_ok(pair, entry, time.time()) is False
    reasons = feed._pulse_gate_reasons(pair, entry, time.time())
    assert any(r.startswith("vol5m") for r in reasons)
    assert any(r.startswith("swaps5m") for r in reasons)


def test_5m_flow_floor_tracks_effective_1h_floors():
    """Default 0 = derive from effective 1h floors ÷12; explicit >0 wins."""
    feed = _feed(auto_tune_enabled=False)
    vol5, sw5 = feed.live_flow_floor_5m()
    assert vol5 == 2_500.0 / 12.0
    assert sw5 == 60 // 12
    # Explicit dashboard overrides still win.
    feed.config.min_live_volume_5m_usd = 150.0
    feed.config.min_live_swaps_5m = 8
    vol5, sw5 = feed.live_flow_floor_5m()
    assert vol5 == 150.0 and sw5 == 8
    feed.config.min_live_volume_5m_usd = 0.0
    feed.config.min_live_swaps_5m = 0
    # A hot venue scales the 1 h floors up; the derived floor must follow.
    feed.config.auto_tune_enabled = True
    feed._market_conditions = {
        "sol_usd": 240.0, "sol_chg_24h_pct": 0.0, "venue_ratio": 1.5,
        "fetched_at": time.time(),
    }
    vol5, sw5 = feed.live_flow_floor_5m()
    eff = feed.effective_gates()
    assert vol5 == eff["min_volume_usd"] / 12.0
    assert sw5 == max(1, eff["min_swaps"] // 12)
    assert vol5 > 2_500.0 / 12.0              # hot regime scales the floor up


def test_near_dead_5m_tape_fails_restored_pace_floor():
    """2026-12-20: 25k/300 1h floors imply ~$2.1k/25 swaps in the current
    5m.  A once-active token now printing $1.1k/36 swaps (DRKT) must fail;
    a genuinely active one (>$2.1k, >25 swaps) passes."""
    feed = _feed(auto_tune_enabled=False, min_volume_usd=25_000.0,
                 min_swaps=300)
    entry = {"created_at": time.time() - 600}
    dead = _pair(volume={"h1": 89_000.0, "m5": 1_129.0},
                 txns={"h1": {"buys": 1_100, "sells": 927},
                       "m5": {"buys": 20, "sells": 16}})
    assert feed._pulse_cheap_ok(dead, entry, time.time()) is False
    reasons = feed._pulse_gate_reasons(dead, entry, time.time())
    assert any(r.startswith("vol5m") for r in reasons)
    active = _pair(volume={"h1": 89_000.0, "m5": 9_000.0},
                   txns={"h1": {"buys": 1_100, "sells": 927},
                         "m5": {"buys": 80, "sells": 60}})
    assert feed._pulse_cheap_ok(active, entry, time.time()) is True


def test_slow_continuous_tape_passes_pulse_gates():
    """A continuous tape that also keeps pace with the (test) 1h floors —
    120 swaps/1h, ~$4k/1h, 10 swaps/$400 in 5m — clears every pulse gate."""
    feed = _feed()
    entry = {"created_at": time.time() - 3000}   # 50 min: inside 2 h cap
    pair = _pair(volume={"h1": 4_000.0, "m5": 400.0},
                 txns={"h1": {"buys": 70, "sells": 50},
                       "m5": {"buys": 6, "sells": 4}})
    assert feed._pulse_gate_reasons(pair, entry, time.time()) == []
    assert feed._to_candidate(_raw(_pair=pair)) is not None


def test_candidate_parser_rejects_dead_current_flow():
    feed = _feed()
    pair = _pair(volume={"h1": 90_000.0, "m5": 100.0},
                 txns={"h1": {"buys": 800, "sells": 600},
                       "m5": {"buys": 2, "sells": 2}})
    tally = {}
    assert feed._to_candidate(_raw(_pair=pair), tally) is None
    assert "min_volume_5m" in tally


def test_missing_5m_metrics_fail_closed():
    """DexScreener always returns m5 keys; absence is a shape failure."""
    feed = _feed()
    entry = {"created_at": time.time() - 600}
    pair = _pair()
    pair["volume"] = {"h1": 90_000.0}
    assert feed._pulse_cheap_ok(pair, entry, time.time()) is False



# ── dust-sibling pool gate (2026-12-20, TENEO) ─────────────────────────────

def test_dust_sibling_pool_rejects_pulse_candidate(monkeypatch):
    """TENEO carried a deep pool plus a dust pool whose 3.6k swaps/h made
    4,500 'holders' for $0.23/ticket; the sibling must reject the candidate."""
    feed = _feed()
    main = _pair()
    dust = _pair(
        pairAddress="Dust" + "d" * 40,
        liquidity={"usd": 10_842.57},
        volume={"h1": 846.3, "h24": 1_000.0, "m5": 53.62},
        txns={"h1": {"buys": 2_791, "sells": 882},
              "m5": {"buys": 155, "sells": 146}},
    )
    feed._pulse_add(PulsePool(mint=MINT, pool=main["pairAddress"],
                              created_at=time.time() - 300,
                              source="gecko_new_pool"))

    async def fake_pairs(mints):
        # Dust listed first: the deepest pool must still be chosen.
        return {MINT: [dust, main]}

    async def fake_rug(mint, **kwargs):
        return {"totalHolders": 1_200,
                "creator": "Creator" + "c" * 37,
                "mintAuthority": None, "freezeAuthority": None}

    monkeypatch.setattr(pumpfun_client, "get_ds_pairs_by_mints", fake_pairs)
    monkeypatch.setattr(organic_screen, "rugcheck_report", fake_rug)
    asyncio.run(feed._pulse_refresh())
    entry = feed._pulse_watch[MINT]
    assert entry["pair"]["pairAddress"] == main["pairAddress"]
    assert entry["dust_pool"].startswith("dust_pool ")
    assert feed._pulse_rows() == []


def test_dust_sibling_gate_ignores_normal_sibling_pool():
    feed = _feed()
    main = _pair()
    sibling = _pair(
        pairAddress="Sib" + "s" * 40,
        liquidity={"usd": 9_000.0},
        volume={"h1": 40_000.0, "h24": 90_000.0, "m5": 9_000.0},
        txns={"h1": {"buys": 400, "sells": 350},
              "m5": {"buys": 80, "sells": 70}},
    )
    assert feed._dust_sibling_reason([main, sibling], main) == ""


def test_pick_best_pair_prefers_deepest_pumpswap_pool():
    main = _pair(pairAddress="Deep" + "d" * 40,
                 liquidity={"usd": 34_105.0},
                 volume={"h1": 219_913.0, "h24": 374_921.0,
                         "m5": 22_683.0})
    dust = _pair(pairAddress="Dust" + "d" * 40,
                 liquidity={"usd": 10_842.0},
                 volume={"h1": 846.0, "h24": 5_000.0, "m5": 53.0})
    curve = {"dexId": "pumpfun", "pairAddress": "Curve" + "c" * 40,
             "liquidity": {"usd": None}, "quoteToken": {"address": WSOL}}
    assert pumpfun_client.pick_best_pair([dust, curve, main]) is main
    assert pumpfun_client.pick_best_pair([dust]) is dust
    assert pumpfun_client.pick_best_pair([]) is None


def test_pick_best_pair_uses_volume_tiebreak():
    a = _pair(pairAddress="A" + "a" * 40, liquidity={"usd": 10_000.0},
              volume={"h1": 10_000.0, "h24": 20_000.0, "m5": 1_000.0})
    b = _pair(pairAddress="B" + "b" * 40, liquidity={"usd": 10_000.0},
              volume={"h1": 10_000.0, "h24": 90_000.0, "m5": 1_000.0})
    assert pumpfun_client.pick_best_pair([a, b]) is b
