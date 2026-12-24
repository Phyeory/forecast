# AGENTS.md

Real-time analytics + auto-trading for volatile Solana memecoins (pump.fun/PumpSwap).
Browser dashboard (vanilla JS) ↔ single FastAPI app (`backend/main.py`): trade streaming,
1 s candle aggregation, stochastic strategy engines, live on-chain execution (Jupiter),
SQLite recording, batch backtests over recordings.

Research history: **RESEARCH_LOG.md** (condensed). Old 900-line inline version:
`git show 3a33e47:AGENTS.md`. Original 8,977-line log: `git show fde6abc:RESEARCH_LOG.md`.

## Commands

```bash
./start.sh
# or: cd backend && source .venv/bin/activate && python main.py  # :8000, serves frontend

cd backend && ./.venv/bin/python -m pytest analysis/ -q \
  --ignore=analysis/test_live_trader_balance.py \
  --ignore=analysis/test_timeout_hypothesis.py \
  --ignore=analysis/test_iter98_fill_attribution.py \
  --ignore=analysis/test_iter100_tuner.py

BACKTEST_RESULTS_DIR=backend/v2_results python run_iteration.py --label <label> --max-workers 8
BACKTEST_RESULTS_DIR=backend/v2_results python run_iteration.py --label <label> \
  --recording-ids-file /path/to/ids.json --max-workers 8
python backend/analysis/paired_diff.py --baseline <batch> --candidate <batch> --save <name>
python backend/analysis/aggregate_results.py --batch-id <batch> --save <name>
```

No batch resume (restart re-runs the cell); full-DB cell ≈60–70 min at 8 workers, ~7× slower
under load; batch label = start unix time; **restart `main.py` after deploy** (pool workers
freeze engine code at spawn). `run_backtest()` returns a summary dict, not trades — read
per-trade logs from `backend/v2_results/`.

## Invariants (do not break)

1. **Pipeline parity** — `Backtester`/`ForwardTester`/`LiveTrader` must evolve the engine
   identically. Gate: `backend/analysis/test_live_parity.py`.
2. **4-state intra-candle expansion** — every candle = `open → extreme1 → extreme2 → close`
   (4× `engine.update()`). Never one update per candle.
3. **Signal-instant execution (iter73)** — live swaps on the signal state; BT default
   `exec_model="instant"` fills at that state's close ± slippage (`legacy` = retired n+1 model).
   `entry/exit_latency_seconds > 0` defers to `t_signal + latency` on the recorded path.
4. **Delay knobs live on the ENGINE** (`v2_entry_delay_seconds` 0.0; `v2_exit_delay_seconds`
   20.0 + `v2_exit_delay_armed_only` 1.0, iter83 ADOPTED 2026-09-12: full-DB Δ+5.06 p=5.6e-17,
   holdout-confirmed). 0.0 = byte-exact signal-instant. Batch cells pass only `--params`, so
   set ALL knobs explicitly in sweep cells; `shasum` the engine file around long burns.
5. **Complete decision streams** — BT force-closes open positions at tape end
   (`recording_ended`). Never drop unclosed trades.
6. **Determinism** across backtest/paper/live.
7. **Engine factory only** — `engine_factory.create_engine(version=1|2|3|4|6)`. V2
   `StrategyEngineV2Adapter` mirrors V1's interface. V3/V4/V6 non-default.
8. **DB isolation** — real data in `backend/data/*.db`; never write `backend/candles.db`.
9. **Result dirs** — `BACKTEST_RESULTS_DIR=backend/v2_results` for all V2 sweeps; do not prune.
10. **No orphaned pool workers** — every worker calls `guard_parent()`
    (`backend/process_watchdog.py`).
11. **Effective-basis tape (iter94)** — PumpSwap pools price on `vault +
    virtual_quote_reserves` (V = 17.5845 SOL protocol constant); every price the
    engine/chart/recorder/backtester sees for a graduated token must be on that
    executable basis. Live: `pool_virtual_reserves.py` V resolution + correction in
    `pumpfun_client._normalise` / `PumpSwapRPCClient`. Replay: `get_recording_candles`
    corrects pre-FIX_EPOCH recordings via `(pool_sol+V)/pool_sol`, pairCreatedAt-gated
    (curve-era prefix untouched). Escape hatches: `effective_basis=False` (loader param),
    `PUMPCHART_DISABLE_VR_FIX=1` (global). Never reintroduce raw-vault pricing.

## Architecture

```mermaid
graph TD
    Client[Browser: frontend/js/app.js] <-->|REST + WS| FastAPI[backend/main.py]
    FastAPI <--> Stream[pumpfun_client.py]
    Stream --> Agg[candle_aggregator.py]
    Agg --> Factory[engine_factory.py]
    Factory --> V1[strategy_engine.py]
    Factory --> V2[strategy_engineV2.py]
    Sub1[backtester.py] --> FT[forward_tester.py] --> Factory
    Sub2[live_trader.py] --> FT
    HF[holder_flow.py] --> Main & FT
    Data[data_store.py SQLite] --> Sub1 & HF
```

