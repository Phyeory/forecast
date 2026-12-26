"""Tests for the BSC memecoin market pipeline (branch market/bsc-memecoins).

Hermetic suite: registry discovery, config sanity, pulse parsing, DexScreener
enrichment, probe/screen evaluation, resolution, and router wiring.  Live
network checks are gated behind RUN_LIVE_MARKET_SMOKE=1.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

import pulse
from markets import get_market, list_markets
from markets.base import MarketPool
from markets.bsc.adapter import BscMarketAdapter
from markets.bsc.config import BSC_CONFIG, BSC_USDT, BSC_WBNB
from markets.evm import discovery as evm_discovery
from markets.evm import screen as evm_screen

SKYAI_MINT = "0x92aa03137385F18539301349dcfC9EbC923fFb10"
SKYAI_POOL = "0xbC42145d5A574EDe9b8860FCa2A49EB7B239Efa5"


def run(coro):
    return asyncio.run(coro)


# ── registry / config ───────────────────────────────────────────────────────

def test_registry_discovers_bsc_adapter():
    ids = {a.spec.id for a in list_markets()}
    assert "bsc" in ids and "pumpfun" in ids
    ad = get_market("bsc")
    assert isinstance(ad, BscMarketAdapter)
    assert ad.spec.id == "bsc" and ad.spec.chain == "bsc"
    assert ad.spec.chain_id == 56 and ad.spec.ui_tab == "execution"
    assert ad.spec.quote_symbol == "BNB"
    assert ad.candidate_key("0xAbCd") == "bsc:0xAbCd"
    assert ad.validate_address("0x" + "ab" * 20) is True
    assert ad.validate_address("not-an-address") is False


def test_config_sanity():
    cfg = BSC_CONFIG
    assert cfg.chain_id == 56 and cfg.network == "bsc"
    assert cfg.wrapped_native == BSC_WBNB
    assert cfg.wrapped_native.lower() in {q.lower() for q in (BSC_WBNB, BSC_USDT)}
    assert "pancakeswap_v2" in cfg.dex_ids
    assert "pancakeswap-v3-bsc" in cfg.dex_ids
    assert "uniswap-v4-bsc" in cfg.dex_ids
    assert cfg.pool_manager.lower() == "0x28e2ea090877bf75740558f6bfb36a5ffee9e9df"
    # publicnode serves eth_getLogs; dataseed 429/limit-exceeds -> first.
    assert cfg.rpc_urls[0] == "https://bsc-rpc.publicnode.com"
    assert cfg.routers["pancakeswap_v2"]["kind"] == "v2"
    assert cfg.routers["pancakeswap_v2"]["router"].lower() == \
        "0x10ed43c718714eb63d5aa57b78b54704e256024e"
    assert cfg.routers["pancakeswap-v3-bsc"]["kind"] == "v3"
    assert cfg.routers["uniswap-v4-bsc"]["kind"] == "v4"
    for spec in cfg.routers.values():
        assert spec["router"].startswith("0x") and len(spec["router"]) == 42


# ── pulse parsing ───────────────────────────────────────────────────────────

def _bsc_pulse_payload():
    def row(addr, dex, base, quote, name, liq="80000", vol5="3000"):
        return {
            "attributes": {
                "address": addr, "name": name,
                "pool_created_at": "2026-12-20T00:00:00Z",
                "fdv_usd": "456789", "reserve_in_usd": liq,
                "volume_usd": {"h1": "95000", "m5": vol5},
                "transactions": {
                    "h1": {"buys": 320, "sells": 130, "unique_traders": 90},
                    "m5": {"buys": 24, "sells": 16},
                },
                "price_change_percentage": {"h1": "12", "m5": "2.5"},
            },
            "relationships": {
                "dex": {"data": {"id": dex}},
                "base_token": {"data": {"id": base}},
                "quote_token": {"data": {"id": quote}},
            },
        }
    return {"data": [
        row(SKYAI_POOL, "pancakeswap_v2", "bsc_" + SKYAI_MINT, "bsc_" + BSC_WBNB,
            "SKYAI / WBNB"),
        row("0x" + "11" * 20, "pancakeswap-v3-bsc", "bsc_" + SKYAI_MINT,
            "bsc_" + BSC_USDT, "SKYAI / USDT 0.25%"),
        row("0x" + "22" * 20, "pumpswap", "solana_x", "solana_y", "NOPE / SOL"),
    ]}


def test_pulse_parse_bsc_and_pool_from_pulse():
    rows = pulse.parse_pools_payload(
        _bsc_pulse_payload(), "gecko_new_pool", network="bsc",
        dex_ids=BSC_CONFIG.dex_ids, market="bsc")
    assert len(rows) == 2
    p = rows[0]
    assert p.mint == SKYAI_MINT and p.pool == SKYAI_POOL
    assert p.market == "bsc" and p.network == "bsc"
    assert p.dex == "pancakeswap_v2" and p.quote_symbol == "WBNB"
    assert p.liquidity_usd == 80000.0 and p.volume_5m == 3000.0
    assert p.swaps_1h == 450 and p.swaps_5m == 40
    assert p.unique_traders_1h == 90

    ad = get_market("bsc")
    mp = ad.pool_from_pulse(p)
    assert isinstance(mp, MarketPool)
    assert mp.market == "bsc" and mp.dex == "pancakeswap_v2"
    assert mp.pool == SKYAI_POOL and mp.quote_symbol == "WBNB"


# ── enrich / probe / screen ─────────────────────────────────────────────────

def test_enrich_bsc_preserves_gecko_dex(monkeypatch):
    pair = {
        "chainId": "bsc", "dexId": "pancakeswap",
        "pairAddress": SKYAI_POOL,
        "baseToken": {"address": SKYAI_MINT, "name": "SKYAI", "symbol": "SKYAI"},
        "quoteToken": {"address": BSC_WBNB, "name": "WBNB", "symbol": "WBNB"},
        "priceUsd": "0.0604", "priceNative": "0.0001368",
        "marketCap": 59666185, "fdv": 59666185,
        "liquidity": {"usd": 5718131},
        "volume": {"h1": 3469641, "m5": 374518},
        "txns": {"h1": {"buys": 4000, "sells": 2534},
                 "m5": {"buys": 450, "sells": 270}},
        "priceChange": {"h1": 5.0, "m5": 0.5},
        "pairCreatedAt": 1740000000000,
    }

    async def fake_fetch(cfg_arg, addr, session=None):
        return pair

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fake_fetch)
    pool = MarketPool(market="bsc", mint=SKYAI_MINT, pool=SKYAI_POOL,
                      dex="pancakeswap_v2", quote_symbol="WBNB",
                      quote_mint=BSC_WBNB)
    out = run(evm_discovery.enrich_evm_pool(BSC_CONFIG, pool))
    assert out is not None
    assert out.dex == "pancakeswap_v2"       # Gecko id preserved
    assert out.market_cap_usd == 59666185.0
    assert out.liquidity_usd == 5718131.0
    assert out.volume_5m == 374518.0
    assert out.swaps_1h == 6534 and out.swaps_5m == 720
    assert out.extra["quote_usd"] == pytest.approx(0.0604 / 0.0001368, rel=1e-3)


def test_probe_evaluation_bsc_rows():
    rows = []
    for i in range(40):
        rows.append({
            "attributes": {
                "tx_from_address": f"0x{i % 25:040x}",
                "volume_in_usd": "10", "kind": "buy" if i % 2 == 0 else "sell",
            }
        })
    res = evm_discovery.evaluate_evm_trades(BSC_CONFIG, rows)
    assert res["ok"] is True and res["features"]["swaps"] == 40
    thin = evm_discovery.evaluate_evm_trades(BSC_CONFIG, rows[:10])
    assert thin["ok"] is False and thin["reason"] == "thin_tape_10"


def test_screen_goplus_holders_fallback_and_pool_exclusion(monkeypatch):
    acfg = SimpleNamespace(min_holders=100, max_top10_holder_rate=0.35,
                           organic_screen_max_dev_hold_pct=0.12,
                           max_buy_sell_tax_pct=5.0)
    payload = {"code": 200, "result": {SKYAI_MINT.lower(): {
        "is_honeypot": "0", "buy_tax": "0", "sell_tax": "0",
        "holder_count": "99291",
        "creator_address": "0x" + "ab" * 20, "creator_percent": "0.0",
        "is_mintable": "0", "can_take_back_ownership": "0",
        "holders": [
            {"address": SKYAI_POOL, "tag": "PancakeV2", "percent": "0.90"},
            {"address": "0x" + "01" * 20, "percent": "0.10"},
            {"address": "0x" + "02" * 20, "percent": "0.08"},
        ],
        "lp_holders": [{"percent": "0.99", "is_locked": 1}],
    }}}

    async def fake_get(url, session=None, timeout=8.0):
        return payload

    monkeypatch.setattr(evm_screen, "_get_json", fake_get)
    pool = MarketPool(market="bsc", mint=SKYAI_MINT, pool=SKYAI_POOL)
    ok, reason, feats = run(evm_screen.screen_evm_token(
        BSC_CONFIG, pool, adapter_cfg=acfg))
    assert ok is True and reason == ""
    assert feats["source"] == "goplus" and feats["holders"] == 99291
    # pool (0.90) excluded; top10 = 0.10 + 0.08
    assert feats["top10_pct"] == pytest.approx(0.18)


# ── resolution / execution wiring ───────────────────────────────────────────

def test_adapter_resolve_bsc_v2_mocked(monkeypatch):
    import markets.evm.adapter as evm_adapter
    gecko_pools = [{
        "dex": "pancakeswap_v2", "pool": SKYAI_POOL, "address": SKYAI_POOL,
        "fee_tier": None,
        "base_token": SKYAI_MINT, "quote_token": BSC_WBNB,
        "name": "SKYAI / WBNB", "symbol": "SKYAI", "quote_symbol": "WBNB",
        "created_at": 1740000000.0,
        "fdv_usd": 59666185.0, "liquidity_usd": 5718131.0,
        "volume_1h": 3469641.0, "volume_5m": 374518.0,
        "swaps_1h": 6534, "swaps_5m": 720, "unique_traders_1h": 0,
        "price_change_1h": 5.0, "price_change_5m": 0.5,
    }]
    ds_pair = {
        "chainId": "bsc", "dexId": "pancakeswap", "pairAddress": SKYAI_POOL,
        "baseToken": {"address": SKYAI_MINT, "name": "SKYAI", "symbol": "SKYAI"},
        "quoteToken": {"address": BSC_WBNB, "name": "WBNB", "symbol": "WBNB"},
        "priceUsd": "0.0604", "priceNative": "0.0001368",
        "marketCap": 59666185, "fdv": 59666185,
        "liquidity": {"usd": 5718131},
        "volume": {"h1": 3469641, "m5": 374518},
        "txns": {"h1": {"buys": 4000, "sells": 2534},
                 "m5": {"buys": 450, "sells": 270}},
        "priceChange": {"h1": 5.0, "m5": 0.5},
        "pairCreatedAt": 1740000000000,
    }

    async def fake_gecko_pools(cfg, token_address, **kw):
        return gecko_pools

    async def fake_fetch(cfg_arg, addr, session=None):
        return ds_pair

    async def fake_token_usd(cfg, token, symbol="", session=None):
        return 441.68 if token.lower() == BSC_WBNB.lower() else 1.0

    async def fake_native_usd(cfg, session=None):
        return 441.68

    async def fake_decimals(token, symbol=""):
        return 18

    monkeypatch.setattr(evm_adapter, "fetch_gecko_token_pools", fake_gecko_pools)
    monkeypatch.setattr(evm_adapter, "fetch_ds_pair", fake_fetch)
    monkeypatch.setattr(evm_adapter, "token_usd_price", fake_token_usd)
    monkeypatch.setattr(evm_adapter, "native_usd_price", fake_native_usd)
    ad = get_market("bsc")
    monkeypatch.setattr(ad, "_decimals_for", fake_decimals)
    ti = run(ad.resolve(SKYAI_MINT))
    assert ti is not None
    assert ti["mint"].lower() == SKYAI_MINT.lower()
    assert ti["pair_address"] == SKYAI_POOL
    assert ti["dex"] == "pancakeswap_v2"
    assert ti["quote_symbol"] == "WBNB"
    assert ti["quote_token"].lower() == BSC_WBNB.lower()
    assert ti["base_decimals"] == 18 and ti["quote_decimals"] == 18
    q_usd = 0.0604 / 0.0001368  # pair priceUsd / priceNative = USD per WBNB
    assert ti["price"] == pytest.approx(0.0604 / q_usd, rel=1e-3)
    assert ti["market_cap_usd"] == 59666185.0
    assert ti["quote_usd"] == pytest.approx(q_usd)
    assert ti["native_usd"] == pytest.approx(q_usd)
    # Router wiring exists for the resolved dex.
    assert ti["dex"] in BSC_CONFIG.routers


def test_execution_adapter_construction():
    ad = get_market("bsc")
    signer = ad.create_signer("0x" + "11" * 32)
    assert signer.pubkey().startswith("0x") and len(signer.pubkey()) == 42
    ex = ad.execution_adapter(signer, {
        "mint": SKYAI_MINT, "pair_address": SKYAI_POOL,
        "dex": "pancakeswap_v2", "quote_token": BSC_WBNB,
        "quote_symbol": "WBNB", "quote_decimals": 18,
        "base_decimals": 18, "quote_is_native": True,
        "quote_usd": 441.68, "native_usd": 441.68,
    })
    from markets.evm.execution import EvmExecutionAdapter
    assert isinstance(ex, EvmExecutionAdapter)


# ── optional live smoke (read-only; no keys/trades) ─────────────────────────

@pytest.mark.skipif(not os.environ.get("RUN_LIVE_MARKET_SMOKE"),
                    reason="set RUN_LIVE_MARKET_SMOKE=1 for live network smoke")
def test_live_smoke_bsc_resolve_enrich_stream():
    ad = get_market("bsc")

    async def go():
        ti = await ad.resolve(SKYAI_MINT)
        assert ti is not None and ti["pair_address"]
        pool = MarketPool(market="bsc", mint=ti["mint"],
                          pool=ti["pair_address"],
                          quote_mint=ti.get("quote_token", ""),
                          quote_symbol=ti.get("quote_symbol", ""),
                          dex=ti["dex"], network="bsc")
        en = await ad.enrich(pool)
        assert en is not None and en.market_cap_usd > 0 and en.liquidity_usd > 0
        stream = ad.stream_client(ti, "1s")
        got = []

        async def grab():
            async for tr in stream.stream():
                got.append(tr)
                if len(got) >= 2:
                    break
            stream.stop()

        try:
            await asyncio.wait_for(grab(), timeout=45.0)
        finally:
            stream.stop()
        assert got, "no trades decoded in 45s"
        for tr in got:
            assert tr["price"] > 0 and tr["sol_amount"] > 0
            assert tr["tx_type"] in ("buy", "sell")
            assert tr["tx_hash"].startswith("0x")
        print("live smoke trades:", got[:2])

    run(go())
