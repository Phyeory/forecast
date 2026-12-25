"""Robinhood Chain configuration for the shared EVM DEX market pipeline.

Verified 2026-12-22: chain id 4663, GeckoTerminal network ``robinhood``, public
RPC ``https://rpc.mainnet.chain.robinhood.com`` (Arbitrum Orbit L2, 100 ms
blocks, ETH gas, FCFS sequencing); WETH, USDG, Uniswap v4 PoolManager,
Universal Router and PancakeSwap v3 SmartRouter addresses have deployed
bytecode on-chain.  Blockscout API sits behind Cloudflare, so the screen
falls back to on-chain Transfer-log holder reconstruction; GoPlus does not
support chain 4663.
"""

from __future__ import annotations

from ..evm.config import EvmMarketConfig

ROBINHOOD_WETH = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
ROBINHOOD_USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"

# GeckoTerminal's public quota is bursty; pace Robinhood requests at 3 s
# (shared pulse default is 2 s, which sits at the 30 calls/min ceiling).
ROBINHOOD_GECKO_MIN_INTERVAL_S = 3.0

ROBINHOOD_CONFIG = EvmMarketConfig(
    market_id="robinhood",
    label="Robinhood Chain memecoins (Uniswap / Pancake)",
    chain="robinhood",
    chain_id=4663,
    network="robinhood",
    rpc_urls=(
        "https://rpc.mainnet.chain.robinhood.com",
    ),
    explorer="https://robinhoodchain.blockscout.com/tx",
    dex_ids=(
        "uniswap-v4-robinhood",
        "uniswap-v3-robinhood",
        "aero-slipstream-robinhood",
        "pancakeswap-v3-robinhood",
        "ramses-v3-robinhood",
        "uniswap-v2-robinhood",
        "metric-robinhood",
        # Pons V3 pools are Uniswap-v4-style bytes32 pool ids on the
        # configured PoolManager; Pons V2 are standard V2 pairs (tape/probe
        # work now, execution router still pending).
        "pons-v3",
        "pons-v2",
    ),
    launchpad_dexes=(
        "pons-dot-family", "pons-v2", "pons-v2-dex",
        "bankr-robinhood", "virtuals-robinhood", "clanker-robinhood",
        "o1-launchpad-robinhood",
    ),
    quote_symbols=("WETH", "USDG"),
    wrapped_native=ROBINHOOD_WETH,
    # GoPlus supports Robinhood Chain (4663) as of 2026-12; unlocks holder
    # screens for established pools (e.g. PONS) outside the Transfer-log
    # window.  Fresh pools still use exact on-chain Transfer reconstruction.
    goplus_chain_id=4663,
    blockscout_base="https://robinhoodchain.blockscout.com/api/v2",
    routers={
        # Universal Router v4 (PoolManager 0x8366...a40951, code verified).
        "uniswap-v4-robinhood": {
            "kind": "v4",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
        },
        # No SwapRouter02 on Robinhood: route Uniswap v3 pools through the
        # Universal Router's V3_SWAP_EXACT_IN command path.
        "uniswap-v3-robinhood": {
            "kind": "universal",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
            "default_fee": 3000,
        },
        # Pons V3 pools are v4-style bytes32 ids on the same PoolManager;
        # route through the Universal Router v4 path.
        "pons-v3": {
            "kind": "v4",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
        },
        "pons-dot-family": {
            "kind": "v4",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
        },
        # PancakeSwap v3 SmartRouter (code verified on Robinhood).
        "pancakeswap-v3-robinhood": {
            "kind": "v3",
            "router": "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4",
            "default_fee": 2500,
        },
        # Aerodrome / Ramses / Uniswap v2 routers are discovery/tape-only
        # until their ABIs are added to the execution encoder.
    },
    pool_manager="0x8366a39cc670b4001a1121b8f6a443a643e40951",
    # Fresh launches arrive as Uniswap-v4 pools ~2/min; poll Initialize/Swap
    # logs directly instead of waiting 1-5 min for Gecko/DexScreener.
    onchain_v4_watch=True,
    quote_token_addresses={"USDG": ROBINHOOD_USDG},
    native_symbol="ETH",
    quote_symbol="ETH",
    # Neutral Auto-Tune reference = tuning-run window (2026-12-24
    # 14:28-16:28 UTC): ETH ~$1,570 (+5.0% 24h), Robinhood DEX 24h volume
    # ~1x its prior-7-day median (measured ~0.9x; 1.0 neutral avoids
    # DeFiLlama intraday-revision skew), normal launch rate.
    regime_reference={
        "native_usd": 1570.0,
        "chg_24h_pct": 5.0,
        "vol_ratio": 1.0,
        "launch_ratio": 1.0,
    },
)
