# Market pipelines

The engine is venue-agnostic: it consumes a 1 s candle tape (4-state expansion:
`open → extreme1 → extreme2 → close`) with volume, buy/sell split, quote depth
and USD market cap, and emits long-only entry/exit decisions. Only the
discovery, tape transport and order execution are venue-specific.

This repo extension turns the native Solana Pump.fun / PumpSwap pipeline into
one **market adapter** among several. Every new market lives on its own branch
and is discovered automatically — no core file needs editing to add a market.

## Identified markets (2026-12-20 research snapshot)

### Memecoin-like (thin-pool retail launches — same mechanism as PumpSwap)

| Branch | Market | Venue / launchpads | Why |
|---|---|---|---|
| `main` | Pump.fun / PumpSwap (Solana) | native | baseline |
| `market/base-memecoins` | Base | Uniswap v3/v4, Aerodrome Slipstream, Clanker/Bankr/Zora/Virtuals | $972M/day DEX, 0.18 s blocks, $0.3–3M hot-pool depth, fresh launches reach $10–20M/day |
| `market/robinhood-memecoins` | Robinhood Chain | Uniswap v3/v4 (Universal Router), Aerodrome Slipstream, Pancake v3, Pons/Bankr/Clanker/Virtuals | $223M/day DEX, 100 ms blocks, FCFS sequencing (no priority-gas MEV), $0.4–1.6M meme pools + deep stock-token pools |
| `market/bsc-memecoins` | BNB Smart Chain | PancakeSwap v2/v3/Infinity, Uniswap v4, Flap | $672M/day DEX, 0.45 s blocks, huge fresh-token churn ($10–150M/day pools), 0.01–0.25% fees |
| `market/solana-launchpads` (deferred) | Solana | pre-graduation pump.fun curves, Bags, LaunchLab, Meteora DBC | same chain/execution; pump.fun curve adds ~$89M/day — small relative to PumpSwap but cheap to add later |

Rejected / not worth a pipeline now: Ethereum mainnet memecoins (deep pools,
~zero current flow, 12 s blocks + gas/MEV); Tron/Sui/Monad/Arc/MegaETH
launchpads (tiny or immature flow); Solana professional venues (BisonFi,
Scorch, Deriverse, …) serve mid-caps/RFQ, not fresh launches.

### Non-memecoin / attention-driven (backtest-first, new tab only if verified)

| Branch | Market | Rule |
|---|---|---|
| `market/cex-perps` | Binance USDT-M perpetuals (attention-driven high-vol perps) | multi-year train/unseen backtest + buy-and-hold benchmark MUST verify before any live/UI stack is built; if built, it gets its own new tab (not the Execution tab) |

Tokenized stocks on Base/Robinhood Chain (NVDAc, SPY, QQQ, …) have deep pools
but pegged/low-vol dynamics: not a fit for this engine; a separate
mean-reversion/arb strategy would be needed.

## Architecture (shared core, zero-edit market branches)

```
backend/markets/
  base.py         MarketSpec, MarketPool, MarketAdapter (hooks)
  registry.py     auto-discovers backend/markets/<id>/adapter.py :: ADAPTER
  pumpfun/        native Solana adapter (delegates to existing modules)
  evm/            shared EVM DEX toolkit (Base / Robinhood / BSC reuse it)
  <market>/       config.py + adapter.py (market branches add only this + tests)
```

`MarketAdapter` hooks: `discover()`, `enrich()`, `probe()`, `screen()`,
`resolve()`, `stream_client()`, `historical_candles()`, `fetch_history()`,
`calibrate()`, `create_signer()`, `execution_adapter()`, `correct_candles()`,
`tape_tripwire_enabled()`.

Core wiring:
- `pulse.py` — GeckoTerminal parser/client parameterised by network + DEX ids
  (defaults unchanged: Solana / PumpSwap).
- `autofeed.py` — `enabled_markets` config (default `["pumpfun"]`); the native
  Pump.fun path is untouched; a plugin loop runs the same gates/probe/screen
  for every other enabled adapter and forwards candidates with `market`,
  `network`, `pool_address`, `quote_symbol`, `dex` fields.
- `data_store.py` — `recordings.market/network/pool_address/quote_symbol`
  (migration default `pumpfun/solana/SOL`); replay applies the PumpSwap basis
  fix only to `market == "pumpfun"` tapes and delegates other markets to
  `adapter.correct_candles`.
- `live_trader.py` — `exec_adapter=` hook: `execute_buy`, `execute_sell`,
  balances and tx-recovery primitives delegate to the venue backend; the
  signal/4-state/engine-notify/fill-anchor/booking path is shared and stays
  byte-identical to the backtester. Native Pump.fun passes `exec_adapter=None`.
- `main.py` — sessions are keyed `_session_key(market, mint)` (`base:0x…` for
  new markets, bare mint for pumpfun); `/ws/live/{mint}?market=…`,
  `/api/markets`, `/api/token/{mint}?market=…`, `/api/recorder/start` with
  `market`, `/api/live/stop` with `market`; autofeed spawn passes market/pool.
- `frontend/` — Execution tab (same tab) gains a registry-driven market
  selector for manual starts, market checkboxes in AutoFeed settings (all
  memecoin-like sources feed the same Execution stack), and market/quote
  badges on live cards and candidate rows. Non-memecoin markets
  (`ui_tab != "execution"`) are filtered out of this tab and get their own.

## Self-contained environment (Nix)

`shell.nix` / `flake.nix` at the repo root provide the Nix runtime libraries
(libstdc++, zlib, openssl, sqlite) that PyPI wheels need on NixOS, plus a
per-worktree `backend/.venv` (set `PUMPCHART_VENV` to reuse an existing one):

```bash
nix-shell          # or: nix develop
$PUMPCHART_PY -m pytest backend/test_markets_core.py -q
```

## Byte-identical execution contract

The engine only sees candles and engine kwargs. A venue adapter must:
1. emit the same canonical trade dict live that the recording stores and the
   backtester replays (`price`, `sol_amount` = canonical quote volume,
   `tx_type`, `timestamp`, `market_cap_usd`, `pool_sol` = quote depth);
2. persist pre-session history into `mint_history_candles` before the same
   `initialize_calibration` ladder so the live calibration snapshot is what
   replay reads;
3. never call `engine.notify_trade_opened/closed` from the execution adapter —
   notification stays on the shared candle-clock schedule;
4. preserve single-attempt buys, single-close sells and fill-anchor booking
   from the tape (not the chain fill).