- **`main.py`** — REST (`/api/token/*`, `/api/recorder/*`, `/api/backtest*`, `/api/live/*`),
  WS (`/ws/{mint}`, `/ws/live/{mint}`, `/ws/autofeed`). Server-side live sessions (trader,
  stream, auto-recording, 1 s holder-flow pump + immediate exit dispatch, multi-engine fleet
  registry) survive tab closure. Backend restart does NOT auto-resume autofeed. `live_status`
  / portfolio aggregate cash/fees/rent/wallet-Δ alongside model PnL (iter95, GLM-FIX).
  **Session-creation concurrency contract (2026-11-23/24):** `/ws/live` accepts the socket
  BEFORE creating the session (ticks are 20–60 s since chain calibration became real; the
  browser's 25 s connect timer otherwise closes it and the onclose probe tears the card
  down). `_get_or_create_live_session` = guards + mint resolve + per-mint dedupe
  (`_session_create_inflight`, shielded task — autofeed spawn and the browser connect share
  ONE creation) + `max_concurrent_feed` cap (code 1013 when full); `_create_live_session` =
  fleet + calibration OUTSIDE `_live_session_lock`, then atomic register. Autofeed spawns
  are detached tasks with a pending-spawn count in `_autofeed_active_count()` — never await
  session creation inside the poll loop.
  **Calibration is serialized (`_calibration_gate`, 1); the autofeed cap is 20 sessions**
  (`max_concurrent_feed`, 2026-11-27). The Nov-24 RPC storm was 19 PARALLEL chain walks —
  impossible now that walks are serialized — while each session's steady-state cost is two
  shared-WS vault subscriptions (`_SharedSolanaWSHub`), so 20 ≈ 40 subscriptions. The prior
  cap of 6 was over-correction: with a ~39 min median session it limited the feed to ~3/h
  (18-22 recordings/night vs 113-114 on Nov 15-16). `_spawn_slot_available` fixes a second
  bug: a spawn must not be refused by its OWN `_autofeed_pending_spawns` reservation (that
  silently burned fed candidates: 26 fed vs 7 recordings). A calibration-queue depth of
  4 (`_AUTOFEED_MAX_PENDING_SPAWNS`) and a 180 s candidate TTL keep the queue from feeding
  stale pumps. One tick nominates ~19 trending tokens; the dashboard must therefore NOT
  create sessions per candidate: the backend spawn is authoritative and
  `afFeedToLiveTrader` only attaches (`session_started` push). Chain walks also prefer the
  first endpoint (publicnode) and only spill to mainnet-beta while it is cooling, keep their
  **newest gap-free prefix** on budget exhaustion (never discard 40 s of work), and are
  bounded to 700 sigs / 40 s so a launch is not stuck behind a 1000-tx walk.
