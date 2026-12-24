"""Hermetic + optional live tests for the Robinhood Chain market pipeline.

Normal runs are fully offline (RPCs, GeckoTerminal and DexScreener are
scripted fakes).  Set ``RUN_LIVE_MARKET_SMOKE=1`` to run the read-only live
smoke test against Robinhood Chain (no keys, no trades).
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))

import pytest
from eth_abi import encode as abi_encode

import markets
import pulse
from markets.base import MarketPool, MarketSpec
from markets.evm import adapter as evm_adapter_mod
from markets.evm import discovery as evm_discovery
from markets.evm import screen as evm_screen
from markets.evm.dex import (
    TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE, TOPIC_V4_SWAP, decode_swap_log, resolve_pool_meta,
)
from markets.evm.discovery import evaluate_evm_trades
from markets.evm.execution import EvmExecutionAdapter, EvmSigner
from markets.evm.rpc import decode_abi, encode_call
from markets.evm.screen import (
    TOPIC_TRANSFER, reconstruct_holders_from_transfer_logs,
    screen_evm_token,
)
from markets.evm.tape import EvmTapeClient
from markets.robinhood.adapter import (
    RobinhoodMarketAdapter, TOPIC_V4_INITIALIZE, _RobinhoodTapeClient,
)
from markets.robinhood.config import (
    ROBINHOOD_CONFIG, ROBINHOOD_GECKO_MIN_INTERVAL_S, ROBINHOOD_USDG,
    ROBINHOOD_WETH,
)

ZERO = "0x" + "00" * 20
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

PONS = "0x39dbed3a2bd333467115de45665cc57f813c4571"
PONS_POOL_V3 = "0x10cc6bd38112cac182db90b6a71d8bb5939526ba"
PONS_POOL_V4_NATIVE = (
    "0x161ec2fa5447ca83d96db7b3f0c9401de3e62efcaeb8af7be98bde31a568a04d"
)
V4_POOL_ID = PONS_POOL_V4_NATIVE
UNIVERSAL_ROUTER = "0x6fF5693b99212Da76ad316178A184AB56D299b43"
PANCAKE_ROUTER = "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4"
POOL_MANAGER = "0x8366a39cc670b4001a1121b8f6a443a643e40951"
TRADER = "0x" + "44" * 20
CREATED_TS = 1_700_000_000
CREATED_ISO = "2023-11-14T22:13:20Z"


def run(coro):
    return asyncio.run(coro)


def pad_topic_addr(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower().replace("0x", "")


def _selector(sig: str) -> str:
    return encode_call(sig)[:10].lower()


class FakeRpc:
    """Scripted EVM RPC for Robinhood resolve / screen / tape tests."""

    def __init__(
        self,
        *,
        token0=None,
        token1=None,
        fee=3000,
        decimals=18,
        symbols=None,
        total_supply=1000 * 10**18,
        owner_word=None,
        code="0x6000",
        logs=None,
        transactions=None,
        block_num=1000,
        block_ts=None,
        fail_eth_call=False,
    ):
        self.token0 = token0
        self.token1 = token1
        self.fee = fee
        self.decimals = decimals
        self.symbols = dict(symbols or {})
        self.total_supply = total_supply
        self.owner_word = owner_word
        self.code = code
        self.logs = list(logs or [])
        self.transactions = dict(transactions or {})
        self.block_num = block_num
        self.block_ts = block_ts if block_ts is not None else CREATED_TS
        self.fail_eth_call = fail_eth_call
        self.log_calls = []
        self.eth_calls = []

    async def eth_call(self, to, data, block="latest"):
        self.eth_calls.append((to, data))
        if self.fail_eth_call:
            raise RuntimeError("rpc eth_call down")
        sel = data[:10].lower()
        if sel == _selector("token0()"):
            return abi_encode(["address"], [self.token0 or ZERO])
        if sel == _selector("token1()"):
            return abi_encode(["address"], [self.token1 or ZERO])
        if sel == _selector("fee()"):
            return abi_encode(["uint24"], [int(self.fee)])
        if sel == _selector("decimals()"):
            dec = (self.decimals.get(to.lower(), 18)
                   if isinstance(self.decimals, dict) else self.decimals)
            return abi_encode(["uint8"], [int(dec)])
        if sel == _selector("symbol()"):
            sym = self.symbols.get(to.lower(), "TKN")
            return abi_encode(["string"], [sym])
        if sel == _selector("totalSupply()"):
            return abi_encode(["uint256"], [int(self.total_supply)])
        if sel == _selector("owner()"):
            return self.owner_word if self.owner_word is not None else "0x"
        if sel == _selector("balanceOf(address)"):
            return abi_encode(["uint256"], [0])
        raise RuntimeError(f"FakeRpc unhandled selector {sel}")

    async def get_code(self, address, block="latest"):
        return self.code

    async def get_logs(self, address, topics, from_block, to_block):
        self.log_calls.append((address, topics, from_block, to_block))
        out = []
        for lg in self.logs:
            bn = lg.get("blockNumber", lg.get("block_number"))
            try:
                num = (int(str(bn), 16) if str(bn).startswith("0x")
                       else int(bn))
            except (TypeError, ValueError):
                num = 0
            if int(from_block) <= num <= int(to_block):
                out.append(lg)
        return out

    async def block_number(self):
        return self.block_num

    async def get_block(self, block):
        num = (int(str(block), 16) if str(block).startswith("0x")
               else int(block))
        ts = (self.block_ts(num) if callable(self.block_ts)
              else self.block_ts)
        return {"number": hex(num), "timestamp": hex(int(ts))}

    async def block_timestamp(self, block):
        blk = await self.get_block(block)
        return int(str(blk["timestamp"]), 16)

    async def get_transaction(self, tx_hash):
        return self.transactions.get(tx_hash)

    async def close(self):
        return None


class FakeGeckoGetClient:
    def __init__(self, payload):
        self.payload = payload
        self.paths = []

    async def get(self, path, params=None):
        self.paths.append((path, params))
        return self.payload


# ── registry / config ───────────────────────────────────────────────────────

def test_registry_robinhood_adapter_spec_and_candidate_key():
    adapter = markets.get_market("robinhood")
    assert isinstance(adapter, RobinhoodMarketAdapter)
    spec = adapter.spec
    assert isinstance(spec, MarketSpec)
    assert spec.id == "robinhood"
    assert spec.chain == "robinhood"
    assert spec.chain_id == 4663
    assert spec.quote_symbol == "ETH"
    assert spec.native_symbol == "ETH"
    assert spec.kind == "memecoin"
    assert spec.ui_tab == "execution"
    assert adapter.candidate_key("0xAbC") == "robinhood:0xAbC"
    # pumpfun keeps its historical bare mint key
    assert markets.get_market("pumpfun").candidate_key("0xAbC") == "0xAbC"


def test_config_addresses_and_router_mapping():
    cfg = ROBINHOOD_CONFIG
    assert cfg.chain == "robinhood" and cfg.chain_id == 4663
    assert cfg.network == "robinhood"
    assert cfg.market_id == "robinhood"
    assert cfg.quote_symbol == "ETH"
    assert cfg.canonical_quote_symbol() == "ETH"
    assert cfg.goplus_chain_id == 4663
    assert cfg.wrapped_native == ROBINHOOD_WETH
    assert cfg.wrapped_native.lower() == "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
    assert ROBINHOOD_USDG.lower() == "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
    assert ADDR_RE.match(cfg.wrapped_native)
    assert ADDR_RE.match(ROBINHOOD_USDG)
    assert ADDR_RE.match(cfg.pool_manager)
    assert cfg.pool_manager.lower() == POOL_MANAGER
    assert "robinhood" in cfg.explorer
    for dex in (
        "uniswap-v4-robinhood", "uniswap-v3-robinhood",
        "aero-slipstream-robinhood", "pancakeswap-v3-robinhood",
        "ramses-v3-robinhood", "uniswap-v2-robinhood",
    ):
        assert dex in cfg.dex_ids
    for spec in cfg.routers.values():
        assert ADDR_RE.match(spec["router"])

    v4 = cfg.routers["uniswap-v4-robinhood"]
    assert v4["kind"] == "v4"
    assert v4["router"].lower() == UNIVERSAL_ROUTER.lower()
    v3 = cfg.routers["uniswap-v3-robinhood"]
    assert v3["kind"] == "universal"          # Universal Router V3 commands
    assert v3["router"].lower() == UNIVERSAL_ROUTER.lower()
    assert v3["default_fee"] == 3000
    pc = cfg.routers["pancakeswap-v3-robinhood"]
    assert pc["kind"] == "v3"
    assert pc["router"].lower() == PANCAKE_ROUTER.lower()
    assert pc["default_fee"] == 2500
    for dex in ("aero-slipstream-robinhood", "ramses-v3-robinhood",
                "uniswap-v2-robinhood"):
        assert dex not in cfg.routers    # discovery/tape-only
    assert ROBINHOOD_GECKO_MIN_INTERVAL_S >= 3.0


# ── pulse parser / pool_from_pulse ──────────────────────────────────────────

def _gecko_item(pool, dex, base, quote, name, **attrs_over):
    attrs = {
        "address": pool,
        "name": name,
        "pool_created_at": CREATED_ISO,
        "fdv_usd": "94565327.5",
        "reserve_in_usd": "1485137.7",
        "volume_usd": {"h1": "3302.98", "m5": "100.5"},
        "price_change_percentage": {"h1": "0.5", "m5": "-0.2"},
        "transactions": {
            "h1": {"buys": 16, "sells": 12, "unique_traders": 16},
            "m5": {"buys": 2, "sells": 1},
        },
    }
    attrs.update(attrs_over)
    return {
        "id": f"robinhood_{pool}",
        "type": "pool",
        "attributes": attrs,
        "relationships": {
            "dex": {"data": {"id": dex}},
            "base_token": {"data": {"id": f"robinhood_{base}"}},
            "quote_token": {"data": {"id": f"robinhood_{quote}"}},
        },
    }


def test_pulse_parse_robinhood_new_and_trending_rows():
    payload = {"data": [
        _gecko_item(PONS_POOL_V3, "uniswap-v3-robinhood", PONS,
                    ROBINHOOD_WETH, "PONS / WETH 1%"),
        _gecko_item(V4_POOL_ID, "uniswap-v4-robinhood", PONS, ZERO,
                    "PONS / WETH 1.02%",
                    fdv_usd="92176090", reserve_in_usd="43358",
                    transactions={"h1": {"buys": 0, "sells": 8,
                                         "unique_traders": 8},
                                  "m5": {"buys": 0, "sells": 1}}),
        _gecko_item("0x" + "51" * 20, "ramses-v3-robinhood", PONS,
                    ROBINHOOD_WETH, "PONS / WETH 1%"),
        _gecko_item("0x" + "52" * 20, "long-xyz", PONS, ROBINHOOD_WETH,
                    "PONS / WETH 1%"),     # not in config dex allow-list
    ]}
    rows = pulse.parse_pools_payload(
        payload, "gecko_new_pool", now=1_800_000_000.0,
        network="robinhood", dex_ids=ROBINHOOD_CONFIG.dex_ids,
        market="robinhood")
    assert len(rows) == 3
    by_pool = {r.pool: r for r in rows}
    v3 = by_pool[PONS_POOL_V3]
    assert v3.mint == PONS and v3.quote_mint == ROBINHOOD_WETH
    assert v3.quote_symbol == "WETH" and v3.dex == "uniswap-v3-robinhood"
    assert v3.market == "robinhood" and v3.network == "robinhood"
    assert v3.fdv_usd == pytest.approx(94565327.5)
    assert v3.liquidity_usd == pytest.approx(1485137.7)
    assert v3.volume_1h == pytest.approx(3302.98)
    assert v3.volume_5m == pytest.approx(100.5)
    assert v3.swaps_1h == 28 and v3.swaps_5m == 3
    assert v3.unique_traders_1h == 16
    assert v3.price_change_1h == pytest.approx(0.5)
    assert v3.price_change_5m == pytest.approx(-0.2)
    assert v3.created_at == pytest.approx(CREATED_TS)
    assert v3.symbol == "PONS"

    v4 = by_pool[V4_POOL_ID]
    assert v4.dex == "uniswap-v4-robinhood"
    assert v4.quote_mint == ZERO
    assert v4.quote_symbol == "WETH"
    assert v4.swaps_1h == 8 and v4.swaps_5m == 1

    ramses = by_pool["0x" + "51" * 20]
    assert ramses.dex == "ramses-v3-robinhood"

    # subset allow-list filters ramses/long-xyz
    only_v3 = pulse.parse_pools_payload(
        payload, "gecko_new_pool", now=1_800_000_000.0,
        network="robinhood", dex_ids=("uniswap-v3-robinhood",),
        market="robinhood")
    assert [r.pool for r in only_v3] == [PONS_POOL_V3]

    adapter = RobinhoodMarketAdapter()
    mp = adapter.pool_from_pulse(v3)
    assert isinstance(mp, MarketPool)
    assert mp.market == "robinhood" and mp.mint == PONS
    assert mp.pool == PONS_POOL_V3 and mp.dex == "uniswap-v3-robinhood"
    assert mp.market_cap_usd == pytest.approx(94565327.5)


# ── enrich ──────────────────────────────────────────────────────────────────

def _ds_pair(**over):
    pair = {
        "chainId": "robinhood",
        "dexId": "uniswap",
        "pairAddress": PONS_POOL_V3,
        "baseToken": {"address": PONS, "name": "Pons", "symbol": "PONS"},
        "quoteToken": {"address": ROBINHOOD_WETH,
                       "name": "Robinhood Wrapped ETH", "symbol": "WETH"},
        "priceUsd": "0.1405",
        "priceNative": "0.00009455",
        "marketCap": 93619552,
        "fdv": 93619552,
        "liquidity": {"usd": 1478177.47},
        "volume": {"h1": 2443.98, "m5": 29.77},
        "txns": {"h1": {"buys": 17, "sells": 11},
                 "m5": {"buys": 1, "sells": 0}},
        "priceChange": {"h1": 0.33, "m5": -0.12},
        "pairCreatedAt": 1783975341000,
        "labels": ["v3"],
    }
    pair.update(over)
    return pair


def test_enrich_preserves_gecko_dex_v3_and_v4(monkeypatch):
    calls = []

    async def fake_fetch(cfg, addr, session=None):
        calls.append(addr)
        if "v4" in str(addr) or len(str(addr)) == 66:
            return _ds_pair(
                pairAddress=V4_POOL_ID, labels=["v4"],
                quoteToken={"address": ROBINHOOD_USDG, "name": "Global Dollar",
                            "symbol": "USDG"},
                priceUsd="0.1394", priceNative="0.1394",
                liquidity={"usd": 313987.07},
                volume={"h1": 3776.5, "m5": 250.0},
                txns={"h1": {"buys": 16, "sells": 19},
                      "m5": {"buys": 3, "sells": 2}},
            )
        return _ds_pair()

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fake_fetch)
    adapter = RobinhoodMarketAdapter()

    pool_v3 = MarketPool(
        market="robinhood", mint=PONS, pool=PONS_POOL_V3,
        dex="uniswap-v3-robinhood", quote_symbol="WETH",
        network="robinhood", extra={"keep": 1})
    out = run(adapter.enrich(pool_v3))
    assert out is not None
    assert out.dex == "uniswap-v3-robinhood"       # Gecko dex preserved
    assert out.mint == PONS and out.pool == PONS_POOL_V3
    assert out.quote_mint == ROBINHOOD_WETH
    assert out.quote_symbol == "WETH"
    assert out.market_cap_usd == pytest.approx(93619552)
    assert out.fdv_usd == pytest.approx(93619552)
    assert out.liquidity_usd == pytest.approx(1478177.47)
    assert out.volume_1h == pytest.approx(2443.98)
    assert out.volume_5m == pytest.approx(29.77)
    assert out.swaps_1h == 28 and out.swaps_5m == 1
    assert out.price_change_1h == pytest.approx(0.33)
    assert out.price_change_5m == pytest.approx(-0.12)
    assert out.created_at == pytest.approx(1783975341.0)
    assert out.extra["keep"] == 1
    expected_quote_usd = 0.1405 / 0.00009455
    assert out.extra["quote_usd"] == pytest.approx(expected_quote_usd)
    assert out.extra["native_usd"] == pytest.approx(expected_quote_usd)
    assert out.extra["price_usd"] == pytest.approx(0.1405)

    pool_v4 = MarketPool(
        market="robinhood", mint=PONS, pool=V4_POOL_ID,
        dex="uniswap-v4-robinhood", quote_symbol="",
        network="robinhood")
    out4 = run(adapter.enrich(pool_v4))
    assert out4 is not None
    assert out4.dex == "uniswap-v4-robinhood"      # DS generic "uniswap" ignored
    assert out4.pool == V4_POOL_ID
    assert out4.quote_mint == ROBINHOOD_USDG
    assert out4.quote_symbol == "USDG"
    assert out4.liquidity_usd == pytest.approx(313987.07)
    assert out4.extra["quote_usd"] == pytest.approx(1.0)
    assert "native_usd" not in out4.extra


# ── v4 native-quote handling ────────────────────────────────────────────────

def test_v4_native_quote_maps_to_wrapped_native_and_pool_manager():
    rpc = FakeRpc()
    meta = run(resolve_pool_meta(
        rpc, ROBINHOOD_CONFIG, V4_POOL_ID, "uniswap-v4-robinhood",
        PONS, ZERO, base_decimals=18, quote_decimals=18,
        quote_symbol="ETH", fee_tier=100))
    assert meta.kind == "v4"
    assert meta.pool_id == V4_POOL_ID
    assert meta.pool == POOL_MANAGER.lower()
    assert meta.quote_token == ROBINHOOD_WETH.lower()
    assert meta.base_token == PONS.lower()
    # address(0) sorts before PONS -> PONS is token1
    assert meta.base_is_token0 is False
    assert meta.token0 == ROBINHOOD_WETH.lower()
    assert meta.token1 == PONS.lower()
    assert meta.token0_decimals == 18 and meta.token1_decimals == 18
    assert meta.fee_tier == 100


def _init_log(pool_id, fee, tick_spacing, hooks=ZERO, block=500):
    return {
        "address": POOL_MANAGER,
        "topics": [
            TOPIC_V4_INITIALIZE, pool_id,
            pad_topic_addr(ZERO), pad_topic_addr(PONS),
        ],
        "data": "0x" + abi_encode(
            ["uint24", "int24", "address", "uint160", "int24"],
            [int(fee), int(tick_spacing), hooks, 2**96, 0]).hex(),
        "blockNumber": hex(block), "logIndex": "0x0",
        "transactionHash": "0x" + "ab" * 32,
    }


def test_v4_pool_params_require_fee_tick_spacing_hooks_from_initialize(
        monkeypatch):
    # Gecko list payload lacks pool_fee_percentage; DS labels are just ["v4"].
    gecko_payload = {"data": [_gecko_item(
        V4_POOL_ID, "uniswap-v4-robinhood", PONS, ZERO,
        "PONS / WETH 1.02%", pool_created_at=CREATED_ISO,
        fdv_usd="92176090", reserve_in_usd="43358")]}
    gecko_client = FakeGeckoGetClient(gecko_payload)
    rpc = FakeRpc(
        block_num=1000,
        block_ts=lambda b: 1_699_995_000 + int(b) * 10,
        logs=[_init_log(V4_POOL_ID, 10203, 204, ZERO, block=500)],
    )

    async def fake_ds_pair(cfg, addr, session=None):
        return _ds_pair(
            pairAddress=V4_POOL_ID, labels=["v4"],
            quoteToken={"address": ZERO, "name": "Ether", "symbol": "ETH"},
            priceUsd="0.1404", priceNative="0.00009449",
            marketCap=93552456, fdv=93552456,
            liquidity={"usd": 43369.4},
            pairCreatedAt=CREATED_TS * 1000,
        )

    monkeypatch.setattr(evm_adapter_mod, "fetch_ds_pair", fake_ds_pair)
    adapter = RobinhoodMarketAdapter()
    adapter._discovery_client = gecko_client
    adapter._rpc_inst = rpc
    async def _no_oc_resolve(*_a, **_k):
        return None
    monkeypatch.setattr(adapter, "_resolve_onchain_v4", _no_oc_resolve)

    info = run(adapter.resolve(V4_POOL_ID))
    assert info is not None
    assert info["mint"] == PONS
    assert info["dex"] == "uniswap-v4-robinhood"
    assert info["pair_address"] == V4_POOL_ID
    assert info["pool_id"] == V4_POOL_ID
    assert info["quote_token"].lower() == ROBINHOOD_WETH.lower()
    assert info["quote_is_native"] is True
    assert info["base_decimals"] == 18 and info["quote_decimals"] == 18
    assert info["fee_tier"] == 10203
    assert info["tick_spacing"] == 204
    assert info["hooks"] == ZERO
    assert info["quote_usd"] == pytest.approx(0.1404 / 0.00009449)
    assert info["native_usd"] == pytest.approx(info["quote_usd"])
    assert info["price"] == pytest.approx(0.00009449)

    # Execution needs fee + tick_spacing; v4 plan emits V4_SWAP (0x10).
    signer = EvmSigner("0x" + "00" * 31 + "01")
    ex = EvmExecutionAdapter(
        ROBINHOOD_CONFIG, signer, info, rpc=rpc)
    spec = ex._router_spec()
    assert ex._route_kind(spec) == "v4"
    assert ex._v4_params(spec) == (10203, 204, ZERO)
    # Native-ETH-quote v4 pools are resolved (fee/tick_spacing/hooks) and
    # taped, but live execution fails fast: the shared V4 encoder does not
    # implement address(0) value/SETTLE/TAKE handling yet.  Stable-quote v4
    # pools (e.g. USDG) use the V4_SWAP path.
    with pytest.raises(RuntimeError,
                       match="evm_v4_native_quote_execution_unsupported"):
        ex._build_swap_plan(
            "v4", spec, ROBINHOOD_WETH, PONS, 1000, 900,
            signer.pubkey(), CREATED_TS + 300)
    info_stable = dict(info)
    info_stable["quote_is_native"] = False
    ex_stable = EvmExecutionAdapter(
        ROBINHOOD_CONFIG, signer, info_stable, rpc=rpc)
    plan = ex_stable._build_swap_plan(
        "v4", spec, info_stable["quote_token"], PONS, 1000, 900,
        signer.pubkey(), CREATED_TS + 300)
    assert plan["to"].lower() == UNIVERSAL_ROUTER.lower()
    sel = plan["data"][:10]
    assert sel == _selector(
        "execute(bytes,bytes[],uint256)")
    # missing tick_spacing must fail closed
    ex_bad = EvmExecutionAdapter(
        ROBINHOOD_CONFIG, signer,
        {k: v for k, v in info.items() if k != "tick_spacing"}, rpc=rpc)
    with pytest.raises(RuntimeError, match="evm_v4_execution_unsupported"):
        ex_bad._v4_params(spec)


# ── v3 resolve (Gecko dex + on-chain fee) ───────────────────────────────────

def test_resolve_v3_gecko_dex_eth_canonical_fields(monkeypatch):
    gecko_payload = {"data": [_gecko_item(
        PONS_POOL_V3, "uniswap-v3-robinhood", PONS, ROBINHOOD_WETH,
        "PONS / WETH 1%", pool_created_at=CREATED_ISO,
        fdv_usd="94565327.5", reserve_in_usd="1485137.7",
        volume_usd={"h1": "3302.98", "m5": "100.5"},
        transactions={"h1": {"buys": 16, "sells": 12,
                             "unique_traders": 16},
                      "m5": {"buys": 2, "sells": 1}})]}
    gecko_client = FakeGeckoGetClient(gecko_payload)

    async def fake_ds_pair(cfg, addr, session=None):
        return _ds_pair(pairCreatedAt=CREATED_TS * 1000)

    monkeypatch.setattr(evm_adapter_mod, "fetch_ds_pair", fake_ds_pair)
    rpc = FakeRpc(fee=3000)
    adapter = RobinhoodMarketAdapter()
    adapter._discovery_client = gecko_client
    adapter._rpc_inst = rpc

    info = run(adapter.resolve(PONS))
    assert info is not None
    assert info["mint"] == PONS
    assert info["dex"] == "uniswap-v3-robinhood"
    assert info["pair_address"] == PONS_POOL_V3
    assert info["pool"] == PONS_POOL_V3
    assert info["pool_id"] == ""
    assert info["quote_token"].lower() == ROBINHOOD_WETH.lower()
    assert info["quote_symbol"] == "WETH"
    assert info["quote_is_native"] is True
    assert info["decimals"] == 18 and info["base_decimals"] == 18
    assert info["quote_decimals"] == 18
    assert info["fee_tier"] == 3000
    # canonical price in ETH (priceUsd / native_usd)
    assert info["quote_usd"] == pytest.approx(0.1405 / 0.00009455)
    assert info["native_usd"] == pytest.approx(info["quote_usd"])
    assert info["price"] == pytest.approx(0.1405 / info["native_usd"])
    assert info["price"] == pytest.approx(0.00009455)
    assert info["price_usd"] == pytest.approx(0.1405)
    assert info["market_cap_usd"] == pytest.approx(93619552)
    assert info["liquidity_usd"] == pytest.approx(1478177.47)
    assert info["volume_1h"] == pytest.approx(2443.98)
    assert info["volume_5m"] == pytest.approx(29.77)
    assert info["swaps_1h"] == 28 and info["swaps_5m"] == 1
    assert info["created_at"] == pytest.approx(CREATED_TS)
    assert info["_live_source"] == "evm_rpc"
    assert info["market"] == "robinhood" and info["chain_id"] == 4663
    assert info["token_symbol"] == "PONS" and info["token_name"] == "Pons"
    assert any("tokens/" in p and "pools" in p for p, _ in gecko_client.paths)


def test_resolve_v3_onchain_fee_overrides_router_default(monkeypatch):
    async def fake_ds_pair(cfg, addr, session=None):
        return _ds_pair(pairCreatedAt=CREATED_TS * 1000)

    monkeypatch.setattr(evm_adapter_mod, "fetch_ds_pair", fake_ds_pair)
    adapter = RobinhoodMarketAdapter()
    adapter._discovery_client = FakeGeckoGetClient({"data": []})
    # Gecko down/empty + router default_fee=3000, but the pool is 1% on-chain.
    adapter._rpc_inst = FakeRpc(fee=10000)
    info = run(adapter.resolve(PONS))
    assert info is not None
    assert info["dex"] == "uniswap-v3-robinhood"   # inferred from DS + v3
    assert info["fee_tier"] == 10000


# ── probe ───────────────────────────────────────────────────────────────────

def _trade_rows(n=40, wallets=25, volume=10.0, side=None):
    rows = []
    for i in range(n):
        kind = side or ("buy" if i % 2 == 0 else "sell")
        rows.append({"attributes": {
            "tx_from_address": f"0x{i % wallets:040x}",
            "volume_in_usd": str(volume),
            "kind": kind,
            "block_number": i + 1,
        }})
    return rows


def test_probe_evaluate_evm_trades_pass_and_reject_cases():
    cfg = ROBINHOOD_CONFIG
    ok = evaluate_evm_trades(cfg, _trade_rows())
    assert ok["ok"] is True and ok["reason"] == ""
    f = ok["features"]
    assert f["swaps"] == 40 and f["distinct_traders"] == 25
    assert f["median_trade_usd"] == pytest.approx(10.0)
    assert f["top_wallet_share"] == pytest.approx(20.0 / 400.0)
    assert f["buy_share"] == pytest.approx(0.5)

    thin = evaluate_evm_trades(cfg, _trade_rows(n=10))
    assert thin["ok"] is False and thin["reason"] == "thin_tape_10"

    dust = evaluate_evm_trades(cfg, _trade_rows(n=30, volume=0.5))
    assert dust["ok"] is False and dust["reason"].startswith("dust_farm_")

    single = evaluate_evm_trades(cfg, _trade_rows(wallets=5))
    assert single["ok"] is False
    assert single["reason"] == "single_actor_tape_5wallets"

    buyers = evaluate_evm_trades(cfg, _trade_rows(side="buy"))
    assert buyers["ok"] is False and buyers["reason"] == "buyer_dominated_tape"

    # one wallet controls >65% of volume while 25 wallets trade
    rows = _trade_rows()
    for row in rows[:20]:
        row["attributes"]["tx_from_address"] = f"0x{0:040x}"
        row["attributes"]["volume_in_usd"] = "100"
    control = evaluate_evm_trades(cfg, rows)
    assert control["ok"] is False
    assert control["reason"].startswith("wallet_volume_control_")


def test_probe_fail_closed_on_gecko_error(monkeypatch):
    evm_discovery._PROBE_CACHE.clear()
    pool = MarketPool(market="robinhood", mint=PONS, pool=PONS_POOL_V3)

    class FakeGeckoError:
        last_status = 429

        async def pool_trades(self, pool_address, min_volume_usd=0.0,
                              limit=300):
            raise RuntimeError("gecko 429")

        async def close(self):
            return None

    res = run(evm_discovery.probe_evm_pool(
        ROBINHOOD_CONFIG, pool, gecko_client=FakeGeckoError()))
    assert res == {"ok": False, "reason": "probe_unavailable", "features": {}}
    evm_discovery._PROBE_CACHE.clear()


# ── screen: on-chain Transfer-log fallback ──────────────────────────────────

def _transfer_log(mint, from_addr, to_addr, value, block, log_index,
                  tx_hash):
    return {
        "address": mint,
        "topics": [TOPIC_TRANSFER, pad_topic_addr(from_addr),
                   pad_topic_addr(to_addr)],
        "data": "0x" + abi_encode(["uint256"], [int(value)]).hex(),
        "blockNumber": hex(block), "logIndex": hex(log_index),
        "transactionHash": tx_hash,
    }


def _screen_cfg(**over):
    base = dict(min_holders=0, max_top10_holder_rate=0.35,
                organic_screen_max_dev_hold_pct=0.12,
                max_buy_sell_tax_pct=5.0)
    base.update(over)
    return SimpleNamespace(**base)


def test_screen_onchain_logs_pass_and_reject_holder_concentration(monkeypatch):
    async def blocked_get(url, session=None, timeout=8.0):
        return None        # Blockscout Cloudflare challenge / HTML -> None

    monkeypatch.setattr(evm_screen, "_get_json", blocked_get)
    mint = PONS
    creator = "0x" + "88" * 20
    supply = 1000 * 10**18
    mint_tx = "0xmint"

    # Distributed holders: creator keeps 40 (4%), 40 wallets get 24 each.
    logs = [_transfer_log(mint, ZERO, creator, supply, 100, 0, mint_tx)]
    idx = 1
    for i in range(40):
        wallet = "0x" + f"{i + 1:040x}"
        logs.append(_transfer_log(mint, creator, wallet, 24 * 10**18,
                                  101, idx, f"0xt{i}"))
        idx += 1
    rec = reconstruct_holders_from_transfer_logs(logs, supply)
    assert rec["holder_count"] == 41
    assert rec["top1_pct"] == pytest.approx(40 / 1000)
    assert rec["top10_pct"] == pytest.approx(256 / 1000)

    rpc = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32, logs=logs,
        transactions={mint_tx: {"from": creator}},
        block_num=200, block_ts=CREATED_TS)
    pool = MarketPool(market="robinhood", mint=mint, pool=PONS_POOL_V3,
                      created_at=CREATED_TS)
    passed, reason, feats = run(screen_evm_token(
        ROBINHOOD_CONFIG, pool, adapter_cfg=_screen_cfg(min_holders=10),
        rpc=rpc, token_info={"creation_block": 100}))
    assert passed is True, reason
    assert reason == ""
    assert feats["source"] == "onchain_logs"
    assert feats["holders"] == 41
    assert feats["top10_pct"] == pytest.approx(0.256)
    assert feats["creator"].lower() == creator.lower()
    assert feats["creator_pct"] == pytest.approx(0.04)
    assert feats["renounced_freeze"] is True
    assert rpc.log_calls and rpc.log_calls[0][0] == mint

    # Creator keeps 800/1000 (80%): top10 and dev-hold both breached.
    concentrated = [
        _transfer_log(mint, ZERO, creator, supply, 100, 0, mint_tx),
    ]
    for i in range(4):
        concentrated.append(_transfer_log(
            mint, creator, "0x" + f"{i + 100:040x}", 50 * 10**18,
            101, i, f"0xc{i}"))
    rpc2 = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32, logs=concentrated,
        transactions={mint_tx: {"from": creator}}, block_num=200,
        block_ts=CREATED_TS)
    ok2, why2, f2 = run(screen_evm_token(
        ROBINHOOD_CONFIG, pool, adapter_cfg=_screen_cfg(), rpc=rpc2,
        token_info={"creation_block": 100}))
    assert ok2 is False and why2 == "max_top10_holder_rate"
    assert f2["top10_pct"] == pytest.approx(1.0)
    assert f2["creator_pct"] == pytest.approx(0.8)

    # Creator keeps 150 (15%) with 40 distributed holders; top10 <=35%,
    # but the dev-hold gate (12%) rejects.
    dev_logs = [_transfer_log(mint, ZERO, creator, supply, 100, 0, mint_tx)]
    for i in range(40):
        wallet = "0x" + f"{i + 200:040x}"
        dev_logs.append(_transfer_log(
            mint, creator, wallet, (850 * 10**18) // 40, 101, i,
            f"0xd{i}"))
    rpc3 = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32, logs=dev_logs,
        transactions={mint_tx: {"from": creator}}, block_num=200,
        block_ts=CREATED_TS)
    ok3, why3, f3 = run(screen_evm_token(
        ROBINHOOD_CONFIG, pool, adapter_cfg=_screen_cfg(), rpc=rpc3,
        token_info={"creation_block": 100}))
    assert ok3 is False and why3 == "dev_hold"
    assert f3["creator_pct"] == pytest.approx(0.15)
    assert f3["top10_pct"] <= 0.35


def test_screen_adapter_starts_at_bounded_window_including_prepool_mint(
        monkeypatch):
    async def blocked_get(url, session=None, timeout=8.0):
        return None

    monkeypatch.setattr(evm_screen, "_get_json", blocked_get)
    mint = PONS
    creator = "0x" + "77" * 20
    supply = 1000 * 10**18
    mint_tx = "0xmint"
    # Mint happened well before pool creation; scan must include it.
    logs = [_transfer_log(mint, ZERO, creator, supply, 802500, 0, mint_tx)]
    for i in range(40):
        logs.append(_transfer_log(
            mint, creator, "0x" + f"{i + 300:040x}", 24 * 10**18,
            803000, i, f"0xt{i}"))
    # latest=1_000_000; wait at low=802000; block timestamps near CREATED_TS.
    rpc = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32, logs=logs,
        transactions={mint_tx: {"from": creator}},
        block_num=1_000_000,
        block_ts=lambda b: CREATED_TS - (1_000_000 - int(b)) * 10,
    )
    adapter = RobinhoodMarketAdapter()
    adapter._rpc_inst = rpc
    pool = MarketPool(market="robinhood", mint=mint, pool=PONS_POOL_V3,
                      dex="uniswap-v3-robinhood", quote_symbol="WETH",
                      created_at=CREATED_TS - 1_000_000)
    passed, reason, feats = run(adapter.screen(
        pool, _screen_cfg(min_holders=10)))
    assert passed is True, reason
    assert feats["source"] == "onchain_logs"
    assert feats["holders"] == 41
    assert feats["creator"].lower() == creator.lower()
    assert feats["creator_pct"] == pytest.approx(0.04)
    # scan range starts at window start (latest-200k+margin), not pool block
    _, _, from_block, to_block = rpc.log_calls[0]
    assert from_block == 1_000_000 - 200_000 + 2_000
    assert to_block == from_block + 9_999

    # Token older than the 200k-block window -> fail-closed quickly.
    rpc_old = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32, block_num=1_000_000,
        block_ts=CREATED_TS,
    )
    adapter._rpc_inst = rpc_old
    old_pool = MarketPool(market="robinhood", mint=mint, pool=PONS_POOL_V3,
                          created_at=CREATED_TS - 10_000_000)
    ok_old, why_old, f_old = run(adapter.screen(old_pool, _screen_cfg()))
    assert ok_old is False and why_old == "screen_unavailable"
    assert f_old == {} and rpc_old.log_calls == []


def test_screen_goplus_and_blockscout_unavailable_degrades_safely(
        monkeypatch):
    # GoPlus 4663 is enabled for established pools, but an unavailable
    # GoPlus response degrades to the on-chain path; Blockscout is blocked.
    async def blocked_get(url, session=None, timeout=8.0):
        return None

    monkeypatch.setattr(evm_screen, "_get_json", blocked_get)
    rpc = FakeRpc(code="0x", block_num=100, block_ts=CREATED_TS)
    pool = MarketPool(market="robinhood", mint=PONS, pool=PONS_POOL_V3,
                      created_at=CREATED_TS)
    ok, why, _ = run(screen_evm_token(
        ROBINHOOD_CONFIG, pool, adapter_cfg=_screen_cfg(), rpc=rpc,
        token_info={"creation_block": 50}))
    assert ok is False and why == "not_contract"
    assert ROBINHOOD_CONFIG.goplus_chain_id == 4663

    # RPC unavailable -> fail closed, no crash.
    class DeadRpc(FakeRpc):
        async def get_code(self, address, block="latest"):
            raise RuntimeError("rpc down")

    ok2, why2, feats2 = run(screen_evm_token(
        ROBINHOOD_CONFIG, pool, adapter_cfg=_screen_cfg(),
        rpc=DeadRpc(), token_info={"creation_block": 50}))
    assert ok2 is False and why2 == "screen_unavailable" and feats2 == {}


# ── tape: v3 Universal Router meta fix + v4 native quote decode ─────────────

def test_tape_v3_universal_router_decodes_swaps():
    # Uniswap v3 pool: token0=WETH (quote), token1=PONS (base)
    v3_buy = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [10**18, -2 * 10**18, 2**96, 10**18, 0]).hex()
    log = {
        "topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER),
                   pad_topic_addr(PONS_POOL_V3)],
        "data": "0x" + v3_buy,
        "transactionHash": "0x" + "d1" * 32,
        "blockNumber": hex(100), "logIndex": hex(1),
    }
    rpc = FakeRpc(
        token0=ROBINHOOD_WETH, token1=PONS, fee=3000,
        logs=[log], transactions={"0x" + "d1" * 32: {"from": TRADER}},
        block_num=100, block_ts=CREATED_TS)
    ti = {
        "mint": PONS, "pair_address": PONS_POOL_V3,
        "dex": "uniswap-v3-robinhood", "quote_token": ROBINHOOD_WETH,
        "quote_symbol": "WETH", "quote_decimals": 18, "decimals": 18,
        "fee_tier": 3000, "quote_is_native": True, "quote_usd": 1500.0,
        "native_usd": 1500.0, "market_cap_usd": 123456.0,
        "liquidity_usd": 300000.0,
    }
    adapter = RobinhoodMarketAdapter()
    adapter._rpc_inst = rpc
    client = adapter.stream_client(ti, "1s")
    assert isinstance(client, _RobinhoodTapeClient)
    assert client._quote_is_native is True and client._ratio_now() == 1.0

    async def scenario():
        gen = client.stream()
        try:
            tr = await asyncio.wait_for(gen.__anext__(), 2.0)
        finally:
            client.stop()
            await gen.aclose()
        return tr

    tr = run(scenario())
    assert tr["mint"] == PONS
    assert tr["tx_type"] == "buy"
    assert tr["token_amount"] == pytest.approx(2.0)
    assert tr["sol_amount"] == pytest.approx(1.0)
    assert tr["price"] == pytest.approx(0.5)
    assert tr["timestamp"] == CREATED_TS
    assert tr["market_cap_usd"] == pytest.approx(123456.0)
    assert tr["pool_sol"] == pytest.approx(300000.0 / (2 * 1500.0))
    assert tr["tx_hash"] == "0x" + "d1" * 32
    assert tr["trader"] == TRADER
    # the log filter used the v3 Swap topic on the pool, not v2
    assert rpc.log_calls[0][0].lower() == PONS_POOL_V3
    assert rpc.log_calls[0][1] == [[TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE]]


def test_v4_native_quote_swap_decode():
    meta = run(resolve_pool_meta(
        FakeRpc(), ROBINHOOD_CONFIG, V4_POOL_ID, "uniswap-v4-robinhood",
        PONS, ZERO, base_decimals=18, quote_decimals=18, quote_symbol="ETH"))
    # base PONS is token1; quote (zero→WETH) is token0
    # buy: base out (amount1 negative), native quote in (amount0 positive)
    data = "0x" + abi_encode(
        ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
        [10**18, -2 * 10**18, 2**96, 10**18, 0, 3000]).hex()
    log = {
        "topics": [TOPIC_V4_SWAP, V4_POOL_ID, pad_topic_addr(TRADER)],
        "data": data, "transactionHash": "0x" + "e1" * 32,
        "blockNumber": hex(101), "logIndex": hex(2),
    }
    d = decode_swap_log(meta, log)
    assert d is not None
    assert d["tx_type"] == "buy"
    assert d["base_amount"] == pytest.approx(2.0)
    assert d["quote_amount"] == pytest.approx(1.0)
    assert d["price"] == pytest.approx(0.5)
    assert d["trader"] == TRADER


# ── execution construction ──────────────────────────────────────────────────

def test_execution_adapter_construction_and_router_specs():
    signer = EvmSigner("0x" + "00" * 31 + "01")
    assert signer.pubkey() == "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"
    rpc = FakeRpc()
    base_ti = {
        "mint": PONS, "quote_token": ROBINHOOD_WETH,
        "quote_symbol": "WETH", "quote_decimals": 18, "decimals": 18,
        "quote_usd": 1500.0, "native_usd": 1500.0,
    }
    adapter = RobinhoodMarketAdapter()
    adapter._rpc_inst = rpc
    expected = {
        "uniswap-v3-robinhood": ("universal_v3", UNIVERSAL_ROUTER),
        "uniswap-v4-robinhood": ("v4", UNIVERSAL_ROUTER),
        "pancakeswap-v3-robinhood": ("v3", PANCAKE_ROUTER),
    }
    wallet = signer.pubkey()
    for dex, (kind, router) in expected.items():
        ti = dict(base_ti, dex=dex, fee_tier=3000, tick_spacing=60)
        ex = adapter.execution_adapter(signer, ti)
        assert isinstance(ex, EvmExecutionAdapter)
        assert ex.base_token == PONS
        assert ex.quote_token == ROBINHOOD_WETH
        assert ex.dex_id == dex
        assert ex.quote_is_wrapped_native is True
        assert ex._ratio_now() == 1.0
        spec = ex._router_spec()
        assert spec["router"].lower() == router.lower()
        assert ex._route_kind(spec) == kind
        assert ex.explorer_url("0xabc").startswith(
            "https://robinhoodchain.blockscout.com/tx/")

    # Pancake v3 plan goes to the SmartRouter with exactInputSingle
    pc_ex = EvmExecutionAdapter(
        ROBINHOOD_CONFIG, signer,
        dict(base_ti, dex="pancakeswap-v3-robinhood", fee_tier=2500),
        rpc=rpc)
    plan = pc_ex._build_swap_plan(
        "v3", pc_ex._router_spec(), ROBINHOOD_WETH, PONS, 1000, 900,
        wallet, CREATED_TS + 60)
    assert plan["to"].lower() == PANCAKE_ROUTER.lower()
    assert plan["data"][:10] == _selector(
        "exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))")

    # Universal Router v3 plan goes to Universal Router via execute()
    v3_ex = EvmExecutionAdapter(
        ROBINHOOD_CONFIG, signer,
        dict(base_ti, dex="uniswap-v3-robinhood", fee_tier=3000),
        rpc=rpc)
    plan_v3 = v3_ex._build_swap_plan(
        "universal_v3", v3_ex._router_spec(), ROBINHOOD_WETH, PONS,
        1000, 900, wallet, CREATED_TS + 60)
    assert plan_v3["to"].lower() == UNIVERSAL_ROUTER.lower()
    assert plan_v3["data"][:10] == _selector("execute(bytes,bytes[],uint256)")


# ── optional live smoke (RUN_LIVE_MARKET_SMOKE=1) ───────────────────────────

def _live_required():
    return os.environ.get("RUN_LIVE_MARKET_SMOKE") == "1"


@pytest.mark.skipif(not _live_required(),
                    reason="set RUN_LIVE_MARKET_SMOKE=1 for live smoke")
def test_smoke_robinhood_live(tmp_path, monkeypatch):
    """Read-only live smoke against Robinhood Chain (no keys, no trades)."""
    from pulse import GeckoPulseClient
    from markets.evm.rpc import EvmRpc

    class RetryGecko(GeckoPulseClient):
        async def _get(self, path, params=None):
            for _ in range(6):
                p = await super()._get(path, params)
                if p:
                    return p
                print(f"[smoke] gecko retry {path} status={self.last_status} "
                      f"err={self.last_error}")
                await asyncio.sleep(10)
            return None

    async def smoke():
        cfg = ROBINHOOD_CONFIG
        rpc = EvmRpc(cfg.rpc_urls)
        try:
            chain_id = int(await rpc.call("eth_chainId", []), 16)
            assert chain_id == 4663
            print(f"[smoke] eth_chainId={chain_id}")
            addresses = {
                "wrapped_native": cfg.wrapped_native,
                "usdg": ROBINHOOD_USDG,
                "pool_manager": cfg.pool_manager,
            }
            for dex, spec in cfg.routers.items():
                addresses[f"router[{dex}]"] = spec["router"]
            for name, addr in addresses.items():
                code = await rpc.get_code(addr)
                nbytes = max(0, (len(code) - 2) // 2)
                print(f"[smoke] code {name} {addr} bytes={nbytes}")
                assert nbytes > 0, f"no bytecode at {name} {addr}"
            # SwapRouter02 is not deployed on Robinhood Chain
            sr02 = await rpc.get_code(
                "0x2626664c2603336E57B271c5C0b26F421741e481")
            assert len(sr02) <= 2
        finally:
            await rpc.close()

        # Gecko dex list contains the configured dex ids
        cl = GeckoPulseClient(min_interval_s=3.0, network=cfg.network,
                              dex_ids=cfg.dex_ids, market=cfg.market_id)
        try:
            payload = None
            for _ in range(5):
                payload = await cl.get("/networks/robinhood/dexes",
                                       {"page": "1"})
                if payload:
                    break
                print(f"[smoke] gecko dexes retry status={cl.last_status}")
                await asyncio.sleep(6)
            assert payload, "gecko dexes unavailable"
            ids = {r.get("id") for r in payload.get("data") or []}
            for d in cfg.dex_ids:
                assert d in ids, f"Gecko dex missing: {d}"
            print(f"[smoke] gecko dexes ok ({len(ids)} listed; "
                  f"all {len(cfg.dex_ids)} configured present)")
        finally:
            await cl.close()

        adapter = RobinhoodMarketAdapter()
        gecko = RetryGecko(min_interval_s=6.0, network=cfg.network,
                           dex_ids=cfg.dex_ids, market=cfg.market_id)
        adapter._discovery_client = gecko
        try:
            # v3 resolve (PONS/WETH): on-chain fee() = 10000, canonical ETH
            t0 = time.time()
            ti_v3 = await adapter.resolve(PONS_POOL_V3)
            assert ti_v3 is not None
            print(f"[smoke] resolve PONS v3 ({time.time()-t0:.1f}s): "
                  f"dex={ti_v3['dex']} quote={ti_v3['quote_symbol']} "
                  f"quote_token={ti_v3['quote_token']} "
                  f"quote_is_native={ti_v3['quote_is_native']} "
                  f"fee_tier={ti_v3['fee_tier']} "
                  f"price={ti_v3['price']:.9g} "
                  f"quote_usd={ti_v3['quote_usd']:.2f} "
                  f"native_usd={ti_v3['native_usd']:.2f}")
            assert ti_v3["dex"] == "uniswap-v3-robinhood"
            assert ti_v3["quote_token"].lower() == ROBINHOOD_WETH.lower()
            assert ti_v3["quote_is_native"] is True
            assert ti_v3["fee_tier"] == 10000
            assert ti_v3["price"] > 0
            assert ti_v3["quote_usd"] > 0 and ti_v3["native_usd"] > 0

            # v4 native-ETH pool resolve (PONS/WETH 1.02%, fee 10203, ts 204)
            t0 = time.time()
            ti_v4 = await adapter.resolve(PONS_POOL_V4_NATIVE)
            assert ti_v4 is not None
            print(f"[smoke] resolve PONS v4 native ({time.time()-t0:.1f}s): "
                  f"dex={ti_v4['dex']} pool_id={ti_v4['pool_id']} "
                  f"quote_token={ti_v4['quote_token']} "
                  f"quote_is_native={ti_v4['quote_is_native']} "
                  f"fee={ti_v4['fee_tier']} ts={ti_v4.get('tick_spacing')} "
                  f"hooks={ti_v4.get('hooks')} price={ti_v4['price']:.9g}")
            assert ti_v4["dex"] == "uniswap-v4-robinhood"
            assert ti_v4["pool_id"] == PONS_POOL_V4_NATIVE
            assert ti_v4["quote_token"].lower() == ROBINHOOD_WETH.lower()
            assert ti_v4["quote_is_native"] is True
            assert ti_v4["fee_tier"] == 10203
            assert ti_v4["tick_spacing"] == 204
            assert ti_v4["hooks"].lower() == ZERO

            # screen: old PONS pool is outside the 200k-block window →
            # fail-closed quickly; does not hang.
            t0 = time.time()
            old_pool = MarketPool(
                market="robinhood", mint=ti_v3["mint"],
                pool=ti_v3["pair_address"], dex=ti_v3["dex"],
                quote_symbol=ti_v3["quote_symbol"], network="robinhood",
                created_at=ti_v3["created_at"])
            ok, why, feats = await adapter.screen(old_pool)
            print(f"[smoke] screen old PONS ({time.time()-t0:.2f}s): "
                  f"ok={ok} reason={why} feats={feats}")
            assert ok is False and why == "screen_unavailable"
            assert time.time() - t0 < 60.0

            # calibration persistence on a temp DB
            db = tmp_path / "price.db"
            monkeypatch.setenv("PUMPCHART_PRICE_DB", str(db))
            monkeypatch.setenv("PUMPCHART_ORIGINAL_DB",
                               str(tmp_path / "orig.db"))
            import data_store
            monkeypatch.setattr(data_store, "PRICE_DB", db)
            data_store.init_price_db()
            # Gecko OHLCV is rate-limited; retry with spacing.
            gecko._min_interval = 8.0
            now = time.time()
            t0 = time.time()
            n = await adapter.fetch_history(
                ti_v3, before_unix=now, lookback_seconds=86400,
                source="chain")
            print(f"[smoke] fetch_history PONS v3 rows={n} "
                  f"({time.time()-t0:.1f}s)")
            assert n >= 20
            conn = sqlite3.connect(str(db))
            cnt, srcs = conn.execute(
                "SELECT COUNT(*), GROUP_CONCAT(DISTINCT source) "
                "FROM mint_history_candles WHERE mint=?", (ti_v3["mint"],)
            ).fetchone()
            conn.close()
            print(f"[smoke] mint_history_candles rows={cnt} sources={srcs}")
            assert cnt >= 20 and srcs == "chain"
            from session_calibrator import calibrate_from_mint_history
            ov = calibrate_from_mint_history(
                ti_v3["mint"], now, db_path=str(db),
                lookback_seconds=86400.0)
            print(f"[smoke] calibration keys ({len(ov)}): "
                  f"{sorted(ov.keys())}")
            assert isinstance(ov, dict) and len(ov) > 0
        finally:
            await gecko.close()
            if adapter._rpc_inst:
                await adapter._rpc_inst.close()

    run(smoke())
