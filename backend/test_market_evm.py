"""Hermetic tests for the shared EVM DEX market toolkit (backend/markets/evm).

No network is used: RPCs, GeckoTerminal and DexScreener calls are scripted
fakes or monkeypatched module functions.
"""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))

import pytest
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak

import pulse
from markets.base import MarketPool, MarketSpec
from markets.evm import discovery as evm_discovery
from markets.evm import screen as evm_screen
from markets.evm import tape as evm_tape
from markets.evm import execution as evm_exec
from markets.evm import v4_watch as evm_v4_watch
from markets.evm.adapter import EvmMarketAdapter
from markets.evm.config import EvmMarketConfig
from markets.evm.adapter import _is_tokenized_stock
from markets.evm.dex import (
    TOPIC_V2_SWAP, TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE,
    TOPIC_V4_INITIALIZE, TOPIC_V4_SWAP,
    PoolMeta, decode_initialize_log, decode_swap_log,
    erc20_balance, erc20_info, format_units, parse_units, price_from_sqrt_price_x96,
    resolve_pool_meta,
)
from markets.evm.execution import (
    EvmExecutionAdapter, EvmSigner, encode_erc20_approve,
    encode_permit2_approve, encode_universal_execute,
    encode_universal_unwrap_weth, encode_universal_v3_exact_in,
    encode_universal_v4_swap_input, encode_universal_wrap_eth,
    encode_v2_swap, encode_v3_exact_input_single, encode_v3_path,
    encode_v4_settle_all, encode_v4_swap_exact_in_single,
    encode_v4_take_all, encode_weth_deposit, encode_weth_withdraw,
)
from markets.evm.rpc import EvmRpc, encode_call
from markets.evm.screen import reconstruct_holders_from_transfer_logs
from markets.evm.tape import (
    EvmTapeClient, pool_history_candles, pool_history_candles_onchain,
)

ZERO = "0x" + "00" * 20
BASE_WETH = "0x4200000000000000000000000000000000000006"
BASE_MINT = "0x" + "11" * 20
BASE_QUOTE = "0x" + "22" * 20
BASE_POOL = "0x" + "33" * 20
TRADER = "0x" + "44" * 20
POOL_MANAGER = "0x498581ff718922c3f8e6a244956af099b2652b2b"
UNIVERSAL_ROUTER = "0x6fF5693b99212Da76ad316178A184AB56D299b43"
SWAPROUTER02 = "0x2626664c2603336E57B271c5C0b26F421741e481"
V4_POOL_ID = "0x" + "ab" * 32


def run(coro):
    return asyncio.run(coro)


def make_cfg(**over):
    base = dict(
        market_id="base",
        label="Base",
        chain="base",
        chain_id=8453,
        network="base",
        rpc_urls=(),
        explorer="https://basescan.org",
        dex_ids=("uniswap-v3-base", "uniswap-v4-base"),
        launchpad_dexes=(),
        quote_symbols=("WETH", "USDC"),
        wrapped_native=BASE_WETH,
        goplus_chain_id=8453,
        blockscout_base="",
        routers={
            "uniswap-v3-base": {
                "kind": "v3", "router": SWAPROUTER02, "default_fee": 3000,
            },
            "uniswap-v4-base": {
                "kind": "universal", "router": UNIVERSAL_ROUTER, "v4": True,
            },
        },
        pool_manager=POOL_MANAGER,
        native_symbol="ETH",
    )
    base.update(over)
    return EvmMarketConfig(**base)


def pad_topic_addr(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower().replace("0x", "")


def meta_v2(base_is_token0=True, base_dec=18, quote_dec=6):
    base = BASE_MINT if base_is_token0 else BASE_QUOTE
    quote = BASE_QUOTE if base_is_token0 else BASE_MINT
    return PoolMeta(
        pool=BASE_POOL, dex="uniswap-v2-base", kind="v2", pool_id="",
        token0=base, token1=quote,
        token0_decimals=base_dec if base_is_token0 else quote_dec,
        token1_decimals=quote_dec if base_is_token0 else base_dec,
        base_token=BASE_MINT, quote_token=BASE_QUOTE,
        base_decimals=base_dec, quote_decimals=quote_dec,
        base_is_token0=base_is_token0, fee_tier=None, quote_symbol="USDC",
    )


class FakeRpc:
    """Scripted EVM RPC covering token/dex/screen/tape calls."""

    def __init__(self, *, token0=None, token1=None, fee=None, decimals=None,
                 symbol="TKN", total_supply=0, owner_word=None,
                 code="0x6000", logs=None, transactions=None,
                 block_num=100, block_ts=1700000000, balances=None,
                 allowances=None, fail_eth_call=False, fail_logs=False,
                 receipts=None):
        self.token0 = token0
        self.token1 = token1
        self.fee = fee
        self.decimals = decimals if decimals is not None else 18
        self.symbol = symbol
        self.total_supply = total_supply
        self.owner_word = owner_word
        self.code = code
        self.logs = list(logs or [])
        self.transactions = dict(transactions or {})
        self.receipts = dict(receipts or {})
        self.block_num = block_num
        self.block_ts = block_ts
        self.balances = balances or {}
        self.allowances = allowances or {}
        self.fail_eth_call = fail_eth_call
        self.fail_logs = fail_logs
        self.log_calls = []
        self.eth_calls = []

    @staticmethod
    def _sel(sig):
        return encode_call(sig)[:10].lower()

    async def eth_call(self, to, data, block="latest"):
        self.eth_calls.append((to, data))
        if self.fail_eth_call:
            raise RuntimeError("rpc eth_call down")
        sel = data[:10].lower()
        body = bytes.fromhex(data[10:]) if len(data) > 10 else b""
        if sel == self._sel("token0()"):
            return abi_encode(["address"], [self.token0 or ZERO])
        if sel == self._sel("token1()"):
            return abi_encode(["address"], [self.token1 or ZERO])
        if sel == self._sel("fee()"):
            return abi_encode(["uint24"], [int(self.fee or 0)])
        if sel == self._sel("decimals()"):
            dec = self.decimals.get(to.lower(), 18) if isinstance(self.decimals, dict) else self.decimals
            return abi_encode(["uint8"], [int(dec)])
        if sel == self._sel("symbol()"):
            return abi_encode(["string"], [self.symbol])
        if sel == self._sel("totalSupply()"):
            return abi_encode(["uint256"], [int(self.total_supply)])
        if sel == self._sel("owner()"):
            if self.owner_word is None:
                return "0x"
            return self.owner_word
        if sel == self._sel("balanceOf(address)"):
            owner = abi_decode(["address"], body)[0].lower()
            key = (to.lower(), owner)
            val = self.balances.get(key, self.balances.get(to.lower(), 0))
            if callable(val):
                val = val(owner)
            return abi_encode(["uint256"], [int(val)])
        if sel == self._sel("allowance(address,address)"):
            owner, spender = [x.lower() for x in
                              abi_decode(["address", "address"], body)]
            val = self.allowances.get((to.lower(), owner, spender), 0)
            return abi_encode(["uint256"], [int(val)])
        raise RuntimeError(f"FakeRpc unhandled eth_call selector {sel}")

    async def get_code(self, address, block="latest"):
        return self.code

    async def get_logs(self, address, topics, from_block, to_block):
        self.log_calls.append((address, topics, from_block, to_block))
        if self.fail_logs:
            raise RuntimeError("get_logs failed")
        return list(self.logs)

    async def block_number(self):
        return self.block_num

    async def block_timestamp(self, block):
        return self.block_ts

    async def get_block(self, block):
        return {"number": hex(self.block_num),
                "timestamp": hex(self.block_ts),
                "baseFeePerGas": "0x1"}

    async def get_transaction(self, tx_hash):
        return self.transactions.get(tx_hash)

    async def get_receipt(self, tx_hash):
        return self.receipts.get(tx_hash)

    async def get_balance(self, address, block="latest"):
        return int(self.balances.get("__native__", 0))

    async def close(self):
        return None


# ── config / validation / spec ───────────────────────────────────────────────

def test_config_spec_and_validation():
    cfg = make_cfg()
    spec = cfg.spec()
    assert isinstance(spec, MarketSpec)
    assert spec.id == "base" and spec.chain == "base" and spec.chain_id == 8453
    assert spec.quote_symbol == "ETH"        # wrapped_native present → native
    assert spec.native_symbol == "ETH"
    assert spec.explorer == "https://basescan.org"
    assert spec.ui_tab == "execution" and spec.kind == "memecoin"
    assert spec.to_dict()["id"] == "base"

    stable_cfg = make_cfg(wrapped_native="", quote_symbols=("USDC", "USDT"))
    assert stable_cfg.spec().quote_symbol == "USDC"
    explicit = make_cfg(quote_symbol="WETH")
    assert explicit.spec().quote_symbol == "WETH"

    adapter = EvmMarketAdapter(cfg)
    assert adapter.spec.id == "base"
    assert adapter.validate_address(BASE_MINT)
    assert adapter.validate_address("0xABCDEF0123456789abcdef0123456789ABCDEF01")
    assert not adapter.validate_address("0x1234")
    assert not adapter.validate_address("not-an-address")
    assert not adapter.validate_address("")

    class SubAdapter(EvmMarketAdapter):
        config = cfg

    sub = SubAdapter()
    assert sub.config is cfg and sub.spec.id == "base"

    class CustomSpecAdapter(EvmMarketAdapter):
        config = cfg
        spec = MarketSpec(id="custom", label="Custom", chain="base")

    assert CustomSpecAdapter().spec.id == "custom"

    class PropertySpecAdapter(EvmMarketAdapter):
        config = cfg

        @property
        def spec(self):
            return MarketSpec(id="prop", label="Prop")

    assert PropertySpecAdapter().spec.id == "prop"


# ── RPC failover / ABI helpers ───────────────────────────────────────────────

def test_rpc_failover_batch_and_block_cache():
    calls = []

    async def transport(url, method, params):
        calls.append((url, method, params))
        if url == "u1":
            raise RuntimeError("dead endpoint")
        if method == "eth_blockNumber":
            return "0x64"
        if method == "eth_getBlockByNumber":
            return {"number": params[0], "timestamp": hex(1700000000 + int(params[0], 16))}
        return "0x1"

    rpc = EvmRpc(["u1", "u2"], max_attempts=1, retry_backoff_s=0.0,
                 transport=transport)
    assert run(rpc.block_number()) == 0x64
    assert calls[-1][0] == "u2"
    assert rpc._active_idx == 1
    # active endpoint is tried first next time
    assert run(rpc.batch([("eth_blockNumber", []), ("eth_gasPrice", [])])) == ["0x64", "0x1"]
    ts1 = run(rpc.block_timestamp(100))
    ts2 = run(rpc.block_timestamp(100))
    assert ts1 == 1700000000 + 100 and ts2 == ts1
    block_calls = [c for c in calls if c[1] == "eth_getBlockByNumber"]
    assert len(block_calls) == 1      # cached


# ── pulse parsing / adapter pool_from_pulse ─────────────────────────────────

def _base_pulse_payload():
    pool = "0x" + "aa" * 20
    mint = "0x" + "bb" * 20
    return pool, mint, {
        "data": [{
            "id": f"base_{pool}",
            "type": "pool",
            "attributes": {
                "address": pool,
                "name": "TEST / WETH",
                "pool_created_at": "2026-12-21T10:00:00Z",
                "fdv_usd": "123456",
                "reserve_in_usd": "45678",
                "volume_usd": {"h1": "9999", "m5": "1234"},
                "price_change_percentage": {"h1": "12.5", "m5": "2.1"},
                "transactions": {
                    "h1": {"buys": 10, "sells": 5, "unique_traders": 12},
                    "m5": {"buys": 4, "sells": 2},
                },
            },
            "relationships": {
                "dex": {"data": {"id": "uniswap-v3-base"}},
                "base_token": {"data": {"id": f"base_{mint}"}},
                "quote_token": {"data": {"id": f"base_{BASE_WETH}"}},
            },
        }],
    }


def test_pulse_parse_base_shaped_and_pool_from_pulse():
    cfg = make_cfg()
    pool, mint, payload = _base_pulse_payload()
    rows = pulse.parse_pools_payload(
        payload, "gecko_new_pool", network="base",
        dex_ids=cfg.dex_ids, market=cfg.market_id)
    assert len(rows) == 1
    p = rows[0]
    assert p.mint == mint and p.pool == pool and p.quote_mint == BASE_WETH
    assert p.quote_symbol == "WETH"
    assert p.network == "base" and p.market == "base"
    assert p.dex == "uniswap-v3-base"
    assert p.fdv_usd == 123456.0
    assert p.liquidity_usd == 45678.0
    assert p.volume_1h == 9999.0 and p.volume_5m == 1234.0
    assert p.swaps_1h == 15 and p.swaps_5m == 6
    assert p.unique_traders_1h == 12 and p.created_at > 0

    wrong = pulse.parse_pools_payload(
        payload, "gecko_new_pool", network="base",
        dex_ids=("pumpswap",), market="base")
    assert wrong == []

    adapter = EvmMarketAdapter(cfg)
    mp = adapter.pool_from_pulse(p)
    assert isinstance(mp, MarketPool)
    assert mp.market == "base" and mp.mint == mint and mp.pool == pool
    assert mp.quote_symbol == "WETH" and mp.dex == "uniswap-v3-base"
    assert mp.fdv_usd == 123456.0 and mp.liquidity_usd == 45678.0


# ── DexScreener fetch / enrich ───────────────────────────────────────────────

def _ds_pair(**over):
    pair = {
        "chainId": "base",
        "dexId": "uniswap",
        "pairAddress": "0x" + "cc" * 20,
        "baseToken": {"address": BASE_MINT, "name": "Test Token", "symbol": "TEST"},
        "quoteToken": {"address": BASE_QUOTE, "name": "USD Coin", "symbol": "USDC"},
        "priceUsd": "0.05",
        "priceNative": "25.0",         # 0.05 USD / 25 USDC => 0.002 USD? no: quote USD = priceUsd/priceNative
        "marketCap": 500000,
        "fdv": 600000,
        "liquidity": {"usd": 120000},
        "volume": {"h1": 50000, "m5": 5000},
        "txns": {"h1": {"buys": 100, "sells": 50},
                 "m5": {"buys": 10, "sells": 5}},
        "priceChange": {"h1": 25.0, "m5": -3.0},
        "pairCreatedAt": 1700000000000,
        "labels": ["v3", "0.3%"],
    }
    pair.update(over)
    return pair


def test_fetch_ds_pair_chain_only_and_deepest_liquidity(monkeypatch):
    cfg = make_cfg()
    payload = {"pairs": [
        {"chainId": "base", "dexId": "uniswap",
         "pairAddress": "0x" + "01" * 20, "liquidity": {"usd": 100},
         "baseToken": {"address": BASE_MINT}, "quoteToken": {"address": BASE_WETH}},
        {"chainId": "base", "dexId": "aero",
         "pairAddress": "0x" + "02" * 20, "liquidity": {"usd": 5000},
         "baseToken": {"address": BASE_MINT}, "quoteToken": {"address": BASE_WETH}},
        {"chainId": "ethereum", "dexId": "uniswap",
         "pairAddress": "0x" + "03" * 20, "liquidity": {"usd": 999999},
         "baseToken": {"address": BASE_MINT}, "quoteToken": {"address": BASE_WETH}},
    ]}
    seen_urls = []

    async def fake_get(url, session=None, timeout=10.0):
        seen_urls.append(url)
        return payload

    monkeypatch.setattr(evm_discovery, "_get_json", fake_get)
    pair = run(evm_discovery.fetch_ds_pair(cfg, "0x" + "99" * 20))
    # generic DS dexId "aero" is accepted; deepest base pair wins
    assert pair is not None
    assert pair["dexId"] == "aero"
    assert pair["pairAddress"] == "0x" + "02" * 20
    assert seen_urls[0].startswith("https://api.dexscreener.com/latest/dex/pairs/base/")


def test_enrich_evm_pool_preserves_gecko_dex_and_parses_metrics(monkeypatch):
    cfg = make_cfg()
    pair = _ds_pair()

    async def fake_fetch(cfg_arg, addr, session=None):
        assert addr in (BASE_POOL, BASE_MINT)
        return pair

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fake_fetch)
    pool = MarketPool(market="base", mint=BASE_MINT, pool=BASE_POOL,
                      dex="uniswap-v3-base", quote_symbol="WETH",
                      quote_mint="", extra={"keep": 1})
    out = run(evm_discovery.enrich_evm_pool(cfg, pool))
    assert out is not None
    assert out.dex == "uniswap-v3-base"       # Gecko id preserved
    assert out.mint == BASE_MINT and out.pool == "0x" + "cc" * 20
    assert out.quote_mint == BASE_QUOTE and out.quote_symbol == "WETH"
    assert out.market_cap_usd == 500000.0 and out.fdv_usd == 600000.0
    assert out.liquidity_usd == 120000.0
    assert out.volume_1h == 50000.0 and out.volume_5m == 5000.0
    assert out.swaps_1h == 150 and out.swaps_5m == 15
    assert out.price_change_1h == 25.0 and out.price_change_5m == -3.0
    assert out.created_at == 1700000000.0
    assert out.extra["keep"] == 1
    # priceUsd/priceNative = 0.05/25 = 0.002 USD per USDC quote unit
    assert out.extra["quote_usd"] == pytest.approx(0.002)
    assert out.extra["price_usd"] == pytest.approx(0.05)

    # empty dex falls back to DS dexId
    pool2 = MarketPool(market="base", mint=BASE_MINT, pool=BASE_POOL,
                       dex="", quote_symbol="")
    out2 = run(evm_discovery.enrich_evm_pool(cfg, pool2))
    assert out2.dex == "uniswap"

    async def fail_fetch(*a, **k):
        return None

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", fail_fetch)
    assert run(evm_discovery.enrich_evm_pool(cfg, pool)) is None


