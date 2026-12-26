"""BNB Smart Chain configuration for the shared EVM DEX market pipeline.

Verified 2026-12-22: chain id 56, GeckoTerminal network ``bsc``, public RPCs
``https://bsc-dataseed.binance.org`` (+ mirrors), 0.45 s measured blocks,
gas ~0.05 gwei; WBNB, PancakeSwap v2 Router, PancakeSwap v3 SmartRouter,
Uniswap v4 PoolManager and Universal Router all have deployed bytecode.
GoPlus token security supports chain 56.
"""

from __future__ import annotations

from ..evm.config import EvmMarketConfig

BSC_WBNB = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c"
BSC_USDT = "0x55d398326f99059fF775485246999027B3197955"
BSC_USDC = "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d"

BSC_CONFIG = EvmMarketConfig(
    market_id="bsc",
    label="BNB Chain memecoins (PancakeSwap)",
    chain="bsc",
    chain_id=56,
    network="bsc",
    rpc_urls=(
        # publicnode serves recent logs only (~<=10k blocks) but is fast;
        # 1rpc is the archive leg for older pool/tape history; the Binance
        # dataseeds reject eth_getLogs with "limit exceeded" on every range.
        "https://bsc-rpc.publicnode.com",
        "https://1rpc.io/bnb",
        "https://bsc.drpc.org",
    ),
    explorer="https://bscscan.com/tx",
    # Only venues whose Swap logs the shared V2/V3/V4 tape can decode.
    # Metric / Pancake Infinity / generic uniswap-bsc are excluded until
    # their event decoders exist (feeding them caused runner_error crashes).
    dex_ids=(
        "pancakeswap_v2",
        "pancakeswap-v3-bsc",
        "uniswap-v4-bsc",
    ),
    launchpad_dexes=("flap", "fourmeme"),
    quote_symbols=("WBNB", "USDT", "USDC"),
    wrapped_native=BSC_WBNB,
    goplus_chain_id=56,
    blockscout_base="",
    routers={
        "pancakeswap_v2": {
            "kind": "v2",
            "router": "0x10ED43C718714eb63d5aA57B78B54704E256024E",
        },
        "pancakeswap-v3-bsc": {
            "kind": "v3",
            "router": "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4",
            "default_fee": 2500,
        },
        "uniswap-v4-bsc": {
            "kind": "v4",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
        },
        # Metric / Pancake Infinity pools: discovery/tape only until their
        # router ABIs are added to the shared execution encoder.
    },
    pool_manager="0x28e2ea090877bf75740558f6bfb36a5ffee9e9df",
    onchain_v4_watch=True,
    # Recent-log window only: publicnode refuses archive eth_getLogs beyond
    # ~10k blocks, and fresh launches are what the watch is for.
    onchain_v4_watch_window_s=3600.0,
    quote_token_addresses={"USDT": BSC_USDT, "USDC": BSC_USDC},
    # Public BSC endpoints reject wide eth_getLogs ranges (403/limit >5k).
    max_log_range_blocks=4000,
    native_symbol="BNB",
    quote_symbol="BNB",
    # Neutral Auto-Tune reference = tuning-run window (2026-12-24
    # 14:28-16:28 UTC): BNB ~$465 (+3.9% 24h), BSC DEX 24h volume ~1x its
    # prior-7-day median (measured 0.7-1.2x across intraday revisions;
    # 1.0 neutral avoids revision skew), normal launch rate.
    regime_reference={
        "native_usd": 465.0,
        "chg_24h_pct": 3.9,
        "vol_ratio": 1.0,
        "launch_ratio": 1.0,
    },
)