- **Adaptive market-regime thresholds (`market_regime.py`)** — **2026-12-24 evening restoration (user directive):** the 12-24 relaxation fed "lots and only rug pulls / bundles", so the neutral anchors are back to the OG/commit `1bb6033` (2026-12-22) operating point: discovery 20k/5k/400/25k/300, 300%/25% chase; screen top1 .10 / top10 .50 / dominant .22 / dev .12 / insider .10 / bh-share .80 membership-only (`bundle_holder_min_supply` 0.0 — the 12-24 dust floor .22 is retired) / funder .22 / fresh .22 / launch .22 / union .35 (aged .10/.65/.25/.25/.40).  Reference conditions are the commit day (SOL $57.5, 24h ~−1.5%, Solana DEX ~$1.0B/24h, pump.fun ~$78M, PumpSwap ~$110M, ~0.75 tokens/s): at commit-day conditions the regime scales ≈1 (effective thresholds = commit-day); today's warmer regime (SOL ~$60.6, Solana vol 1.63×, heat ~1.23, +2.7% 24h) tightens them ~7%.  Restoring by code (not day-specific manual overrides) is the user's requirement: the auto-tune adapts thresholds from daily market conditions.  Validation corpus: `autofeed_reference_profile.json` (first 100 unseen tokens, OG corpus, last 3 days of fed tokens via `analysis/derive_autofeed_reference.py`; fed-only p10/p95 quantiles are audit references, not hard caps).  Live SOL price/momentum, Solana DEX / pump.fun / PumpSwap volumes and tokens created per second (GeckoTerminal `new_pools` / PumpPortal) scale every decision threshold continuously within absolute guards — discovery floors/caps/chase/windows, organic-screen supply caps/fingerprint tolerances/counts/timing windows/reject memory (the zero-valued bundle supply floor stays 0 = strictest), tape-probe flow/ticket/dust/top-wallet/motion thresholds, and `max_feeds_per_tick`; hot/launch-burst regimes tighten, cold regimes ease.  Only operational/resource limits stay static by design: `max_concurrent_feed` 20, poll/refresh cadence, fetch/probe budgets and timeouts.  `auto_tune_enabled=False` restores static user gates; `effective_gates` / `effective_screen` / `effective_tape_config` expose live values in `/api/autofeed/status`; `market_context` persists snapshots (only since 12-24; commit-day conditions were reconstructed from `/tmp/pump-chart.log` old-format auto-tune lines + CoinGecko/DefiLlama).  Dashboard HTML defaults mirror the restored anchors (screen 12/10/80).
- **`organic_screen.py` / `tape_integrity.py`** — autofeed quality gates (2026-11-27).
  **GMGN-FREE since 2026-12-08 (user directive: "completely ditch gmgn").** Raw
  holder rows come from RugCheck's public `/report` (`topHolders` + `totalHolders` +
  `creator` + `mintAuthority`/`freezeAuthority`, no key, ~0.2 s), NOT from GMGN and
  NOT from `getTokenLargestAccounts` (paywalled/403 on every free public RPC). Every
  RugCheck/GMGN INDICATOR is ignored: our own thresholds run in `evaluate_holders`
  (top1 ≤4%, top10 ≤25%, identical holdings, shared funders/bursts, similar SOL
  balances, launch-window co-buys, fresh wallets, dev/flagged supply) and every
  freshness/funding input is recomputed from the chain (`augment_rows_from_chain`:
  first-buy = token-account oldest sig, fresh wallet = birth <7 d, funding parent =
  oldest-signature getTransaction) — user directive 2026-11-28: no third-party
  indicator may reach a verdict. LP/pool vault rows are dropped by owner match against
  the mint's DexScreener pool addresses + a system-owned check on the SOL-balance read.
  Verdicts persist to `feed_data.db::organic_profiles` (`feed_store.py`). The GMGN
  trend-row INDICATOR gates are RETIRED (config None, inert; CLI removed).
  Unimplemented Setuh checks: bubble-map multi-hop clusters, co-trade overlap,
  same-terminal (need an indexer or terminal attribution). Candidates that miss the
  per-tick holder budget stay in `_pending_screen`; a screen `unavailable` verdict is
  FAIL-CLOSED — the candidate stays queued and is never fed unscreened.
  **Screen-reject memory (2026-12-10, TOWN):** a screen reject is durable for
  `organic_screen_reject_memory_hours` (24, hot-swappable) via the append-only
  `feed_events` ledger (`feed_store.recent_screen_reject`) — the snapshot
  screen alone re-qualified TOWN 6 h after its correct reject once the launch
  cohort sold out of the top-20 window. Memory-hit retries do not extend the
  window; a threshold-fingerprint mismatch (intentional config change) clears
  it; `force_refresh` bypasses. Mint-level only (no creator memory). No
  threshold changes accompanied it (frozen policy intact).
  `tape_integrity.py` holds the iter103 rules and feeds the live post-feed tripwire
  (60 s, FULL session lifetime since 2026-11-28 — ZK6900's dev pulled the pool 20 min
  after a clean-table feed, five minutes after the old window expired; it scores
  `is_rug` directly so short tapes are covered too). A `rug_pull` kill blacklists the
  mint AND its creator in `feed_data.db::rug_blacklist` (self-computed — our own tape
  verdict), and the feed also refuses mints already recorded in the last
  `dedupe_recent_hours` (6 h), so a restart cannot re-feed a rug or a duplicate tape.
  **2026-12-06 final-pass blacklist:** the collapse almost always lands in the tape's
  FINAL 60 s (all 14 fed rugs), so when another guard won the race (mcap floor /
  pool drain) the old loop exited on cancellation before scoring the finished tape
  (3/14 blacklisted). After cancellation the loop now runs ONE final verdict pass and
  blacklists the rug without stopping anything (`final_pass: true` in the event vector).
  Recordings are never auto-deleted. The mcap floor is now RELATIVE as well as
  absolute (`mcap_floor_frac` 0.15, hot-swappable): effective floor =
  max($3k, first-observed mcap × frac) — the hardcoded $3k never caught e.g. a
  $50k→$8k rug (−84%), which is why rugs "didn't get terminated" (2026-11-28). The MCap floor tracks the SOL-anchored graduation mcap
  (`GRAD_MCAP_USD_PER_SOL × SOL × 1.0`; user value is an absolute floor only) — at SOL
  `$72 the old static $20k sat 32% below the $29.5k graduation level and fed
  post-graduation bleeders. **GMGN is retired from the feed (2026-12-08).** The
  autofeed no longer invokes gmgn-cli at all; `holder_flow`'s GMGN poll stays
  disabled by default (`PUMPCHART_HF_GMGN_POLL=1` re-enables, orthogonal to the
  feed).
  **2026-12-06 feed-quality policy** (user directive: feed as much as possible with
  good volume, eliminate rugs; slightly clustered/bundled is fine as long as it does
  not govern the price dynamic). Measured on the 7-day feed+tape join: **every fed
  rug was a vertical-pump apex** (14 rug tapes median 1h change +2,808% vs +68% clean)
  and had LOW cluster metrics (top1 ≤4.9%, launch/fresh clusters ≤15%) — the bundle
  caps were costing volume without preventing rugs. Therefore: single-fingerprint
  caps relaxed to ≤22% (aged 25%) and a **union cap** added — the union of the
  identical/balance/funder/launch/fresh member sets over the top-20 window must stay
  ≤35% (aged 40%) of supply; only a complex that can own the price dynamic is
  rejected. The chase gate is BACK: `max_price_change_1h_pct` 300% plus
  `max_price_change_5m_pct` 25% (the 5m apex gate); every fed rug was a vertical
  pump, so both windows are enforced at discovery. Shape floors are now
  mcap $75k / liquidity $15k / 750 holders / 300 swaps (the measured bad cohort
  was $34k / 557 holders; the good cohort $140k / 1,557 holders), and
  `min_liquidity_usd` is never auto-tuned DOWN. Non-WSOL PumpSwap quotes
  (xStock / WBTC / PUMP) are now priceable end-to-end: the RPC client converts
  quote volume/price/depth via `quote_usd/SOL_usd`, and the chain parser takes
  `quote_mint/quote_to_sol` so calibration candles land on the same SOL basis.
  They reach the same tape/holder screen—no venue-level discard. Read-only
  recheck of 115 labelled outcomes: 33 had a ≥50% drawdown or price death
  before the floors; among the tokens passing the floors, zero did.
  **Policy is FROZEN (2026-12-06)** — these are plateau bounds, not per-token
  fits. Chronological audit: early half 0 severe failures in 6 selected vs
  19/57 baseline; late half 0 in 14 vs 14/58; Fisher p=0.0036 on the full
  cohort. Moving any single floor ±20% shifts the selected set smoothly.
  Do not retune against this same `feed_outcomes` table; future changes need a
  genuinely forward holdout. Three implementation fixes followed from live
  audits, not outcome fitting: (1) GMGN's own top10/bundler/insider/entrapment/
  dev/sniper indicator gates are actually OFF now (defaults None, dashboard
  fields blank) — they were dropping rows before the chain screen ran;
  (2) auto-tune may tighten volume/swaps but never lower them below the user's
  quality floors (Suzy: $16k/h, 255 swaps had been admitted by a 0.5× cold-
  venue scale); (3) candidates are ranked by CURRENT traded volume, with the
  bundle proxy only as a tie-break, so probe/screen budget goes to real movers.
  Dead-coin guard: autofeed spawns whose live source is DexScreener price-polling
  are REFUSED (retry once) — that stream emits constant-price, zero-volume candles;
  and an idle session with no REAL trade for `no_trade_stop_seconds` (180 s) stops
  via `no_trade_volume`.
  **`market_quality.py`** — pre-feed tape probe (newest 200 PumpSwap swaps, ≤20 s):
  rejects thin tape (<20 swaps), dust farms, single-actor tapes (<15 distinct
  signer wallets) and one-wallet volume control (>65%); an unavailable probe never
  feeds. The probe runs before the holder screen, six candidates CONCURRENTLY per
  tick, with a 90 s retry backoff and a 300 s pass cache so flaky RPC does not
  starve the queue. **Pulse discovery (2026-12-08, replaces GMGN):** three
  surfaces feed one watch buffer — GeckoTerminal `new_pools` (public, no key; every
  new Solana pool, 1 page per 30 s, filtered to `pumpswap`, ~20-40 s indexer lag),
  PumpPortal `subscribeMigration` (instant pump.fun graduations), and a
  ROTATING one-board-per-30 s backfill across `trending_pools` 1h p1/p2, 6h p1,
  24h p1 and `pools?sort=h24_volume_usd_desc` p1/p2 (≤6 h old). The old
  single-board backfill (1h page 1 only) starved after its first burst —
  measured 2026-12-08: 3 feeds in the first tick then zero for 6+ minutes, and
  the one token the user's run fed (BXBL) was sitting on page 2. Watch expiry is measured
  from OUR first-seen time (2 h), not token age; `max_migrated_age_minutes` stays 0
  (no cap) so a still-hot older migration can be fed. Per-mint enrichment is
  DexScreener (mcap/liq/1h volume/1h swaps/1h+5m change) + RugCheck
  (`totalHolders`, creator, mint/freeze authority); a mint reaches the parser only
  with BOTH. GeckoTerminal's public quota is bursty — poll 1 page/30 s and back off
  90 s on HTTP 429; never add a second discovery poll. Cheap gates: mcap ≥$20k,
  liq ≥$5k, vol1h ≥$25k, swaps1h ≥300, holders ≥400, age ≥2 min, chase caps
  +300% 1h / +25% 5m (all auto-tune-aware). **Current-flow gate (2026-12-09,
  user: feeds were "barely any volume or motion")**: the 1 h floors are
  CUMULATIVE, so a token whose pump was 30-40 min ago and has since gone quiet
  still passed them and recorded a dead tape. The pulse now also enforces the
  same frozen policy on the 5-minute window — DexScreener `volume.m5` ≥
  effective vol1h floor ÷12 and `txns.m5` swaps ≥ effective swaps1h floor ÷12
  (explicit overrides `min_live_volume_5m_usd` / `min_live_swaps_5m`; 0 =
  derive; missing m5 keys are a shape failure, fail-closed). Only `pump_amm`/`pumpswap` pools are
  admitted: the tape/calibration parser prices PumpSwap vaults. The organic screen
  and tape probe remain the quality decision; the pulse only guarantees coverage.
  **No-motion stop DISABLED (user directive 2026-12-09)** — live sessions pass
  `no_motion_stop_seconds=0`; the `no_trade_volume` stop (180 s without a REAL
  trade while flat) remains the dead-tape terminator.
  **Axiom-style filters (user config 2026-12-08)** are the screen defaults:
  mcap ≥$20k, dev ≤12% on the **raw mint-creator holding** (Poppy's Axiom row
  showed dev 0% while its creator wallet held 38.44% on-chain — that bag dumped
  the token −82% / liq→0 within 20 min, so the raw balance is authoritative;
  `exclude_creator_holdings` is opt-in and defaults False), insiders
  (launch-window co-buy supply) ≤10% (restored OG anchor; the brief 12-24
  relaxation to 15% is retired), "Active Viewers ≥40" translated to ≥40
  unique traders in the pool's 1h Gecko snapshot, and a "100% bundle"
  translation: ≥80% of the visible top-10 wallets inside any coordination
  set rejects (`bundle_holders_10/10`; membership-only, no supply floor —
  replay with OG defaults rejects QSOLC, SantaHat, Elonmas, BOXINGDOG, Yobu,
  Willa; TENEO 9/10 union 7.6% still rejects).  Top-10 and bundle-supply
  fields are left loose per the user's blank Axiom fields; the union cap
  (35% neutral, 40% aged, regime-tightened) remains as the price-control
  guard.
  **Direct PumpSwap pools** (no pumpfun
  curve pair, mint not ending "pump") must be ≥6 h old
  (`pulse_direct_pool_min_age_hours`): UBF/BXBL were <2 h and rugged −68/−80%.
  All knobs are hot-swappable and exposed in the dashboard's Axiom-filters
  section.
  **Tape-probe sample override:** a pool doing >1k swaps/1h gets a 20 s
  newest-200 scan; `thin_tape_N`/`single_actor_tape_N` on that truncated sample
  are ignored when the candidate already has ≥1,000 swaps and ≥$100k/1h
  (RUMORS: 17 swaps in the sample, 23k tx/1h).  Dust-farm and top-wallet
  reasons are never overridden.
  **Dashboard HTML defaults** are now 20000/5000/400; the old 75000/15000/750
  values were still hardcoded and got pushed when a tab toggled autofeed
  before the first status snapshot — the usual "feed is starved" cause.
  The autofeed config is dashboard-pushed, so start() writes a `__config__` audit
  event (gates + screen params) and logs **STALE GATES** if the GMGN-era
  75k/15k/750 floors arrive from an old tab (backend pulse defaults are
  20k/5k/400) — that is the usual cause of a "starved" pulse. Candidate rows now
  carry `verdict` (fed / rejected:screen / rejected:tape / queued) so a rejected
  rug in the panel cannot be mistaken for a feed.
- **`pumpfun_client.py`** — mint/pool resolution + streaming (PumpPortal WS, pump.fun REST,
  RPC `accountSubscribe` vault-diff, DexScreener), `Semaphore(8)`. FD-leak fix (4731969):
  `stop()` force-closes the aiohttp session — do not remove. Hub resolves per-mint
  PumpSwap virtual quote reserves (iter94) so pool-era prints are on the executable basis.
  Non-WSOL quotes (xStock/WBTC/PUMP) are converted onto the SOL basis via
  `quote_usd/SOL_usd`; the same conversion is used by the chain parser
  (`quote_mint/quote_to_sol`) and the pre-feed tape probe. Gate:
  `analysis/test_pumpswap_non_wsol.py` (6/6 green), plus a live OPCAT probe
  showing 120 historical swaps/79 calibration candles end-to-end.
- **`pool_virtual_reserves.py`** — iter94 V resolver (DexScreener pair → pool decode),
  sidecar cache (`pool_virtual_resolves` in price_data.db), `prewarm_mints()` for batch
  workers (hooked in `run_backtest_batch`).
- **`candle_aggregator.py`** — trades → OHLCV with 4-state expansion.
- **`data_store.py`** — SQLite recordings + holder-flow persistence (`get_holder_flow_since`).
- **`holder_flow.py`** — insider/whale sells: realtime watcher (≥$100 stream sells tick-time +
  dev ATA subscribe) + legacy GMGN poll (fallback). CoinGecko SOL cached, off hot paths.
- **`forward_tester.py`** — shared execution simulator (slippage, `exec_model`, latency,
  `holder_flow_latency_seconds`, per-trade JSON).
- **`live_trader.py`** — Jupiter V1 Lite + `solders`. Blocked launches retry every
  state/boundary/settle; BUY may queue while prior trade settles. Mcap-floor breach =
  emergency sell + entry block + terminate (idle breach = immediate terminate).
  Fast rug guard (2026-12-02, tightened 2026-12-06): pool quote-vault drain ≥35% in
  90 s (was 50% — above every observed rug) = the same emergency path, at the drain
  instead of at ref×0.15 (−85%). Fill-anchor
  booking (iter91b): books BT-identical fills, journals wallet truth as `cash_*`;
  first-buy account rent journaled separately (`rent_sol`), `exit_price_actual` = ledger
  price (iter94). Display truth (iter95, GLM-FIX): `starting_balance` set-once
  (balance-cache seed) + `current_balance` seeded there; wallet-truth stats
  (`total_cash_pnl_sol`, `total_fees_sol` measured both sides, `total_rent_sol` NET via
  `rent_sol_net`, `wallet_balance`, derived `wallet_delta_sol`); displays read
  `wallet_delta_ex_rent_sol` = cash − fees (ATA rent excluded — user directive 10-03;
  10-03 evening revert: quote-based entry booking and wallet-measured PnL were UNDONE,
  booking anchors + ledger-derived PnL are authoritative); `_resolve_landed_sell_sig`
  books retry-path fills under the true landed sig (`tx_delta_resolved`). Booking anchors
  verified BT-exact: entry = signal-candle OPEN, deferred exit = boundary-candle OPEN,
  loss-book exit = intrabar(frac≈0.505) — all ×(1±1%); live `_fill_fraction` reads the
  *configured* fee. Iter96 hardening (GLM-FIX): deferred-exit anchor freezes two-tier
  (provisional at launch, BT-exact upgrade once a buffered time exceeds the target —
  drain-launches ahead of the boundary candle no longer misprice wicked candles);
  detection freezes buy anchor/sig_t once, boundary hook and launch both READ without
  consuming (either order starved the other), values overwritten at next detection and
  cleared on fail/close paths — engine/trader/BT entry unified; fleet sell mutex per
  (wallet,mint) + wallet SOL reservations + monotonic confirmed-balance sell amounts
  (≈zero first-attempt 6024s). Session journals now carry `code_commit`/`code_dirty` in
  `session_open`, `recalibration` events, `engine_heartbeat` (position/entry/peak/counters
  per 15 candle-s + pending ages + flat decision snapshot + suppression totals),
  `engine_ticks.jsonl` (per-state cascade telemetry while in position),
  `signal_suppressed` (throttled per guard + cumulative totals),
  `signal_launch` (sig_t/launch_t/via/fill-source) and `engine_boundary` (hook firings).
  NOTE: main branch (parallel iter95) additionally re-calibrates V2
  from `{}` like `run_backtest` (stale dashboard `engineParamsV2` caused the Luna 11-vs-8
  divergence) + fee escalation/slippage widening — not yet in GLM-FIX; rebase to inherit.
  Steady-state resync (watchdog): trader-OPEN/engine-flat (or reverse) persisting 20 s
  with no pending signals/swaps/buys/stops → re-notify + consume stale hook state,
  journalled as `engine_resync` (backstop for silent holds of any trigger).
- **`backtester.py`** — replay via ForwardTester + ProcessPool (`guard_parent`), persists to
  `backtest_data.db` + `v2_results/`.
- **`signal_capture.py` / `autofeed.py` / `newpairs*.py` / `process_watchdog.py`** — live
  signal capture (`data/live_logs/<session>/signals.jsonl`), server-side session auto-open,
  newborn recorder (separate DB, default OFF), orphan protection.
  **`pulse.py`** — GMGN-free discovery surfaces (GeckoTerminal new/trending pools,
  pure parsers + a polite rate-limited client); `autofeed` owns the watch buffer,
  enrichment and gates.
- **`analysis/`** — paired_diff, aggregate_results, test suite, per-iteration artifacts.
- **`frontend/`** — vanilla JS + LightweightCharts; `app.js::engineParamsV2` mirrors all knobs.
  Session/trader cards + portfolio show **Model PnL vs Wallet Δ** side by side, labelled
  (iter95, GLM-FIX); trade rows carry a Cash PnL column.
  **Reload mcap basis (2026-12-09):** the live card's mcap axis is anchored on the first
  recorded candle's `market_cap_usd` (the feed's own USD mcap) and scaled by price.
  `/api/token/{mint}` is only a fallback for old tapes without a recorded mcap; never
  re-derive with a hardcoded 1e9 supply / SOL price (a resolver outage on reload silently
  switched the axis to price×1e9 = mcap in SOL, ~61× low at SOL≈$62, which made sessions
  look below their floor while the backend's USD mcap was fine).

Removed (graveyard — need a new data channel to resurrect): futures, sniper, MSM/HMM gate (reverted
2026-09-11), iter57 Q-layer, whale-dump/SPE/pool-drain exits, V1 trailing stop, mayhem V7.

## Engines

- **V1** (`strategy_engine.py`): Langevin/Kalman (p, m); S=|m̂|/ATR_floor, barrier-adjusted
  S_eff; IDLE→TREND→EXHAUSTION→REVERSAL/CONTINUATION; 4-pillar confidence ≥0.79; blow-off-top
  guard, anti-chop, cold-start breakout. Math: `strategyV1.md`.
- **V2** (`strategy_engineV2.py`): latent [log-price, drift μ, log-vol h, flow φ, liquidity ℓ];
  OU drift/log-vol (anchored to observable EWMA r̄²/φ̄), adaptive measurement variance (Mehra),
  RBPF → topological regime + entropy confidence; volume-KDE potential U, Kramers k± →
  P⁺/P⁻/P⁰, Bayesian-majority direction, Kelly E* long gate.
- **V2 exit cascade** (first match): `tp_v2` → `gain_retrace` (armed +10%, exit at 50%
  give-back) → `breakeven_scratch` → `rate_split_flip` (split ≥0.55 × 12 ticks while armed)
  → `reversal_exit` → `kramers_down_exit` (P⁻≥0.5) → `bayesian_flip` → `kelly_flat`
  (no-long + E*≤0 × 60 ticks + ≥40% offside) → `evr_triage` (unconfirmed + buy-ratio<0.45 +
  ≥20% offside after 120 s, veto if max 1 s sell share >0.25). Plus BT `recording_ended`.
- **Production defaults** (`DEFAULT_CONFIG` authoritative; `app.js` must mirror):
  EVR ON (120 s/20%/0.45/veto 0.25) · HF entry gate OFF · dev-sell exit OFF (iter62 policy)
  · rate-split ON (10%/0.55/12) · kelly_flat ON (60/40%) · entry delay 0.0 · exit delay 20.0
  armed-only · warmup 100 · confidence_high 0.79 · popcal/mintcal/per-coin(gated) ON ·
  harvestcal OFF · **τ program = VR horizon** (`v2_tau_vr_enable/scale` 1.0/1.0, iter90e:
  `tau_max=clip(H*×scale,10,60)`; +3.935 p=0.00014, breadth 60%, holdout p=0.017) ·
  **live calibration from `{}`**
  (iter101 `strip_stale_sde_echo`: stale dashboard SDE echoes never win the merge;
  `calibration_audit` journalled in `session_open`). **Spike guard REMOVED 2026-12-01**
  (user directive: no non-engine-side entry/exit decision gates; only watchdogs and
  stale-entry/execution-integrity protections may override the engine. Live now takes
  every BT signal; `entry_quote_premium` stays as journal-only forensics).

## Holder flow

Events → `holder_flow` table in `price_data.db`; BT replays at on-chain timestamps; live
pre-loads + 1 s id-cursor pump with immediate exit dispatch. Gates **OFF** (iter62 policy;
`require_tag=0` = any ≥$100 sell qualifies when enabled). Whale stream events are anonymous;
GMGN tags sparse (12/44 iter43). Coverage: pre-iter72 recs ~6.7% of ≥$100 sells,
post-iter72 ~full.

## Benchmarking

- **Accept gate**: paired per-recording ΔPnL Wilcoxon p<0.05 + 10k-bootstrap 95% CI>0 +
  ≥50% breadth. Tail tools need tail tests too (~80% of tokens have no tail).
- **Re-baseline before comparing** — history in `v2_results/` was measured on older stacks
  (MSM/gates/delays changed 2026-09-11; calibration made causal 2026-09-17; the tape moved
  to the executable basis 2026-09-26 — iter94: pool-era prices were the raw vault ratio,
  understated by (vault+17.58)/vault). WR ~66% only cross-era invariant.
  **Cross-STACK trap (iter101, 2026-10-23)**: `iter100_full_inst_g16` (+5.004) ran on the
  **param-retune WIP** (commit 83098e9 on branch `param-retune` — legacy-default exec model,
  `v2_calib_*` ratio-mapping quartet, popcal cache, n+1 geometry; tree checked back to main
  2 min after committing, so the working tree silently reverted). Replaying its recorded
  params on main gives DIFFERENT trades; the quartet is inert on main. Current-stack
  full-DB reference = `iter101_full_confirm` **+10.6626/62.6%/2483** (937 recs).
  Revised iter101 live target at measured fill premiums (mean +0.17% vs state,
  guard cuts the +13.8%-mean tail): honest +10.66 → live ≈ +10.2 pre-rent →
  **≈ +9–12 net cash after rent**. (Guard since REMOVED 2026-12-01 — live now takes
  the full BT signal set; this target's guard-selection term no longer applies.)
  **Causal verdict (user directive 2026-10-23): the live cash shortfall was NEVER
  caused by god candles.** The god-bucket booked→honest table is only a map of
  where the OLD book's candle-open anchor measurement was inflated — god-candle
  harvesting is honestly profitable on the current stack+g16 (confirm +10.66).
  SPIKE_GUARD @8 gated the FILL premium (execution timing), never the entry class.
- **Tick-0 calibration parity (2026-11-23)** — live resolves the session start from the
  token's own PRE-session tape: DB mint history → on-chain fetch (`mint_chain_history.py`)
  → population → defaults. The chain leg was silently dead (129/138 live sessions recorded
  `chain_inserted=0`): a 403ing `rpc.ankr.com/solana` leg poisoned every scan, v1
  transactions were rejected at `maxSupportedTransactionVersion: 0`, and PumpSwap candles
  were parsed from mint-keyed balances (taker ATAs) instead of the **pool-owned** vaults —
  ~4000× wrong prices. Now: failover + per-endpoint cooldowns, v1 tx support, pool-owned
  vault parse on the executable `(quote_vault+V)/base_vault` basis (pool_sol = raw quote
  vault), `max_sigs` truncates the newest window instead of dropping the account, and
  cutoffs older than `_RETENTION_SECONDS` (2 d) skip the fetch.
  **2026-12-06 "as much mint history as possible" (user directive after the
  `mint_history_required` refusals):** (1) indexed methods — `getSignaturesForAddress`,
  `getTokenLargestAccounts`, … — are rejected when a leg answers HTTP-200 with an
  EMPTY page and the next endpoint is tried (`_INDEXED_METHODS` in `_rpc_call`;
  measured: a hot curve PDA returned 0 from publicnode and 1000 from mainnet-beta at
  the same second — that silent degradation was the refusal cause, not missing
  history); (2) every early-ended scan KEEPS its newest contiguous prefix (failed
  page / unknown blockTime / repeated cursor / page budget) instead of discarding the
  surface — `usable=True`; only a scan with zero signatures falls through;
  (3) the PumpSwap pool is resolved BEFORE the scans and both surfaces run
  CONCURRENTLY, so a hot curve walk can no longer starve the pool surface.
  Live snapshots the RAW layer output into `calibration_init_cache` (`main.py` passes
  `persist_result=True`; anchor = the auto-recording's `started_at`). Rows are
  PERMANENT (no TTL/pruning — delete manually with SQL); the chain window is gone
  within days, so the snapshot is the only long-term record of that start. Replay
  (`initialize_calibration_sync`, default `persist_result=False`) reads that snapshot by
  `_init_cache_key` = mint|cutoff|lookback|tau_vr|tau_scale|popcal_source|mintcal and does
  NOT chain-fetch; a miss (old recordings) runs the same deterministic offline ladder.
  Sentinels/harvest switch are re-derived per call, never stored. Gate:
  `analysis/test_calibration_init_cache.py`, `analysis/test_mint_chain_history_window.py`.
  Per-coin online recalibration policy is unchanged (`v2_percoin_requires_mintcal`).
- **Traps**: 10× notional + restart-reset counters break live-vs-BT headlines (use iter67
  journal method); `v2_results` JSONs are survivor-conditioned; pool workers freeze code at
  spawn; thin tapes need random-sample probes; subset burns can't reconstruct engine-native
  layers (iter86c); UI batches re-fit calibration — like-for-like replay needs session kwargs.
  Live sessions inherit dashboard `engineParamsV2` incl. stale calibration (Luna 11-vs-8;
  main-branch iter95 recalibrates from `{}` — GLM-FIX still exposed, rebase to inherit).

## Testing / Ops

- `test_live_parity.py` (parity gate), `test_exit_delay_hold_reset.py`,
  `test_signal_capture.py`, `test_client_fd_leak.py`,
  `test_pool_virtual_reserves.py` (iter94 effective-basis gate),
  `test_pumpswap_non_wsol.py` (quote→SOL basis gate),
  `test_display_truth.py` (iter95 wallet-Δ gate), `test_first_buy_rent_preflight.py`.
  Feed-side (backend): `test_pulse_discovery.py` (2026-12-08 pulse parser/gates,
  watch buffer, spawn-release), `test_autofeed_gates.py`, `test_autofeed_cap.py`,
  `test_autofeed_tune.py`, `test_autofeed_tape_rotation.py`,
  `test_organic_screen.py`, `test_market_quality.py`, `test_tape_integrity_live.py`,
  `test_holder_flow_gmgn_disabled.py` — 127/127 green. `test_autofeed_migration.py`
  was deleted with the GMGN migration qualifier (its coverage moved to
  `test_pulse_discovery.py`).
  Standard run = command block above. Rot note (verified 2026-09-27 on pristine tree):
  8 failures in `test_live_chain_parity.py` + `test_real_entry_basis.py` target the
  stashed iter92/93 `buy_wallet_delta_sol` API (never merged) — see iter94/95 in
  RESEARCH_LOG before resurrecting. iter101 rot: `test_iter98_fill_attribution.py`
  (import error, `execution_attribution` removed) + `test_iter100_tuner.py` (8 fails,
  tuner unbuilt) now ignored in the standard run; `test_spike_premium_guard.py` deleted
  2026-12-01 with the guard itself (it imported the removed `SPIKE_GUARD_*` symbols;
  `iter104_live_exec_sim.py` keeps its own local threshold constant for the model).
  **Full-suite triage (2026-10-23, verified against a pristine f860a79 worktree):**
  all 51 standard-run failures fail IDENTICALLY at HEAD — zero caused by iter101.
  **2026-12-08 re-run (pulse work):** same 51 failures in the same clusters; 3
  additional untracked files (`test_db_resilience.py`, `test_recording_db_switch.py`,
  `test_stream_fallback.py`) error at COLLECTION on the missing `sqlite_utils`
  module — environment, pre-existing, ignore them in the run. `test_session_refusal.py`
  now has 3 failures (was 4): its `note_spawn_refused` accounting test passes; the
  remaining assertion pins the parallel branch's 6 h `_fed_mints` retention, which
  this build deliberately replaces with `feed_retry_seconds` backoff.
  Clusters: untracked (gitignored `backend/analysis/*`) test files from the parallel
  main-branch lineage pinning APIs absent here — sell_quote_prefetch 13, cat_stop 6,
  iter99_god_candle 5, iter100_exec_model 4, quote_premium_guard 4, real_entry_basis 4
  (stashed iter92/93 API), exit_delay_hold_reset 3, buy_settle_finality 2,
  iter80_exit_delay 2, live_chain_parity 1, pool_virtual_reserves 1 (pre-epoch V
  correction under monkeypatched DB) — plus tracked `TestPopcalAdoption` 2 +
  `TestAdoptionHatchMatrix` 4 (slow population-calibration expectations, also red at
  HEAD). Only 3 analysis test files are git-tracked (test_live_parity,
  test_percoin_calibration, test_session_calibrator); everything else is untracked. Bare `ForwardTester()` defaults `slippage_pct=10.0`
  vs 1.0 in `run_backtest`/live — always pass slippage explicitly in harnesses.
- Deploy: restart `main.py` + hard-refresh browser (app.js cached). After EVERY deploy,
  confirm the first `session_open`'s `code_commit` == HEAD (a stale process silently
  diverges — INU Sep-29). Live audits use
  `backend/data/live_logs/<session>/` (`trades.jsonl`, `signals.jsonl`), not dashboard counters.
  Silent-hold tripwire: any position held >~3 min past a +10% peak with no `exit_signal`,
  or any `engine_heartbeat` with `has_trade=true, engine_in_position=false` — page with the session dir.
- Fill forensics: `analysis/iter94_wedge_study.py` (on-chain fill vs tape),
  `analysis/iter94_validate_fix.py` (post-fix fill/PnL parity per session).
- External: pump.fun/Cloudflare blocks curl (use browser API-proxy); DexScreener 30-mint
  batches; DefiLlama newest `dexs/solana` row is copy-forward; CoinGecko SOL cached 60 s.
- Stash hazard: stale `ce4a316`-era stash merges into selective pops — check
  `git stash list`; restore via `git checkout HEAD -- <path>`.