# ── dex: topics / resolve_pool_meta / swap decode ───────────────────────────

def test_swap_topics_match_canonical_hashes():
    assert TOPIC_V2_SWAP == "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
    assert TOPIC_V3_SWAP == "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
    assert TOPIC_V3_SWAP_PANCAKE == "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
    assert TOPIC_V4_SWAP == "0x" + keccak(
        text="Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()


def test_resolve_pool_meta_v2_v3_v4_and_native_eth_quote():
    cfg = make_cfg()
    base_meta_token = BASE_MINT
    quote_meta_token = BASE_QUOTE
    rpc = FakeRpc(token0=base_meta_token, token1=quote_meta_token,
                  fee=3000, decimals={base_meta_token: 18, quote_meta_token: 6})
    m2 = run(resolve_pool_meta(
        rpc, cfg, BASE_POOL, "uniswap-v2-base", BASE_MINT, BASE_QUOTE,
        base_decimals=18, quote_decimals=6, quote_symbol="USDC"))
    assert m2.kind == "v2" and m2.base_is_token0 is True
    assert m2.token0 == BASE_MINT.lower() and m2.token1 == BASE_QUOTE.lower()
    assert m2.quote_decimals == 6 and m2.fee_tier is None

    m3 = run(resolve_pool_meta(
        rpc, cfg, BASE_POOL, "uniswap-v3-base", BASE_MINT, BASE_QUOTE,
        base_decimals=18, quote_decimals=6, quote_symbol="USDC"))
    assert m3.kind == "v3" and m3.fee_tier == 3000

    # v3 decimals resolved through cached erc20_info when omitted
    rpc.decimals = BASE_MINT.lower()  # ensure base_decimals fallback works? use dict
    rpc.decimals = {BASE_MINT.lower(): 18, BASE_QUOTE.lower(): 6}
    m3b = run(resolve_pool_meta(
        rpc, cfg, BASE_POOL, "uniswap-v3-base", BASE_MINT, BASE_QUOTE))
    assert m3b.base_decimals == 18 and m3b.quote_decimals == 6

    # v4 pool with native ETH currency0 (zero address) → normalized quote token
    m4 = run(resolve_pool_meta(
        rpc, cfg, V4_POOL_ID, "uniswap-v4-base", BASE_MINT, ZERO,
        base_decimals=18, quote_decimals=18, quote_symbol="ETH",
        fee_tier=3000))
    assert m4.kind == "v4" and m4.pool_id == V4_POOL_ID
    assert m4.pool == POOL_MANAGER.lower()
    assert m4.quote_token == BASE_WETH.lower()
    # address(0) sorts before every ERC-20 → base is token1
    assert m4.base_is_token0 is False
    assert m4.token1 == BASE_MINT.lower() and m4.token0 == BASE_WETH.lower()
    assert m4.token1_decimals == 18 and m4.token0_decimals == 18


def test_decode_v2_swap_buy_sell_and_token_order():
    meta = meta_v2(base_is_token0=True, base_dec=18, quote_dec=6)
    buy_data = abi_encode(
        ["uint256", "uint256", "uint256", "uint256"],
        [0, 1000 * 10**6, 2 * 10**18, 0]).hex()
    log = {
        "topics": [TOPIC_V2_SWAP, pad_topic_addr(TRADER), pad_topic_addr(BASE_POOL)],
        "data": "0x" + buy_data,
        "transactionHash": "0x" + "aa" * 32,
        "blockNumber": "0x64", "logIndex": "0x1",
    }
    d = decode_swap_log(meta, log)
    assert d["tx_type"] == "buy"
    assert d["base_amount"] == pytest.approx(2.0)
    assert d["quote_amount"] == pytest.approx(1000.0)
    assert d["price"] == pytest.approx(500.0)
    assert d["trader"] == TRADER.lower()
    assert d["tx_hash"] == "0x" + "aa" * 32
    assert d["block_number"] == 100 and d["log_index"] == 1

    sell_data = abi_encode(
        ["uint256", "uint256", "uint256", "uint256"],
        [2 * 10**18, 0, 0, 1000 * 10**6]).hex()
    d2 = decode_swap_log(meta, {**log, "data": "0x" + sell_data})
    assert d2["tx_type"] == "sell"
    assert d2["base_amount"] == pytest.approx(2.0)
    assert d2["quote_amount"] == pytest.approx(1000.0)
    assert d2["price"] == pytest.approx(500.0)

    # base is token1 / quote token0: quote in (a0In) → base out (a1Out) = buy
    meta2 = meta_v2(base_is_token0=False, base_dec=18, quote_dec=6)
    data2 = abi_encode(
        ["uint256", "uint256", "uint256", "uint256"],
        [1000 * 10**6, 0, 0, 2 * 10**18]).hex()
    d3 = decode_swap_log(meta2, {**log, "data": "0x" + data2})
    assert d3["tx_type"] == "buy"
    assert d3["price"] == pytest.approx(500.0)


def test_decode_v3_and_v4_swap_logs():
    meta = meta_v2(base_is_token0=False, base_dec=18, quote_dec=6)
    meta.kind = "v3"
    meta.dex = "uniswap-v3-base"
    # amount0 (quote token0) positive=paid in; amount1 (base token1) negative=out → buy
    v3_data = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [1000 * 10**6, -2 * 10**18, 0, 10**18, 0]).hex()
    log = {
        "topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER), pad_topic_addr(BASE_POOL)],
        "data": "0x" + v3_data,
        "transactionHash": "0x" + "bb" * 32,
        "blockNumber": 101, "logIndex": 2,
    }
    d = decode_swap_log(meta, log)
    assert d["tx_type"] == "buy"
    assert d["base_amount"] == pytest.approx(2.0)
    assert d["quote_amount"] == pytest.approx(1000.0)
    assert d["price"] == pytest.approx(500.0)
    assert d["trader"] == TRADER.lower()

    v3_sell = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [-1000 * 10**6, 2 * 10**18, 0, 10**18, 0]).hex()
    d2 = decode_swap_log(meta, {**log, "data": "0x" + v3_sell})
    assert d2["tx_type"] == "sell" and d2["price"] == pytest.approx(500.0)

    # V4: base is token0
    meta4 = meta_v2(base_is_token0=True, base_dec=18, quote_dec=6)
    meta4.kind = "v4"
    meta4.pool_id = V4_POOL_ID
    meta4.pool = POOL_MANAGER
    v4_buy = abi_encode(
        ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
        [-2 * 10**18, 1000 * 10**6, 0, 10**18, 0, 3000]).hex()
    log4 = {
        "topics": [TOPIC_V4_SWAP, V4_POOL_ID, pad_topic_addr(TRADER)],
        "data": "0x" + v4_buy,
        "transactionHash": "0x" + "cc" * 32,
        "blockNumber": 102, "logIndex": 3,
    }
    d4 = decode_swap_log(meta4, log4)
    assert d4["tx_type"] == "buy"
    assert d4["base_amount"] == pytest.approx(2.0)
    assert d4["quote_amount"] == pytest.approx(1000.0)
    assert d4["price"] == pytest.approx(500.0)
    assert d4["trader"] == TRADER.lower()
    v4_sell = abi_encode(
        ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
        [2 * 10**18, -1000 * 10**6, 0, 10**18, 0, 3000]).hex()
    d5 = decode_swap_log(meta4, {**log4, "data": "0x" + v4_sell})
    assert d5["tx_type"] == "sell" and d5["price"] == pytest.approx(500.0)
    assert decode_swap_log(meta4, {**log4, "topics": [TOPIC_V4_SWAP]}) is None


def test_units_and_sqrt_price_helper():
    assert float(format_units(2 * 10**18, 18)) == 2.0
    assert parse_units("1.5", 18) == 15 * 10**17
    assert parse_units("0.0000001", 6) == 0  # truncates, never overspends
    meta = meta_v2(base_is_token0=True, base_dec=18, quote_dec=18)
    meta.quote_decimals = 18
    meta.quote_token = BASE_QUOTE
    # raw token1/token0 ratio = 4 → human price 4 when both are 18-dec
    p = price_from_sqrt_price_x96(meta, 2 * 2**96)
    assert p == pytest.approx(4.0)
    meta2 = meta_v2(base_is_token0=False, base_dec=18, quote_dec=18)
    meta2.quote_decimals = 18
    p2 = price_from_sqrt_price_x96(meta2, 2 * 2**96)
    assert p2 == pytest.approx(0.25)


def test_erc20_info_cached_and_balance():
    rpc = FakeRpc(decimals=6, symbol="USDC", total_supply=10**12,
                  balances={BASE_QUOTE.lower(): 42})
    info = run(erc20_info(rpc, BASE_QUOTE))
    assert info == {"decimals": 6, "symbol": "USDC", "total_supply": 10**12}
    calls_before = len(rpc.eth_calls)
    info2 = run(erc20_info(rpc, BASE_QUOTE))
    assert info2 == info and len(rpc.eth_calls) == calls_before
    assert run(erc20_balance(rpc, BASE_QUOTE, TRADER)) == 42


# ── tape probe ───────────────────────────────────────────────────────────────

class FakeGecko:
    def __init__(self, rows=None, exc=None, last_status=200):
        self.rows = rows or []
        self.exc = exc
        self.last_status = last_status
        self.closed = False

    async def pool_trades(self, pool_address, min_volume_usd=0.0, limit=300):
        if self.exc:
            raise self.exc
        return self.rows

    async def close(self):
        self.closed = True


def _gecko_trade_rows(n=40, wallets=25, volume=10.0):
    rows = []
    for i in range(n):
        rows.append({"attributes": {
            "tx_from_address": f"0x{i % wallets:040x}",
            "volume_in_usd": str(volume),
            "kind": "buy" if i % 2 == 0 else "sell",
            "block_number": i + 1,
        }})
    return rows


def test_probe_evm_pool_pass_and_rejects():
    evm_discovery._PROBE_CACHE.clear()
    cfg = make_cfg()
    pool = MarketPool(market="base", mint=BASE_MINT, pool=BASE_POOL)

    ok = run(evm_discovery.probe_evm_pool(
        cfg, pool, gecko_client=FakeGecko(_gecko_trade_rows())))
    assert ok["ok"] is True and ok["reason"] == ""
    f = ok["features"]
    assert f["swaps"] == 40 and f["distinct_traders"] == 25
    assert f["median_trade_usd"] == pytest.approx(10.0)
    assert f["total_usd"] == pytest.approx(400.0)
    assert f["dust_share"] == 0.0 and f["buy_share"] == pytest.approx(0.5)
    assert f["top_wallet_share"] == pytest.approx(20.0 / 400.0)

    # thin
    pool2 = MarketPool(market="base", mint=BASE_MINT, pool="0x" + "51" * 20)
    thin = run(evm_discovery.probe_evm_pool(
        cfg, pool2, gecko_client=FakeGecko(_gecko_trade_rows(n=10))))
    assert thin["ok"] is False and thin["reason"] == "thin_tape_10"

    # dust farm (all sub-$1 tickets)
    pool3 = MarketPool(market="base", mint=BASE_MINT, pool="0x" + "52" * 20)
    dust = run(evm_discovery.probe_evm_pool(
        cfg, pool3, gecko_client=FakeGecko(_gecko_trade_rows(n=30, volume=0.5))))
    assert dust["ok"] is False and dust["reason"].startswith("dust_farm_")

    # single actor
    pool4 = MarketPool(market="base", mint=BASE_MINT, pool="0x" + "53" * 20)
    single = run(evm_discovery.probe_evm_pool(
        cfg, pool4, gecko_client=FakeGecko(_gecko_trade_rows(wallets=5))))
    assert single["ok"] is False and single["reason"] == "single_actor_tape_5wallets"

    # unavailable fail-closed
    pool5 = MarketPool(market="base", mint=BASE_MINT, pool="0x" + "54" * 20)
    unavail = run(evm_discovery.probe_evm_pool(
        cfg, pool5, gecko_client=FakeGecko(exc=RuntimeError("gecko down"))))
    assert unavail == {"ok": False, "reason": "probe_unavailable", "features": {}}


# ── screen: GoPlus + Blockscout + on-chain logs ─────────────────────────────

def _goplus_payload(mint, **row_over):
    row = {
        "is_honeypot": "0",
        "buy_tax": "0.01",
        "sell_tax": "0.02",
        "holder_count": "1500",
        "top10_holders": [{"percent": "0.05"}, {"percent": "0.10"}],
        "creator_percent": "0.05",
        "creator_address": "0x" + "77" * 20,
        "is_mintable": "0",
        "can_take_back_ownership": "0",
        "lp_holders": [{"percent": "0.9", "is_locked": 1}],
    }
    row.update(row_over)
    return {"code": 200, "result": {mint.lower(): row}}


def test_screen_goplus_pass_honeypot_tax_and_unavailable(monkeypatch):
    cfg = make_cfg(goplus_chain_id=8453)
    mint = BASE_MINT
    pool = MarketPool(market="base", mint=mint, pool=BASE_POOL)
    acfg = SimpleNamespace(min_holders=100, max_top10_holder_rate=0.35,
                           organic_screen_max_dev_hold_pct=0.12,
                           max_buy_sell_tax_pct=5.0)

    async def fake_get(url, session=None, timeout=8.0):
        return _goplus_payload(mint)

    monkeypatch.setattr(evm_screen, "_get_json", fake_get)
    ok, reason, feats = run(evm_screen.screen_evm_token(cfg, pool, adapter_cfg=acfg))
    assert ok is True and reason == ""
    assert feats["holders"] == 1500
    assert feats["top10_pct"] == pytest.approx(0.15)
    assert feats["creator"] == "0x" + "77" * 20
    assert feats["creator_pct"] == pytest.approx(0.05)
    assert feats["buy_tax"] == pytest.approx(1.0)
    assert feats["sell_tax"] == pytest.approx(2.0)
    assert feats["is_honeypot"] is False
    assert feats["renounced_mint"] is True and feats["renounced_freeze"] is True
    assert feats["source"] == "goplus"

    evm_screen._GOPLUS_CACHE.clear()
    async def hp_get(url, session=None, timeout=8.0):
        return _goplus_payload(mint, is_honeypot="1")

    monkeypatch.setattr(evm_screen, "_get_json", hp_get)
    ok, reason, feats = run(evm_screen.screen_evm_token(cfg, pool, adapter_cfg=acfg))
    assert ok is False and reason == "honeypot"
    assert feats["is_honeypot"] is True

    evm_screen._GOPLUS_CACHE.clear()
    async def tax_get(url, session=None, timeout=8.0):
        return _goplus_payload(mint, buy_tax="0.08")

    monkeypatch.setattr(evm_screen, "_get_json", tax_get)
    ok, reason, _ = run(evm_screen.screen_evm_token(cfg, pool, adapter_cfg=acfg))
    assert ok is False and reason == "max_buy_sell_tax_pct"

    # GoPlus unavailable + on-chain RPC unavailable → fail closed
    evm_screen._GOPLUS_CACHE.clear()
    async def none_get(url, session=None, timeout=8.0):
        return None

    monkeypatch.setattr(evm_screen, "_get_json", none_get)
    ok, reason, feats = run(evm_screen.screen_evm_token(
        cfg, pool, adapter_cfg=acfg))
    assert ok is False and reason == "screen_unavailable" and feats == {}

    # Empty GoPlus result (Robinhood chain 4663 behaviour) falls through to RPC
    evm_screen._GOPLUS_CACHE.clear()
    async def empty_get(url, session=None, timeout=8.0):
        return {"code": 200, "result": {}}

    monkeypatch.setattr(evm_screen, "_get_json", empty_get)
    eoa_rpc = FakeRpc(code="0x")
    ok, reason, _ = run(evm_screen.screen_evm_token(
        cfg, pool, adapter_cfg=acfg, rpc=eoa_rpc))
    assert ok is False and reason == "not_contract"


