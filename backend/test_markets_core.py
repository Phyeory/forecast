"""Tests for the shared market-adapter core (branch market/core).

Covers the venue-neutral contract every market pipeline plugs into:
registry discovery, the generalised pulse parser, recording metadata,
plugin autofeed dispatch, and LiveTrader execution-adapter delegation.
No network calls.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

import markets
from markets.base import MarketAdapter, MarketPool, MarketSpec


class _FakeGeckoAdapter(MarketAdapter):
    spec = MarketSpec(
        id="faketest", label="Fake Test Market", kind="memecoin",
        chain="faketest", chain_id=999999, quote_symbol="WETH",
        explorer="https://example.invalid", ui_tab="execution",
    )

    def __init__(self):
        self.calls = []

    def validate_address(self, value: str) -> bool:
        return str(value).startswith("0x") and len(str(value)) == 42

    async def discover(self):
        return [MarketPool(
            market="faketest",
            mint="0x" + "ab" * 20,
            pool="0x" + "cd" * 20,
            quote_mint="0x" + "ee" * 20,
            quote_symbol="WETH",
            dex="uniswap-v3",
            network="faketest",
            created_at=1_700_000_000.0,
            name="FAKE / WETH",
            symbol="FAKE",
            source="gecko_new_pool",
            market_cap_usd=250_000.0,
            liquidity_usd=40_000.0,
            volume_1h=90_000.0,
            volume_5m=12_000.0,
            swaps_1h=420,
            swaps_5m=40,
            unique_traders_1h=80,
            price_change_1h=15.0,
            price_change_5m=3.0,
            extra={"holders": 1200},
        )]

    async def enrich(self, pool):
        self.calls.append("enrich")
        pool.extra = dict(pool.extra or {})
        pool.extra["holders"] = 1200
        return pool

    async def probe(self, pool, cfg=None):
        self.calls.append("probe")
        return {"ok": True, "reason": "", "features": {"swaps": 120}}

    async def screen(self, pool, cfg=None):
        self.calls.append("screen")
        return True, "", {"top10_pct": 0.12, "renounced_mint": True}


def _run(coro):
    return asyncio.run(coro)


def test_registry_discovers_pumpfun_and_lists_specs():
    adapters = markets.discover(force=True)
    assert "pumpfun" in adapters
    spec = markets.get_market("pumpfun").spec
    assert spec.kind == "memecoin" and spec.ui_tab == "execution"
    specs = markets.market_specs()
    assert any(s["id"] == "pumpfun" for s in specs)
    assert markets.get_market(None).spec.id == "pumpfun"
    with pytest.raises(KeyError):
        markets.get_market("does-not-exist")


def test_pulse_parser_defaults_unchanged_and_custom_network():
    from pulse import parse_pools_payload

    def _pool(addr, dex_id, base_id, quote_id, name):
        return {
            "attributes": {
                "address": addr, "name": name,
                "pool_created_at": "2026-12-20T00:00:00Z",
                "fdv_usd": "123456", "reserve_in_usd": "40000",
                "volume_usd": {"h1": "90000", "m5": "12000"},
                "transactions": {
                    "h1": {"buys": 300, "sells": 120, "unique_traders": 80},
                    "m5": {"buys": 25, "sells": 15},
                },
                "price_change_percentage": {"h1": "15", "m5": "3"},
            },
            "relationships": {
                "dex": {"data": {"id": dex_id}},
                "base_token": {"data": {"id": base_id}},
                "quote_token": {"data": {"id": quote_id}},
            },
        }

    payload = {"data": [
        _pool("pool1", "pumpswap", "solana_base1", "solana_quote1", "TOK / SOL"),
        _pool("pool2", "uniswap-v3-base", "base_0xabc", "base_0xweth", "FAKE / WETH 0.3%"),
    ]}
    sol = parse_pools_payload(payload, "gecko_new_pool", now=1_800_000_000.0)
    assert [p.mint for p in sol] == ["base1"]
    assert sol[0].market == "pumpfun" and sol[0].network == "solana"
    assert sol[0].quote_symbol == "SOL"

    base = parse_pools_payload(
        payload, "gecko_new_pool", now=1_800_000_000.0,
        network="base", dex_ids=("uniswap-v3-base",), market="base",
    )
    assert [p.mint for p in base] == ["0xabc"]
    assert base[0].market == "base" and base[0].dex == "uniswap-v3-base"
    assert base[0].quote_symbol == "WETH"
    assert base[0].liquidity_usd == 40000.0
    assert base[0].volume_5m == 12000.0 and base[0].swaps_5m == 40
    assert base[0].unique_traders_1h == 80


def test_data_store_recording_market_metadata_and_basis_gate(tmp_path, monkeypatch):
    import data_store

    db = tmp_path / "rec.db"
    monkeypatch.setattr(data_store, "PRICE_DB", db)
    data_store.init_price_db()
    rec_pf = data_store.create_recording("mintPF", "1s", "PF", "PF",
                                         started_at=1000.0)
    rec_evm = data_store.create_recording(
        "0xabc", "1s", "FAKE", "FAKE", started_at=1000.0,
        market="base", network="base", pool_address="0xpool",
        quote_symbol="WETH",
    )
    row = data_store.get_recording(rec_evm)
    assert row["market"] == "base" and row["network"] == "base"
    assert row["pool_address"] == "0xpool" and row["quote_symbol"] == "WETH"
    # Legacy default row remains pumpfun/solana/SOL.
    assert data_store.get_recording(rec_pf)["market"] == "pumpfun"

    data_store.insert_candle(rec_evm, 1001, 1.0, 1.1, 0.9, 1.05, 10.0)
    data_store.insert_candle(rec_evm, 1002, 1.05, 1.2, 1.0, 1.15, 12.0)
    candles = data_store.get_recording_candles(rec_evm)
    # Non-pumpfun tapes must never go through the PumpSwap VR basis fix.
    assert [round(c["close"], 2) for c in candles] == [1.05, 1.15]


def test_autofeed_plugin_tick_forwards_candidate_with_market_fields(monkeypatch):
    from autofeed import AutoFeed, AutofeedConfig, Candidate
    import feed_store

    events = []

    def _record(mint, source, decision, **kw):
        events.append((mint, decision, kw.get("market")))

    monkeypatch.setattr(feed_store, "record_event", _record)

    adapter = _FakeGeckoAdapter()
    cfg = AutofeedConfig(
        enabled=True,
        enabled_markets=["faketest"],
        min_mcap_usd=20_000.0,
        max_mcap_usd=10_000_000.0,
        min_liquidity_usd=5_000.0,
        min_holders=100,
        min_volume_usd=25_000.0,
        min_swaps=300,
        max_price_change_1h_pct=300.0,
        max_price_change_5m_pct=25.0,
        pulse_max_token_age_hours=1_000_000.0,
        min_migrated_age_minutes=0.0,
        max_concurrent_feed=5,
        max_feeds_per_tick=3,
        feed_candidate_ttl_seconds=600.0,
        cooldown_after_feed_minutes=0.0,
    )
    forwarded: list[Candidate] = []

    async def _forward(cand):
        forwarded.append(cand)
        return True

    af = AutoFeed(cfg, forward_fn=_forward, active_count_fn=lambda: 0)
    monkeypatch.setattr(af, "_enabled_plugin_adapters", lambda: [adapter])
    monkeypatch.setattr(af, "_plugin_adapter_for", lambda mid: adapter)

    _run(af._plugin_tick())
    assert adapter.calls == ["enrich", "probe", "screen"]
    assert len(forwarded) == 1
    cand = forwarded[0]
    assert isinstance(cand, Candidate)
    assert cand.market == "faketest" and cand.network == "faketest"
    assert cand.pool_address == "0x" + "cd" * 20
    assert cand.quote_symbol == "WETH" and cand.dex == "uniswap-v3"
    assert cand.market_cap == 250_000.0 and cand.holders == 1200
    assert cand.verdict == "fed"
    assert af.total_fed == 1
    assert events and events[-1][1] == "fed" and events[-1][2] == "faketest"

    # A second tick must dedupe the same pool (no second forward).
    _run(af._plugin_tick())
    assert len(forwarded) == 1


def test_autofeed_plugin_refusal_reinjects_pool_without_discovery(monkeypatch):
    from autofeed import AutoFeed, AutofeedConfig
    import feed_store
    import time as _time

    monkeypatch.setattr(feed_store, "record_event", lambda *a, **k: None)
    adapter = _FakeGeckoAdapter()
    calls = {"discover": 0}

    async def _discover_once():
        calls["discover"] += 1
        return await _FakeGeckoAdapter.discover(adapter) if calls["discover"] == 1 else []

    adapter.discover = _discover_once
    cfg = AutofeedConfig(
        enabled=True, enabled_markets=["faketest"],
        min_mcap_usd=20_000.0, max_mcap_usd=10_000_000.0,
        min_liquidity_usd=5_000.0, min_holders=100,
        min_volume_usd=25_000.0, min_swaps=300,
        max_price_change_1h_pct=300.0, max_price_change_5m_pct=25.0,
        pulse_max_token_age_hours=1_000_000.0,
        min_migrated_age_minutes=0.0,
        max_concurrent_feed=5, max_feeds_per_tick=3,
        feed_candidate_ttl_seconds=600.0,
        cooldown_after_feed_minutes=0.0, feed_retry_seconds=180.0,
    )
    forwarded = []

    async def _forward(cand):
        forwarded.append(cand)
        return True

    af = AutoFeed(cfg, forward_fn=_forward, active_count_fn=lambda: 0)
    monkeypatch.setattr(af, "_enabled_plugin_adapters", lambda: [adapter])
    monkeypatch.setattr(af, "_plugin_adapter_for", lambda mid: adapter)
    _run(af._plugin_tick())
    assert len(forwarded) == 1
    key = adapter.candidate_key(adapter_mint())
    # Simulate the detached spawn failing later on mint-history calibration.
    af.note_spawn_refused(key, "mint_history_required source=defaults")
    assert key in af._plugin_retry_pools
    # Retry backoff elapsed; discovery returns [] on the second tick, yet the
    # retained pool is re-injected, re-enriched and forwarded again.
    af._feed_retry_after[key] = _time.time() - 1.0
    _run(af._plugin_tick())
    assert len(forwarded) == 2
    assert af._plugin_tally.get("retried") == 1
    assert adapter.calls.count("enrich") == 2


def adapter_mint():
    return "0x" + "ab" * 20


def test_autofeed_plugin_gate_rejects_thin_pool(monkeypatch):
    from autofeed import AutoFeed, AutofeedConfig
    import feed_store

    events = []
    monkeypatch.setattr(
        feed_store, "record_event",
        lambda mint, source, decision, **kw: events.append((mint, decision, kw)))

    adapter = _FakeGeckoAdapter()
    cfg = AutofeedConfig(
        enabled=True, enabled_markets=["faketest"],
        min_mcap_usd=20_000.0, min_liquidity_usd=50_000.0,
        min_holders=100, min_volume_usd=25_000.0, min_swaps=300,
        pulse_max_token_age_hours=1_000_000.0, min_migrated_age_minutes=0.0,
    )
    forwarded = []

    async def _forward(cand):
        forwarded.append(cand)
        return True

    af = AutoFeed(cfg, forward_fn=_forward, active_count_fn=lambda: 0)
    monkeypatch.setattr(af, "_enabled_plugin_adapters", lambda: [adapter])
    monkeypatch.setattr(af, "_plugin_adapter_for", lambda mid: adapter)
    _run(af._plugin_tick())
    assert forwarded == []
    assert adapter.calls == ["enrich"]  # probe/screen never spent on rejected row
    assert any(ev[1] == "rejected" and "liq_low" in str(ev[2]) for ev in events)


def test_session_key_namespacing():
    # main imports heavy modules; import lazily so the core test stays fast.
    import main
    assert main._session_key("pumpfun", "MintXYZ") == "MintXYZ"
    assert main._session_key(None, "MintXYZ") == "MintXYZ"
    assert main._session_key("base", "0xabc") == "base:0xabc"
    assert main._session_key("robinhood", "0xabc") != main._session_key("base", "0xabc")


def test_live_trader_delegates_execution_to_adapter():
    from types import SimpleNamespace
    from live_trader import LiveTrader

    class _Exec:
        def __init__(self):
            self.calls = []

        async def execute_buy(self, trader, reason):
            self.calls.append(("buy", reason))
            return "buy-sig"

        async def execute_sell(self, trader, reason):
            self.calls.append(("sell", reason))
            return "sell-sig"

        async def quote_balance(self, trader):
            return 12.5

        async def token_balance(self, trader, commitment="processed"):
            return 987654321

    ex = _Exec()
    dummy = SimpleNamespace(exec_adapter=ex)

    async def _go():
        assert await LiveTrader.execute_buy(dummy, "signal") == "buy-sig"
        assert await LiveTrader.execute_sell(dummy, "tp_v2") == "sell-sig"
        assert await LiveTrader._get_sol_balance(dummy) == 12.5
        assert await LiveTrader._get_token_balance(dummy, "confirmed") == 987654321

    _run(_go())
    assert ex.calls == [("buy", "signal"), ("sell", "tp_v2")]
