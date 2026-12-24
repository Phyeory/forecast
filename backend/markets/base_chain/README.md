# Base memecoin pipeline

Branch `market/base-memecoins` — memecoin-like EVM DEX market sharing the
Execution tab / live trader stack via the market-adapter core (`market/core`).

## Market profile (2026-12-20 snapshot)

- Chain: Base (chain id 8453), GeckoTerminal network `base`.
- $972M/day DEX volume (+78% 7d), 0.18 s measured blocks, gas ~0.006 gwei.
- Hot memecoin pools: Uniswap v4 (`O/USDC` $285k liq / $20M vol), Aerodrome
  Slipstream (`GEN/USDC` $985k / $19M), Uniswap v3 (`ants/USDC` $3M liq).
- Discovery surfaces: GeckoTerminal `new_pools`, `trending_pools`,
  `pools?sort=h24_volume_usd_desc` filtered to the dex ids in `config.py`.
- Enrichment: DexScreener pair lookup (mcap, liquidity, h1/m5 volume, txns,
  price change).  Safety: GoPlus token security (chain 8453), fail-closed.

## Execution

| Pool DEX | Router | Kind | Status |
|---|---|---|---|
| uniswap-v3-base | `0x2626664c2603336E57B271c5C0b26F421741e481` | v3 exactInputSingle (7-field) | verified: bytecode + selector `0x04e45aaf`, factory `0x33128a8f…` |
| uniswap-v4-base | Universal Router `0x6fF5693b99212Da76ad316178A184AB56D299b43` + PoolManager `0x498581fF718922c3f8e6A244956aF099B2652b2b` | v4 (V4_SWAP) | verified: bytecode + `execute(bytes,bytes[],uint256)`; fee/tick-spacing resolved from pool id (O/USDC = fee 0 / tickSpacing 1); live swap untested |
| pancakeswap-v3-base | `0x678Aa4bF4E210cf2166753e054d5b7c31cc7fa86` | v3 exactInputSingle (7-field) | verified: selector `0x04e45aaf`; `factory()` = Pancake v3 factory `0x0bfbcf9f…` (100/500/2500/10000 tick spacings) |
| aero-slipstream-base / aerodrome-slipstream-{,-2,-3} | — | `kind="v3"` (tape decode only) | verified: Slipstream emits the Uniswap-v3 Swap event (GEN/USDC: 75 V3-topic logs, 0 V2-topic); NO router configured → execution raises `evm_router_address_missing` (Aerodrome ABI not in encoder) |
| aerodrome-base / aero-volatile-base / aero-stable-base | — | v2 tape | discovery/tape only |

Native-ETH-quoted Uniswap v4 pools are discovered/taped; live execution on
them fails fast (`evm_v4_native_quote_execution_unsupported`) until address(0)
value/SETTLE/TAKE handling is implemented.  Stable-quote (USDC) v4 pools use
the V4_SWAP path.  V4 execution is unit-tested, not yet live-exercised.

## Live verification (2026-12-22, read-only)

- All three RPCs respond; `eth_getLogs` works on publicnode + drpc and returns
  HTTP 429 on `mainnet.base.org` → publicnode stays first.
- All `dex_ids` exist on GT `/networks/base/dexes` (122 dexes, pages 1-2).
  `aero-slipstream-base` dominates hot pools; GT also exposes
  `aerodrome-slipstream-2/-3`.
- `resolve()` O/USDC v4: pool id `0xfddc…c00c`, quote USDC (6 dec), canonical
  price in ETH, `fee_tier=0`, `tick_spacing=1`. `xdp/USDC` v3: fee_tier 100.
- `enrich()` preserves the Gecko dex id; `probe()` passed on O/xdp via Gecko
  trades (rate limit is bursty → retry after cooldown; fail-closed otherwise).
- `EvmTapeClient.stream()` decoded O/USDC v4 and GEN/USDC Slipstream trades in
  canonical native units (`sol_amount = token_amount × price`, `pool_sol` in
  ETH, `market_cap_usd` USD).
- Tick-0 calibration: `fetch_history()` persisted 1000 Gecko minute bars into
  a temp `mint_history_candles`; `calibrate_from_mint_history()` returned 11
  override keys (`sigma_mu`, `lambda_mu`, `tau_max`, geometry, …).
- Known shared-toolkit gaps (worked around here / reported):
  GT token-pools embeds fees only in pool name (`adapter._gecko_pools_for` +
  on-chain `fee()` fallback); v4 pool-key fee/tick-spacing recovered by
  matching the pool id; GoPlus returns top-10 under `holders` (not
  `top10_holders`) and `is_locked: 0` on CL NFT LP positions → `lp_unlocked`
  rejects most v3/v4 pools; minute OHLCV enters the 1-second estimator.

## Byte-identical execution contract

- `EvmTapeClient` emits trades in canonical native units (ETH per base token,
  quote volume in ETH, quote depth in ETH) with USD market cap; the same dict
  is stored in `candles` and replayed by the backtester.
- Tick-0 calibration persists GeckoTerminal pool OHLCV into
  `mint_history_candles` (`source="chain"`) before `initialize_calibration`,
  so replay reads the same snapshot.
- `exec_adapter` only executes; engine notify / fill anchors / booking stay on
  the shared LiveTrader schedule.

## Commands

```bash
nix-shell
cd backend && $PUMPCHART_PY -m pytest test_market_base.py test_market_evm.py test_markets_core.py -q
# live smoke (read-only discovery/enrich/probe, no trades):
RUN_LIVE_MARKET_SMOKE=1 $PUMPCHART_PY -m pytest test_market_base.py -q -k smoke -s
```