def test_screen_blockscout_fallback(monkeypatch):
    cfg = make_cfg(goplus_chain_id=None,
                   blockscout_base="https://bs.example/api/v2")
    mint = BASE_MINT
    pool = MarketPool(market="base", mint=mint, pool=BASE_POOL)
    acfg = SimpleNamespace(min_holders=100, max_top10_holder_rate=0.35,
                           organic_screen_max_dev_hold_pct=0.12,
                           max_buy_sell_tax_pct=5.0)
    supply = 1000 * 10**18
    creator = "0x" + "88" * 20

    async def bs_get(url, session=None, timeout=8.0):
        if url.endswith(f"/tokens/{mint}"):
            return {"total_supply": str(supply), "holders_count": "1200",
                    "creator_address": creator}
        if url.endswith(f"/tokens/{mint}/holders"):
            return {"items": [
                {"address": {"hash": "0x" + "99" * 20}, "value": str(150 * 10**18)},
                {"address": {"hash": creator}, "value": str(50 * 10**18)},
                {"address": {"hash": "0x" + "9a" * 20}, "value": str(100 * 10**18)},
            ]}
        return None

    monkeypatch.setattr(evm_screen, "_get_json", bs_get)
    rpc = FakeRpc(
        code="0x6080", total_supply=supply, decimals=18,
        owner_word="0x" + "00" * 32)
    ok, reason, feats = run(evm_screen.screen_evm_token(
        cfg, pool, adapter_cfg=acfg, rpc=rpc))
    assert ok is True, reason
    assert feats["source"] == "blockscout"
    assert feats["holders"] == 1200
    assert feats["top10_pct"] == pytest.approx(0.30)
    assert feats["creator"].lower() == creator.lower()
    assert feats["creator_pct"] == pytest.approx(0.05)
    assert feats["renounced_freeze"] is True


def _transfer_log(from_addr, to_addr, value, block, log_index, tx_hash):
    return {
        "address": BASE_MINT,
        "topics": [evm_screen.TOPIC_TRANSFER,
                   pad_topic_addr(from_addr), pad_topic_addr(to_addr)],
        "data": abi_encode(["uint256"], [int(value)]).hex(),
        "blockNumber": hex(block), "logIndex": hex(log_index),
        "transactionHash": tx_hash,
    }


def test_transfer_log_holder_reconstruction_and_screen_onchain_fallback(monkeypatch):
    a = "0x" + "a1" * 20
    b = "0x" + "b2" * 20
    c = "0x" + "c3" * 20
    logs = [
        _transfer_log(a, b, 300 * 10**18, 101, 0, "0xt1"),
        _transfer_log(ZERO, a, 1000 * 10**18, 100, 0, "0xmint"),
        _transfer_log(b, c, 100 * 10**18, 101, 1, "0xt2"),
        _transfer_log(a, ZERO, 200 * 10**18, 102, 0, "0xt3"),
        _transfer_log(c, a, 50 * 10**18, 103, 0, "0xt4"),
    ]
    rec = reconstruct_holders_from_transfer_logs(logs, total_supply=800 * 10**18)
    assert rec["holder_count"] == 3
    assert rec["balances"][a] == 550 * 10**18
    assert rec["balances"][b] == 200 * 10**18
    assert rec["balances"][c] == 50 * 10**18
    assert rec["top1_pct"] == pytest.approx(550 / 800)
    assert rec["top10_pct"] == pytest.approx(1.0)
    assert rec["first_mint_tx"] == "0xmint"

    # On-chain screen fallback: GoPlus off, Blockscout blocked (None),
    # token_info carries creation_block; holder balances rebuilt from logs.
    cfg = make_cfg(goplus_chain_id=None,
                   blockscout_base="https://blocked.example/api/v2")
    pool = MarketPool(market="base", mint=BASE_MINT, pool=BASE_POOL)
    acfg = SimpleNamespace(min_holders=0, max_top10_holder_rate=1.0,
                           organic_screen_max_dev_hold_pct=0.12,
                           max_buy_sell_tax_pct=5.0)

    async def blocked_get(url, session=None, timeout=8.0):
        return None

    monkeypatch.setattr(evm_screen, "_get_json", blocked_get)
    rpc = FakeRpc(
        code="0x6080", total_supply=800 * 10**18, decimals=18,
        owner_word="0x" + "00" * 32, logs=logs,
        transactions={"0xmint": {"from": c}}, block_num=200)
    ok, reason, feats = run(evm_screen.screen_evm_token(
        cfg, pool, adapter_cfg=acfg, rpc=rpc,
        token_info={"creation_block": 100}))
    assert ok is True, reason
    assert feats["source"] == "onchain_logs"
    assert feats["holders"] == 3
    assert feats["top10_pct"] == pytest.approx(1.0)
    assert feats["creator"].lower() == c.lower()
    assert feats["creator_pct"] == pytest.approx(50 / 800)
    # creator balance 6.25% <= 12% dev gate, top10 100% <= configured cap

    # logs unavailable → fail-closed
    rpc_bad = FakeRpc(code="0x6080", total_supply=800 * 10**18,
                      decimals=18, owner_word="0x" + "00" * 32,
                      fail_logs=True, block_num=200)
    ok2, reason2, feats2 = run(evm_screen.screen_evm_token(
        cfg, pool, adapter_cfg=acfg, rpc=rpc_bad,
        token_info={"creation_block": 100}))
    assert ok2 is False and reason2 == "screen_unavailable" and feats2 == {}


# ── history / persistence / calibration ─────────────────────────────────────

class FakeGeckoOHLCV:
    def __init__(self, bars):
        self.bars = sorted(bars, key=lambda r: r[0])
        self.calls = []

    async def pool_ohlcv(self, pool_address, timeframe="minute", aggregate=1,
                         limit=1000, before_timestamp=None):
        self.calls.append((pool_address, timeframe, aggregate, limit,
                           before_timestamp))
        rows = [b for b in self.bars
                if before_timestamp is None or b[0] < int(before_timestamp)]
        return rows[-int(limit):]

    async def close(self):
        return None


def _make_ohlcv_bars(n, before_ts, spacing=60):
    end = int(before_ts) - spacing
    start = end - (n - 1) * spacing
    rows = []
    for i in range(n):
        t = start + i * spacing
        p = 2000.0 * (1.0 + 0.05 * math.sin(i / 7.0)
                      + 0.02 * math.sin(i / 2.3)
                      + 0.004 * ((i * 37) % 11 - 5) / 5.0)
        o = p * (1 + 0.001 * math.sin(i))
        c = p * (1 + 0.0015 * math.cos(i * 1.3))
        h = max(o, c) * 1.01
        l = min(o, c) * 0.99
        v = 10000.0 * (1.0 + 0.4 * math.sin(i / 5.0)
                       + 0.1 * math.cos(i / 1.7))
        rows.append([t, o, h, l, c, v])
    return rows


def test_pool_history_candles_pagination_and_native_scale():
    cfg = make_cfg()
    before = int(time.time()) - 60
    bars = _make_ohlcv_bars(1200, before)
    gecko = FakeGeckoOHLCV(bars)
    out = run(pool_history_candles(
        cfg, BASE_POOL, gecko, lookback_seconds=20 * 3600,
        before_ts=before, native_usd=2000.0))
    times = [c["time"] for c in out]
    assert len(out) == 1200
    assert times == sorted(times) and times[-1] < before
    assert all(before - 20 * 3600 <= t < before for t in times)
    c0 = out[0]
    raw = next(b for b in bars if b[0] == c0["time"])
    assert c0["open"] == pytest.approx(raw[1] / 2000.0)
    assert c0["high"] == pytest.approx(raw[2] / 2000.0)
    assert c0["low"] == pytest.approx(raw[3] / 2000.0)
    assert c0["close"] == pytest.approx(raw[4] / 2000.0)
    assert c0["volume"] == pytest.approx(raw[5] / 2000.0)
    assert c0["buy_volume"] + c0["sell_volume"] == pytest.approx(c0["volume"])
    assert c0["pool_sol"] == 0.0 and c0["market_cap_usd"] == 0.0
    # pagination: at most 1000 rows per call, older cursor used
    assert len(gecko.calls) >= 2
    assert gecko.calls[0][4] == before
    assert gecko.calls[1][4] < before


