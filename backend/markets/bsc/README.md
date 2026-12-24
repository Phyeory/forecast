# BNB Smart Chain memecoin pipeline

Branch `market/bsc-memecoins` — memecoin-like EVM DEX market sharing the
Execution tab / live trader stack via the market-adapter core (`market/core`).

## Market profile (2026-12-20 snapshot)

- Chain: BNB Smart Chain (chain id 56), GeckoTerminal network `bsc`.
- $672M/day DEX volume, 0.45 s measured blocks, gas ~0.05 gwei.
- Fresh-token churn is large (`Santa/USDT` $2M liq / $157M vol,
  `SKYAI/WBNB` $4.9M liq / $23M vol, `BDOG/USDT` $31k liq / $17M vol) but
  many fresh pools are very thin and rug-prone — the tape probe + GoPlus
  screen are fail-closed.
- Discovery: GeckoTerminal network `bsc` filtered to PancakeSwap v2/v3,
  Uniswap v4/BSC, Pancake Infinity, Metric; launchpads Flap/four.meme.
- Safety screen: GoPlus token security (chain 56), fail-closed.

## Execution

| Pool DEX | Router | Kind | Status |
|---|---|---|---|
| pancakeswap_v2 | `0x10ED43C718714eb63d5aA57B78B54704E256024E` | v2 | verified bytecode |
| pancakeswap-v3-bsc | `0x13f4EA83D0bd40E75C8222255bc855a974568Dd4` | v3 exactInputSingle | verified bytecode |
| uniswap-v4-bsc | Universal Router `0x6fF5693b99212Da76ad316178A184AB56D299b43` + PoolManager `0x28e2ea090877bf75740558f6bfb36a5ffee9e9df` | v4 (V4_SWAP) | verified bytecode |
| pancake-infinity / metric | — | — | discovery/tape only |

Native WBNB-quoted Uniswap v4 pools are discovered and taped in canonical BNB
units; live execution on them fails fast (`evm_v4_native_quote_execution_unsupported`)
until address(0) value/SETTLE/TAKE handling is implemented.  Stable-quote
(USDT/USDC) v4 pools use the V4_SWAP path; v4 execution is unit-tested but not
yet exercised against a live RPC/keys.

## Commands

```bash
nix-shell
cd backend && $PUMPCHART_PY -m pytest test_market_bsc.py test_market_evm.py test_markets_core.py -q
RUN_LIVE_MARKET_SMOKE=1 $PUMPCHART_PY -m pytest test_market_bsc.py -q -k smoke -s
```
