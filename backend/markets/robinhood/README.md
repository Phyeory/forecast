# Robinhood Chain memecoin pipeline

Branch `market/robinhood-memecoins` — memecoin-like EVM DEX market sharing the
Execution tab / live trader stack via the market-adapter core (`market/core`).

## Market profile (2026-12-20 snapshot)

- Chain: Robinhood Chain (Arbitrum Orbit L2, chain id 4663, 100 ms blocks,
  ETH gas, FCFS sequencing — no priority-gas MEV).
- $223M/day DEX volume; memecoin pools: `PONS/WETH` $0.4–1.6M liq /
  $3.6M vol, `CASHCAT/WETH` $870k, `PIPEDOG/WETH` $1.3M, `ANT/USDG` $1.1M;
  plus deep tokenized-stock pools (not this strategy's target).
- Discovery: GeckoTerminal network `robinhood` filtered to the dex ids in
  `config.py` (Uniswap v3/v4, Aerodrome Slipstream, Pancake v3, Ramses v3,
  Uniswap v2, Metric).  Launchpads: Pons, Bankr, Virtuals, Clanker, o1.
- Safety screen: GoPlus does not support chain 4663 and Blockscout is
  Cloudflare-protected, so the shared EVM adapter reconstructs holder
  concentration from the token's Transfer logs over a bounded recent block
  window via the RPC (fail-closed on unavailable data).

## Execution

| Pool DEX | Router | Kind | Status |
|---|---|---|---|
| uniswap-v4-robinhood | Universal Router `0x6fF5693b99212Da76ad316178A184AB56D299b43` + PoolManager `0x8366a39cc670b4001a1121b8f6a443a643e40951` | v4 (V4_SWAP) | verified bytecode |
| uniswap-v3-robinhood | Universal Router `0x6fF5693b99212Da76ad316178A184AB56D299b43` | universal (V3_SWAP_EXACT_IN) | verified bytecode |
| pancakeswap-v3-robinhood | `0x13f4EA83D0bd40E75C8222255bc855a974568Dd4` | v3 exactInputSingle | verified bytecode |
| aero-slipstream / ramses / uniswap-v2 | — | — | discovery/tape only |

Uniswap v4 pools can quote against the zero address (native ETH); the toolkit
maps `0x000…0` to the configured wrapped-native (WETH) token and normalises
volume/price/depth to native ETH units.

## Verification (live, 2026-12-22)

- RPC `eth_chainId=4663`; bytecode present for WETH (2202 B), USDG (170 B),
  PoolManager (24009 B), Universal Router (19499 B), Pancake SmartRouter
  (24275 B); SwapRouter02 `0x2626…` absent (0 B).
- GeckoTerminal `/networks/robinhood/dexes` lists 54 dexes; all 7 configured
  dex ids exist. Public quota is very bursty (HTTP 429); adapter paces at 3 s.
- `PONS/WETH` Uniswap v3 (`0x10cc…26ba`): resolve gives fee 10000 (on-chain),
  quote WETH/native, price 9.45e-05 ETH. Uniswap v4 native-ETH pool
  `0x161e…a04d` resolves `quote_is_native=True`, fee 10203, tickSpacing 204,
  hooks 0 (from PoolManager `Initialize`). Tape streams decoded v4-native and
  v3 swaps; calibration persisted 482 chain rows → 11 overrides.
- On-chain holder screen: fresh pools scan full 200k-block window (~4–8 s),
  e.g. MN passed (1134 holders, top10 26.4%), RUBY/Pilly rejected (top10
  90%/59%); PONS (older than 5.5 h window) fails closed in 0.26 s.
- Branch-local fixes live in `adapter.py`: on-chain v3 `fee()`; v4
  `(fee,tick_spacing,hooks)` from `Initialize`; v3 Universal Router tape meta
  kind; full-window Transfer scan including pre-pool mint. Gecko list
  endpoints omit fee fields and `resolve_pool_meta` treats `universal` as v2 —
  both are shared-toolkit gaps reported upstream. V4 native execution
  (address(0) currency) remains untested/unsupported by the shared encoder.

## Commands

```bash
nix-shell
cd backend && $PUMPCHART_PY -m pytest test_market_robinhood.py test_market_evm.py test_markets_core.py -q
RUN_LIVE_MARKET_SMOKE=1 $PUMPCHART_PY -m pytest test_market_robinhood.py -q -k smoke -s
```