def test_fetch_history_persist_and_calibrate_from_mint_history(tmp_path, monkeypatch):
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    before = int(time.time()) - 30
    bars = _make_ohlcv_bars(150, before)
    adapter._discovery_client = FakeGeckoOHLCV(bars)

    db = tmp_path / "price.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE recordings (id INTEGER PRIMARY KEY, mint TEXT, started_at REAL);
        CREATE TABLE candles (recording_id INTEGER, time INTEGER,
            open REAL, high REAL, low REAL, close REAL,
            volume REAL, buy_volume REAL, sell_volume REAL, pool_sol REAL);
    """)
    conn.commit()
    conn.close()
    monkeypatch.setenv("PUMPCHART_PRICE_DB", str(db))
    token_info = {
        "mint": BASE_MINT, "pair_address": BASE_POOL,
        "native_usd": 2000.0, "quote_usd": 2000.0,
    }
    count = run(adapter.fetch_history(
        token_info, before_unix=before, lookback_seconds=86400, source="chain"))
    assert count == 150
    conn = sqlite3.connect(db)
    n_rows, sources = conn.execute(
        "SELECT COUNT(*), GROUP_CONCAT(DISTINCT source) FROM mint_history_candles"
    ).fetchone()
    conn.close()
    assert n_rows == 150 and sources == "chain"

    from session_calibrator import calibrate_from_mint_history
    overrides = calibrate_from_mint_history(
        BASE_MINT, before, db_path=str(db), lookback_seconds=86400.0)
    assert isinstance(overrides, dict) and overrides
    assert "sigma_mu" in overrides or "lambda_mu" in overrides
    assert abs(overrides.get("sigma_mu", 1.0)) <= 1.0


def test_adapter_calibrate_persists_history_then_calls_base(monkeypatch):
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    calls = {}

    async def fake_fetch(ti, before_unix, lookback_seconds, *, source="chain"):
        calls["fetch"] = (ti.get("mint"), before_unix, lookback_seconds, source)
        return 12

    async def fake_init(mint, started_at, params, db_path=None,
                        persist_result=False):
        calls["init"] = (mint, started_at, dict(params), persist_result)
        return {"sigma_mu": 0.1}, {"source": "mint_history"}

    import calibration_startup
    monkeypatch.setattr(adapter, "fetch_history", fake_fetch)
    monkeypatch.setattr(calibration_startup, "initialize_calibration", fake_init)
    merged, audit = run(adapter.calibrate(
        BASE_MINT, 1700000000.0,
        {"v2_calibration_history_seconds": 3600},
        token_info={"mint": BASE_MINT, "pair_address": BASE_POOL},
        persist_result=True))
    assert calls["fetch"] == (BASE_MINT, 1700000000.0, 3600.0, "chain")
    assert calls["init"][0] == BASE_MINT and calls["init"][3] is True
    assert merged == {"sigma_mu": 0.1}
    assert audit["source"] == "mint_history"
    assert "history_source" in audit and "history_inserted" in audit


# ── calldata builders ────────────────────────────────────────────────────────

def _decode_call(data, types):
    raw = data[2:] if data.startswith("0x") else data
    sel = "0x" + raw[:8]
    args = abi_decode(types, bytes.fromhex(raw[8:])) if types else ()
    return sel, args


def test_router_calldata_builders():
    a = "0x" + "10" * 20
    b = "0x" + "20" * 20
    c = "0x" + "30" * 20
    recipient = "0x" + "40" * 20

    sel, args = _decode_call(encode_erc20_approve(b, 123), ["address", "uint256"])
    assert sel == "0x095ea7b3" and args[0].lower() == b.lower() and args[1] == 123
    sel, args = _decode_call(
        encode_permit2_approve(a, b, 999, 123456),
        ["address", "address", "uint160", "uint48"])
    assert sel == "0x87517c45" and args[2] == 999 and args[3] == 123456
    assert encode_weth_deposit() == "0xd0e30db0"
    sel, args = _decode_call(encode_weth_withdraw(500), ["uint256"])
    assert sel == "0x2e1a7d4d" and args[0] == 500

    # V2 uniswap
    sel, args = _decode_call(
        encode_v2_swap(1000, 900, [a, b], recipient, 1700000100),
        ["uint256", "uint256", "address[]", "address", "uint256"])
    assert sel == "0x38ed1739"
    assert args[:2] == (1000, 900) and list(args[2]) == [a, b]
    assert args[3].lower() == recipient.lower() and args[4] == 1700000100
    assert _decode_call(encode_v2_swap(
        1000, 900, [a, b], recipient, 1, fee_on_transfer=True),
        ["uint256", "uint256", "address[]", "address", "uint256"])[0] == "0x5c11d795"
    sel, args = _decode_call(
        encode_v2_swap(1000, 900, [a, b], recipient, 5, kind="eth_for_tokens"),
        ["uint256", "address[]", "address", "uint256"])
    assert sel == "0x7ff36ab5" and args[0] == 900 and list(args[1]) == [a, b]
    sel, args = _decode_call(
        encode_v2_swap(1000, 900, [a, b], recipient, 5, kind="tokens_for_eth"),
        ["uint256", "uint256", "address[]", "address", "uint256"])
    assert sel == "0x18cbafe5"
    # Aerodrome Route[] form
    sel, args = _decode_call(
        encode_v2_swap(1000, 900, [a, b, c], recipient, 5,
                       aerodrome=True, stable=True),
        ["uint256", "uint256", "(address,address,bool)[]", "address", "uint256"])
    assert sel == "0xf41766d8"
    assert [(r[0], r[1], r[2]) for r in args[2]] == [(a, b, True), (b, c, True)]

    # V3 exactInputSingle (SwapRouter02 7-field vs legacy 8-field)
    sel, args = _decode_call(
        encode_v3_exact_input_single(a, b, 3000, recipient, 1000, 900),
        ["(address,address,uint24,address,uint256,uint256,uint160)"])
    assert sel == "0x04e45aaf"
    assert args[0] == (a, b, 3000, recipient, 1000, 900, 0)
    sel, args = _decode_call(
        encode_v3_exact_input_single(a, b, 500, recipient, 1000, 900, deadline=77),
        ["(address,address,uint24,address,uint256,uint256,uint256,uint160)"])
    assert sel == "0x414bf389"
    assert args[0][4] == 77 and args[0][5] == 1000

    path = encode_v3_path([a, b, c], [500, 3000])
    assert path[:20] == bytes.fromhex(a[2:])
    assert int.from_bytes(path[20:23], "big") == 500
    assert path[23:43] == bytes.fromhex(b[2:])
    assert int.from_bytes(path[43:46], "big") == 3000
    assert path[46:] == bytes.fromhex(c[2:])

    # Universal Router V3_SWAP_EXACT_IN payload + execute wrapper
    v3_payload = encode_universal_v3_exact_in(
        recipient, 1000, 900, [a, b], 3000, payer_is_user=False)
    r, amt_in, amt_out, packed, payer = abi_decode(
        ["address", "uint256", "uint256", "bytes", "bool"], v3_payload)
    assert r.lower() == recipient.lower() and amt_in == 1000 and amt_out == 900
    assert packed == encode_v3_path([a, b], [3000]) and payer is False

    sel, args = _decode_call(
        encode_universal_execute(bytes([0x0b, 0x00]), [v3_payload], 1700000200),
        ["bytes", "bytes[]", "uint256"])
    assert sel == "0x3593564c"
    assert args[0] == bytes([0x0b, 0x00]) and list(args[1]) == [v3_payload]
    assert args[2] == 1700000200
    sel, _ = _decode_call(encode_universal_execute(b"\x00", [v3_payload]),
                          ["bytes", "bytes[]"])
    assert sel == "0x24856bc3"

    wrap = encode_universal_wrap_eth(recipient, 5000)
    assert abi_decode(["address", "uint256"], wrap) == (recipient, 5000)
    unwrap = encode_universal_unwrap_weth(recipient, 10)
    assert abi_decode(["address", "uint256"], unwrap) == (recipient, 10)

    # Universal Router V4_SWAP: SWAP_EXACT_IN_SINGLE + SETTLE_ALL + TAKE_ALL
    v4_input = encode_universal_v4_swap_input(
        b, a, 3000, 60, 1000, 900, hooks=ZERO)
    actions, params = abi_decode(["bytes", "bytes[]"], v4_input)
    assert actions == bytes([0x06, 0x0C, 0x0F])
    assert len(params) == 3
    key, zfo, amt_in, amt_out, hook_data = abi_decode(
        ["(address,address,uint24,int24,address)", "bool",
         "uint128", "uint128", "bytes"], params[0])
    lo, hi = sorted([a.lower(), b.lower()])
    assert key[0].lower() == lo and key[1].lower() == hi
    assert key[2] == 3000 and key[3] == 60 and key[4] == ZERO
    assert zfo is (b.lower() == lo)
    assert amt_in == 1000 and amt_out == 900 and hook_data == b""
    assert abi_decode(["address", "uint256"], params[1]) == (b, 1000)
    assert abi_decode(["address", "uint256"], params[2]) == (a, 900)
    assert abi_decode(["address", "uint256"], encode_v4_settle_all(a, 5)) == (a, 5)
    assert abi_decode(["address", "uint256"], encode_v4_take_all(a, 5)) == (a, 5)
    single = encode_v4_swap_exact_in_single(a, b, 500, 10, 7, 6, hooks=ZERO)
    assert len(abi_decode(["(address,address,uint24,int24,address)", "bool",
                           "uint128", "uint128", "bytes"], single)) == 5


# ── signer / execution adapter basics + canonical conversion ─────────────────

def test_evm_signer_derivation_and_validation():
    key = "0x" + "00" * 31 + "01"
    s = EvmSigner(key)
    expected = "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"
    assert s.address == expected
    assert s.pubkey() == expected
    s2 = EvmSigner("00" * 31 + "01")     # bare hex accepted
    assert s2.address == expected
    with pytest.raises(ValueError):
        EvmSigner("0x1234")


def test_execution_adapter_canonical_units_and_buy_failure_lifecycle():
    cfg = make_cfg()
    signer = EvmSigner("0x" + "00" * 31 + "01")
    ti = {
        "mint": BASE_MINT, "quote_token": BASE_QUOTE, "quote_symbol": "USDC",
        "quote_decimals": 6, "decimals": 18, "dex": "uniswap-v3-base",
        "fee_tier": 3000, "quote_usd": 1.0, "native_usd": 2000.0,
    }
    rpc = FakeRpc()
    ex = EvmExecutionAdapter(cfg, signer, ti, rpc=rpc)
    assert ex.quote_is_wrapped_native is False
    assert ex._ratio_now() == pytest.approx(1.0 / 2000.0)
    trader = SimpleNamespace(_last_price=1.0, buy_slippage_bps=0.0,
                             slippage_bps=0.0)
    # 2000 USDC (= 1 native ETH at native_usd=2000) buys 1 base token at 1 ETH/base
    min_buy = ex._min_out_raw(trader, 2000 * 10**6, "buy")
    assert min_buy == 10**18
    # selling 1 base token (1 ETH) yields 2000 USDC
    min_sell = ex._min_out_raw(trader, 10**18, "sell")
    assert min_sell == 2000 * 10**6

    # WETH-quoted pool ratio is exactly 1 even without USD rates.
    ti_w = {"mint": BASE_MINT, "quote_token": BASE_WETH, "quote_symbol": "WETH",
            "quote_decimals": 18, "decimals": 18, "dex": "uniswap-v3-base"}
    ex_w = EvmExecutionAdapter(cfg, signer, ti_w, rpc=rpc)
    assert ex_w.quote_is_wrapped_native is True and ex_w._ratio_now() == 1.0

    # Failed buy (missing router config) calls _fail_buy_flat and clears flags.
    bad_cfg = make_cfg(routers={})
    ex_bad = EvmExecutionAdapter(bad_cfg, signer, ti, rpc=rpc)
    failed = {}

    class FakeTrader:
        _swap_in_flight = False
        _buy_tx_in_flight = False
        buy_size_sol = 0.01
        _last_price = 1.0
        buy_slippage_bps = 100
        slippage_bps = 100
        current_trade = SimpleNamespace(status="pending", tx_hash_buy="",
                                        size_tokens=0.0, cost_sol=0.0,
                                        entry_time=123)
        _journal_event = lambda self, kind, **kw: None

        async def _fail_buy_flat(self, detail, reason):
            failed["detail"] = detail
            failed["reason"] = reason

        async def _broadcast_status(self, *a, **k):
            return None

    tr = FakeTrader()
    res = run(ex_bad.execute_buy(tr, "signal"))
    assert res is None
    assert "evm_router_not_configured" in failed["detail"]
    assert tr._swap_in_flight is False and tr._buy_tx_in_flight is False


def test_execution_adapter_router_dispatch_plans():
    cfg = make_cfg()
    signer = EvmSigner("0x" + "00" * 31 + "01")
    wallet = signer.pubkey()
    ti = {
        "mint": BASE_MINT, "quote_token": BASE_QUOTE, "quote_symbol": "USDC",
        "quote_decimals": 6, "decimals": 18, "dex": "uniswap-v3-base",
        "fee_tier": 3000, "quote_usd": 1.0, "native_usd": 2000.0,
        "tick_spacing": 60,
    }
    rpc = FakeRpc()
    ex = EvmExecutionAdapter(cfg, signer, ti, rpc=rpc)
    deadline = 1700000300

    # direct V3 SwapRouter02 (7-field, no deadline)
    plan_v3 = ex._build_swap_plan(
        "v3", cfg.routers["uniswap-v3-base"], BASE_QUOTE, BASE_MINT,
        1000, 900, wallet, deadline)
    assert plan_v3["to"] == SWAPROUTER02 and plan_v3["value"] == 0
    sel, args = _decode_call(
        plan_v3["data"],
        ["(address,address,uint24,address,uint256,uint256,uint160)"])
    assert sel == "0x04e45aaf" and args[0][2] == 3000

    # Universal Router V3_SWAP_EXACT_IN (no native wrap)
    uspec = {"kind": "universal", "router": UNIVERSAL_ROUTER,
             "default_fee": 3000}
    plan_u = ex._build_swap_plan(
        "universal_v3", uspec, BASE_QUOTE, BASE_MINT, 1000, 900,
        wallet, deadline, fee_override=500)
    assert plan_u["to"] == UNIVERSAL_ROUTER and plan_u["value"] == 0
    sel, args = _decode_call(
        plan_u["data"], ["bytes", "bytes[]", "uint256"])
    assert sel == "0x3593564c" and args[0] == b"\x00"
    assert args[2] == deadline
    recip, amt_in, amt_out, path, payer = abi_decode(
        ["address", "uint256", "uint256", "bytes", "bool"], list(args[1])[0])
    assert recip.lower() == wallet.lower() and amt_in == 1000
    assert path == encode_v3_path([BASE_QUOTE, BASE_MINT], [500])
    assert payer is True

    # Universal native buy wraps via WRAP_ETH; sell unwraps to native
    plan_wrap = ex._plan_universal_v3(
        uspec, BASE_QUOTE, BASE_MINT, 1000, 900, wallet, deadline,
        wrap_native_from_value=True)
    assert plan_wrap["value"] == 1000
    _, args = _decode_call(plan_wrap["data"], ["bytes", "bytes[]", "uint256"])
    assert args[0] == bytes([0x0B, 0x00])
    wr_recip, wr_amount = abi_decode(
        ["address", "uint256"], list(args[1])[0])
    assert wr_recip.lower() == UNIVERSAL_ROUTER.lower() and wr_amount == 1000
    _, amt_in, _, _, payer2 = abi_decode(
        ["address", "uint256", "uint256", "bytes", "bool"],
        list(args[1])[1])
    assert amt_in == 1000 and payer2 is False

    plan_unwrap = ex._plan_universal_v3(
        uspec, BASE_MINT, BASE_QUOTE, 1000, 900, wallet, deadline,
        unwrap_weth_to=wallet)
    _, args = _decode_call(plan_unwrap["data"], ["bytes", "bytes[]", "uint256"])
    assert args[0] == bytes([0x00, 0x0C])
    swap_recip, _, _, _, payer3 = abi_decode(
        ["address", "uint256", "uint256", "bytes", "bool"],
        list(args[1])[0])
    assert swap_recip.lower() == UNIVERSAL_ROUTER.lower() and payer3 is True
    unwrap_recip, unwrap_min = abi_decode(
        ["address", "uint256"], list(args[1])[1])
    assert unwrap_recip.lower() == wallet.lower() and unwrap_min == 900

    # V4_SWAP via Universal Router requires tick_spacing and emits 0x10
    v4spec = {"kind": "universal", "router": UNIVERSAL_ROUTER, "v4": True}
    plan_v4 = ex._build_swap_plan(
        "v4", v4spec, BASE_QUOTE, BASE_MINT, 1000, 900, wallet, deadline)
    _, args = _decode_call(plan_v4["data"], ["bytes", "bytes[]", "uint256"])
    assert args[0] == bytes([0x10])
    actions, params = abi_decode(["bytes", "bytes[]"], list(args[1])[0])
    assert actions == bytes([0x06, 0x0C, 0x0F]) and len(params) == 3
    # missing tick_spacing → explicit unsupported error
    ex_no_ts = EvmExecutionAdapter(
        cfg, signer, {k: v for k, v in ti.items() if k != "tick_spacing"},
        rpc=rpc)
    try:
        ex_no_ts._v4_params(v4spec)
        raise AssertionError("expected v4 unsupported")
    except RuntimeError as e:
        assert "evm_v4_execution_unsupported" in str(e)


def test_execution_sell_records_status_and_landed_resolution():
    cfg = make_cfg()
    signer = EvmSigner("0x" + "00" * 31 + "01")
    tx = "0x" + "de" * 32
    rpc = FakeRpc(receipts={
        tx: {"status": "0x1", "blockNumber": "0x2a",
             "gasUsed": "0x5208", "effectiveGasPrice": "0x3b9aca00"},
    })
    ti = {"mint": BASE_MINT, "quote_token": BASE_WETH, "quote_symbol": "WETH",
          "quote_decimals": 18, "decimals": 18, "dex": "uniswap-v3-base",
          "fee_tier": 3000}
    ex = EvmExecutionAdapter(cfg, signer, ti, rpc=rpc)
    now = time.time()
    ex._sell_records[tx] = {"proceeds": 1.5, "fee": 0.0001, "ts": now}
    trader = SimpleNamespace(_last_sell_sig=tx, _last_price=1.0)
    assert run(ex.tx_proceeds(trader, tx)) == (1.5, 0.0001)
    assert run(ex.resolve_landed_sell_sig(trader, now - 1.0)) == (
        tx, 1.5, 0.0001)
    st = run(ex.signature_status(trader, tx))
    assert st == {"err": None, "confirmationStatus": "finalized", "slot": 42}
    assert ex.explorer_url(tx) == f"https://basescan.org/tx/{tx}"
    assert run(ex.cleanup(trader)) is None
    # reverted receipt → err / no landed resolution
    bad = "0x" + "ad" * 32
    rpc.receipts[bad] = {"status": "0x0", "blockNumber": "0x2b"}
    st2 = run(ex.signature_status(trader, bad))
    assert st2["err"] == "reverted"
    trader._last_sell_sig = bad
    # the reverted last broadcast does not hide an earlier landed sell
    assert run(ex.resolve_landed_sell_sig(trader, now - 1.0)) == (
        tx, 1.5, 0.0001)
    ex._sell_records.clear()
    assert run(ex.resolve_landed_sell_sig(trader, now - 1.0)) is None


# ── tape normalization (canonical native units) ──────────────────────────────

def test_tape_client_normalizes_usdc_quote_to_canonical_native(monkeypatch):
    cfg = make_cfg()
    base, quote = BASE_MINT, BASE_QUOTE
    # V3 pool: token0 = base, token1 = USDC (base_is_token0 True)
    v3_buy = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [-2 * 10**18, 4000 * 10**6, 0, 10**18, 0]).hex()
    log1 = {
        "topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER), pad_topic_addr(BASE_POOL)],
        "data": "0x" + v3_buy, "transactionHash": "0x" + "d1" * 32,
        "blockNumber": hex(100), "logIndex": hex(1),
    }
    # same tx/log duplicate + a second distinct sell log
    v3_sell = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [1 * 10**18, -1500 * 10**6, 0, 10**18, 0]).hex()
    log2 = {
        "topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER), pad_topic_addr(BASE_POOL)],
        "data": "0x" + v3_sell, "transactionHash": "0x" + "d2" * 32,
        "blockNumber": hex(100), "logIndex": hex(2),
    }
    rpc = FakeRpc(
        token0=base, token1=quote,
        logs=[log1, dict(log1), log2],
        transactions={"0x" + "d1" * 32: {"from": "0x" + "e1" * 20},
                      "0x" + "d2" * 32: {"from": "0x" + "e2" * 20}},
        block_num=100, block_ts=1700000000)
    token_info = {
        "mint": base, "pair_address": BASE_POOL, "dex": "uniswap-v3-base",
        "quote_token": quote, "quote_symbol": "USDC", "quote_decimals": 6,
        "decimals": 18, "fee_tier": 3000,
        "quote_usd": 1.0, "native_usd": 2000.0,
        "market_cap_usd": 123456.0, "liquidity_usd": 400000.0,
    }
    client = EvmTapeClient(cfg, token_info, rpc=rpc, poll_seconds=0.01,
                           ds_refresh_seconds=60.0)

    async def scenario():
        gen = client.stream()
        t1 = await asyncio.wait_for(gen.__anext__(), 2.0)
        t2 = await asyncio.wait_for(gen.__anext__(), 2.0)
        client.stop()
        await gen.aclose()
        return t1, t2

    t1, t2 = run(scenario())
    # ratio = quote_usd/native_usd = 1/2000
    assert t1["mint"] == base
    assert t1["tx_type"] == "buy"
    assert t1["token_amount"] == pytest.approx(2.0)
    assert t1["sol_amount"] == pytest.approx(4000.0 / 2000.0)     # 2 ETH
    assert t1["price"] == pytest.approx(2000.0 / 2000.0)          # 1 ETH/base
    assert t1["timestamp"] == 1700000000.0
    assert t1["trader"] == TRADER.lower()          # topic sender, no tx lookup
    assert t1["tx_hash"] == "0x" + "d1" * 32
    assert t1["market_cap_usd"] == 123456.0
    # depth = liq/(2*quote_usd) quote units × ratio = 400000/(2*2000) = 100 ETH
    assert t1["pool_sol"] == pytest.approx(100.0)
    assert t1["synthetic"] is False
    assert t2["tx_type"] == "sell"
    assert t2["sol_amount"] == pytest.approx(1500.0 / 2000.0)
    assert t2["price"] == pytest.approx(1500.0 / 2000.0)
    # duplicate tx/log was dropped; log loop called once for block 100
    assert len(rpc.log_calls) == 1 and rpc.log_calls[0][2:] == (100, 100)


def test_tape_client_native_quote_ratio_is_one():
    cfg = make_cfg()
    client = EvmTapeClient(cfg, {
        "mint": BASE_MINT, "pair_address": BASE_POOL, "dex": "uniswap-v3-base",
        "quote_token": BASE_WETH, "quote_symbol": "WETH", "quote_decimals": 18,
        "decimals": 18, "quote_usd": 2500.0, "native_usd": 2500.0,
    })
    assert client._quote_is_native is True and client._ratio_now() == 1.0


# ── adapter resolve end-to-end with mocked Gecko token-pools + DS ───────────

def test_adapter_resolve_uses_gecko_dex_and_v4_pool_id(monkeypatch):
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    gecko_payload = {
        "data": [
            {
                "id": f"base_{V4_POOL_ID}",
                "type": "pool",
                "attributes": {
                    "address": V4_POOL_ID,
                    "name": "TEST / ETH",
                    "pool_created_at": "2026-12-20T00:00:00Z",
                    "fdv_usd": "1200000",
                    "reserve_in_usd": "500000",
                    "pool_fee_percentage": "0.3",
                    "volume_usd": {"h1": "80000", "m5": "4000"},
                    "price_change_percentage": {"h1": "10", "m5": "1"},
                    "transactions": {"h1": {"buys": 50, "sells": 40,
                                            "unique_traders": 30},
                                     "m5": {"buys": 4, "sells": 3}},
                },
                "relationships": {
                    "dex": {"data": {"id": "uniswap-v4-base"}},
                    "base_token": {"data": {"id": f"base_{BASE_MINT}"}},
                    "quote_token": {"data": {"id": f"base_{ZERO}"}},
                },
            },
            {
                "id": "base_" + "0x" + "fe" * 20,
                "type": "pool",
                "attributes": {
                    "address": "0x" + "fe" * 20,
                    "name": "TEST / WETH",
                    "pool_created_at": "2026-12-20T00:00:00Z",
                    "reserve_in_usd": "100000",
                    "pool_fee_percentage": "0.05",
                },
                "relationships": {
                    "dex": {"data": {"id": "uniswap-v3-base"}},
                    "base_token": {"data": {"id": f"base_{BASE_MINT}"}},
                    "quote_token": {"data": {"id": f"base_{BASE_WETH}"}},
                },
            },
        ]
    }

    class FakeGeckoClient:
        async def get(self, path, params=None):
            assert path == f"/networks/base/tokens/{BASE_MINT}/pools"
            return gecko_payload

    pools = run(evm_discovery.fetch_gecko_token_pools(
        cfg, BASE_MINT, gecko_client=FakeGeckoClient()))
    assert len(pools) == 2
    assert pools[0]["dex"] == "uniswap-v4-base"
    assert pools[0]["fee_tier"] == 3000
    assert pools[1]["fee_tier"] == 500
    assert pools[0]["quote_token"] == ZERO

    async def fake_gecko_pools(self, token):
        return pools

    monkeypatch.setattr(EvmMarketAdapter, "_gecko_pools_for", fake_gecko_pools)
    ds_pair = {
        "chainId": "base", "dexId": "uniswap",
        "pairAddress": V4_POOL_ID,
        "baseToken": {"address": BASE_MINT, "name": "Test Token",
                      "symbol": "TEST"},
        "quoteToken": {"address": ZERO, "name": "Ether", "symbol": "ETH"},
        "priceUsd": "2.0", "priceNative": "1.0",
        "marketCap": 1000000, "fdv": 1200000,
        "liquidity": {"usd": 500000},
        "volume": {"h1": 80000, "m5": 4000},
        "txns": {"h1": {"buys": 50, "sells": 40},
                 "m5": {"buys": 4, "sells": 3}},
        "priceChange": {"h1": 10.0, "m5": 1.0},
        "pairCreatedAt": 1700000000000,
    }

    async def fake_ds_pair(cfg_arg, addr, session=None):
        return ds_pair

    monkeypatch.setattr("markets.evm.adapter.fetch_ds_pair", fake_ds_pair)
    info = run(adapter.resolve(BASE_MINT))
    assert info is not None
    assert info["mint"] == BASE_MINT
    assert info["pair_address"] == V4_POOL_ID
    assert info["pool_id"] == V4_POOL_ID
    assert info["dex"] == "uniswap-v4-base"
    assert info["quote_token"].lower() == BASE_WETH.lower()
    assert info["quote_is_native"] is True
    assert info["quote_decimals"] == 18 and info["decimals"] == 18
    assert info["fee_tier"] == 3000
    assert info["quote_usd"] == pytest.approx(2.0)
    assert info["native_usd"] == pytest.approx(2.0)
    assert info["market_cap_usd"] == 1000000.0
    assert info["liquidity_usd"] == 500000.0
    assert info["price"] == pytest.approx(1.0)
    assert info["_live_source"] == "evm_rpc" and info["market"] == "base"
    assert info["token_name"] == "Test Token" and info["token_symbol"] == "TEST"


def test_adapter_discover_and_stream_client_wiring():
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    row = pulse.PulsePool(
        mint=BASE_MINT, pool=BASE_POOL, quote_mint=BASE_WETH,
        created_at=time.time() - 600, name="TEST / WETH", symbol="TEST",
        source="gecko_new_pool", fdv_usd=200000, volume_1h=50000,
        swaps_1h=400, liquidity_usd=50000, volume_5m=5000, swaps_5m=30,
        market="base", network="base", dex="uniswap-v3-base",
        quote_symbol="WETH")

    class FakeDiscovery:
        async def new_pools(self, **kw):
            return [row]

        async def trending_pools(self, **kw):
            return []

        async def top_pools(self, **kw):
            return []

    adapter._discovery_client = FakeDiscovery()
    pools = run(adapter.discover())
    assert len(pools) == 1
    assert pools[0].mint == BASE_MINT and pools[0].market == "base"
    ti = {"mint": BASE_MINT, "pair_address": BASE_POOL,
          "dex": "uniswap-v3-base"}
    client = adapter.stream_client(ti, "1s")
    assert isinstance(client, EvmTapeClient)
    assert adapter.fallback_stream_client(ti, "1s") is None
    assert run(adapter.historical_candles(ti, "1s")) == []
    assert adapter.correct_candles([{"x": 1}], {}) == [{"x": 1}]
    assert adapter.tape_tripwire_enabled() is False


def test_pancake_v3_swap_topic_decodes_buy_sell():
    meta = PoolMeta(pool=BASE_POOL, dex="pancakeswap-v3-bsc", kind="v3",
                    pool_id="", token0=BASE_MINT, token1=BASE_QUOTE,
                    token0_decimals=18, token1_decimals=6,
                    base_token=BASE_MINT, quote_token=BASE_QUOTE,
                    base_decimals=18, quote_decimals=6,
                    base_is_token0=True, fee_tier=2500, quote_symbol="USDT")
    # 9-field Pancake V3 Swap: 7 data words; buy = negative token0 amount.
    data = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24", "uint128", "uint128"],
        [-2 * 10**18, 4000 * 10**6, 0, 10**18, 0, 0, 0]).hex()
    log = {
        "topics": [TOPIC_V3_SWAP_PANCAKE, pad_topic_addr(TRADER),
                   pad_topic_addr(BASE_POOL)],
        "data": "0x" + data, "transactionHash": "0x" + "f1" * 32,
        "blockNumber": hex(100), "logIndex": hex(1),
    }
    tr = decode_swap_log(meta, log)
    assert tr is not None and tr["tx_type"] == "buy"
    assert tr["base_amount"] == pytest.approx(2.0)
    assert tr["quote_amount"] == pytest.approx(4000.0)
    assert tr["trader"] == TRADER.lower()


def test_tokenized_asset_filter_covers_wrapped_etfs():
    assert _is_tokenized_stock("NVDAc", "NVDAc / USDC")
    assert _is_tokenized_stock("cbXRP", "cbXRP / WETH")
    assert _is_tokenized_stock("FXIon", "FXIon / USDT")
    assert _is_tokenized_stock("QQQB", "QQQB / USDT")
    assert not _is_tokenized_stock("O", "O / USDC")
    assert not _is_tokenized_stock("ELSA", "Elsa / USDC")


def test_onchain_history_reconstructs_fresh_pool_candles():
    cfg = make_cfg()
    # Two v3 swaps in consecutive seconds before session start.
    v3_buy = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [-2 * 10**18, 4000 * 10**6, 0, 10**18, 0]).hex()
    v3_sell = abi_encode(
        ["int256", "int256", "uint160", "uint128", "int24"],
        [1 * 10**18, -1500 * 10**6, 0, 10**18, 0]).hex()

    class HistRpc(FakeRpc):
        def __init__(self):
            super().__init__(token0=BASE_MINT, token1=BASE_QUOTE, fee=3000,
                             decimals={BASE_MINT: 18, BASE_QUOTE: 6},
                             block_num=110)
        async def block_timestamp(self, block):
            return 1700000000.0 + int(block)
        async def get_logs(self, address, topics, from_block, to_block):
            self.log_calls.append((address, topics, from_block, to_block))
            return list(self.logs)

    rpc = HistRpc()
    rpc.logs = [
        {"topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER),
                    pad_topic_addr(BASE_POOL)],
         "data": "0x" + v3_buy, "transactionHash": "0x" + "91" * 32,
         "blockNumber": hex(100), "logIndex": hex(1)},
        {"topics": [TOPIC_V3_SWAP, pad_topic_addr(TRADER),
                    pad_topic_addr(BASE_POOL)],
         "data": "0x" + v3_sell, "transactionHash": "0x" + "92" * 32,
         "blockNumber": hex(101), "logIndex": hex(1)},
    ]
    ti = {
        "mint": BASE_MINT, "pair_address": BASE_POOL,
        "dex": "uniswap-v3-base", "quote_token": BASE_QUOTE,
        "quote_symbol": "USDC", "quote_decimals": 6, "decimals": 18,
        "quote_usd": 1.0, "native_usd": 2000.0,
    }
    candles = run(pool_history_candles_onchain(
        cfg, ti, rpc, before_ts=1700000500.0, lookback_seconds=3600.0,
        max_chunks=2, chunk_blocks=100))
    assert len(candles) == 2
    assert candles[0]["time"] == 1700000100
    assert candles[0]["close"] == pytest.approx(2000.0 / 2000.0)
    assert candles[0]["volume"] == pytest.approx(4000.0 / 2000.0)
    assert candles[0]["buy_volume"] == pytest.approx(2.0)
    assert candles[1]["time"] == 1700000101
    assert candles[1]["close"] == pytest.approx(1500.0 / 2000.0)
    assert candles[1]["sell_volume"] == pytest.approx(0.75)
    # causal: swaps at/after session start are excluded
    candles2 = run(pool_history_candles_onchain(
        cfg, ti, rpc, before_ts=1700000100.0, lookback_seconds=3600.0,
        max_chunks=2, chunk_blocks=100))
    assert candles2 == []


def test_dust_swap_price_uses_sqrt_price_when_amount_ratio_deviates():
    meta = meta_v2(base_is_token0=True, base_dec=18, quote_dec=6)
    meta.kind = "v4"
    meta.pool_id = V4_POOL_ID
    meta.pool = POOL_MANAGER
    # Real O v4 dust swap: 2.239e-10 O for 2e-6 USDC → amount ratio ~8931
    # USDC/O, while sqrtPriceX96 encodes the true ~0.1906 USDC/O mid.
    sqrt_ok = 34589089259260360700833
    dust = abi_encode(
        ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
        [223932124, -2, sqrt_ok, 10**18, -292901, 3000]).hex()
    log = {
        "topics": [TOPIC_V4_SWAP, V4_POOL_ID, pad_topic_addr(TRADER)],
        "data": "0x" + dust, "transactionHash": "0x" + "e1" * 32,
        "blockNumber": hex(102), "logIndex": hex(3),
    }
    d = decode_swap_log(meta, log)
    assert d is not None and d["tx_type"] == "sell"
    assert d["price"] == pytest.approx(0.1906, rel=0.01)
    assert d["base_amount"] == pytest.approx(223932124 / 1e18)
    assert d["quote_amount"] == pytest.approx(2 / 1e6)


# ── on-chain v4 PoolManager watch / metrics / fallbacks ──────────────────────

V4_SQRT_DEN = float(2 ** 96)


def _sqrt_x96_for_quote_per_base(price: float, base_is_token0: bool = False,
                                 d0: int = 18, d1: int = 18) -> int:
    """sqrtPriceX96 for a human quote-per-base price at given token decimals."""
    if base_is_token0:
        raw_ratio = price * (10.0 ** (d1 - d0))
    else:
        raw_ratio = (10.0 ** (d1 - d0)) / price
    return int(math.sqrt(raw_ratio) * V4_SQRT_DEN)


def _make_v4_init_log(pool_id, c0, c1, *, fee=3000, tick_spacing=60,
                      hooks=ZERO, sqrt_price_x96=0, tick=0,
                      block_number=300, log_index=0):
    data = "0x" + abi_encode(
        ["uint24", "int24", "address", "uint160", "int24"],
        [int(fee), int(tick_spacing), hooks, int(sqrt_price_x96),
         int(tick)]).hex()
    return {
        "topics": [TOPIC_V4_INITIALIZE, pool_id, pad_topic_addr(c0),
                   pad_topic_addr(c1)],
        "data": data,
        "blockNumber": hex(block_number),
        "logIndex": hex(log_index),
        "transactionHash": "0x" + "77" * 32,
    }


def _make_v4_swap_log(pool_id, sender, amount0, amount1, sqrt_price_x96,
                      liquidity, *, tick=0, fee=3000, block_number=100,
                      log_index=0, tx_hash="0x" + "aa" * 32):
    data = "0x" + abi_encode(
        ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
        [int(amount0), int(amount1), int(sqrt_price_x96), int(liquidity),
         int(tick), int(fee)]).hex()
    return {
        "topics": [TOPIC_V4_SWAP, pool_id, pad_topic_addr(sender)],
        "data": data,
        "blockNumber": hex(block_number),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
    }


class V4FakeRpc:
    """Duck-typed EvmRpc covering v4 watch logs, tokens, blocks and sends."""

    def __init__(self, *, init_logs=None, swap_logs=None, tokens=None,
                 latest=1000, chain_ts0=1_700_000_000, block_seconds=10,
                 tx_senders=None):
        self.init_logs = list(init_logs or [])
        self.swap_logs = list(swap_logs or [])
        self.tokens = {k.lower(): dict(v) for k, v in (tokens or {}).items()}
        self.latest = int(latest)
        self.chain_ts0 = chain_ts0
        self.block_seconds = block_seconds
        self.tx_senders = {k.lower(): v.lower()
                           for k, v in (tx_senders or {}).items()}
        self.log_calls = []
        self.eth_calls = []
        self._erc20_info_cache = {}
        self._erc20_name_cache = {}

    def block_ts(self, bn) -> int:
        return int(self.chain_ts0) + int(bn) * int(self.block_seconds)

    async def eth_call(self, to, data, block="latest"):
        self.eth_calls.append((to, data))
        tok = str(to).lower()
        meta = self.tokens.get(tok)
        sel = str(data or "")[:10].lower()
        if sel == encode_call("decimals()")[:10].lower():
            if meta is None:
                raise RuntimeError("token missing")
            return abi_encode(["uint8"], [int(meta["decimals"])])
        if sel == encode_call("symbol()")[:10].lower():
            if meta is None:
                raise RuntimeError("token missing")
            return abi_encode(["string"], [str(meta.get("symbol") or "")])
        if sel == encode_call("name()")[:10].lower():
            if meta is None:
                raise RuntimeError("token missing")
            return abi_encode(["string"], [str(meta.get("name") or "")])
        if sel == encode_call("totalSupply()")[:10].lower():
            if meta is None:
                raise RuntimeError("token missing")
            return abi_encode(["uint256"], [int(meta.get("total_supply") or 0)])
        raise RuntimeError(f"V4FakeRpc unhandled call {sel}")

    @staticmethod
    def _bn(value) -> int:
        if isinstance(value, int):
            return value
        s = str(value or "0")
        return int(s, 16) if s.startswith(("0x", "0X")) else int(s)

    async def batch(self, calls):
        out = []
        for method, params in calls:
            if method == "eth_getBlockByNumber":
                bn = self._bn(params[0])
                out.append({"number": hex(bn),
                            "timestamp": hex(self.block_ts(bn))})
            elif method == "eth_getTransactionByHash":
                h = str(params[0]).lower()
                sender = self.tx_senders.get(h)
                out.append({"from": sender} if sender else None)
            elif method == "eth_call":
                out.append(await self.eth_call(
                    params[0]["to"], params[0]["data"]))
            else:
                out.append(None)
        return out

    async def get_logs(self, address, topics, from_block, to_block):
        self.log_calls.append((address, topics, from_block, to_block))
        topic0 = str((topics or [None])[0] or "").lower()
        if topic0 == TOPIC_V4_INITIALIZE.lower():
            cand = self.init_logs
        elif topic0 == TOPIC_V4_SWAP.lower():
            cand = self.swap_logs
        else:
            cand = []
        out = []
        for lg in cand:
            bn = self._bn(lg.get("blockNumber", 0))
            if not (int(from_block) <= bn <= int(to_block)):
                continue
            ltop = list(lg.get("topics") or [])
            ok = True
            for i, want in enumerate(topics or []):
                if i >= len(ltop):
                    ok = False
                    break
                if want is None:
                    continue
                have = str(ltop[i] or "").lower()
                if isinstance(want, (list, tuple)):
                    if have not in {str(x or "").lower() for x in want}:
                        ok = False
                        break
                elif have != str(want or "").lower():
                    ok = False
                    break
            if ok:
                out.append(lg)
        return out

    async def block_number(self):
        return self.latest

    async def block_timestamp(self, block):
        if isinstance(block, str) and not block.startswith(("0x", "0X")):
            if block in ("latest", "pending", "safe", "finalized"):
                return float(self.block_ts(self.latest))
        return float(self.block_ts(self._bn(block)))

    async def get_block(self, block):
        bn = self._bn(block)
        return {"number": hex(bn), "timestamp": hex(self.block_ts(bn))}

    async def get_code(self, address, block="latest"):
        return "0x6000"

    async def close(self):
        return None


def _patch_v4_rates(monkeypatch, native_usd=2000.0, stable_usd=1.0):
    async def fake_native(cfg, session=None):
        return float(native_usd)

    async def fake_token(cfg, token, symbol="", session=None):
        sym = str(symbol or "").upper()
        if sym in evm_discovery.STABLE_SYMBOLS:
            return float(stable_usd)
        return float(native_usd)

    monkeypatch.setattr(evm_v4_watch, "native_usd_price", fake_native)
    monkeypatch.setattr(evm_v4_watch, "token_usd_price", fake_token)


def _v4_scenario_cfg(**over):
    return make_cfg(
        onchain_v4_watch=True,
        quote_token_addresses={
            "USDC": "0x" + "c1" * 20,
            "USDT": "0x" + "c2" * 20,
        },
        **over,
    )


def _v4_scenario_rpc():
    # Native (address(0)) quote, base 18 dec; currency0 sorts first.
    sqrt_init = _sqrt_x96_for_quote_per_base(2.0, base_is_token0=False)
    sqrt_2_4 = _sqrt_x96_for_quote_per_base(2.4, base_is_token0=False)
    sqrt_2_2 = _sqrt_x96_for_quote_per_base(2.2, base_is_token0=False)
    L = 1000 * 10 ** 18
    tokens = {
        BASE_MINT: {"decimals": 18, "symbol": "GOAT", "name": "Goat Token",
                    "total_supply": 1_000_000 * 10 ** 18},
        BASE_WETH: {"decimals": 18, "symbol": "WETH", "name": "Wrapped Ether",
                    "total_supply": 10 ** 24},
    }
    tx_senders = {
        "0x" + "a1" * 32: "0x" + "b1" * 20,
        "0x" + "a2" * 32: "0x" + "b2" * 20,
        "0x" + "a3" * 32: "0x" + "b1" * 20,
    }
    init_logs = [
        _make_v4_init_log(V4_POOL_ID, ZERO, BASE_MINT, fee=3000,
                          tick_spacing=60, hooks=ZERO,
                          sqrt_price_x96=sqrt_init, tick=-6931,
                          block_number=300, log_index=0),
    ]
    # latest block 1000 -> ref_ts = ts0 + 10000.
    swap_logs = [
        # base_is_token0=False: token0=quote(native), token1=base.
        # block 988 -> 120 s ago (5m), buy 1 base for 2 native @ 2.0
        _make_v4_swap_log(V4_POOL_ID, TRADER, 2 * 10 ** 18, -10 ** 18,
                          sqrt_init, L, block_number=988, log_index=1,
                          tx_hash="0x" + "a1" * 32),
        # block 990 -> 100 s ago (5m), sell 0.5 base for 1.2 native @ 2.4
        _make_v4_swap_log(V4_POOL_ID, TRADER, -12 * 10 ** 17, 5 * 10 ** 17,
                          sqrt_2_4, L, block_number=990, log_index=2,
                          tx_hash="0x" + "a2" * 32),
        # block 950 -> 500 s ago (1h only), buy 2 base for 4.4 native @ 2.2
        _make_v4_swap_log(V4_POOL_ID, TRADER, 44 * 10 ** 17, -2 * 10 ** 18,
                          sqrt_2_2, L, block_number=950, log_index=3,
                          tx_hash="0x" + "a3" * 32),
        # block 600 -> 4000 s ago (outside 1h), must not count
        _make_v4_swap_log(V4_POOL_ID, TRADER, 99 * 10 ** 17, -10 ** 18,
                          sqrt_init, L, block_number=600, log_index=4,
                          tx_hash="0x" + "a4" * 32),
    ]
    return V4FakeRpc(init_logs=init_logs, swap_logs=swap_logs,
                     tokens=tokens, latest=1000, tx_senders=tx_senders)


def test_v4_initialize_decode_topics_and_data():
    sqrt_x96 = _sqrt_x96_for_quote_per_base(2.0, base_is_token0=False)
    hooks = "0x" + "55" * 20
    log = _make_v4_init_log(V4_POOL_ID, ZERO, BASE_MINT, fee=3000,
                            tick_spacing=60, hooks=hooks,
                            sqrt_price_x96=sqrt_x96, tick=-6931,
                            block_number=321, log_index=7)
    row = decode_initialize_log(log)
    assert row is not None
    assert row["pool_id"] == V4_POOL_ID
    assert row["currency0"] == ZERO and row["currency1"] == BASE_MINT
    assert row["fee"] == 3000 and row["tick_spacing"] == 60
    assert row["hooks"] == hooks
    assert row["sqrt_price_x96"] == sqrt_x96 and row["tick"] == -6931
    assert row["block_number"] == 321 and row["log_index"] == 7
    # Wrong topic / truncated data / bad pool id fail closed.
    assert decode_initialize_log({**log, "topics": [TOPIC_V4_SWAP] + log["topics"][1:]}) is None
    assert decode_initialize_log({**log, "data": "0x" + "00" * 10}) is None
    assert decode_initialize_log({**log, "topics": [TOPIC_V4_INITIALIZE, "0x12"]}) is None
    # address(0) native handling happens at watch entry construction.
    cfg = _v4_scenario_cfg()
    rpc = _v4_scenario_rpc()
    watcher = evm_v4_watch.OnchainV4Watcher(cfg, rpc)
    entry = watcher._build_entry(row, created_at=1234.0)
    assert entry is not None
    assert entry["quote_token"] == BASE_WETH
    assert entry["quote_is_native"] is True
    assert entry["base_token"] == BASE_MINT
    assert entry["base_is_token0"] is False
    assert entry["fee_tier"] == 3000 and entry["tick_spacing"] == 60
    assert entry["hooks"] == hooks
    assert entry["created_at"] == 1234.0


def test_v4_watch_poll_aggregates_windows_metrics_and_candidates(monkeypatch):
    _patch_v4_rates(monkeypatch, native_usd=2000.0)
    cfg = _v4_scenario_cfg()
    rpc = _v4_scenario_rpc()
    watcher = evm_v4_watch.OnchainV4Watcher(cfg, rpc)
    pools = run(watcher.poll())
    assert len(watcher.pools) == 1
    assert len(pools) == 1
    p = pools[0]
    assert p.source == "onchain_v4_watch"
    assert p.mint == BASE_MINT
    assert p.pool == V4_POOL_ID
    assert p.dex == "uniswap-v4-base"
    assert p.quote_symbol == "WETH"
    assert p.symbol == "GOAT" and p.name == "Goat Token"
    assert p.created_at == rpc.block_ts(300)
    assert p.swaps_5m == 2 and p.swaps_1h == 3
    # 3.2 native / 7.6 native, converted to USD at native_usd=2000.
    assert p.volume_5m == pytest.approx(3.2 * 2000.0)
    assert p.volume_1h == pytest.approx(7.6 * 2000.0)
    assert p.unique_traders_1h == 2
    assert p.price_change_5m == pytest.approx(20.0)
    assert p.price_change_1h == pytest.approx((2.4 - 2.2) / 2.2 * 100.0)
    # mcap = price_native * total_supply_human * native_usd
    assert p.market_cap_usd == pytest.approx(2.4 * 1_000_000 * 2000.0)
    # liquidity from last swap sqrtPriceX96 + L (quote is token0 here)
    sqrtp = _sqrt_x96_for_quote_per_base(2.4, base_is_token0=False) / V4_SQRT_DEN
    quote_reserve = (1000 * 10 ** 18) / sqrtp / 1e18
    assert p.liquidity_usd == pytest.approx(2.0 * quote_reserve * 2000.0)
    oc = p.extra["_onchain_metrics"]
    assert oc["volume_5m"] == pytest.approx(3.2)      # canonical native
    assert oc["volume_1h"] == pytest.approx(7.6)
    assert oc["volume_usd_5m"] == pytest.approx(6400.0)
    assert oc["quote_is_native"] is True
    assert oc["fee_tier"] == 3000 and oc["tick_spacing"] == 60
    assert oc["hooks"] == ZERO
    assert p.extra["creation_block"] == 300
    assert p.extra["quote_usd"] == pytest.approx(2000.0)
    assert p.extra["native_usd"] == pytest.approx(2000.0)
    assert p.extra["price_usd"] == pytest.approx(2.4 * 2000.0)
    # The swap query used PoolManager + TOPIC_V4_SWAP with topic1=poolId.
    swap_calls = [c for c in rpc.log_calls
                  if c[0].lower() == POOL_MANAGER.lower()
                  and c[1] and str(c[1][0]).lower() == TOPIC_V4_SWAP.lower()]
    assert swap_calls and str(swap_calls[0][1][1]).lower() == V4_POOL_ID.lower()


def test_v4_watch_skips_stable_stable_and_unrelated_initialize():
    cfg = _v4_scenario_cfg()
    USDC = "0x" + "c1" * 20
    USDT = "0x" + "c2" * 20
    OTHER = "0x" + "d1" * 20
    init_logs = [
        _make_v4_init_log(V4_POOL_ID, ZERO, BASE_MINT, block_number=300),
        _make_v4_init_log("0x" + "99" * 32, USDC, USDT, block_number=301),
        _make_v4_init_log("0x" + "98" * 32, BASE_MINT, OTHER, block_number=302),
    ]
    tokens = {
        BASE_MINT: {"decimals": 18, "symbol": "GOAT", "name": "Goat",
                    "total_supply": 1},
        BASE_WETH: {"decimals": 18, "symbol": "WETH", "name": "WETH",
                    "total_supply": 1},
        USDC: {"decimals": 6, "symbol": "USDC", "name": "USD Coin",
               "total_supply": 1},
        USDT: {"decimals": 6, "symbol": "USDT", "name": "Tether",
               "total_supply": 1},
        OTHER: {"decimals": 18, "symbol": "OTHR", "name": "Other",
                "total_supply": 1},
    }
    rpc = V4FakeRpc(init_logs=init_logs, tokens=tokens, latest=1000)
    watcher = evm_v4_watch.OnchainV4Watcher(cfg, rpc)
    run(watcher.poll())
    assert set(watcher.pools) == {V4_POOL_ID}


def test_v4_watch_reconstructs_pool_from_pool_id_and_resolve_fallback(monkeypatch):
    _patch_v4_rates(monkeypatch, native_usd=2000.0)
    cfg = _v4_scenario_cfg()
    rpc = _v4_scenario_rpc()
    adapter = EvmMarketAdapter(cfg)
    adapter._rpc_inst = rpc
    info = run(adapter.resolve(BASE_MINT, pool=V4_POOL_ID))
    assert info is not None
    assert info["mint"] == BASE_MINT
    assert info["pair_address"] == V4_POOL_ID
    assert info["pool"] == V4_POOL_ID
    assert info["pool_id"] == V4_POOL_ID
    assert info["dex"] == "uniswap-v4-base"
    assert info["quote_token"] == BASE_WETH
    assert info["quote_symbol"] == "WETH"
    assert info["quote_decimals"] == 18
    assert info["quote_is_native"] is True
    assert info["base_decimals"] == 18
    assert info["token_symbol"] == "GOAT"
    assert info["base_symbol"] == "GOAT"
    assert info["token_name"] == "Goat Token"
    assert info["fee_tier"] == 3000 and info["tick_spacing"] == 60
    assert info["hooks"] == ZERO
    assert info["quote_usd"] == pytest.approx(2000.0)
    assert info["native_usd"] == pytest.approx(2000.0)
    assert info["market_cap_usd"] == pytest.approx(2.4 * 1_000_000 * 2000.0)
    assert info["liquidity_usd"] > 0
    assert info["created_at"] == rpc.block_ts(300)
    assert info["volume_1h"] == pytest.approx(7.6 * 2000.0)
    assert info["swaps_1h"] == 3 and info["swaps_5m"] == 2
    assert info["price_change_5m"] == pytest.approx(20.0)
    assert info["_live_source"] == "evm_rpc"
    assert info["base_is_token0"] is False
    # targeted Initialize reconstruction queried the PoolManager by topic1.
    init_calls = [c for c in rpc.log_calls
                  if c[0].lower() == POOL_MANAGER.lower()
                  and c[1] and str(c[1][0]).lower() == TOPIC_V4_INITIALIZE.lower()
                  and len(c[1]) > 1 and str(c[1][1]).lower() == V4_POOL_ID.lower()]
    assert init_calls

    # Mint-only fallback when DexScreener is unavailable uses the watch cache.
    async def fail_ds(cfg_arg, addr, session=None):
        return None

    monkeypatch.setattr("markets.evm.adapter.fetch_ds_pair", fail_ds)
    info2 = run(adapter.resolve(BASE_MINT))
    assert info2 is not None and info2["pool"] == V4_POOL_ID
    assert info2["_live_source"] == "evm_rpc"


def test_enrich_evm_pool_keeps_onchain_metrics_when_ds_missing_or_zero(monkeypatch):
    cfg = _v4_scenario_cfg()
    oc = {
        "source": "onchain_v4_watch",
        "market_cap_usd": 180000.0,
        "liquidity_usd": 42000.0,
        "volume_usd_1h": 60000.0,
        "volume_usd_5m": 7000.0,
        "swaps_1h": 140,
        "swaps_5m": 18,
        "price_change_1h": 12.5,
        "price_change_5m": -4.0,
        "price_usd": 0.0018,
        "quote_usd": 2000.0,
        "native_usd": 2000.0,
        "fee_tier": 3000,
        "tick_spacing": 60,
        "hooks": ZERO,
        "base_is_token0": False,
    }
    pool = MarketPool(
        market="base", mint=BASE_MINT, pool=V4_POOL_ID,
        quote_mint=BASE_WETH, quote_symbol="WETH", dex="uniswap-v4-base",
        network="base", created_at=1700000300.0, name="Goat Token",
        symbol="GOAT", source="onchain_v4_watch",
        market_cap_usd=180000.0, fdv_usd=180000.0, liquidity_usd=42000.0,
        volume_1h=60000.0, volume_5m=7000.0, swaps_1h=140, swaps_5m=18,
        unique_traders_1h=25, price_change_1h=12.5, price_change_5m=-4.0,
        extra={"quote_usd": 2000.0, "native_usd": 2000.0,
               "price_usd": 0.0018, "_onchain_metrics": oc},
    )

    async def no_pair(cfg_arg, addr, session=None):
        return None

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", no_pair)
    out = run(evm_discovery.enrich_evm_pool(cfg, pool))
    assert out is not None
    assert out.market_cap_usd == 180000.0
    assert out.liquidity_usd == 42000.0
    assert out.volume_1h == 60000.0 and out.swaps_1h == 140
    assert out.extra["_onchain_metrics"] is oc

    # A zeroed DexScreener stub must not erase positive on-chain metrics.
    zero_pair = {
        "chainId": "base", "dexId": "uniswap",
        "pairAddress": V4_POOL_ID,
        "baseToken": {"address": BASE_MINT, "name": "Goat Token",
                      "symbol": "GOAT"},
        "quoteToken": {"address": BASE_WETH, "symbol": "WETH"},
        "priceUsd": "0", "priceNative": "0",
        "marketCap": 0, "fdv": 0, "liquidity": {"usd": 0},
        "volume": {"h1": 0, "m5": 0},
        "txns": {"h1": {"buys": 0, "sells": 0},
                 "m5": {"buys": 0, "sells": 0}},
        "priceChange": {"h1": 0, "m5": 0},
        "pairCreatedAt": 0,
    }

    async def zero_fetch(cfg_arg, addr, session=None):
        return zero_pair

    monkeypatch.setattr(evm_discovery, "fetch_ds_pair", zero_fetch)
    out2 = run(evm_discovery.enrich_evm_pool(cfg, pool))
    assert out2 is not None
    assert out2.pool == V4_POOL_ID
    assert out2.dex == "uniswap-v4-base"
    assert out2.market_cap_usd == 180000.0
    assert out2.fdv_usd == 180000.0
    assert out2.liquidity_usd == 42000.0
    assert out2.volume_1h == 60000.0 and out2.volume_5m == 7000.0
    assert out2.swaps_1h == 140 and out2.swaps_5m == 18
    assert out2.price_change_1h == 12.5 and out2.price_change_5m == -4.0
    assert out2.extra["quote_usd"] == 2000.0
    assert out2.extra["native_usd"] == 2000.0
    assert out2.extra["price_usd"] == pytest.approx(0.0018)
    assert "_onchain_metrics" in out2.extra


def test_adapter_discover_merges_onchain_and_prefers_richer_metrics():
    cfg = _v4_scenario_cfg()
    adapter = EvmMarketAdapter(cfg)
    gecko_rich = "0x" + "e1" * 20
    gecko_weak = "0x" + "e2" * 20

    def _row(mint, sym, vol, liq, swaps):
        return pulse.PulsePool(
            mint=mint, pool="0x" + "f" * 40, quote_mint=BASE_WETH,
            created_at=time.time() - 600, name=f"{sym} / WETH", symbol=sym,
            source="gecko_new_pool", fdv_usd=1000, volume_1h=vol,
            swaps_1h=swaps, liquidity_usd=liq, volume_5m=vol / 10,
            swaps_5m=max(1, swaps // 10), market="base", network="base",
            dex="uniswap-v3-base", quote_symbol="WETH")

    class FakeDiscovery:
        async def new_pools(self, **kw):
            return [_row(gecko_rich, "RICH", 90000, 80000, 400),
                    _row(gecko_weak, "WEAK", 100, 50, 1)]

        async def trending_pools(self, **kw):
            return []

        async def top_pools(self, **kw):
            return []

    class FakeWatcher:
        def __init__(self, pools):
            self._pools = pools

        async def poll(self):
            return list(self._pools)

    onchain_weak = MarketPool(
        market="base", mint=gecko_weak, pool="0x" + "31" * 32,
        quote_symbol="WETH", dex="uniswap-v4-base", network="base",
        symbol="WEAK", source="onchain_v4_watch",
        market_cap_usd=0, liquidity_usd=1.0, volume_1h=10.0, swaps_1h=1,
        volume_5m=1.0, swaps_5m=1,
        extra={"_onchain_metrics": {"swaps_1h": 1}})
    onchain_rich = MarketPool(
        market="base", mint=gecko_rich, pool="0x" + "32" * 32,
        quote_symbol="WETH", dex="uniswap-v4-base", network="base",
        symbol="RICH", source="onchain_v4_watch",
        market_cap_usd=5000000.0, liquidity_usd=500000.0,
        volume_1h=500000.0, swaps_1h=1200, volume_5m=80000.0,
        swaps_5m=200,
        extra={"_onchain_metrics": {"swaps_1h": 1200}})
    adapter._discovery_client = FakeDiscovery()
    adapter._onchain_watcher = FakeWatcher([onchain_rich, onchain_weak])
    pools = run(adapter.discover())
    by_mint = {p.mint: p for p in pools}
    assert len(pools) == 2
    # same mint deduped; onchain wins only where its metrics are richer
    assert by_mint[gecko_rich].source == "onchain_v4_watch"
    assert by_mint[gecko_rich].pool == "0x" + "32" * 32
    assert by_mint[gecko_weak].source == "gecko_new_pool"
    assert by_mint[gecko_weak].pool == "0x" + "f" * 40


def test_evm_tape_v4_meta_uses_pool_manager_filter_and_native_order():
    cfg = _v4_scenario_cfg()
    ti = {
        "mint": BASE_MINT, "pair_address": V4_POOL_ID, "pool_id": V4_POOL_ID,
        "dex": "uniswap-v4-base", "quote_token": BASE_WETH,
        "quote_symbol": "WETH", "quote_is_native": True,
        "decimals": 18, "base_decimals": 18, "quote_decimals": 18,
        "base_is_token0": False, "fee_tier": 3000,
        "quote_usd": 2000.0, "native_usd": 2000.0,
    }
    rpc = FakeRpc(decimals=18)
    client = EvmTapeClient(cfg, ti, rpc=rpc)
    meta = run(client._ensure_meta())
    assert meta.kind == "v4" and meta.pool_id == V4_POOL_ID
    assert meta.base_is_token0 is False
    assert meta.token0_decimals == 18 and meta.token1_decimals == 18
    address, topics = client._log_filter(meta)
    assert address.lower() == cfg.pool_manager.lower()
    assert str(topics[0]).lower() == TOPIC_V4_SWAP.lower()
    assert str(topics[1]).lower() == V4_POOL_ID.lower()
    # Decoding a native-quote v4 swap uses the explicit ordering.
    log = _make_v4_swap_log(V4_POOL_ID, TRADER, 2 * 10 ** 18, -10 ** 18,
                            _sqrt_x96_for_quote_per_base(2.0, False),
                            10 ** 21)
    dec = decode_swap_log(meta, log)
    assert dec is not None and dec["tx_type"] == "buy"
    assert dec["base_amount"] == pytest.approx(1.0)
    assert dec["quote_amount"] == pytest.approx(2.0)
    assert dec["liquidity"] == 10 ** 21
    assert dec["sqrt_price_x96"] > 0


def test_get_logs_adaptive_shrinks_on_error_and_cap():
    class Rpc:
        def __init__(self):
            self.calls = []
            self.ok_calls = []

        async def get_logs(self, address, topics, from_block, to_block):
            self.calls.append((from_block, to_block))
            span = to_block - from_block + 1
            if span > 400:
                raise RuntimeError("block range too large")
            if span > 25:
                return [{"blockNumber": hex(from_block)}] * 20  # 10k cap
            self.ok_calls.append((from_block, to_block))
            return [{"blockNumber": hex(from_block)}]

    rpc = Rpc()
    logs = run(evm_v4_watch.get_logs_adaptive(
        rpc, "0xpool", [TOPIC_V4_SWAP], 0, 999, initial_span=1000,
        max_logs=10))
    # Wide requests failed or hit the cap; every block was still covered by
    # narrow successful chunks.
    assert any(hi - lo + 1 > 25 for lo, hi in rpc.calls)
    covered = set()
    for lo, hi in rpc.ok_calls:
        covered.update(range(lo, hi + 1))
    assert covered == set(range(0, 1000))
    assert all((hi - lo + 1) <= 25 for lo, hi in rpc.ok_calls)
    assert len(logs) == len(rpc.ok_calls) and len(logs) > 0


def test_evm_adapter_exposes_shared_engine_defaults_with_config_override():
    cfg = _v4_scenario_cfg(engine_defaults={"s_0": 0.009})
    adapter = EvmMarketAdapter(cfg)
    d = adapter.engine_defaults()
    assert d["v2_ema_macro_entry_gate"] == 0.0
    assert d["v2_tau_override"] == 30.0
    assert d["v2_min_warmup_intakes"] == 40
    assert d["s_0"] == 0.009


# ── EVM adaptive market-regime thresholds ──────────────────────────────────

def _regime_cond(kind: str):
    now = time.time()
    if kind == "hot":
        return {
            "sol_usd": 1600.0, "reference_native_usd": 1000.0,
            "sol_chg_24h_pct": 20.0,
            "solana_vol_ratio": 2.0, "pumpfun_vol_ratio": 2.0,
            "pumpswap_vol_ratio": 2.0, "launch_rate_ratio": 2.0,
            "tokens_per_second": 2.0, "tokens_per_second_baseline": 1.0,
            "fetched_at": now,
        }
    if kind == "cold":
        return {
            "sol_usd": 700.0, "reference_native_usd": 1000.0,
            "sol_chg_24h_pct": -20.0,
            "solana_vol_ratio": 0.5, "pumpfun_vol_ratio": 0.5,
            "pumpswap_vol_ratio": 0.5, "launch_rate_ratio": 0.5,
            "tokens_per_second": 0.25, "tokens_per_second_baseline": 0.5,
            "fetched_at": now,
        }
    return {
        "sol_usd": 1000.0, "reference_native_usd": 1000.0,
        "sol_chg_24h_pct": 0.0,
        "solana_vol_ratio": 1.0, "pumpfun_vol_ratio": 1.0,
        "pumpswap_vol_ratio": 1.0, "launch_rate_ratio": 1.0,
        "tokens_per_second": 0.5, "tokens_per_second_baseline": 0.5,
        "fetched_at": now,
    }


def test_evm_discovery_gates_adapt_every_threshold_to_conditions():
    import market_regime
    from autofeed import AutofeedConfig
    cf = AutofeedConfig()
    # neutral cross-market EVM anchors (caller-configured, not chain fitted)
    cf.min_mcap_usd = 10_000.0
    cf.max_mcap_usd = 10_000_000.0
    cf.min_liquidity_usd = 3_000.0
    cf.min_holders = 25
    cf.max_holders = 1_000
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 30
    cf.min_live_volume_5m_usd = 300.0
    cf.min_live_swaps_5m = 5
    cf.live_min_volume_usd = 1_000.0
    cf.live_min_swaps = 75
    cf.max_price_change_1h_pct = 1_000.0
    cf.max_price_change_5m_pct = 350.0
    cf.spike_ratio_max = 3.0
    cf.min_price_change_1h_pct = 2.0
    cf.min_price_change_5m_pct = -5.0
    cf.pulse_max_token_age_hours = 720.0
    cf.pulse_min_unique_traders_1h = 15
    cf.pulse_watch_hours = 2.0
    cf.pulse_max_watch = 300
    cf.feed_candidate_ttl_seconds = 900.0
    cf.cooldown_after_feed_minutes = 2.0
    cf.max_feeds_per_tick = 6
    cf.auto_tune_enabled = True
    gh = market_regime.compute_evm_discovery_gates(_regime_cond("hot"), cf)
    gn = market_regime.compute_evm_discovery_gates(_regime_cond("neutral"), cf)
    gc = market_regime.compute_evm_discovery_gates(_regime_cond("cold"), cf)
    assert gn["min_mcap_usd"] == pytest.approx(10_000.0)
    assert gn["min_swaps"] == 30
    for k in ("min_mcap_usd", "min_liquidity_usd", "min_volume_usd",
              "min_holders", "min_swaps", "min_live_volume_5m_usd",
              "min_live_swaps_5m", "live_min_volume_usd", "live_min_swaps",
              "pulse_min_unique_traders_1h", "max_holders"):
        assert gh[k] > gn[k] > gc[k], (k, gh[k], gn[k], gc[k])
    assert gh["max_price_change_1h_pct"] < gn["max_price_change_1h_pct"] < gc["max_price_change_1h_pct"]
    assert gh["max_price_change_5m_pct"] < gn["max_price_change_5m_pct"] < gc["max_price_change_5m_pct"]
    assert gh["spike_ratio_max"] < gn["spike_ratio_max"] < gc["spike_ratio_max"]
    assert gh["min_price_change_1h_pct"] > gn["min_price_change_1h_pct"] > gc["min_price_change_1h_pct"]
    assert gh["min_price_change_5m_pct"] > gn["min_price_change_5m_pct"] > gc["min_price_change_5m_pct"]
    assert gh["pulse_max_token_age_hours"] < gn["pulse_max_token_age_hours"] < gc["pulse_max_token_age_hours"]
    assert gh["feed_candidate_ttl_seconds"] < gn["feed_candidate_ttl_seconds"] < gc["feed_candidate_ttl_seconds"]
    assert gh["cooldown_after_feed_minutes"] < gn["cooldown_after_feed_minutes"] < gc["cooldown_after_feed_minutes"]
    assert gh["max_feeds_per_tick"] > gn["max_feeds_per_tick"] > gc["max_feeds_per_tick"]
    assert gh["max_mcap_usd"] > gn["max_mcap_usd"]


def test_evm_probe_screen_thresholds_adapt_to_conditions():
    import market_regime
    from autofeed import AutofeedConfig
    cfg = make_cfg()
    cf = AutofeedConfig()
    cf.min_mcap_usd = 10_000.0
    cf.min_liquidity_usd = 3_000.0
    cf.min_holders = 25
    cf.max_holders = 1_000
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 30
    cf.max_price_change_1h_pct = 1_000.0
    cf.max_price_change_5m_pct = 350.0
    cf.pulse_max_token_age_hours = 720.0
    cf.max_top10_holder_rate = 0.35
    cf.organic_screen_max_dev_hold_pct = 0.12
    cf.auto_tune_enabled = True
    eh, ah = market_regime.compute_evm_market_configs(_regime_cond("hot"), cfg, cf)
    en, an = market_regime.compute_evm_market_configs(_regime_cond("neutral"), cfg, cf)
    ec, ac = market_regime.compute_evm_market_configs(_regime_cond("cold"), cfg, cf)
    assert en.min_probe_swaps == cfg.min_probe_swaps
    assert en.min_probe_unique_traders == cfg.min_probe_unique_traders
    for k in ("min_probe_swaps", "min_probe_unique_traders",
              "min_median_trade_usd", "dust_usd", "min_lp_burn_pct"):
        assert getattr(eh, k) > getattr(en, k) > getattr(ec, k), k
    for k in ("max_probe_top_wallet_share", "max_dust_frac",
              "max_probe_staleness_seconds"):
        assert getattr(eh, k) < getattr(en, k) < getattr(ec, k), k
    assert ah.min_holders > an.min_holders > ac.min_holders
    assert an.min_holders == 25
    assert ah.max_holders > an.max_holders > ac.max_holders
    for k in ("max_top10_holder_rate", "organic_screen_max_dev_hold_pct",
              "max_buy_sell_tax_pct"):
        assert getattr(ah, k) < getattr(an, k) < getattr(ac, k), k


def test_evm_adapter_effective_thresholds_isolated_per_market():
    import market_regime
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    from autofeed import AutofeedConfig
    cf = AutofeedConfig()
    cf.min_mcap_usd = 10_000.0
    cf.min_liquidity_usd = 3_000.0
    cf.min_holders = 25
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 30
    cf.max_price_change_1h_pct = 1_000.0
    cf.max_price_change_5m_pct = 350.0
    cf.pulse_max_token_age_hours = 720.0
    cf.auto_tune_enabled = True
    # no conditions → exact static user gates
    static = adapter.effective_discovery_gates(cf)
    assert static["min_mcap_usd"] == 10_000.0
    adapter._market_conditions = _regime_cond("hot")
    gh = adapter.effective_discovery_gates(cf)
    ph, sh = adapter._effective_probe_screen_configs(cf)
    assert gh["min_mcap_usd"] > static["min_mcap_usd"]
    assert ph.min_probe_swaps >= cfg.min_probe_swaps
    assert sh.min_holders >= 25
    adapter._market_conditions = _regime_cond("cold")
    gc = adapter.effective_discovery_gates(cf)
    pc, sc = adapter._effective_probe_screen_configs(cf)
    assert gc["min_mcap_usd"] < static["min_mcap_usd"]
    assert pc.min_probe_swaps <= cfg.min_probe_swaps
    assert sc.min_holders <= 25
    # stale conditions fall back to static gates
    old = dict(_regime_cond("hot"), fetched_at=time.time() - 7 * 3600.0)
    adapter._market_conditions = old
    assert adapter.effective_discovery_gates(cf)["min_mcap_usd"] == 10_000.0


def test_auto_feed_plugin_uses_per_market_effective_gates(monkeypatch):
    from autofeed import AutoFeed, AutofeedConfig
    cfg = AutofeedConfig(enabled_markets=["base"])
    feed = AutoFeed(cfg)
    gates = {
        "min_mcap_usd": 9_000.0, "max_mcap_usd": 10_000_000.0,
        "min_liquidity_usd": 3_210.0, "min_holders": 11,
        "max_holders": 0, "min_volume_usd": 5_432.0,
        "min_swaps": 21, "min_live_volume_5m_usd": 111.0,
        "min_live_swaps_5m": 3, "max_price_change_1h_pct": 999.0,
        "max_price_change_5m_pct": 222.0,
        "min_price_change_1h_pct": None, "min_price_change_5m_pct": None,
        "pulse_max_token_age_hours": 720.0,
        "min_migrated_age_minutes": 0.0,
    }
    adapter = SimpleNamespace(
        spec=SimpleNamespace(id="base"),
        effective_discovery_gates=lambda cf=None: dict(gates),
    )
    monkeypatch.setattr(feed, "_plugin_adapter_for", lambda mid: adapter)
    pool = SimpleNamespace(
        market="base", market_cap_usd=11_000.0, liquidity_usd=4_000.0,
        volume_1h=6_000.0, volume_5m=500.0, swaps_1h=25, swaps_5m=5,
        price_change_1h=10.0, price_change_5m=5.0, created_at=time.time() - 60,
        extra={"holders": 20},
    )
    reasons = feed._plugin_gate_reasons(pool)
    # ratio/gate checks use the adapter's effective values, not cf defaults
    assert "mcap_low" not in reasons
    assert "holders_low" not in reasons
    pool.market_cap_usd = 8_000.0
    assert "mcap_low" in feed._plugin_gate_reasons(pool)


def test_auto_feed_refreshes_each_evm_market_from_its_own_conditions(monkeypatch):
    import market_regime
    from autofeed import AutoFeed, AutofeedConfig

    class _Adapter:
        def __init__(self, mid, cond):
            self.spec = SimpleNamespace(id=mid)
            self._cond = dict(cond)
            self.calls = 0
        async def market_conditions(self, refresh=False):
            self.calls += 1
            return dict(self._cond)
        def effective_discovery_gates(self, cf=None):
            return market_regime.compute_evm_discovery_gates(self._cond, cf)
        def regime_snapshot(self, cf=None):
            import market_regime as mr
            return {
                "conditions": self._cond,
                "regime": mr.compute_regime(self._cond),
                "effective_gates": self.effective_discovery_gates(cf),
                "effective_probe": {},
                "effective_screen": {},
            }

    hot = _regime_cond("hot")
    hot["market_id"] = "base"
    cold = _regime_cond("cold")
    cold["market_id"] = "robinhood"
    a_base = _Adapter("base", hot)
    a_rh = _Adapter("robinhood", cold)
    cf = AutofeedConfig(enabled_markets=["base", "robinhood"],
                        auto_tune_enabled=True)
    cf.min_mcap_usd = 10_000.0
    cf.min_liquidity_usd = 3_000.0
    cf.min_holders = 25
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 30
    cf.max_price_change_1h_pct = 1_000.0
    cf.max_price_change_5m_pct = 350.0
    cf.pulse_max_token_age_hours = 720.0
    feed = AutoFeed(cf)
    adapters = [a_base, a_rh]
    by_id = {"base": a_base, "robinhood": a_rh}
    monkeypatch.setattr(feed, "_enabled_plugin_adapters", lambda: adapters)
    monkeypatch.setattr(feed, "_plugin_adapter_for", lambda mid: by_id[mid])
    async def _no_native():
        raise AssertionError("EVM-only config must not fetch Solana conditions")
    monkeypatch.setattr(feed, "_fetch_market_conditions", _no_native)
    assert asyncio.run(feed.refresh_market_conditions()) is True
    assert set(feed._plugin_conditions) == {"base", "robinhood"}
    snap = feed.snapshot()
    assert set(snap["market_regimes"]) == {"base", "robinhood"}
    assert snap["market_conditions"]["market_id"] == "base"
    assert snap["effective_gates"]["min_mcap_usd"] > 10_000.0
    rh_gates = a_rh.effective_discovery_gates(cf)
    assert rh_gates["min_mcap_usd"] < 10_000.0
    assert snap["effective_gates"]["min_mcap_usd"] != rh_gates["min_mcap_usd"]
    # A pool's gate evaluation uses its own market's effective gates.
    pool = SimpleNamespace(
        market="robinhood", market_cap_usd=9_000.0, liquidity_usd=3_500.0,
        volume_1h=6_000.0, volume_5m=500.0, swaps_1h=35, swaps_5m=6,
        price_change_1h=10.0, price_change_5m=5.0,
        created_at=time.time() - 60, extra={"holders": 20})
    assert "mcap_low" not in feed._plugin_gate_reasons(pool)
    pool.market = "base"
    assert "mcap_low" in feed._plugin_gate_reasons(pool)


def test_evm_adapter_partial_condition_refresh_preserves_prior_fields(monkeypatch):
    cfg = make_cfg()
    adapter = EvmMarketAdapter(cfg)
    full = {
        "fetched_at": time.time(), "source": "evm_market_conditions",
        "market_id": "base", "native_usd": 1500.0, "sol_usd": 1500.0,
        "reference_native_usd": 1200.0, "sol_chg_24h_pct": 4.0,
        "chain_dex_vol_24h_usd": 9e8, "chain_vol_ratio": 1.3,
        "solana_dex_vol_24h_usd": 9e8, "solana_vol_ratio": 1.3,
        "pumpfun_vol_24h_usd": 9e8, "pumpfun_vol_ratio": 1.3,
        "pumpswap_vol_24h_usd": 9e8, "pumpswap_vol_ratio": 1.3,
        "venue_vol_usd": 9e8, "venue_ratio": 1.3,
    }
    partial_vol = dict(full, fetched_at=time.time(),
                       chain_dex_vol_24h_usd=1.1e9,
                       solana_dex_vol_24h_usd=1.1e9,
                       pumpfun_vol_24h_usd=1.1e9,
                       pumpswap_vol_24h_usd=1.1e9,
                       venue_vol_usd=1.1e9)
    for k in ("native_usd", "sol_usd", "reference_native_usd",
              "sol_chg_24h_pct"):
        partial_vol.pop(k, None)
    calls = {"n": 0}

    async def fake_fetch(cfg_, **kw):
        calls["n"] += 1
        return dict(full if calls["n"] == 1 else partial_vol)

    monkeypatch.setattr("markets.evm.adapter.fetch_market_conditions",
                        fake_fetch)
    monkeypatch.setattr(adapter, "_launch_rate_now", lambda: None)
    first = run(adapter.market_conditions())
    assert first["native_usd"] == 1500.0
    second = run(adapter.market_conditions(refresh=True))
    assert second["native_usd"] == 1500.0
    assert second["reference_native_usd"] == 1200.0
    assert second["sol_chg_24h_pct"] == 4.0
    assert second["chain_dex_vol_24h_usd"] == 1.1e9
    assert adapter._market_conditions["native_usd"] == 1500.0

    only_price = {
        "fetched_at": time.time(), "market_id": "base",
        "native_usd": 1600.0, "sol_usd": 1600.0,
        "reference_native_usd": 1200.0, "sol_chg_24h_pct": 5.0,
    }
    calls["n"] = 0

    async def fake_fetch2(cfg_, **kw):
        calls["n"] += 1
        return dict(full if calls["n"] == 1 else only_price)

    monkeypatch.setattr("markets.evm.adapter.fetch_market_conditions",
                        fake_fetch2)
    adapter._market_conditions = None
    run(adapter.market_conditions())
    third = run(adapter.market_conditions(refresh=True))
    assert third["native_usd"] == 1600.0
    assert third["chain_dex_vol_24h_usd"] == 9e8
    assert third["solana_dex_vol_24h_usd"] == 9e8
    assert third["chain_vol_ratio"] == 1.3


def test_evm_regime_reference_neutralizes_to_tuning_run_anchors():
    """Tuning-run conditions (2026-12-24 14:28-16:28 UTC) map to its
    static thresholds: 10k/3k/50/5k/30, 300/5, 1000/350, probe 12/10/0.65,
    dev cap 0.12, tax cap 5.0."""
    import market_regime
    from autofeed import AutofeedConfig

    cf = AutofeedConfig(auto_tune_enabled=True)
    cf.min_mcap_usd = 10_000.0
    cf.max_mcap_usd = 10_000_000.0
    cf.min_liquidity_usd = 3_000.0
    cf.min_holders = 50
    cf.min_volume_usd = 5_000.0
    cf.min_swaps = 30
    cf.min_live_volume_5m_usd = 300.0
    cf.min_live_swaps_5m = 5
    cf.max_price_change_1h_pct = 1_000.0
    cf.max_price_change_5m_pct = 350.0
    cf.min_price_change_1h_pct = 0.0
    cf.min_price_change_5m_pct = -5.0

    cond = {
        "fetched_at": time.time(),
        "native_usd": 1570.0,
        "reference_native_usd": 1570.0,
        "sol_chg_24h_pct": 5.0,
        "reference_sol_chg_24h_pct": 5.0,
        "solana_vol_ratio": 1.11,
        "pumpfun_vol_ratio": 1.11,
        "pumpswap_vol_ratio": 1.11,
        "chain_vol_ratio": 1.11,
        "reference_volume_ratio": 1.11,
        "launch_rate_ratio": 1.0,
        "reference_launch_ratio": 1.0,
    }
    r = market_regime.compute_regime(cond)
    assert abs(r["heat"] - 1.0) < 1e-9
    assert abs(r["momentum_adj"] - 1.0) < 1e-9
    assert abs(r["sol_price_scale"] - 1.0) < 1e-9
    assert abs(r["solana_vol_ratio"] - 1.0) < 1e-9

    g = market_regime.compute_evm_discovery_gates(cond, cf)
    assert g["min_mcap_usd"] == 10_000.0
    assert g["min_liquidity_usd"] == 3_000.0
    assert g["min_holders"] == 50
    assert g["min_volume_usd"] == 5_000.0
    assert g["min_swaps"] == 30
    assert g["min_live_volume_5m_usd"] == 300.0
    assert g["min_live_swaps_5m"] == 5
    assert g["max_price_change_1h_pct"] == 1_000.0
    assert g["max_price_change_5m_pct"] == 350.0

    ev, ad = market_regime.compute_evm_market_configs(cond, make_cfg(), cf)
    assert ev.min_probe_swaps == 12
    assert ev.min_probe_unique_traders == 10
    assert abs(ev.max_probe_top_wallet_share - 0.65) < 1e-9
    assert abs(ev.dust_usd - 1.0) < 1e-9
    assert abs(ev.max_dust_frac - 0.50) < 1e-9
    assert abs(ev.min_median_trade_usd - 5.0) < 1e-9
    assert abs(ev.max_probe_staleness_seconds - 300.0) < 1e-9
    assert abs(ev.min_lp_burn_pct - 0.5) < 1e-9
    assert ad.min_holders == 50
    assert abs(ad.organic_screen_max_dev_hold_pct - 0.12) < 1e-9
    assert abs(ad.max_buy_sell_tax_pct - 5.0) < 1e-9


def test_apply_regime_reference_overlays_market_condition_keys():
    from markets.evm.regime import apply_regime_reference
    cfg = make_cfg(regime_reference={
        "native_usd": 1570.0, "chg_24h_pct": 5.0,
        "vol_ratio": 1.11, "launch_ratio": 1.0,
    })
    cond = {"native_usd": 1560.0, "chain_vol_ratio": 1.1}
    out = apply_regime_reference(cond, cfg)
    assert out["reference_native_usd"] == 1570.0
    assert out["reference_sol_chg_24h_pct"] == 5.0
    assert out["reference_volume_ratio"] == 1.11
    assert out["reference_launch_ratio"] == 1.0
    # No reference config → no new keys.
    plain = apply_regime_reference(cond, make_cfg())
    assert "reference_native_usd" not in plain and plain == cond

    import market_regime
    # Reference relative moves still change thresholds dynamically.
    hot = dict(cond, sol_chg_24h_pct=9.0, chain_vol_ratio=1.5,
               solana_vol_ratio=1.5, pumpfun_vol_ratio=1.5,
               pumpswap_vol_ratio=1.5, launch_rate_ratio=1.0)
    hot = apply_regime_reference(hot, cfg)
    rh = market_regime.compute_regime(hot)
    assert rh["heat"] > 1.0 and rh["momentum_adj"] > 1.0
    # Telemetry snapshots round-trip through describe_conditions() without
    # double-applying the reference divisor.
    described = market_regime.describe_conditions(hot)
    r2 = market_regime.compute_regime(described)
    assert abs(r2["heat"] - rh["heat"]) < 1e-9
    assert abs(r2["solana_vol_ratio"] - rh["solana_vol_ratio"]) < 1e-9
    assert abs(r2["launch_rate_ratio"] - rh["launch_rate_ratio"]) < 1e-9


def test_auto_feed_plugin_skips_recently_recorded_after_restart(monkeypatch):
    from autofeed import AutoFeed, AutofeedConfig
    feed = AutoFeed(AutofeedConfig(enabled_markets=["base"],
                                   auto_tune_enabled=False))

    class _Adapter:
        spec = SimpleNamespace(id="base")
        def candidate_key(self, mint):
            return f"base:{mint}"
        async def discover(self):
            return [SimpleNamespace(mint="0xABC", market="base")]

    adapter = _Adapter()
    monkeypatch.setattr(feed, "_enabled_plugin_adapters", lambda: [adapter])
    monkeypatch.setattr(feed, "_recently_recorded_mints", lambda: {"0xabc"})
    asyncio.run(feed._plugin_tick())
    assert feed._plugin_pending == {}
    assert "base:0xABC" in feed._plugin_seen


def test_evm_parse_llama_series_does_not_project_new_day_placeholder():
    import market_regime
    now = 1_766_600_000.0
    day = 86_400.0
    rows = [(now - k * day, 100.0) for k in range(8, 0, -1)]
    rows.append((now - 2 * 3600.0, 110.0))  # new day partial/copy-forward
    raw = market_regime.parse_llama_series(rows, now, project_partial=False)
    assert raw is not None and abs(raw["vol_usd"] - 110.0) < 1e-9
    assert abs(raw["ratio"] - 1.1) < 1e-9
    # Main/Pump.fun default keeps the existing partial projection behaviour.
    proj = market_regime.parse_llama_series(rows, now, project_partial=True)
    assert proj is not None and proj["vol_usd"] > raw["vol_usd"]


def test_missing_momentum_is_neutral_relative_to_reference():
    import market_regime
    cond = {
        "native_usd": 1570.0, "reference_native_usd": 1570.0,
        "solana_vol_ratio": 1.11, "pumpfun_vol_ratio": 1.11,
        "pumpswap_vol_ratio": 1.11, "launch_rate_ratio": 1.0,
        "reference_volume_ratio": 1.11, "reference_launch_ratio": 1.0,
        "reference_sol_chg_24h_pct": 5.0,
    }
    r = market_regime.compute_regime(cond)
    assert abs(r["momentum_adj"] - 1.0) < 1e-9
    assert abs(r["heat"] - 1.0) < 1e-9


def test_recordings_db_selector_single_branch_corpus(tmp_path, monkeypatch):
    """A branch EVM server exposes exactly ONE recordings DB; main keeps its
    unseen/original pair."""
    import data_store
    price = tmp_path / "autofeed_bsc_price.db"
    orig = tmp_path / "autofeed_bsc_original.db"
    stray = tmp_path / "autofeed_bsc_price_run_20261224_142803.db"
    for p_ in (price, orig, stray):
        p_.touch()
    monkeypatch.setattr(data_store, "PRICE_DB", price)
    monkeypatch.setattr(data_store, "ORIGINAL_DB", orig)
    assert data_store.is_branch_corpus()
    assert data_store.normalize_recordings_db("evm") == "evm"
    assert data_store.normalize_recordings_db("autofeed") == "evm"
    assert data_store.normalize_recordings_db(None) == "unseen"
    # "evm" and "unseen" are the same consolidated file on a branch
    assert data_store.recordings_db_path("evm") == price
    assert data_store.recordings_db_path("unseen") == price
    assert data_store.recordings_db_path("original") == orig
    dbs = data_store.list_recordings_dbs()
    assert [d["key"] for d in dbs] == ["evm"]
    assert price.name in dbs[0]["label"] and dbs[0]["path"] == str(price)
    with pytest.raises(ValueError):
        data_store.normalize_recordings_db(f"db:{stray.name}")
    with pytest.raises(ValueError):
        data_store.normalize_recordings_db("nope")

    main_price = tmp_path / "unseen_database.db"
    main_orig = tmp_path / "price_data.db"
    main_price.touch()
    main_orig.touch()
    monkeypatch.setattr(data_store, "PRICE_DB", main_price)
    monkeypatch.setattr(data_store, "ORIGINAL_DB", main_orig)
    assert not data_store.is_branch_corpus()
    assert data_store.recordings_db_path("original") == main_orig
    assert [d["key"] for d in data_store.list_recordings_dbs()] == ["unseen", "original"]
