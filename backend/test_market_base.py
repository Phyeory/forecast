"""Hermetic + opt-in live tests for the Base memecoin market pipeline.

Normal run (no network):
    cd backend && python -m pytest test_market_base.py -q

Live read-only smoke (discovery / enrich / probe / tape only, no keys/trades):
    RUN_LIVE_MARKET_SMOKE=1 python -m pytest test_market_base.py -q -k smoke -s
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

import pytest
from eth_abi import encode as abi_encode
from eth_utils import keccak

import markets
from markets.base import MarketPool
from markets.base_chain.adapter import (
    BaseMarketAdapter,
    fee_tier_from_pool_name,
    v4_pool_key_params,
)
from markets.base_chain.config import (
    BASE_CONFIG,
    BASE_USDC,
    BASE_WETH,
)
from markets.evm import discovery as evm_discovery
from markets.evm import screen as evm_screen
from markets.evm.adapter import EvmMarketAdapter
from markets.evm.execution import EvmExecutionAdapter, EvmSigner
from markets.evm.tape import EvmTapeClient
import pulse

ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
ZERO = "0x" + "00" * 20
BASE_MINT = "0x" + "11" * 20
V3_BASE = "0x" + "33" * 20
V3_POOL = "0x" + "44" * 20
V4_BASE = "0x" + "35" * 20
V4_POOL = "0x" + "ab" * 32
TRADER = "0x" + "44" * 20

# Real Base fixtures verified live 2026-12-22 (read-only).
O_MINT = "0x182FA643E5f29d5EcA75e7b9CF9336A3fe4620b2"
O_V4_POOL = ("0xfddc2b09d89893293f61c40feb8bca5ef63225a4"
             "00d27676745d7502a644c00c")
O_V3_POOL = "0x1E8A70d90Ef9763B2AacA3B5a2222d7749c35f7A"

_RUN_LIVE_SMOKE = bool(os.environ.get("RUN_LIVE_MARKET_SMOKE"))
_LIVE_SKIP = pytest.mark.skipif(
    not _RUN_LIVE_SMOKE,
    reason="set RUN_LIVE_MARKET_SMOKE=1 to run read-only live Base smoke tests",
)


def run(coro):
    return asyncio.run(coro)


def make_v4_pool_id(base_token: str, quote_token: str, fee: int,
                    tick_spacing: int, hooks: str = ZERO) -> str:
    c0, c1 = sorted([base_token.lower(), quote_token.lower()])
    raw = abi_encode(
        ["address", "address", "uint24", "int24", "address"],
        [c0, c1, int(fee), int(tick_spacing), hooks])
    return "0x" + keccak(raw).hex()


# ── registry auto-discovery ──────────────────────────────────────────────────

def test_registry_auto_discovers_base_adapter():
    adapter = markets.get_market("base")
    assert isinstance(adapter, BaseMarketAdapter)
    assert isinstance(adapter, EvmMarketAdapter)
    spec = adapter.spec
    assert spec.id == "base"
    assert spec.label == "Base memecoins (Uniswap / Aerodrome)"
    assert spec.chain == "base"
    assert spec.chain_id == 8453
    assert spec.quote_symbol == "ETH"
    assert spec.native_symbol == "ETH"
    assert spec.ui_tab == "execution" and spec.kind == "memecoin"
    assert spec.supports_autofeed is True
    assert spec.supports_recorder is True
    assert spec.supports_live is True
    assert spec.explorer == "https://basescan.org/tx"
    assert adapter.candidate_key("0xAbC") == "base:0xAbC"
    # other markets keep their own namespace
    assert adapter.candidate_key("0xAbC") != markets.get_market(
        "pumpfun").candidate_key("0xAbC")
    assert adapter.validate_address(BASE_MINT)
    assert adapter.validate_address("0xAbCdEf0123456789abcdef0123456789ABCDEF01")
    assert not adapter.validate_address("0x1234")
    assert not adapter.validate_address("")


# ── config sanity ────────────────────────────────────────────────────────────

def test_base_config_addresses_routers_and_rpc_ordering():
    cfg = BASE_CONFIG
    assert cfg.market_id == "base"
    assert cfg.chain == "base" and cfg.network == "base"
    assert cfg.chain_id == 8453
    assert cfg.goplus_chain_id == 8453
    assert cfg.native_symbol == "ETH"
    assert cfg.canonical_quote_symbol() == "ETH"

    assert cfg.dex_ids
    for required in ("uniswap-v4-base", "uniswap-v3-base",
                     "aero-slipstream-base", "aerodrome-base",
                     "pancakeswap-v3-base"):
        assert required in cfg.dex_ids
    assert "aerodrome-slipstream-3" in cfg.dex_ids

    assert cfg.wrapped_native == BASE_WETH
    assert ADDR_RE.match(cfg.wrapped_native)
    assert cfg.pool_manager and ADDR_RE.match(cfg.pool_manager)
    assert cfg.explorer == "https://basescan.org/tx"

    expected_routers = {
        "uniswap-v3-base": "0x2626664c2603336E57B271c5C0b26F421741e481",
        "uniswap-v4-base": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
        "pancakeswap-v3-base": "0x678Aa4bF4E210cf2166753e054d5b7c31cc7fa86",
    }
    for dex, addr in expected_routers.items():
        assert dex in cfg.routers
        spec = cfg.routers[dex]
        assert spec.get("router") == addr
        assert ADDR_RE.match(spec["router"])
    assert cfg.routers["uniswap-v3-base"]["kind"] == "v3"
    assert cfg.routers["uniswap-v4-base"]["kind"] == "v4"
    assert cfg.routers["pancakeswap-v3-base"]["kind"] == "v3"

    # Every router entry that declares an address must be 0x+40 hex.
    for dex, spec in cfg.routers.items():
        if "router" in spec:
            assert ADDR_RE.match(spec["router"]), dex

    # Slipstream pools emit the v3 Swap event; kind must be v3 for tape
    # decoding, and there must be NO router (execution raises missing).
    for dex in ("aero-slipstream-base", "aerodrome-slipstream",
                "aerodrome-slipstream-2", "aerodrome-slipstream-3"):
        assert dex in cfg.routers
        assert cfg.routers[dex].get("kind") == "v3"
        assert not cfg.routers[dex].get("router")

    # publicnode must stay first (mainnet.base.org 429s on eth_getLogs).
    assert cfg.rpc_urls[0] == "https://base-rpc.publicnode.com"
    assert len(cfg.rpc_urls) == len(set(cfg.rpc_urls))
    assert all(u.startswith("https://") for u in cfg.rpc_urls)


def test_fee_tier_helpers_and_v4_pool_key_matching():
    assert fee_tier_from_pool_name("O / USDC 0.05%") == 500
    assert fee_tier_from_pool_name("GEN / USDC 0.01%") == 100
    assert fee_tier_from_pool_name("DRB / WETH 1%") == 10000
    assert fee_tier_from_pool_name("O / USDC") is None
    assert fee_tier_from_pool_name("") is None

    # Real Base O/USDC v4 pool: pool id encodes fee=0, tickSpacing=1.
    params = v4_pool_key_params(O_V4_POOL, O_MINT, BASE_USDC)
    assert params == {"fee": 0, "tick_spacing": 1, "hooks": ZERO}

    # Synthetic standard tier matches; native-ETH zero currency also matches.
    vid = make_v4_pool_id(V4_BASE, BASE_USDC, 3000, 60)
    assert v4_pool_key_params(vid, V4_BASE, BASE_USDC) == {
        "fee": 3000, "tick_spacing": 60, "hooks": ZERO}
    native_id = make_v4_pool_id(V4_BASE, ZERO, 500, 10)
    assert v4_pool_key_params(
        native_id, V4_BASE, BASE_WETH, quote_is_native=True,
        wrapped_native=BASE_WETH) == {
        "fee": 500, "tick_spacing": 10, "hooks": ZERO}
    assert v4_pool_key_params("0x1234", V4_BASE, BASE_USDC) is None


# ── pulse parse + adapter.pool_from_pulse ────────────────────────────────────

def _gecko_new_pools_payload():
    v4_pool = O_V4_POOL
    aero_pool = "0x" + "22" * 20
    gen_mint = "0x" + "34" * 20
    return {
        "data": [
            {
                "id": f"base_{v4_pool}",
                "type": "pool",
                "attributes": {
                    "address": v4_pool,
                    "name": "O / USDC",
                    "pool_created_at": "2026-12-21T10:00:00Z",
                    "fdv_usd": "5000000",
                    "reserve_in_usd": "220000",
                    "volume_usd": {"h1": "120000", "m5": "8000"},
                    "price_change_percentage": {"h1": "12.5", "m5": "1.2"},
                    "transactions": {
                        "h1": {"buys": 60, "sells": 40,
                               "unique_traders": 55},
                        "m5": {"buys": 8, "sells": 5},
                    },
                },
                "relationships": {
                    "dex": {"data": {"id": "uniswap-v4-base"}},
                    "base_token": {"data": {"id": f"base_{O_MINT}"}},
                    "quote_token": {"data": {"id": f"base_{BASE_USDC}"}},
                },
            },
            {
                "id": f"base_{aero_pool}",
                "type": "pool",
                "attributes": {
                    "address": aero_pool,
                    "name": "GEN / WETH 0.3%",
                    "pool_created_at": "2026-12-20T06:00:00Z",
                    "fdv_usd": "9000000",
                    "reserve_in_usd": "850000",
                    "volume_usd": {"h1": "500000", "m5": "30000"},
                    "price_change_percentage": {"h1": "5.0", "m5": "-1.0"},
                    "transactions": {
                        "h1": {"buys": 300, "sells": 200,
                               "unique_traders": 120},
                        "m5": {"buys": 20, "sells": 10},
                    },
                },
                "relationships": {
                    "dex": {"data": {"id": "aero-slipstream-base"}},
                    "base_token": {"data": {"id": f"base_{gen_mint}"}},
                    "quote_token": {"data": {"id": f"base_{BASE_WETH}"}},
                },
            },
            {
                # not in BASE_CONFIG.dex_ids -> must be filtered out
                "id": "base_0x" + "99" * 20,
                "type": "pool",
                "attributes": {
                    "address": "0x" + "99" * 20,
                    "name": "BAD / SOL",
                    "pool_created_at": "2026-12-21T10:00:00Z",
                    "fdv_usd": "99999", "reserve_in_usd": "1000",
                    "volume_usd": {"h1": "1", "m5": "1"},
                },
                "relationships": {
                    "dex": {"data": {"id": "pumpswap"}},
                    "base_token": {"data": {"id": "base_0x" + "98" * 20}},
                    "quote_token": {"data": {"id": "base_0x" + "97" * 20}},
                },
            },
        ]
    }


def test_pulse_parse_base_new_pools_and_pool_from_pulse():
    payload = _gecko_new_pools_payload()
    rows = pulse.parse_pools_payload(
        payload, "gecko_new_pool", network="base",
        dex_ids=BASE_CONFIG.dex_ids, market="base")
    assert len(rows) == 2
    by_dex = {p.dex: p for p in rows}
    assert set(by_dex) == {"uniswap-v4-base", "aero-slipstream-base"}

    v4 = by_dex["uniswap-v4-base"]
    assert v4.mint == O_MINT and v4.pool == O_V4_POOL
    assert v4.quote_mint == BASE_USDC and v4.quote_symbol == "USDC"
    assert v4.network == "base" and v4.market == "base"
    assert v4.fdv_usd == 5_000_000.0 and v4.liquidity_usd == 220_000.0
    assert v4.volume_1h == 120_000.0 and v4.volume_5m == 8_000.0
    assert v4.swaps_1h == 100 and v4.swaps_5m == 13
    assert v4.unique_traders_1h == 55
    assert v4.price_change_1h == 12.5 and v4.price_change_5m == 1.2
    assert v4.created_at > 0

    aero = by_dex["aero-slipstream-base"]
    assert aero.mint == "0x" + "34" * 20
    assert aero.quote_mint == BASE_WETH and aero.quote_symbol == "WETH"
    assert aero.liquidity_usd == 850_000.0
    assert aero.volume_5m == 30_000.0 and aero.swaps_5m == 30
    assert aero.unique_traders_1h == 120

    adapter = BaseMarketAdapter()
    pools = [adapter.pool_from_pulse(p) for p in rows]
    assert all(isinstance(p, MarketPool) for p in pools)
    mp_v4, mp_aero = pools
    assert mp_v4.market == "base" and mp_v4.network == "base"
    assert mp_v4.mint == O_MINT and mp_v4.pool == O_V4_POOL
    assert mp_v4.quote_mint == BASE_USDC and mp_v4.quote_symbol == "USDC"
    assert mp_v4.dex == "uniswap-v4-base"
    assert mp_v4.market_cap_usd == 5_000_000.0
    assert mp_v4.liquidity_usd == 220_000.0
    assert mp_v4.volume_5m == 8_000.0 and mp_v4.swaps_5m == 13
    assert mp_aero.dex == "aero-slipstream-base"
    assert mp_aero.quote_symbol == "WETH"


# ── enrich ───────────────────────────────────────────────────────────────────

def _ds_v4_pair(**over):
    pair = {
        "chainId": "base",
        "dexId": "uniswap",
        "pairAddress": O_V4_POOL,
        "baseToken": {"address": O_MINT, "name": "o1.exchange", "symbol": "O"},
        "quoteToken": {"address": BASE_USDC, "name": "USD Coin",
                       "symbol": "USDC"},
        "priceUsd": "0.3233",
        "priceNative": "0.3233",
        "marketCap": 55_000_000,
        "fdv": 320_000_000,
        "liquidity": {"usd": 221000},
        "volume": {"h1": 122000, "m5": 4200},
        "txns": {"h1": {"buys": 800, "sells": 600},
                 "m5": {"buys": 30, "sells": 12}},
        "priceChange": {"h1": -3.13, "m5": 0.1},
        "pairCreatedAt": 1797638157000,
        "labels": ["v4"],
    }
    pair.update(over)
    return pair


def test_enrich_preserves_gecko_dex_and_fills_base_metrics(monkeypatch):
    adapter = BaseMarketAdapter()
    pair = _ds_v4_pair()

    async def fake_fetch_ds(cfg, addr, session=None):
        assert cfg is BASE_CONFIG
        assert addr in (O_V4_POOL, O_MINT)
        return pair

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fake_fetch_ds)
    pool = MarketPool(
        market="base", mint=O_MINT, pool=O_V4_POOL,
        dex="uniswap-v4-base", quote_symbol="USDC", quote_mint="",
        extra={"keep": 1})
    out = run(adapter.enrich(pool))
    assert out is not None
    assert out.dex == "uniswap-v4-base"       # Gecko id preserved
    assert out.market == "base" and out.mint == O_MINT
    assert out.pool == O_V4_POOL
    assert out.quote_mint == BASE_USDC and out.quote_symbol == "USDC"
    assert out.market_cap_usd == 55_000_000.0
    assert out.fdv_usd == 320_000_000.0
    assert out.liquidity_usd == 221000.0
    assert out.volume_1h == 122000.0 and out.volume_5m == 4200.0
    assert out.swaps_1h == 1400 and out.swaps_5m == 42
    assert out.price_change_1h == -3.13 and out.price_change_5m == 0.1
    assert out.created_at == 1797638157.0
    assert out.extra["keep"] == 1
    assert out.extra["quote_usd"] == pytest.approx(1.0)
    assert out.extra["price_usd"] == pytest.approx(0.3233)

    async def fail_fetch(*a, **k):
        return None

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fail_fetch)
    assert run(adapter.enrich(pool)) is None


# ── probe ────────────────────────────────────────────────────────────────────

def _gecko_trade_rows(n=40, wallets=25, volume=10.0):
    return [{"attributes": {
        "tx_from_address": f"0x{i % wallets:040x}",
        "volume_in_usd": str(volume),
        "kind": "buy" if i % 2 == 0 else "sell",
        "block_number": i + 1,
    }} for i in range(n)]


def test_evaluate_evm_trades_pass_and_rejects():
    cfg = BASE_CONFIG
    ok = evm_discovery.evaluate_evm_trades(cfg, _gecko_trade_rows())
    assert ok["ok"] is True and ok["reason"] == ""
    f = ok["features"]
    assert f["swaps"] == 40 and f["distinct_traders"] == 25
    assert f["median_trade_usd"] == pytest.approx(10.0)
    assert f["buy_share"] == pytest.approx(0.5)
    assert f["dust_share"] == 0.0

    thin = evm_discovery.evaluate_evm_trades(cfg, _gecko_trade_rows(n=10))
    assert thin["ok"] is False and thin["reason"] == "thin_tape_10"

    dust = evm_discovery.evaluate_evm_trades(
        cfg, _gecko_trade_rows(n=30, volume=0.5))
    assert dust["ok"] is False and dust["reason"].startswith("dust_farm_")

    single = evm_discovery.evaluate_evm_trades(
        cfg, _gecko_trade_rows(wallets=5))
    assert single["ok"] is False
    assert single["reason"] == "single_actor_tape_5wallets"


def test_adapter_probe_uses_gecko_trades():
    evm_discovery._PROBE_CACHE.clear()
    adapter = BaseMarketAdapter()

    class FakeGecko:
        async def pool_trades(self, pool_address, min_volume_usd=0.0,
                              limit=300):
            return _gecko_trade_rows()

    pool = MarketPool(market="base", mint=O_MINT, pool="0x" + "5a" * 20)
    adapter._discovery_client = FakeGecko()
    res = run(adapter.probe(pool))
    evm_discovery._PROBE_CACHE.clear()
    assert res["ok"] is True and res["reason"] == ""
    assert res["features"]["swaps"] == 40


# ── screen ───────────────────────────────────────────────────────────────────

def _goplus_payload(mint, **row_over):
    row = {
        "is_honeypot": "0",
        "buy_tax": "0.01",
        "sell_tax": "0.02",
        "holder_count": "14390",
        "top10_holders": [{"percent": "0.05"}, {"percent": "0.10"}],
        "creator_percent": "0.05",
        "creator_address": "0x" + "77" * 20,
        "is_mintable": "0",
        "can_take_back_ownership": "0",
        "lp_holders": [{"percent": "0.9", "is_locked": "1"}],
    }
    row.update(row_over)
    return {"code": 200, "result": {mint.lower(): row}}


class _FailingRpc:
    async def get_code(self, address, block="latest"):
        raise RuntimeError("rpc unavailable")

    async def block_number(self):
        raise RuntimeError("rpc unavailable")


def test_screen_goplus_clean_honeypot_and_unavailable(monkeypatch):
    adapter = BaseMarketAdapter()
    pool = MarketPool(market="base", mint=O_MINT, pool=O_V4_POOL)
    seen_urls = []

    async def clean_get(url, session=None, timeout=8.0):
        seen_urls.append(url)
        return _goplus_payload(O_MINT)

    monkeypatch.setattr(evm_screen, "_get_json", clean_get)
    ok, reason, feats = run(adapter.screen(pool))
    assert ok is True and reason == ""
    assert feats["source"] == "goplus"
    assert feats["holders"] == 14390
    assert feats["top10_pct"] == pytest.approx(0.15)
    assert feats["creator"] == "0x" + "77" * 20
    assert feats["creator_pct"] == pytest.approx(0.05)
    assert feats["buy_tax"] == pytest.approx(1.0)
    assert feats["sell_tax"] == pytest.approx(2.0)
    assert feats["is_honeypot"] is False
    assert feats["renounced_mint"] is True
    assert feats["renounced_freeze"] is True
    assert feats["lp_locked_pct"] == pytest.approx(0.9)
    assert seen_urls and "8453" in seen_urls[0]
    assert O_MINT.lower() in seen_urls[0].lower()

    evm_screen._GOPLUS_CACHE.clear()
    async def hp_get(url, session=None, timeout=8.0):
        return _goplus_payload(O_MINT, is_honeypot="1")

    monkeypatch.setattr(evm_screen, "_get_json", hp_get)
    ok, reason, feats = run(adapter.screen(pool))
    assert ok is False and reason == "honeypot"
    assert feats["is_honeypot"] is True

    # GoPlus unavailable + RPC unavailable → fail-closed.
    evm_screen._GOPLUS_CACHE.clear()
    async def none_get(url, session=None, timeout=8.0):
        return None

    monkeypatch.setattr(evm_screen, "_get_json", none_get)
    adapter._rpc_inst = _FailingRpc()
    ok, reason, feats = run(adapter.screen(pool))
    assert ok is False and reason == "screen_unavailable" and feats == {}


# ── resolve ──────────────────────────────────────────────────────────────────

class _FakeGeckoClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, params))
        return self.payload


def _gecko_token_pools_payload(pool, base_token, quote_token, name, dex,
                               fdv="1200000", reserve="220000",
                               vol_h1="122000", vol_m5="4200",
                               tx_buys=800, tx_sells=600,
                               unique=300, pc_h1="-3.13", pc_m5="0.1"):
    return {"data": [{
        "id": f"base_{pool}",
        "type": "pool",
        "attributes": {
            "address": pool,
            "name": name,
            "pool_created_at": "2026-12-20T00:00:00Z",
            "fdv_usd": fdv,
            "reserve_in_usd": reserve,
            "volume_usd": {"h1": vol_h1, "m5": vol_m5},
            "price_change_percentage": {"h1": pc_h1, "m5": pc_m5},
            "transactions": {
                "h1": {"buys": tx_buys, "sells": tx_sells,
                       "unique_traders": unique},
                "m5": {"buys": 30, "sells": 12},
            },
        },
        "relationships": {
            "dex": {"data": {"id": dex}},
            "base_token": {"data": {"id": f"base_{base_token}"}},
            "quote_token": {"data": {"id": f"base_{quote_token}"}},
        },
    }]}


def _patch_resolve_network(monkeypatch, adapter, pool_by_token,
                           ds_pair_by_addr, fee_fallback=500):
    """Patch all network edges of resolve with scripted fixtures."""
    import markets.evm.adapter as evm_adapter

    calls = {"fee": []}

    async def fake_ds(cfg, addr, session=None):
        if addr in ds_pair_by_addr:
            return ds_pair_by_addr[addr]
        # pool-first lookup then user input
        for pair in ds_pair_by_addr.values():
            if addr.lower() in (str(pair.get("pairAddress") or "").lower(),
                                str((pair.get("baseToken") or {}).get("address")
                                    or "").lower()):
                return pair
        return None

    async def fake_erc20_info(rpc, token):
        tok = str(token or "").lower()
        if tok == BASE_USDC.lower():
            return {"decimals": 6, "symbol": "USDC", "total_supply": 10**15}
        return {"decimals": 18, "symbol": "TEST", "total_supply": 10**27}

    async def fake_native_usd(cfg, session=None):
        return 2000.0

    async def fake_token_usd(cfg, token, symbol="", session=None):
        return 1.0

    async def fake_fee(pool_addr):
        calls["fee"].append(str(pool_addr))
        return fee_fallback

    monkeypatch.setattr(evm_adapter, "fetch_ds_pair", fake_ds)
    monkeypatch.setattr(evm_adapter, "erc20_info", fake_erc20_info)
    monkeypatch.setattr(evm_adapter, "native_usd_price", fake_native_usd)
    monkeypatch.setattr(evm_adapter, "token_usd_price", fake_token_usd)
    adapter._onchain_pool_fee = fake_fee
    adapter._discovery_client = _FakeGeckoClient(None)
    return calls


class _RoutingGeckoClient:
    """Fake Gecko client returning a payload based on the token in the path."""

    def __init__(self, payload_by_token):
        self.payload_by_token = payload_by_token
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, params))
        for token, payload in self.payload_by_token.items():
            if f"/tokens/{token}/pools" in path:
                return payload
        return None


def test_resolve_v4_and_v3_token_info(monkeypatch):
    adapter = BaseMarketAdapter()
    async def _no_oc_resolve(*_a, **_k):
        return None
    monkeypatch.setattr(adapter, "_resolve_onchain_v4", _no_oc_resolve)
    v4_fee, v4_ts = 3000, 60
    v4_pool = make_v4_pool_id(V4_BASE, BASE_USDC, v4_fee, v4_ts)
    v4_pair = {
        "chainId": "base", "dexId": "uniswap",
        "pairAddress": v4_pool,
        "baseToken": {"address": V4_BASE, "name": "Test V4",
                      "symbol": "TV4"},
        "quoteToken": {"address": BASE_USDC, "name": "USD Coin",
                       "symbol": "USDC"},
        "priceUsd": "0.05", "priceNative": "0.05",
        "marketCap": 1_200_000, "fdv": 1_500_000,
        "liquidity": {"usd": 220_000},
        "volume": {"h1": 122_000, "m5": 4_200},
        "txns": {"h1": {"buys": 800, "sells": 600},
                 "m5": {"buys": 30, "sells": 12}},
        "priceChange": {"h1": -3.13, "m5": 0.1},
        "pairCreatedAt": 1797638157000,
        "labels": ["v4"],
    }
    v3_pair = {
        "chainId": "base", "dexId": "uniswap",
        "pairAddress": V3_POOL,
        "baseToken": {"address": V3_BASE, "name": "Test V3",
                      "symbol": "TV3"},
        "quoteToken": {"address": BASE_USDC, "name": "USD Coin",
                       "symbol": "USDC"},
        "priceUsd": "0.05", "priceNative": "0.05",
        "marketCap": 800_000, "fdv": 900_000,
        "liquidity": {"usd": 30_000},
        "volume": {"h1": 14_000, "m5": 1_500},
        "txns": {"h1": {"buys": 500, "sells": 451},
                 "m5": {"buys": 20, "sells": 10}},
        "priceChange": {"h1": 0.86, "m5": 0.1},
        "pairCreatedAt": 1780000000000,
        "labels": ["v3"],
    }
    gecko_payloads = {
        V4_BASE: _gecko_token_pools_payload(
            v4_pool, V4_BASE, BASE_USDC, "Test V4 / USDC",
            "uniswap-v4-base", fdv="1500000", reserve="220000"),
        V3_BASE: _gecko_token_pools_payload(
            V3_POOL, V3_BASE, BASE_USDC, "Test V3 / USDC 0.05%",
            "uniswap-v3-base", fdv="900000", reserve="30000",
            vol_h1="14000", vol_m5="1500", tx_buys=500, tx_sells=451,
            unique=300, pc_h1="0.86", pc_m5="0.1"),
    }
    calls = _patch_resolve_network(
        monkeypatch, adapter,
        {V4_BASE: gecko_payloads[V4_BASE], V3_BASE: gecko_payloads[V3_BASE]},
        {v4_pool: v4_pair, V3_POOL: v3_pair})
    adapter._discovery_client = _RoutingGeckoClient(gecko_payloads)

    info4 = run(adapter.resolve(V4_BASE, pool=v4_pool))
    assert info4 is not None
    assert info4["mint"].lower() == V4_BASE.lower()
    assert info4["pair_address"].lower() == v4_pool.lower()
    assert len(info4["pool_id"]) == 66
    assert info4["pool_id"].lower() == v4_pool.lower()
    assert info4["dex"] == "uniswap-v4-base"
    assert info4["quote_token"].lower() == BASE_USDC.lower()
    assert info4["quote_symbol"] == "USDC"
    assert info4["quote_is_native"] is False
    assert info4["quote_decimals"] == 6 and info4["decimals"] == 18
    assert info4["fee_tier"] == 3000 and info4["tick_spacing"] == 60
    assert info4["price_usd"] == pytest.approx(0.05)
    assert info4["native_usd"] == pytest.approx(2000.0)
    assert info4["quote_usd"] == pytest.approx(1.0)
    # canonical native price: 0.05 USD / 2000 USD per ETH
    assert info4["price"] == pytest.approx(0.05 / 2000.0)
    assert info4["market_cap_usd"] == 1_200_000.0
    assert info4["liquidity_usd"] == 220_000.0
    assert info4["volume_1h"] == 122_000.0 and info4["volume_5m"] == 4_200.0
    assert info4["swaps_1h"] == 1400 and info4["swaps_5m"] == 42
    assert info4["price_change_1h"] == -3.13
    assert info4["price_change_5m"] == 0.1
    assert info4["token_name"] == "Test V4" and info4["token_symbol"] == "TV4"
    assert info4["_live_source"] == "evm_rpc"
    assert info4["market"] == "base" and info4["chain"] == "base"
    assert info4["chain_id"] == 8453
    assert calls["fee"] == []          # v4 fee came from pool-id matching

    info3 = run(adapter.resolve(V3_BASE, pool=V3_POOL))
    assert info3 is not None
    assert info3["mint"].lower() == V3_BASE.lower()
    assert info3["pair_address"].lower() == V3_POOL.lower()
    assert info3["pool_id"] == ""
    assert info3["dex"] == "uniswap-v3-base"
    assert info3["quote_token"].lower() == BASE_USDC.lower()
    assert info3["quote_symbol"] == "USDC"
    assert info3["quote_decimals"] == 6 and info3["decimals"] == 18
    # Gecko name suffix "0.05%" -> 500 (not the 3000 router default)
    assert info3["fee_tier"] == 500
    assert info3["price"] == pytest.approx(0.05 / 2000.0)
    assert info3["quote_usd"] == pytest.approx(1.0)
    assert info3["native_usd"] == pytest.approx(2000.0)
    assert info3["market_cap_usd"] == 800_000.0
    assert info3["liquidity_usd"] == 30_000.0
    assert info3["volume_5m"] == 1_500.0 and info3["swaps_5m"] == 30
    assert info3["token_symbol"] == "TV3"
    assert calls["fee"] == []          # fee parsed from Gecko pool name


def test_resolve_v3_fee_falls_back_to_onchain_fee_call(monkeypatch):
    adapter = BaseMarketAdapter()
    pair = {
        "chainId": "base", "dexId": "uniswap",
        "pairAddress": V3_POOL,
        "baseToken": {"address": V3_BASE, "name": "Test V3",
                      "symbol": "TV3"},
        "quoteToken": {"address": BASE_USDC, "name": "USD Coin",
                       "symbol": "USDC"},
        "priceUsd": "0.05", "priceNative": "0.05",
        "marketCap": 800_000, "fdv": 900_000,
        "liquidity": {"usd": 30_000},
        "volume": {"h1": 14_000, "m5": 1_500},
        "txns": {"h1": {"buys": 500, "sells": 451},
                 "m5": {"buys": 20, "sells": 10}},
        "priceChange": {"h1": 0.86, "m5": 0.1},
        "pairCreatedAt": 1780000000000,
        "labels": ["v3"],             # no fee label → router default 3000
    }
    # Gecko pool name has no fee suffix → parser yields fee_tier None.
    payload = _gecko_token_pools_payload(
        V3_POOL, V3_BASE, BASE_USDC, "Test V3 / USDC", "uniswap-v3-base",
        fdv="900000", reserve="30000", vol_h1="14000", vol_m5="1500",
        tx_buys=500, tx_sells=451, unique=300, pc_h1="0.86", pc_m5="0.1")
    calls = _patch_resolve_network(
        monkeypatch, adapter, {V3_BASE: payload}, {V3_POOL: pair},
        fee_fallback=100)
    adapter._discovery_client = _RoutingGeckoClient({V3_BASE: payload})
    info = run(adapter.resolve(V3_BASE, pool=V3_POOL))
    assert info is not None
    assert info["dex"] == "uniswap-v3-base"
    assert info["fee_tier"] == 100
    assert calls["fee"] == [V3_POOL.lower()]


# ── execution construction ───────────────────────────────────────────────────

def test_execution_signer_adapter_and_router_spec_lookup():
    adapter = BaseMarketAdapter()
    signer = adapter.create_signer("0x" + "11" * 32)
    assert isinstance(signer, EvmSigner)
    pub = signer.pubkey()
    assert isinstance(pub, str) and ADDR_RE.match(pub)
    assert pub == signer.address

    base_ti = {
        "mint": O_MINT, "quote_token": BASE_USDC, "quote_symbol": "USDC",
        "quote_decimals": 6, "decimals": 18, "quote_usd": 1.0,
        "native_usd": 2000.0,
    }

    ex3 = adapter.execution_adapter(
        signer, {**base_ti, "dex": "uniswap-v3-base", "fee_tier": 500})
    assert isinstance(ex3, EvmExecutionAdapter)
    spec3 = ex3._router_spec()
    assert spec3["kind"] == "v3"
    assert spec3["router"] == BASE_CONFIG.routers["uniswap-v3-base"]["router"]

    ex4 = adapter.execution_adapter(
        signer, {**base_ti, "dex": "uniswap-v4-base", "fee_tier": 3000,
                 "tick_spacing": 60})
    assert isinstance(ex4, EvmExecutionAdapter)
    spec4 = ex4._router_spec()
    assert spec4["kind"] == "v4"
    assert spec4["router"] == BASE_CONFIG.routers["uniswap-v4-base"]["router"]
    # resolved v4 params are exactly what the V4_SWAP encoder consumes
    assert ex4._v4_params(spec4) == (3000, 60, ZERO)

    # Aero Slipstream has a tape kind spec but NO router address → missing.
    ex_aero = adapter.execution_adapter(
        signer, {**base_ti, "dex": "aero-slipstream-base", "fee_tier": 100})
    with pytest.raises(RuntimeError) as ei:
        ex_aero._router_spec()
    assert "evm_router_address_missing" in str(ei.value)

    # Aero v2 dexes have no spec at all → not configured.
    ex_aero_v2 = adapter.execution_adapter(
        signer, {**base_ti, "dex": "aerodrome-base"})
    with pytest.raises(RuntimeError) as ei2:
        ex_aero_v2._router_spec()
    assert "evm_router_not_configured" in str(ei2.value)


# ── opt-in live smoke tests (read-only; no keys / no trades) ─────────────────

@_LIVE_SKIP
def test_live_smoke_resolve_enrich_probe_base():
    from pulse import GeckoPulseClient

    async def go():
        adapter = BaseMarketAdapter()
        client = GeckoPulseClient(
            min_interval_s=12.0, network="base",
            dex_ids=BASE_CONFIG.dex_ids, market="base")
        adapter._discovery_client = client
        try:
            info = await adapter.resolve(O_MINT, pool=O_V4_POOL)
            assert info is not None
            print("\n[live smoke] resolve O:", {
                k: info.get(k) for k in (
                    "mint", "dex", "pair_address", "pool_id", "quote_symbol",
                    "quote_decimals", "fee_tier", "tick_spacing", "price",
                    "price_usd", "quote_usd", "native_usd",
                    "market_cap_usd", "liquidity_usd",
                    "volume_1h", "volume_5m", "swaps_1h", "swaps_5m")})
            assert info["dex"] == "uniswap-v4-base"
            assert info["pool_id"].lower() == O_V4_POOL.lower()
            assert len(info["pool_id"]) == 66
            assert info["quote_symbol"] == "USDC"
            assert info["quote_decimals"] == 6 and info["decimals"] == 18
            assert info["fee_tier"] == 0 and info["tick_spacing"] == 1
            assert info["price"] > 0 and info["price_usd"] > 0
            assert info["quote_usd"] == pytest.approx(1.0)
            assert info["native_usd"] > 0
            assert info["market_cap_usd"] > 0 and info["liquidity_usd"] > 0

            pool = MarketPool(
                market="base", mint=info["mint"], pool=info["pair_address"],
                dex=info["dex"], quote_mint=info["quote_token"],
                quote_symbol=info["quote_symbol"],
                name=info.get("token_name", ""),
                symbol=info.get("token_symbol", ""),
                created_at=info.get("created_at", 0.0),
                extra={"fee_tier": info.get("fee_tier")})
            enriched = await adapter.enrich(pool)
            assert enriched is not None
            assert enriched.dex == "uniswap-v4-base"
            assert enriched.market_cap_usd > 0
            assert enriched.liquidity_usd > 0
            assert enriched.volume_1h > 0 and enriched.volume_5m > 0
            assert enriched.swaps_1h > 0
            print("[live smoke] enrich O:", {
                k: getattr(enriched, k) for k in (
                    "dex", "market_cap_usd", "liquidity_usd", "volume_1h",
                    "volume_5m", "swaps_1h", "swaps_5m",
                    "price_change_1h", "price_change_5m")},
                "extra=", enriched.extra)

            res = None
            for attempt in range(1, 5):
                res = await adapter.probe(pool)
                print(f"[live smoke] probe O attempt {attempt}:", res)
                if res.get("reason") != "probe_unavailable":
                    break
                await asyncio.sleep(15)
            assert res is not None
            assert res.get("reason") != "probe_unavailable"
            assert res["features"].get("swaps", 0) > 0
            assert res["ok"] is True, res

            # v3 path on the same token's 0.05% pool (fee from name/chain).
            info3 = await adapter.resolve(O_MINT, pool=O_V3_POOL)
            assert info3 is not None
            print("[live smoke] resolve O v3:", {
                k: info3.get(k) for k in (
                    "dex", "pair_address", "fee_tier", "price",
                    "quote_symbol", "quote_decimals", "native_usd")})
            assert info3["dex"] == "uniswap-v3-base"
            assert info3["pair_address"].lower() == O_V3_POOL.lower()
            assert info3["fee_tier"] == 500
            assert info3["quote_symbol"] == "USDC"
            assert info3["quote_decimals"] == 6
            assert info3["price"] > 0
        finally:
            await client.close()
            await adapter._rpc().close()

    run(go())


@_LIVE_SKIP
def test_live_smoke_tape_stream_base():
    from pulse import GeckoPulseClient

    async def go():
        adapter = BaseMarketAdapter()
        client = GeckoPulseClient(
            min_interval_s=12.0, network="base",
            dex_ids=BASE_CONFIG.dex_ids, market="base")
        adapter._discovery_client = client
        try:
            info = await adapter.resolve(O_MINT, pool=O_V4_POOL)
            assert info is not None and info["pool_id"].lower() == O_V4_POOL.lower()
            stream = adapter.stream_client(info, "1s")
            assert isinstance(stream, EvmTapeClient)
            trades = []
            gen = stream.stream()
            t0 = time.time()
            try:
                while len(trades) < 2 and time.time() - t0 < 60:
                    try:
                        trade = await asyncio.wait_for(
                            gen.__anext__(),
                            timeout=max(1.0, 60 - (time.time() - t0)))
                    except asyncio.TimeoutError:
                        break
                    trades.append(trade)
                    print("[live smoke] tape trade:", {
                        k: trade.get(k) for k in (
                            "tx_type", "price", "sol_amount", "token_amount",
                            "timestamp", "market_cap_usd", "pool_sol",
                            "tx_hash", "trader")})
            finally:
                stream.stop()
                try:
                    await gen.aclose()
                except Exception:
                    pass
            assert trades, (
                f"no trades decoded in 60s (last_error={stream.last_error!r})")
            for tr in trades:
                assert tr["tx_type"] in ("buy", "sell")
                assert tr["mint"].lower() == O_MINT.lower()
                assert tr["price"] > 0 and tr["token_amount"] > 0
                assert tr["sol_amount"] > 0
                assert tr["pool_sol"] > 0 and tr["market_cap_usd"] > 0
                assert tr["tx_hash"].startswith("0x") and len(tr["tx_hash"]) == 66
                assert tr["synthetic"] is False
                # canonical native units: quote volume = base amount × price
                assert tr["sol_amount"] == pytest.approx(
                    tr["token_amount"] * tr["price"], rel=1e-6)
        finally:
            await client.close()
            await adapter._rpc().close()

    run(go())
