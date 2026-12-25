"""Base chain configuration for the shared EVM DEX market pipeline.

Verified 2026-12-22 (read-only):
* chain id 8453, GeckoTerminal network ``base``; all three RPC endpoints
  respond and ``eth_getLogs`` works on publicnode + drpc (mainnet.base.org
  returns HTTP 429 on eth_getLogs, so publicnode stays first).
* ``eth_getCode`` non-empty for WETH, Uniswap v4 PoolManager, Uniswap v3
  SwapRouter02 (selector 0x04e45aaf = 7-field exactInputSingle, factory()
  0x33128a8f...), Universal Router (execute(bytes,bytes[],uint256) +
  execute(bytes,bytes[]); V4_SWAP enabled) and PancakeSwap v3 SmartRouter
  (selector 0x04e45aaf + factory() 0x0bfbcf9f... with 100/500/2500/10000
  tick spacings).
* All ``dex_ids`` exist on GeckoTerminal ``/networks/base/dexes`` (122 dexes,
  pages 1-2).  ``aero-slipstream-base`` dominates hot memecoin pools; GT also
  uses ``aerodrome-slipstream``/``-2``/``-3`` for Slipstream gauges/versions,
  so all are included.
"""

from __future__ import annotations

from ..evm.config import EvmMarketConfig

# Quote tokens seen on Base memecoin pools (WETH native units, USDC, cbBTC).
BASE_WETH = "0x4200000000000000000000000000000000000006"
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

BASE_CONFIG = EvmMarketConfig(
    market_id="base",
    label="Base memecoins (Uniswap / Aerodrome)",
    chain="base",
    chain_id=8453,
    network="base",
    rpc_urls=(
        "https://base-rpc.publicnode.com",
        "https://mainnet.base.org",
        "https://base.drpc.org",
    ),
    explorer="https://basescan.org/tx",
    # GeckoTerminal dex ids accepted for discovery + tape (all verified to
    # exist on GT network base; see module docstring).
    dex_ids=(
        "uniswap-v4-base",
        "uniswap-v3-base",
        "aero-slipstream-base",
        "aerodrome-slipstream",
        "aerodrome-slipstream-2",
        "aerodrome-slipstream-3",
        "aerodrome-base",
        "aero-volatile-base",
        "aero-stable-base",
        "pancakeswap-v3-base",
        "bankr",
        # Launchpad pools that do exist on GeckoTerminal base; discovery is
        # safe (probe/tape fail closed if a venue is non-standard).
        "o1-launchpad",
        "doppler-base",
        "zora-base",
        "virtuals-base",
    ),
    # Launchpad DEX ids that actually exist on GT network base (provenance
    # only).  Clanker/Flanker-style launches trade on the Uniswap/Aerodrome
    # dexes above; they have no separate GT dex id.
    launchpad_dexes=(
        "bankr", "zora-base", "virtuals-base", "o1-launchpad", "doppler-base",
    ),
    quote_symbols=("WETH", "USDC", "cbBTC"),
    wrapped_native=BASE_WETH,
    goplus_chain_id=8453,
    blockscout_base="",
    routers={
        # SwapRouter02 exactInputSingle (single-hop, 7-field ABI).
        "uniswap-v3-base": {
            "kind": "v3",
            "router": "0x2626664c2603336E57B271c5C0b26F421741e481",
            "default_fee": 3000,
        },
        # Universal Router V4_SWAP (SUPPORTED on Base: code verified).
        "uniswap-v4-base": {
            "kind": "v4",
            "router": "0x6fF5693b99212Da76ad316178A184AB56D299b43",
            # WETH/USDC 0.05% intermediate route for stable-quoted v4 pools.
            "intermediate_fee": 500,
        },
        # PancakeSwap v3 SmartRouter (Base deployment; verified 7-field
        # exactInputSingle selector 0x04e45aaf + PancakeSwap v3 factory).
        "pancakeswap-v3-base": {
            "kind": "v3",
            "router": "0x678Aa4bF4E210cf2166753e054d5b7c31cc7fa86",
            "default_fee": 2500,
        },
        # Aerodrome Slipstream pools emit the Uniswap-v3 Swap event (verified
        # on GEN/USDC: 75 V3-topic logs, 0 V2-topic logs), so they need
        # kind="v3" for correct tape decoding + pool metadata.  NO router
        # address: the shared EVM encoder does not implement Aerodrome's
        # Router ABI, so live execution raises evm_router_address_missing.
        # They remain discoverable/taped/recorded.
        "aero-slipstream-base": {"kind": "v3"},
        "aerodrome-slipstream": {"kind": "v3"},
        "aerodrome-slipstream-2": {"kind": "v3"},
        "aerodrome-slipstream-3": {"kind": "v3"},
        # Aerodrome v2 volatile/stable pools keep kind="v2" by default and
        # are intentionally NOT enabled for execution either.
    },
    pool_manager="0x498581fF718922c3f8e6A244956aF099B2652b2b",
    onchain_v4_watch=True,
    quote_token_addresses={"USDC": BASE_USDC},
    native_symbol="ETH",
    quote_symbol="ETH",
    # Neutral Auto-Tune reference = market conditions measured during the
    # tuning run window (2026-12-24 14:28-16:28 UTC): ETH ~$1,570 (+5.0%
    # 24h), Base DEX 24h volume ~1x its prior-7-day median (measured
    # ~0.9-1.2x; 1.0 neutral avoids DeFiLlama intraday-revision skew),
    # normal launch rate.  Auto-tune scales deviations from this point.
    regime_reference={
        "native_usd": 1570.0,
        "chg_24h_pct": 5.0,
        "vol_ratio": 1.0,
        "launch_ratio": 1.0,
    },
)
