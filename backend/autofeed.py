"""
AutoFeed — feeds clean, organic, non-bundled pump.fun-migrated memecoins into
the Live Trading pipeline the same way a manual "Start Trading" click does.

Design contract (must never be violated):
  * AutoFeed performs NO trading, NO swaps, NO order placing.
  * AutoFeed does NOT touch LiveTrader internals, StrategyEngine, or keys.
  * AutoFeed is purely a *discovery* + *filter* + *feed* loop:
        pulse discovery  →  market gates  →  tape probe  →  organic screen
                                                                   ↓
                                                              WS push / spawn
  * The frontend receives the push and attaches to the SAME `/ws/live/{mint}`
    session the manual button creates; server-side spawns use the same path.

Discovery — GMGN-free since 2026-12-08 (user directive: "completely ditch
gmgn and use the same style as the pulse features in trade.padre.gg /
axiom.gg — tokens just get fed and filtered"):
  * GeckoTerminal `new_pools` (public, no key): every new Solana pool, polled
    every `pulse_poll_seconds`; filtered to PumpSwap (~20-40 s indexer lag).
    This is the true migration pulse and catches tokens GMGN never listed.
  * PumpPortal `subscribeMigration`: instant pump.fun graduation events.
  * GeckoTerminal `trending_pools?duration=1h`: slow hot-board backfill for
    movers created while the backend was offline / pushed off new_pools.
  Watch entries are enriched from DexScreener (mcap/liq/volume/swaps/price
  change) and RugCheck (raw top-holder rows, totalHolders, creator,
  mint/freeze authority).  NO third-party INDICATOR becomes a verdict: the
  organic screen recomputes every Setuh threshold from the raw rows + our own
  chain augment (first-buy time, fresh-wallet birth, funding parent).

The legacy GMGN trending parser (`_to_candidate`) is retained only for
stored-row replays/tests; it is not called by the live loop.

Config is hot-swappable at runtime via REST.  All numeric gates are exposed
to the dashboard so the user can tune them in real-time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field, asdict, replace
from pathlib import Path
from typing import Optional, Callable, Awaitable

import feed_store
from organic_screen import OrganicScreen, ScreenConfig
from pulse import GeckoPulseClient, PulsePool
import market_regime

logger = logging.getLogger("autofeed")

# The only quote asset our trade pipeline can price: the PumpSwap parser and
# the calibration chain walk read the POOL-OWNED WSOL vaults.
_WSOL_MINT = "So11111111111111111111111111111111111111112"


# The only quote asset our trade pipeline can price: the PumpSwap parser and
# the calibration chain walk read the POOL-OWNED WSOL vaults.
_WSOL_MINT = "So11111111111111111111111111111111111111112"

# ── Defaults (tuned for clean, organic, non-bundled migrated tokens) ───────

# ── Market-condition auto-tune (2026-09-05) ──────────────────────────────────
#
# Market conditions drive the activity gates (= thresholds adapt every
# `auto_tune_refresh_seconds`, default 5 min), not fixed day-specific values:
#   * graduation mcap is linear in SOL (≈ $69k at SOL=$168 ⇒ grad_mcap_usd
#     ≈ 410.7 × sol_usd); anchoring is opt-in via `mcap_grad_discount`.
#   * venue activity: a cold PumpSwap venue carries less hourly volume per
#     token than a hot one, so the volume/swap floors follow the venue's
#     latest settled day relative to its prior 7-day median (smoothed, so a
#     single loud or quiet day cannot pin the gate) plus SOL 24h momentum.
#     2026-12-20 (user directive: restore good-quality tokens at a good
#     number without overfitting one day): the scale moves BOTH ways —
#     it used to clamp at the user floor (only tighten in hot venues, never
#     ease in cold ones), which left the gates static in a cooled market.
#     Quality safety comes from the unchanged risk/tape/screen gates, plus
#     absolute motion guards so no venue can collapse the floors to dust:
#       AUTO_TUNE_VOL_MIN_USD / AUTO_TUNE_SWAPS_MIN (absolute lower bounds).
#     If the user's own gate is already below the absolute guard, the user's
#     value wins (auto-tune never raises a gate the user set lower).
#
# Tuned levers (the ONLY values auto-tune may touch):
#   min_mcap_usd      → user floor, or grad_mcap_usd × mcap_grad_discount
#                       when that is higher (discount 0.0 = off)
#   min_volume_usd    → clamp(user × motion_scale, max guard, cap)
#   min_swaps         → clamp(user × motion_scale, max guard, cap)
#   min_liquidity_usd → user gate (quality floor, never moved)
#
#   motion_scale = clamp(venue_ratio × momentum_adj, 0.5, 1.5)
#     venue_ratio  = PumpSwap latest-day DEX volume / median of the prior 7
#                    SETTLED days (DeFiLlama /overview/dexs/solana breakdown;
#                    the latest day is excluded from its own baseline)
#     momentum_adj = 1 + 0.3 × clamp(sol_24h_chg / 10%, −1, +1)
#                    — compensates the ≤24h lag of the daily volume series
#
# Everything else — risk ratios, renounced/wash/honeypot gates, holders,
# smart money, ranking, cooldowns — is NEVER modified.  Escape hatch:
# `auto_tune_enabled=False` restores user-only gates byte-exactly.
GRAD_MCAP_USD_PER_SOL        = 410.7    # $69k grad mcap at SOL=$168 (85-SOL curve)
AUTO_TUNE_MAX_CONDITION_AGE  = 6 * 3600.0   # older conditions → user-only gates
AUTO_TUNE_MOMENTUM_WEIGHT    = 0.3
AUTO_TUNE_RATIO_MIN          = 0.5
AUTO_TUNE_RATIO_MAX          = 1.5
AUTO_TUNE_VOL_CAP_USD        = 200_000.0
AUTO_TUNE_SWAPS_CAP          = 5_000
AUTO_TUNE_VOL_MIN_USD        = 5_000.0   # absolute floor guard when scaling down
AUTO_TUNE_SWAPS_MIN          = 50
AUTO_TUNE_LIQ_CAP_USD        = 100_000.0
AUTO_TUNE_BASELINE_DAYS      = 7           # prior settled days in the median
COINGEKO_SOL_CHART_URL       = "https://api.coingecko.com/api/v3/coins/solana/market_chart"
LLAMA_DEXS_SOLANA_URL        = "https://api.llama.fi/overview/dexs/solana"

DEFAULT_AUTO_TUNE_ENABLED            = True
DEFAULT_AUTO_TUNE_REFRESH_SECONDS    = 300.0
DEFAULT_AUTO_TUNE_MCAP_GRAD_DISCOUNT = 0.0

DEFAULT_POLL_SECONDS              = 30.0
# ── Pulse discovery (2026-12-08, GMGN retirement) ───────────────────────────
# The feed no longer polls gmgn-cli.  Discovery is a "pulse" of every new
# PumpSwap pool (GeckoTerminal new_pools, ~20-40 s indexer lag) plus the
# PumpPortal graduation stream (instant) and a slow hot-board backfill for
# movers created while the backend was down.  Quality is decided by the same
# organic screen + tape probe as before; this is a SOURCE swap, not a gate
# relaxation.
# Spec: feed pump.fun migrated tokens.  The absolute floor is deliberately
# low enough for a just-migrated token: at SOL≈$72 the graduation mcap is
# ≈$29.5k, so the previous $75k floor excluded three of the four names the
# user flagged from the migration board (mcap $28k/$41k/$53k/$77k).
DEFAULT_MIN_MCAP_USD              = float(market_regime.DISCOVERY_ANCHORS["min_mcap_usd"])
DEFAULT_MAX_MCAP_USD              = 10_000_000.0   # OP: allow up to $10M
# A fresh PumpSwap pool holds 85 SOL of liquidity at graduation (≈$6k at
# SOL=$72).  The tape probe + organic screen are the quality decision; the
# liquidity floor only excludes dust pools that cannot take a 0.01 SOL buy.
DEFAULT_MIN_LIQUIDITY_USD         = float(market_regime.DISCOVERY_ANCHORS["min_liquidity_usd"])
# Soft participation floor from RugCheck's totalHolders.  The old 750 floor
# was a shape gate from the GMGN era; the migration-board names carry
# 435-1,990 holders at discovery.  0 disables the gate entirely.
# 2026-12-21 restore: 400 (the Dec 8-13 / first-100-unseen feed default).
# The 12-13 150 relaxation admitted thin, low-breadth tapes; recent-120
# analysis showed the fed cohort drifted to earlier-peaking, weaker-momentum
# tokens than the profitable baselines.
DEFAULT_MIN_HOLDERS               = int(market_regime.DISCOVERY_ANCHORS["min_holders"])
# Upper bound on holder count (2026-12-19 feed-selection study): on the
# 203-recording unseen corpus, traded recordings had median 1,028 holders vs
# 1,539 for untraded; holders <= 1,500 with buyshare >= 0.45 & age <= 1 h
# kept 9/9 larger winners, 36/53 traded recordings, 138/161 trades and
# +0.6867 SOL (vs +0.5967 baseline).  Mature holder-heavy pools are finished
# movers whose tapes the V2 engine rarely trades.  0 disables.
# 2026-12-19 coverage directive (at least 12-16 good-volume feeds/night):
# the holder cap alone had no PnL benefit (+0.5969 vs +0.5967) while cutting
# 10 traded recordings and rejecting active broad-ownership movers (4k+ holders
# with $200k+/h volume).  Disabled by default; the active-flow, continuity,
# buy-share and dust gates carry the quality decision.
DEFAULT_MAX_HOLDERS               = 0
DEFAULT_MIN_SMART_DEGEN_COUNT     = 0            # no requirement (property gate retired 2026-11-28)
# OP: "lots of motion - trending coins" — require minimum USD volume over the
# trending interval to ensure a token is actively traded (not idle rope).
# 2026-12-06 discovery is the sustained 1h list only.  The old 5m
# membership intersection was a liveness proxy and discarded healthy tapes on
# arbitrary bucket edges; `market_quality.probe_market_quality` now verifies
# the token's own recent swaps directly.  The saved GMGN call funds the
# completed-trenches source.
# 2026-12-17 (tradeability restore): the 2026-12-13 continuous-motion
# relaxation replaced the active-flow floors ($25k / 300 swaps) with bare
# existence floors ($2.5k / 60) and let old trending boards back in.  Across
# the 183-recording unseen corpus the relaxed feed is dominated by mature,
# low-momentum tokens (pool age median 10.4 h, 1h change +5.5%) whose tapes
# the V2 engine rarely trades — 4 traded / 58 recordings after Dec 13 vs
# 37 traded / 125 before.  Restoring the $25k/300 active-flow floors on the
# fresh-only pulse retains ALL 24 traded tokens in the fresh (<2 h) cohort
# while rejecting 2 untraded low-volume names, and matches the gate set that
# produced the profitable Dec 9-12 feed.  The tape probe's continuity test
# stays ON as an additional quality check.
DEFAULT_MIN_VOLUME_USD            = float(market_regime.DISCOVERY_ANCHORS["min_volume_usd"])
DEFAULT_MIN_SWAPS                 = int(market_regime.DISCOVERY_ANCHORS["min_swaps"])
# Legacy 5m/1h intersection knobs (no longer used by discovery; kept so an
# older dashboard payload still validates).  `spike_ratio_max` is likewise
# retained for config compatibility.
DEFAULT_LIVE_MIN_VOLUME_USD       = 1_000.0
DEFAULT_LIVE_MIN_SWAPS            = 75
DEFAULT_SPIKE_RATIO_MAX           = 3.0
DEFAULT_INTERVAL                  = "1h"
DEFAULT_ORDER_BY                  = "volume"     # rank by motion (highest traded volume first)
# 2026-12-02 (volume restore): re-enable the OG-era feed's GMGN risk gates.
# The Setuh screen stays wired but runs in SHADOW (enforce_hard=False): 19 of
# 24 of last night's rejects passed these OG gates, and the OG corpus that
# produced +12.69 SOL was collected with exactly this gate set.  Set
# organic_screen_enforce_hard=True to restore strict Setuh gating.
# GMGN trend-row indicators are TELEMETRY ONLY (user directive 2026-11-28):
# every verdict comes from the on-chain holder forensics / tape probe.  These
# used to be active and dropped rows before any chain check ever ran — exactly
# the "good tokens filtered from the first place" failure.  `None` means the
# builder sends no server-side filter and the parser ignores the field.
DEFAULT_MAX_TOP10_HOLDER_RATE     = None
DEFAULT_MAX_RUG_RATIO             = None
DEFAULT_MAX_BUNDLER_RATE          = None
DEFAULT_MAX_INSIDER_RATE          = None
DEFAULT_MAX_RAT_TRADER_RATE       = None
DEFAULT_MAX_ENTRAPMENT_RATIO      = None
DEFAULT_MAX_BOT_DEGEN_RATE        = None
# Organic-only booleans: renounced/freeze stay (on-chain FACTS).  Wash-trading
# was GMGN's own classification — re-enabled with the OG gate set; the tape
# tripwire + rug blacklist remain the final backstop.
DEFAULT_REQUIRE_RENOUNCED_MINT        = True
DEFAULT_REQUIRE_RENOUNCED_FREEZE      = True
DEFAULT_REJECT_WASH_TRADING           = True
DEFAULT_REJECT_HONEYPOT               = True
DEFAULT_REQUIRE_HAS_SOCIAL        = False        # too strict on Pump.fun — many clean tokens lack social
DEFAULT_MAX_CREATED_AGE           = ""           # no age cap by default (PumpSwap tokens can be days old)
# Lifecycle window: feed recently-migrated tokens, not hours-old chases.
# Setuh's "soon" page is age <= 30 min; we allow a wider recording window.
# 2026-12-17 (tradeability): 2-hour freshness cap.  The V2 engine trades the
# volatile post-migration phase: pool age <= 2 h at feed gave 24 traded / 84
# recordings, 87 trades, +0.533 SOL; older (>2 h) gave 5 / 55, 7 trades,
# +0.017 SOL.  The Dec 13-16 feed regression drew mostly from old boards
# (age median 10 h) — those tapes are finished movers and the engine stays
# silent on them (P_zero ~ 1).  0 would disable the cap (not recommended).
# 2026-12-19 (coverage directive): keep the 2 h window — 1 h cut the fresh
# active universe in half (only 4/8 volume-qualified watch rows remained in
# a 2 h sample) and rejected good movers (e.g. a 68-min-old $455k/1h tape
# recording 437 min).  Stale/dead tokens are excluded by the 5m current-flow
# floors, the continuous-motion probe and the buy-volume-share gate, not by
# an over-tight age cut.
# 2026-12-20 (user directive: restore the og / first-100-unseen fed count and
# quality): the 2 h caps cut 57-61% of gecko feeds — including the >6 h cohort
# whose unseen tapes had median dd -8.5% and 0% 50%+ drawdowns — and left
# pumpportal migrations (dd -38%, 25-34% 50%+ drawdowns) as the majority.
# Fed rate fell to 10-23/day vs 40-56/day on Dec 9-13 (og median 43.5/day).
# Restore the pre-Dec-17 lifecycle window (no max; 168 h is a data-sanity cap
# on pulse_max_token_age_hours); the active-flow floors, tape probe and
# organic screen remain the quality decision.
DEFAULT_MIN_MIGRATED_AGE_MINUTES  = 2.0
DEFAULT_MAX_MIGRATED_AGE_MINUTES  = 0.0
# Don't chase a token that already pumped this much in the trending interval
# (the 6-slot feed was selecting exactly these at the top of the volume list).
#
# 2026-12-06 (rug elimination, measured on the 7-day feed+tape join): every
# fed rug was a VERTICAL PUMP APEX, not a bundle-controlled launch.  The 14
# rug tapes had a median 1h price change of +2,808% (p25 +1,167%) while the
# clean tapes sat at +68% median; all 14 had LOW holder-cluster metrics
# (top1 ≤4.9%, launch/fresh clusters ≤15%).  A +1,000% 1h chase cap removes
# 12 of 14 rugs and the worst-bleeding tapes while leaving the mid-wave
# cohort (the OG feed ran with a +300% cap).  The organic screen stays the
# bundle gate; this is the *pumpiness* gate the screen cannot see.
DEFAULT_MAX_PRICE_CHANGE_1H_PCT   = float(market_regime.DISCOVERY_ANCHORS["max_price_change_1h_pct"])
# 2026-12-06 (second chase dimension): the 1h cap still admits a token that
# is vertical RIGHT NOW.  Measured on the p1-filtered cohort: feed-time
# 5-minute change >25% → median tape return −47% (the 10-25% cohort −41%,
# but it carries a +25% median first-30m run-up — tradeable volatility);
# <10% → −0.6%.  25% in five minutes is a blow-off, not an entry window.
DEFAULT_MAX_PRICE_CHANGE_5M_PCT   = float(market_regime.DISCOVERY_ANCHORS["max_price_change_5m_pct"])
# POLICY FREEZE (2026-12-06).  These are round plateau bounds, not fitted
# floats.  Chronological audit of the 115 labelled outcomes: early half
# 0 severe failures in 6 selected (baseline 19/57), late half 0 in 14
# (baseline 14/58); moving any single floor ±20% changes the selected set
# smoothly (no cliff).  Do NOT retune on this table — future changes need a
# genuinely forward holdout and the same leave-one-threshold sensitivity.
# ...
# OP: only pump.fun migrated coins. gmgn-cli's `--platform` filters by the
# token's *launchpad origin* (Pump.fun), so it captures tokens launched on
# pump.fun but does NOT distinguish bonding-curve vs graduated.  We add a
# local allow-list of EXCHANGE venues that indicate an actual migration to
# an open-market AMM (PumpSwap / Raydium / Meteora).  Empty string disables
# the exchange check (allow any exchange).
DEFAULT_REQUIRE_MIGRATION_EXCHANGE = True
# The live tape/calibration pipeline prices pool-owned WSOL vaults on
# PumpSwap.  Other venues cannot be streamed or calibrated here, so admitting
# them only wastes probe/screen slots (2026-12-06 live funnel).
DEFAULT_MIGRATION_EXCHANGES         = "pump_amm"
# OP: only pump.fun migrated coins — `--platform` in gmgn-cli `market trending`
# filters by the *launchpad* origin (Pump.fun), not the current DEX venue.
# Per the gmgn-skills SKILL.md, `Pump.fun` is the canonical sol platform tag
# for tokens launched on pump.fun.  Trending returns tokens that have
# graduated/migrated (since we require motion + smart-money which only appear
# post-graduation on the open market).
DEFAULT_PLATFORMS                 = "Pump.fun"
# (DEFAULT_INTERVAL is defined with the motion gates above — the sustained
# discovery call is 1h; the live liveness call is always 5m.)
# Concurrency budget (2026-11-27).  This is the number of CONCURRENT sessions,
# not the per-tick burst.  The Nov-24 calibration storm was 19 PARALLEL chain
# walks; that is now impossible (`_CALIBRATION_CONCURRENCY=1` serializes every
# tick-0 chain walk), and each session's steady-state cost is two shared-WS
# vault subscriptions.  20 keeps the public WS at ~40 subscriptions while
# restoring overnight throughput (6 slots × ~39 min median session ≈ 3/h was
# the Nov-24..27 collapse: 18-22 recordings/night vs 113-114 on Nov 15-16).
# Raise to 30 only after watching WS/RPC health; 100 exceeds the public WS
# subscription comfort zone.
DEFAULT_MAX_CONCURRENT_FEED         = 20
# A single tick nominating 20 sessions would queue ~13 min of serialized
# calibration and feed tokens that have already moved.  Smooth the burst.
DEFAULT_MAX_FEEDS_PER_TICK          = 4
# A candidate that cannot be started within this window is stale (the pump it
# was selected for is over).  Dropped and released, never silently burned.
# 2026-11-30: tightened 900 → 300 alongside the 5m discovery window — a
# candidate older than one 5m window may already be dead when it spawns.
# 2026-12-13: back to 900 (the 2026-11-30 value).  Under the continuous-
# motion policy the probe/screen queue legitimately takes longer than 5 min
# to reach a quiet candidate (6 probes + 3 screens per 30 s tick, ranked
# motion-first); a 300 s TTL silently dropped them as "stale" before they
# were ever checked.  The motion the probe verified is still inside its
# window at spawn, so a 15 min queue wait is not a dead-chase risk.
DEFAULT_FEED_CANDIDATE_TTL_SECONDS  = 900.0
DEFAULT_COOLDOWN_AFTER_FEED_MINUTES = 1.0
DEFAULT_EXCLUDE_MINTS              = ""   # comma-separated manual exclusion


# ── Candidate record ────────────────────────────────────────────────────────

@dataclass
class Candidate:
    mint:             str
    name:             str = ""
    symbol:           str = ""
    market_cap:       float = 0.0
    liquidity:        float = 0.0
    holders:          int = 0
    swaps:            int = 0
    volume:           float = 0.0
    # Current 5-minute window (DexScreener volume/txns m5).  Persisted with
    # the feed event so a "dead on arrival" feed can be traced to the flow
    # that existed at admission time (2026-12-09).
    volume_5m:        float = 0.0
    swaps_5m:         int = 0
    price_change_1h:  float = 0.0
    price_change_5m:  float = 0.0
    price_change_1m:  float = 0.0
    top10_pct:        float = 0.0
    rug_ratio:        float = 0.0
    bundler_rate:     float = 0.0
    insider_rate:     float = 0.0
    rat_trader_rate:  float = 0.0
    entrapment_ratio: float = 0.0
    bot_degen_rate:   float = 0.0
    is_wash_trading:  bool = False
    is_honeypot:      bool = False
    # Supplementary risk vector (GMGN fields verified 2026-11-16; optional in
    # responses — neutral defaults when absent).  Feeds dashboard + persistence.
    sniper_count:      int = 0
    top70_sniper_hold_rate: float = 0.0
    dev_team_hold_rate: float = 0.0
    cto_flag:          bool = False
    twitter_create_token_count: int = 0
    twitter_del_post_token_count: int = 0
    twitter_rename_count: int = 0
    dup_count:         int = 0   # image/telegram/website duplicate flags (serial-scammer signal)
    buy_tax:           float = 0.0
    sell_tax:          float = 0.0
    is_open_source:    Optional[bool] = None
    history_highest_market_cap: float = 0.0
    renounced_mint:   bool = False
    renounced_freeze: bool = False
    smart_degen_count: int = 0
    renowned_count:    int = 0
    creator_token_status: str = ""
    launchpad_platform:   str = ""
    exchange:             str = ""
    creation_timestamp:   float = 0.0
    open_timestamp:       float = 0.0
    twitter:               str = ""
    telegram:              str = ""
    website:               str = ""
    creator:               str = ""   # dev wallet (holder forensics / blacklist)
    # PumpSwap pool addresses for this mint (all venues): used by the organic
    # screen to drop the pool/vault rows from top-holder distributions without
    # an extra chain read (RugCheck rows carry no `exchange` tag).
    pool_owners:           list = field(default_factory=list)
    reason:                str = "gmgn_organic"
    # Discovery provenance ("pulse_new_pool" / "pulse_trending" /
    # "migration_discovery" / "gmgn_organic" for legacy replays).
    discovery_source:      str = ""
    # Terminal state for the UI: "fed" / "rejected:screen" / "rejected:tape"
    # / "dropped_stale".  Empty = still queued.  Without this the candidate
    # panel showed rejected rugs exactly like fed tokens (2026-12-08).
    verdict:               str = ""
    # Dual-window (2026-12-01): the 5m liveness row's metrics, persisted with
    # the candidate so the selection can be audited against the OG tape
    # profile (spike_ratio = 5m_volume*12 / 1h_volume; steady tape ≈ 1).
    live_metrics:          dict = field(default_factory=dict)
    first_seen:            float = field(default_factory=time.time)
    # Preserved across re-parses so the feed TTL measures true candidate age,
    # not "time since the last trending row mentioned it".
    first_discovered:      float = field(default_factory=time.time)
    # ── Multi-market provenance (2026-12-22) ──────────────────────────────
    # Defaults keep every legacy/native candidate a Pump.fun/Solana row.
    # Plugin adapters (Base / Robinhood / BSC / …) stamp their own market id
    # and the selected pool so session creation + execution can dispatch.
    market:                str = "pumpfun"
    network:               str = "solana"
    pool_address:          str = ""
    quote_symbol:          str = "SOL"
    dex:                   str = ""
    venue_extra:           dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def age_minutes(self) -> float:
        return (time.time() - self.first_seen) / 60.0


# ── Settings ────────────────────────────────────────────────────────────────

@dataclass
class AutofeedConfig:
    enabled:                bool = False
    poll_seconds:           float = DEFAULT_POLL_SECONDS
    # Multi-market plugin feed (2026-12-22): markets whose adapters are enabled
    # in the SAME autofeed loop.  "pumpfun" is the native path; other ids are
    # discovered from the market registry (market branches self-register).
    enabled_markets:        list = field(default_factory=lambda: ["pumpfun"])
    plugin_max_pending:     int = 200
    plugin_max_enrich_per_tick: int = 64
    interval:               str = DEFAULT_INTERVAL              # 1m/5m/1h/6h/24h
    platforms:              str = DEFAULT_PLATFORMS             # comma-separated sol platform list
    min_mcap_usd:           float = DEFAULT_MIN_MCAP_USD
    max_mcap_usd:           float = DEFAULT_MAX_MCAP_USD
    min_liquidity_usd:      float = DEFAULT_MIN_LIQUIDITY_USD
    min_holders:            int = DEFAULT_MIN_HOLDERS
    max_holders:            int = DEFAULT_MAX_HOLDERS
    min_smart_degen_count:  int = DEFAULT_MIN_SMART_DEGEN_COUNT
    min_volume_usd:         float = DEFAULT_MIN_VOLUME_USD       # sustained 1h motion gate
    min_swaps:              int = DEFAULT_MIN_SWAPS              # sustained 1h swap gate
    # 5m liveness companion call (must ALSO pass).  2026-11-30.
    live_min_volume_usd:    float = DEFAULT_LIVE_MIN_VOLUME_USD
    live_min_swaps:         int = DEFAULT_LIVE_MIN_SWAPS
    # Current-flow floor for the PULSE gates (2026-12-09).  The 1h floors are
    # cumulative — a token that pumped 20-40 min ago and has since gone quiet
    # still passes 25k/300 and then records a dead tape (the user's "barely
    # any volume or motion" feeds).  The 5m window (DexScreener volume.m5 /
    # txns.m5) is the current-activity check.  0 = derive from the effective
    # 1h floors as a 5-minute pace (÷12), so it can never drift from the
    # frozen policy; >0 = explicit override.
    # 2026-12-13 (continuous-motion directive): the derived ÷12 pace is the
    # SAME hyperactivity mistake one window down — it rejects a tape trading
    # every ~30 s.  The defaults were made ABSOLUTE motion floors (any recent
    # prints at all): the burst-then-silence pattern the 5m gate exists to
    # kill is rejected by the tape probe's gap test, which sees actual
    # inter-trade times instead of a 5m aggregate.
    # 2026-12-20 (motion restored): the absolute 150/8 floor had drifted into
    # a dead-zone once the OG 25k/300 1h floors returned (12-17) — a token
    # with $25k/1h could print $1k/30 swaps in the last 5 min (DRKT $1,129/36,
    # Achi $931/26; flat price, engine stayed idle) and still pass.  The
    # 12-13 "tape every ~30 s" case cannot clear 25k/300/1h anyway, so the
    # 5m window now again enforces the same policy as a 5-minute pace (÷12:
    # ~$1.9k/22 swaps) and can never drift from the effective 1h floors.
    # >0 = explicit dashboard override.
    min_live_volume_5m_usd: float = 0.0
    min_live_swaps_5m:      int = 0
    spike_ratio_max:        float = DEFAULT_SPIKE_RATIO_MAX
    order_by:               str = DEFAULT_ORDER_BY               # server-side ranking key
    require_migration_exchange: bool = DEFAULT_REQUIRE_MIGRATION_EXCHANGE
    migration_exchanges:    str = DEFAULT_MIGRATION_EXCHANGES    # comma-separated exchange allow-list
    # GMGN manipulation-INDICATOR gates: None = disabled (2026-11-28 — the
    # organic screen's on-chain forensics is authoritative; these remain as
    # configurable overrides).
    max_top10_holder_rate:  Optional[float] = DEFAULT_MAX_TOP10_HOLDER_RATE
    max_rug_ratio:          Optional[float] = DEFAULT_MAX_RUG_RATIO
    max_bundler_rate:       Optional[float] = DEFAULT_MAX_BUNDLER_RATE
    max_insider_rate:       Optional[float] = DEFAULT_MAX_INSIDER_RATE
    max_rat_trader_rate:    Optional[float] = DEFAULT_MAX_RAT_TRADER_RATE
    max_entrapment_ratio:   Optional[float] = DEFAULT_MAX_ENTRAPMENT_RATIO
    max_bot_degen_rate:     Optional[float] = DEFAULT_MAX_BOT_DEGEN_RATE
    max_dev_team_hold_rate:      Optional[float] = None
    max_top70_sniper_hold_rate:  Optional[float] = None
    max_twitter_create_token_count: Optional[int] = None
    reject_cto_flag:             bool = False
    max_buy_sell_tax_pct:        Optional[float] = None
    require_renounced_mint:  bool = DEFAULT_REQUIRE_RENOUNCED_MINT
    require_renounced_freeze: bool = DEFAULT_REQUIRE_RENOUNCED_FREEZE
    reject_wash_trading:     bool = DEFAULT_REJECT_WASH_TRADING  # OG gate (2026-12-02)
    reject_honeypot:         bool = DEFAULT_REJECT_HONEYPOT
    require_has_social:      bool = DEFAULT_REQUIRE_HAS_SOCIAL
    max_created_age:         str = DEFAULT_MAX_CREATED_AGE
    # Lifecycle band (2026-11-27): 0 disables a bound.
    min_migrated_age_minutes: float = DEFAULT_MIN_MIGRATED_AGE_MINUTES
    max_migrated_age_minutes: float = DEFAULT_MAX_MIGRATED_AGE_MINUTES
    max_price_change_1h_pct:  Optional[float] = DEFAULT_MAX_PRICE_CHANGE_1H_PCT
    max_price_change_5m_pct:  Optional[float] = DEFAULT_MAX_PRICE_CHANGE_5M_PCT
    # Optional lower momentum bounds for plugin markets (None = disabled;
    # pumpfun native gates are untouched).  Useful on EVM venues to avoid
    # feeding post-apex dumpers.
    min_price_change_1h_pct:  Optional[float] = None
    min_price_change_5m_pct:  Optional[float] = None
    max_concurrent_feed:     int = DEFAULT_MAX_CONCURRENT_FEED
    max_feeds_per_tick:      int = DEFAULT_MAX_FEEDS_PER_TICK
    feed_candidate_ttl_seconds: float = DEFAULT_FEED_CANDIDATE_TTL_SECONDS
    cooldown_after_feed_minutes: float = DEFAULT_COOLDOWN_AFTER_FEED_MINUTES
    exclude_mints:           str = DEFAULT_EXCLUDE_MINTS
    # Market-condition auto-tune (see §"auto-tune" constants above)
    auto_tune_enabled:       bool = DEFAULT_AUTO_TUNE_ENABLED
    auto_tune_refresh_seconds: float = DEFAULT_AUTO_TUNE_REFRESH_SECONDS
    auto_tune_mcap_grad_discount: float = DEFAULT_AUTO_TUNE_MCAP_GRAD_DISCOUNT
    # Organic holder forensics (organic_screen.py).  HARD RULES ENFORCE
    # (2026-12-02 user directive: no obviously bundled tokens may trade —
    # the shadow window fed identical_holdings_x8 / launch_bundle_x8 /
    # fresh_wallets_x10@25% / top1 40-45% names).  The Setuh tiers stay
    # disabled (they required smart_degen_count>=100 and starved the feed).
    organic_screen_enabled:      bool = True
    organic_screen_enforce_hard: bool = True
    organic_screen_enforce_score: bool = False
    organic_screen_score_threshold: float = 70.0
    organic_screen_require_data: bool = False
    # Self-computed rug blacklist (feed_store.rug_blacklist, written by the
    # live tripwire) + do not re-feed a mint we already recorded recently.
    dedupe_recent_hours: float = 6.0
    # Relative mcap rug floor: terminate a session once its market cap falls
    # below ref(first observed mcap) x frac (plus the absolute $3k floor).
    # The absolute floor alone never catches e.g. $50k -> $8k rugs.
    mcap_floor_frac: float = 0.15
    # ── Setuh's tradability tiers (Day 2 filter pages) ──────────────────────
    # soon = migrated <=30 min ago: pro traders >=20, mcap >= $8.5k
    # migrated (older):    pro traders >=100, mcap >= $30k
    # ("pro traders" maps to GMGN smart_degen_count; new-pairs tier skipped —
    # we only feed graduated tokens)
    # 2026-12-02 (volume restore): DISABLED by default.  The migrated tier
    # requires smart_degen_count>=100, which rejected every selected candidate
    # (`migrated_smart` gate starvation, 0 feeds despite 8 candidates/tick).
    # The OG gate set had no such requirement.  Set True to re-enable.
    setuh_tiers_enabled: bool = False
    setuh_soon_max_age_minutes: float = 30.0
    setuh_soon_min_mcap_usd: float = 8_500.0
    setuh_soon_min_smart_degen_count: int = 20
    setuh_migrated_min_mcap_usd: float = 30_000.0
    setuh_migrated_min_smart_degen_count: int = 100
    organic_screen_max_fetches_per_tick: int = 3
    # Axiom-style screen knobs (2026-12-08 user config; hot-swappable).
    organic_screen_max_dev_hold_pct: float = float(market_regime.SCREEN_ANCHORS["max_dev_hold_pct"])
    organic_screen_exclude_creator: bool = True
    organic_screen_max_insider_supply_pct: float = float(market_regime.SCREEN_ANCHORS["max_insider_supply_pct"])
    organic_screen_max_bundle_holder_share: float = float(market_regime.SCREEN_ANCHORS["max_bundle_holder_share"])
    # Uniform-bag fingerprint (2026-12-20, NCAA): many near-equal small bags
    # in the top window join the coordination set (union / bundle-holder
    # share).  0 disables; rel_tol is the "equal bag" spread.
    organic_screen_uniform_bag_min_holders: int = 6
    organic_screen_uniform_bag_rel_tol: float = 0.40
    # Durable reject memory (2026-12-10, TOWN): a screen reject blocks
    # re-feeding the mint for this many hours even if the holder snapshot
    # later cleans up (launch cohort sells out of the top-20).  0 disables.
    # Memory-hit retries do not extend the window.
    organic_screen_reject_memory_hours: float = 24.0
    # On-chain trade-flow quality probe (market_quality.py).  Runs BEFORE the
    # holder screen so dust farms / single-actor tapes never spend a holder
    # call or a session slot.  Unavailable probes stay queued for a later tick
    # instead of being fed unverified.
    tape_quality_enabled: bool = True
    tape_quality_max_probes_per_tick: int = 6
    plugin_discover_timeout_seconds: float = 90.0
    tape_quality_retry_seconds: float = 90.0
    tape_quality_pass_cache_seconds: float = 300.0
    # ── Pulse discovery (2026-12-08) ────────────────────────────────────────
    # Source A: GeckoTerminal new_pools — every new PumpSwap pool, polled
    # every `pulse_poll_seconds`.  Source B: PumpPortal subscribeMigration —
    # instant pump.fun graduations (the `migration_*` knobs below still
    # control that stream; it now feeds the same pulse watch buffer).
    # Source C: GeckoTerminal trending_pools backfill every
    # `pulse_backfill_poll_seconds` (recovers movers created while offline).
    pulse_discovery_enabled: bool = True
    pulse_poll_seconds: float = 30.0
    # Per-mint DexScreener refresh cadence for watched pools.
    pulse_refresh_seconds: float = 60.0
    # How long a pool stays in the watch buffer while it accumulates the
    # volume/swaps needed to qualify (fresh pools start at 0 on the pool).
    pulse_watch_hours: float = 2.0
    pulse_max_watch: int = 300
    # Persist the watch buffer to data/pulse_watch.json (throttled writes)
    # and restore it on start.  Without this every backend restart wiped
    # all queued candidates; recovery depended on the rotating backfill
    # boards re-surfacing them — a 40-min-old mover not on any current
    # trending page was lost permanently (67f88ZPK/HhRJEB3F, 2026-12-13).
    pulse_watch_persist: bool = True
    pulse_watch_persist_seconds: float = 30.0
    # 2 pages: page 1 covers ~75 s of chain time; a launch burst pushes a
    # PumpSwap creation off page 1 between 30 s polls (2026-12-13 audit).
    # An atomic single-page fetch per poll keeps the total Gecko budget at
    # 2 calls/30 s (1 new_pools page + 1 backfill), inside the burst quota.
    pulse_new_pool_pages: int = 2
    # Hot-board backfill (created-at <= this age, and still passing CURRENT
    # 1h gates) — recovers fresh movers created while the backend was down.
    # 2026-12-17: backfill age cap 168 h -> 2 h to match the freshness gate;
    # the old 6h/24h/top-volume boards surfaced mature tokens the engine
    # does not trade.  2026-12-19 coverage: kept at 2 h alongside the 2 h
    # candidate cap so active 1-2 h movers stay discoverable.
    # 2026-12-20 restore: 168 h data-sanity cap again — the old-board cohort
    # is the high-quality gecko feed the og / first-100-unseen baseline had.
    pulse_backfill_enabled: bool = True
    pulse_backfill_poll_seconds: float = 30.0
    pulse_backfill_max_age_hours: float = 168.0
    # Hard freshness cap on the candidate's pool age (pairCreatedAt).  Also
    # guards against a malformed "1970" pairCreatedAt.  2026-12-17: set to
    # 2 h — the single strongest pre-feed predictor of whether the V2 engine
    # will trade the recorded tape.  2026-12-19 coverage: kept at 2 h; the
    # active-flow + continuity gates exclude stale/dead tapes inside it.
    # 2026-12-20 restore: 168 h data-sanity cap only (see lifecycle comment).
    pulse_max_token_age_hours: float = 168.0
    # Axiom "Active Viewers ≥ 40" translation: unique traders in the pool's
    # 1 h Gecko snapshot.  0/unknown skips the gate (PumpPortal-only rows).
    # 2026-12-21 restore: 40 (the first-100-unseen / OG-era setting).  The
    # 12-13 relaxation to 12 let thin single-actor-ish tapes through.
    pulse_min_unique_traders_1h: int = 40
    # Direct PumpSwap pools (no pump.fun curve pair, mint not ending "pump")
    # are a scam-heavy class at launch (UBF/BXBL, 2026-12-08).  They must
    # prove a longer organic track record; pump.fun migrations may feed early.
    # Poppy (direct, 1 d old) passes; UBF/BXBL (direct, <2 h) do not.
    pulse_direct_pool_min_age_hours: float = 6.0
    # A spawn that failed asynchronously (most often `mint_history_required`
    # on a very fresh token) is RELEASED, not burned: retry after this delay
    # once the token has accrued more pre-session tape.
    feed_retry_seconds: float = 180.0
    # Plugin/multi-market gate/tape rejections are revisited after this
    # short backoff instead of being locked out for dedupe_recent_hours
    # (a launch rejected as thin on new-pools can become a real mover on
    # the trending board within minutes).
    plugin_reject_retry_seconds: float = 900.0
    # Graduation firehose (PumpPortal subscribeMigration, instant events).
    migration_discovery_enabled: bool = True
    migration_poll_seconds: float = 20.0
    migration_watch_seconds: float = 1800.0
    migration_min_age_seconds: float = 45.0
    migration_max_watch: int = 200
    # Completed-trenches source: RETIRED with GMGN (2026-12-08).  Kept so an
    # older dashboard payload still validates; never polled.
    completed_trenches_enabled: bool = False
    completed_trenches_poll_seconds: float = 60.0
    completed_trenches_max_age_hours: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


# ── AutoFeed Engine ─────────────────────────────────────────────────────────

class AutoFeed:
    """
    Polling-only discovery loop.

    Lifecycle:
        start(forward_fn, active_count_fn) -> spawns the polling task
        stop()                              -> cancels the polling task
        set_config(partial_dict)            -> hot-updates settings
    """

    def __init__(
        self,
        config: Optional[AutofeedConfig] = None,
        forward_fn: Optional[Callable[[Candidate], Awaitable[None]]] = None,
        active_count_fn: Optional[Callable[[], int]] = None,
    ):
        self.config = config or AutofeedConfig()
        self._forward_fn = forward_fn
        self._active_count_fn = active_count_fn
        self._task: Optional[asyncio.Task] = None
        self._stop_evt = asyncio.Event()

        # Organic holder-forensics screen (Setuh/Padre-style bundle checks).
        # GMGN-free (2026-12-08): raw holder rows come from RugCheck, verdicts
        # are recomputed from chain primitives.  NO CLI runner is wired.
        self._screen = OrganicScreen(cfg=self._screen_config())
        self._screen_scores: dict[str, float] = {}

        # State
        self._seen: dict[str, Candidate] = {}
        # Candidates that passed the cheap gates but have not reached the
        # holder-screen budget yet.  Kept across ticks so a rotating trending
        # list cannot lose them (2026-11-27 throughput fix).
        self._pending_screen: dict[str, Candidate] = {}
        # Hard 6h re-feed guard (2026-12-02): a mint fed once must not be
        # fed again within `dedupe_recent_hours`, even if its recording row is
        # still being created (the DB-based guard races session spawn).
        self._fed_mints: dict[str, float] = {}
        # SOL-quote cache (2026-12-06): {mint: (is_sol_quoted, checked_at,
        # quote_symbol)}.  A PumpSwap pool's quote asset never changes, so a
        # rejected mint is remembered for the session; accepted entries are
        # re-checked after 6 h (pool re-creation is theoretically possible).
        self._quote_cache: dict[str, tuple[bool, float, str]] = {}
        self.total_dropped_non_sol = 0
        self._last_fed_at: float = 0.0
        self.last_error: str = ""
        self.last_poll_at: float = 0.0
        self.total_seen: int = 0
        self.total_fed: int = 0
        # Feed accounting (2026-11-27): a forward that could not start a
        # session must never be counted as fed.
        self.total_rejected_screen: int = 0
        # Fail-closed screen accounting (2026-12-08): unscreened candidates
        # stay queued, never fed.  Counted so the UI shows indexer outages.
        self.total_screen_unavailable: int = 0
        self._screen_unavailable_tally: dict[str, int] = {}
        self.total_rejected_tape: int = 0
        self._tape_reject_tally: dict[str, int] = {}
        self._tape_unavailable_tally: dict[str, int] = {}
        # Probe rotation (2026-12-06): an unavailable RPC answer must not pin
        # the top of the queue and consume the per-tick probe budget forever.
        # Unavailable mints cool down; passed mints are cached so the next tick
        # can spend its probe slots on PENDING candidates instead.
        self._tape_retry_after: dict[str, float] = {}
        self._tape_ok_until: dict[str, float] = {}
        # ── Pulse discovery state (2026-12-08) ────────────────────────────
        # `_pulse_watch` is the bounded buffer of PumpSwap pools seen on any
        # discovery surface.  The poll loop only ADDS mints; per-mint stats
        # refresh + the organic screen happen in the tick path, so a slow
        # DexScreener/RugCheck call never blocks the discovery poll.
        self._pulse_task: Optional[asyncio.Task] = None
        self._pulse_client = GeckoPulseClient()
        self._pulse_watch: dict[str, dict] = {}
        # Watch persistence (2026-12-13): throttled atomic writes to
        # data/pulse_watch.json + restore on start, so a restart no longer
        # loses every queued candidate (see pulse_watch_persist config).
        self._pulse_watch_path = (
            os.environ.get("PUMPCHART_PULSE_WATCH")
            or str(Path(__file__).parent / "data" / "pulse_watch.json"))
        self._pulse_watch_last_persist = 0.0
        self._pulse_watch_dirty = False
        self._pulse_restored = 0
        self._pulse_lock = asyncio.Lock()
        self._pulse_last_poll_at: float = 0.0
        self._pulse_last_backfill_at: float = 0.0
        self._pulse_backfill_idx: int = 0
        self._pulse_geo_backoff_until: float = 0.0
        self._pulse_last_error: str = ""
        self.total_pulse_pools: int = 0
        self.total_pulse_backfill: int = 0
        self.total_pulse_emitted: int = 0
        self._pulse_source_tally: dict[str, int] = {}
        self._pulse_gate_tally: dict[str, int] = {}
        # Async spawn failures (mintcal refusal, capacity) are released with
        # a retry backoff instead of being burned for `dedupe_recent_hours`.
        self._feed_retry_after: dict[str, float] = {}
        # Migration firehose state (PumpPortal subscribeMigration).  Events
        # now feed `_pulse_watch` directly; the old GMGN requalifier is gone.
        self._migration_task: Optional[asyncio.Task] = None
        self.total_migration_events: int = 0
        self.last_migration_event_at: float = 0.0
        self._last_trenches_at: float = 0.0
        self.total_trenches_seen: int = 0
        self.total_trenches_queued: int = 0
        self.last_trenches_error: str = ""
        self.total_fed_not_started: int = 0
        self.total_dropped_stale: int = 0
        self.total_dropped_blacklist: int = 0
        self.total_dropped_recorded: int = 0
        self._fed_not_started_tally: dict[str, int] = {}
        self._screen_reject_tally: dict[str, int] = {}
        # Auto-tune / market-regime state.  The neutral anchors are the
        # reference-cohort profile (first100 unseen + OG db + last 3 days);
        # live conditions scale them continuously.
        self._market_conditions: Optional[dict] = None
        self._last_tuned_gates: Optional[dict] = None
        self._last_tune_at: float = 0.0
        self._last_tune_refresh_at: float = 0.0
        self._last_regime: dict = {}
        self._tune_history: list[dict] = []
        # Launch-rate samples (tokens created per second) from discovery.
        self._launch_samples: list[dict] = []
        self._launch_rate_baseline: float = market_regime.REFERENCE_TOKENS_PER_SECOND
        self._launch_rate_baseline_at: float = time.time()
        # Shape/health telemetry (fail-closed repair 2026-11-16): per-tick
        # shape report + cumulative totals so GMGN response drift is loud.
        self._shape_report: dict = {}
        self._shape_totals: dict = {"raw_rows": 0, "rows_missing_required": 0}
        self._reject_tally_total: dict = {}
        # ── Multi-market plugin feed state ────────────────────────────────
        # Adapters self-register under backend/markets/<id>/adapter.py; the
        # plugin loop only runs for ids present in config.enabled_markets
        # (besides the native "pumpfun" path, which is untouched).
        self._plugin_pending: dict[str, tuple] = {}
        self._plugin_seen: dict[str, float] = {}
        self._plugin_retry_after: dict[str, float] = {}
        # Pool snapshot of the most recent forward per key; consumed by
        # note_spawn_refused to re-inject refused candidates after backoff
        # even when they have dropped off the discovery board (fresh EVM
        # pools refused for min-history calibration need ~20 min of bars).
        self._plugin_last_pool: dict[str, object] = {}
        self._plugin_retry_pools: dict[str, tuple] = {}
        self._plugin_evaluated: dict[str, dict] = {}
        self._plugin_last_tick: float = 0.0
        self._plugin_last_error: str = ""
        self._plugin_tally: dict[str, int] = {}
        # Per-market adaptive regime state (EVM plugin worlds).  Each market
        # keeps its own conditions/regime snapshot; gates/probe/screen are
        # evaluated per pool.market, never from one market's environment.
        self._plugin_conditions: dict[str, dict] = {}
        self._plugin_conditions_at: dict[str, float] = {}
        self._plugin_regimes: dict[str, dict] = {}

    # -- lifecycle ────────────────────────────────────────────────────────────
    def start(self, forward_fn=None, active_count_fn=None):
        if forward_fn is not None:
            self._forward_fn = forward_fn
        if active_count_fn is not None:
            self._active_count_fn = active_count_fn

        if self._task and not self._task.done():
            logger.warning("[AutoFeed] Already running — ignoring duplicate start()")
            return False

        # Restore the persisted watch buffer before the loops start so a
        # restart resumes queued candidates instead of re-discovering them
        # from scratch (2026-12-13).  Restored entries refresh live before
        # any emission (see _pulse_watch_restore).
        _restored = self._pulse_watch_restore()
        if _restored:
            logger.info(
                f"[AutoFeed] Restored {_restored} watch entries from "
                f"{self._pulse_watch_path}")

        self._stop_evt.clear()
        self._task = asyncio.ensure_future(self._loop())
        if self.config.pulse_discovery_enabled:
            self._pulse_task = asyncio.ensure_future(self._pulse_loop())
        else:
            self._pulse_task = None
        if self.config.migration_discovery_enabled:
            self._migration_task = asyncio.ensure_future(self._migration_loop())
        else:
            self._migration_task = None
        logger.info(
            f"[AutoFeed] Started  source=pulse(geckoterminal+{('pumpportal' if self.config.migration_discovery_enabled else 'polls only')}) "
            f"poll={self.config.poll_seconds}s pulse={self.config.pulse_poll_seconds}s "
            f"mcap≥${self.config.min_mcap_usd:.0f} liq≥${self.config.min_liquidity_usd:.0f} "
            f"holders≥{self.config.min_holders} "
            f"screen={'chain' if self.config.organic_screen_enabled else 'off'}"
        )
        # Stale-dashboard guard (2026-12-08): the browser form is the source
        # of truth for gates, and an old tab can push the GMGN-era 75k/750
        # floors into the new pulse, which then looks "starved".  Warn loudly
        # instead of silently feeding one A-tier name per hour.
        if (self.config.min_mcap_usd > 50_000.0
                or self.config.min_holders > 700
                or self.config.min_liquidity_usd > 15_000.0):
            logger.warning(
                "[AutoFeed] STALE GATES from dashboard: mcap>=%.0f liq>=%.0f "
                "holders>=%d (backend pulse defaults are 20000/5000/400). "
                "Hard-refresh the dashboard (app.js?v=150) and re-save the "
                "autofeed panel, or the feed will look starved.",
                self.config.min_mcap_usd, self.config.min_liquidity_usd,
                self.config.min_holders)
        # 2026-12-17: the opposite drift is just as costly — a cached tab
        # from the 12-13 continuous-motion build pushes the relaxed $2.5k/60
        # existence floors, which let mature low-flow tokens dominate the
        # feed (and the V2 engine traded almost none of them).  Warn but do
        # not override explicit config (the operator may be A/B testing).
        if (self.config.min_volume_usd < 20_000.0
                or self.config.min_swaps < 250):
            logger.warning(
                "[AutoFeed] LOOSE/STALE FLOW GATES: vol>=%.0f swaps>=%d "
                "(backend tradeability defaults are 25000/300). A cached "
                "dashboard form from the 12-13 continuous-motion build may "
                "have pushed these — hard-refresh and re-save, or the feed "
                "will select low-flow tokens the engine rarely trades.",
                self.config.min_volume_usd, self.config.min_swaps)
        # 2026-12-20: same stale-tab failure one window down — the 12-13 form
        # pushes absolute 150/8 5m floors, admitting near-dead tapes.  Explicit
        # values below the ÷12 pace of the effective 1h floors are suspect.
        _eff = self.effective_gates()
        _v5 = float(self.config.min_live_volume_5m_usd or 0.0)
        _s5 = int(self.config.min_live_swaps_5m or 0)
        if ((_v5 > 0 and _v5 < float(_eff["min_volume_usd"]) / 12.0)
                or (_s5 > 0 and _s5 < int(_eff["min_swaps"]) // 12)):
            logger.warning(
                "[AutoFeed] STALE 5m FLOW FLOORS: vol5m>=%.0f swaps5m>=%d "
                "(effective 1h pace is %.0f/%d). A cached dashboard form "
                "from the 12-13 build pushes 150/8 — hard-refresh and "
                "re-save, or the feed will admit near-dead tapes.",
                _v5, _s5, float(_eff["min_volume_usd"]) / 12.0,
                int(_eff["min_swaps"]) // 12)
        # Config audit (2026-12-08): the dashboard can hot-push gates, so the
        # effective config at start must be recoverable from the feed DB —
        # "no tokens fed" is usually a stale 75k/750 form, not a code bug.
        try:
            feed_store.record_event(
                "__config__", "autofeed", "config", reason="start",
                vector={"effective_gates": self.effective_gates(),
                        "user_gates": {
                            "min_mcap_usd": self.config.min_mcap_usd,
                            "min_liquidity_usd": self.config.min_liquidity_usd,
                            "min_holders": self.config.min_holders,
                            "max_holders": self.config.max_holders,
                            "min_volume_usd": self.config.min_volume_usd,
                            "min_swaps": self.config.min_swaps,
                            "min_live_volume_5m_usd": self.config.min_live_volume_5m_usd,
                            "min_live_swaps_5m": self.config.min_live_swaps_5m,
                            "max_price_change_1h_pct": self.config.max_price_change_1h_pct,
                            "max_price_change_5m_pct": self.config.max_price_change_5m_pct,
                            "max_migrated_age_minutes": self.config.max_migrated_age_minutes,
                        },
                        "pulse": {
                            "poll_seconds": self.config.pulse_poll_seconds,
                            "backfill_hours": self.config.pulse_backfill_max_age_hours,
                            "max_token_age_hours": self.config.pulse_max_token_age_hours,
                        },
                        "screen": self._screen_config().to_dict()})
        except Exception as e:
            logger.debug(f"[AutoFeed] config audit failed: {e}")
        return True

    async def stop(self):
        self._stop_evt.set()
        if self._task and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except asyncio.TimeoutError:
                self._task.cancel()
            except Exception:
                pass
        self._task = None
        for task in (self._pulse_task, self._migration_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._pulse_task = None
        self._migration_task = None
        try:
            await self._pulse_client.close()
        except Exception:
            pass
        # Final forced persist so a clean stop loses nothing (a hard kill
        # still keeps the last throttled snapshot, ≤30 s stale).
        self._pulse_watch_persist(force=True)
        logger.info("[AutoFeed] Stopped")

    def is_running(self) -> bool:
        return bool(self._task and not self._task.done() and self.config.enabled)

    # -- hot config update ────────────────────────────────────────────────────
    def set_config(self, partial: dict):
        changed = []
        for k, v in partial.items():
            if hasattr(self.config, k) and v is not None:
                old = getattr(self.config, k)
                if old != v:
                    setattr(self.config, k, v)
                    changed.append(k)
        if changed:
            self._sync_screen_config()
        return changed

    # -- organic screen plumbing ──────────────────────────────────────────────
    def _base_screen_config(self) -> ScreenConfig:
        """Neutral screen config: reference anchors + user-exposed knobs."""
        cf = self.config
        base = (market_regime.reference_screen_config()
                if cf.auto_tune_enabled else ScreenConfig())
        return replace(
            base,
            enabled=cf.organic_screen_enabled,
            enforce_hard=cf.organic_screen_enforce_hard,
            enforce_score=cf.organic_screen_enforce_score,
            score_threshold=cf.organic_screen_score_threshold,
            require_holder_data=cf.organic_screen_require_data,
            max_fetches_per_tick=cf.organic_screen_max_fetches_per_tick,
            max_dev_hold_pct=cf.organic_screen_max_dev_hold_pct,
            exclude_creator_holdings=cf.organic_screen_exclude_creator,
            max_insider_supply_pct=cf.organic_screen_max_insider_supply_pct,
            max_bundle_holder_share=cf.organic_screen_max_bundle_holder_share,
            uniform_bag_min_holders=cf.organic_screen_uniform_bag_min_holders,
            uniform_bag_rel_tol=cf.organic_screen_uniform_bag_rel_tol,
            reject_memory_hours=cf.organic_screen_reject_memory_hours,
        )

    def _conditions_fresh(self) -> bool:
        mc = getattr(self, "_market_conditions", None)
        if not mc:
            return False
        try:
            age = time.time() - float(mc.get("fetched_at", 0.0))
        except (TypeError, ValueError):
            return False
        return age <= AUTO_TUNE_MAX_CONDITION_AGE

    def _screen_config(self) -> ScreenConfig:
        """Current effective organic-screen config (regime-scaled when live)."""
        base = self._base_screen_config()
        mc = getattr(self, "_market_conditions", None)
        if (self.config.auto_tune_enabled and mc
                and self._conditions_fresh()):
            return market_regime.compute_screen_config(mc, base)
        return base

    def effective_screen_config(self) -> ScreenConfig:
        return self._screen_config()

    def effective_quality_config(self):
        """Current effective tape-probe config (regime-scaled when live)."""
        from market_quality import QualityConfig
        base = QualityConfig()
        mc = getattr(self, "_market_conditions", None)
        if (self.config.auto_tune_enabled and mc
                and self._conditions_fresh()):
            return market_regime.compute_quality_config(mc, base)
        return base

    def _sync_screen_config(self) -> None:
        """Copy the hot-swappable screen knobs onto the live screen object."""
        self._screen.cfg = self._screen_config()

    def _recently_recorded_mints(self) -> set[str]:
        """Mints recorded in the last `dedupe_recent_hours` (read-only).

        Restarting the backend clears the in-memory `_seen` dedupe — without
        this the feed re-feeds the same token (and, worse, re-feeds a tape we
        already ruggled)."""
        hours = float(getattr(self.config, "dedupe_recent_hours", 0) or 0)
        if hours <= 0:
            return set()
        cutoff = time.time() - hours * 3600.0
        try:
            import data_store
            db = data_store.recordings_db_path(
                data_store.normalize_recordings_db("unseen"))
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                return {r[0] for r in conn.execute(
                    "SELECT DISTINCT mint FROM recordings WHERE started_at > ?",
                    (cutoff,))}
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"[AutoFeed] recently-recorded lookup failed: {e}")
            return set()

    def _drop_blacklisted(self, cands: list[Candidate],
                          pending: dict[str, Candidate]) -> list[Candidate]:
        """Remove ruggled mints/creators + recently-recorded mints.

        The blacklist is SELF-computed (our own tripwire verdicts), never a
        third-party score."""
        bl = feed_store.blacklist_all()
        recent = self._recently_recorded_mints()
        if not bl["mint"] and not bl["creator"] and not recent:
            return cands
        survivors: list[Candidate] = []
        for c in cands:
            if c.mint in bl["mint"]:
                self.total_dropped_blacklist += 1
                feed_store.record_event(
                    c.mint, "autofeed", "rejected", reason="rug_blacklist_mint",
                    symbol=c.symbol, market_cap=c.market_cap)
                pending.pop(c.mint, None)
                continue
            if c.creator and c.creator in bl["creator"]:
                self.total_dropped_blacklist += 1
                feed_store.record_event(
                    c.mint, "autofeed", "rejected", reason="rug_blacklist_creator",
                    symbol=c.symbol, market_cap=c.market_cap)
                pending.pop(c.mint, None)
                continue
            if c.mint in recent:
                self.total_dropped_recorded += 1
                pending.pop(c.mint, None)
                continue
            survivors.append(c)
        return survivors

    # ── Venue: SOL-quoted PumpSwap pools only ─────────────────────────────
    async def _filter_tradable_pools(self, cands: list[Candidate]) -> list[Candidate]:
        """Venue gate after the 2026-12-06 non-WSOL pricing restoration.

        WSOL, xStock/WBTC and PUMP-quoted PumpSwap pools are all priceable now
        (the RPC client and chain parser convert the quote leg onto the SOL
        basis).  The direct tape probe selects the actual pool and proves flow;
        a token with no valid priced PumpSwap pool stays in the pending queue
        as `unavailable` and is never fed.  No extra DexScreener call here.
        """
        return cands

    async def screen_candidate(self, cand: Candidate,
                               creator: str = "",
                               pool_owners: Optional[set[str]] = None) -> "object":
        """Screen one candidate through the organic holder forensics.

        The candidate's migration age scales Setuh's launch-time thresholds:
        on a week-old token the top holders are legitimately recent wallets
        and accumulated whales.  `pool_owners` (the mint's pool addresses from
        DexScreener) keeps the LP/vault rows out of the holder distribution.
        """
        age_min = None
        if getattr(cand, "open_timestamp", 0):
            age_min = max(0.0, (time.time() - float(cand.open_timestamp)) / 60.0)
        # Always apply the current regime-scaled screen thresholds (conditions
        # may have refreshed or gone stale since the last sync).
        self._screen.cfg = self._screen_config()
        return await self._screen.screen(
            cand.mint, creator=creator, token_age_minutes=age_min,
            pool_owners=(pool_owners or set(getattr(cand, "pool_owners", []) or [])))

    # ── Market-condition auto-tune / adaptive market regime ────────────────
    #
    # Thresholds are NOT frozen to any single day: every numeric gate is an
    # anchor from `market_regime.DISCOVERY_ANCHORS` / `SCREEN_ANCHORS`
    # (derived from the first 100 unseen tokens, the OG corpus and the last 3
    # days of fed tokens) scaled continuously by live market conditions:
    #   * Solana DEX volume, pump.fun volume, PumpSwap volume (DeFiLlama)
    #   * tokens created per second (GeckoTerminal new_pools / PumpPortal)
    #   * SOL price + 24h momentum (CoinGecko)
    # Hot / launch-burst regimes tighten counts, chase caps, holder-screen
    # dominance caps and tape-probe continuity; cold regimes ease them back
    # within absolute guards.  USD floors translate with SOL price so the
    # required SOL flow / mcap class stays comparable across SOL regimes.

    def note_launch_rate(self, stats: Optional[dict]) -> None:
        """Record a tokens-created-per-second sample from discovery."""
        if not isinstance(stats, dict):
            return
        tps = stats.get("pumpfun_tokens_per_second")
        if tps is None:
            tps = stats.get("tokens_per_second")
        try:
            tps = float(tps)
        except (TypeError, ValueError):
            return
        if tps <= 0:
            return
        now = time.time()
        self._launch_samples.append({
            "ts": now,
            "tokens_per_second": tps,
            "pumpfun_tokens_per_second": stats.get("pumpfun_tokens_per_second"),
            "total_pools": stats.get("total_pools"),
            "pumpfun_pools": stats.get("pumpfun_pools"),
            "span_seconds": stats.get("span_seconds"),
        })
        # Keep ~4 h of 30 s samples; cap memory hard.
        self._launch_samples = [x for x in self._launch_samples
                                if now - float(x.get("ts") or 0) <= 4 * 3600.0][-480:]
        # Slow baseline update (daily-scale): starts at the reference rate and
        # adapts over many samples so intraday bursts read as ratios > 1.
        old = float(self._launch_rate_baseline or market_regime.REFERENCE_TOKENS_PER_SECOND)
        self._launch_rate_baseline = max(0.05, min(5.0, old * 0.995 + tps * 0.005))

    def _current_launch_rate(self) -> Optional[float]:
        now = time.time()
        fresh = [x for x in self._launch_samples
                 if now - float(x.get("ts") or 0) <= 900.0]
        if not fresh:
            return None
        vals = sorted(float(x["tokens_per_second"]) for x in fresh)
        if not vals:
            return None
        mid = len(vals) // 2
        return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0

    async def _fetch_market_conditions(self) -> Optional[dict]:
        """Pull SOL price/momentum + Solana/pump.fun/PumpSwap volumes.

        Returns a dict with SOL price + 24h/7d/30d change, daily volume and
        prior-7-day baseline ratios for total Solana DEX, pump.fun and
        PumpSwap, plus the live token-creation rate; or None when nothing
        usable came back.  Never raises — a failed refresh keeps the last
        good snapshot.
        """
        import aiohttp

        now = time.time()
        out: dict = {"fetched_at": now}

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as s:
                # -- SOL spot + 24h/7d/30d momentum (31 days of hourly points)
                try:
                    async with s.get(
                        COINGEKO_SOL_CHART_URL,
                        params={"vs_currency": "usd", "days": "31"},
                    ) as r:
                        if r.status == 200:
                            prices = (await r.json(content_type=None)).get("prices") or []
                            if prices:
                                sol_now = float(prices[-1][1])
                                if sol_now > 0:
                                    out["sol_usd"] = sol_now

                                    def _price_before(secs: float) -> Optional[float]:
                                        pts = [x for x in prices
                                               if x[0] / 1000 <= now - secs]
                                        return float(pts[-1][1]) if pts else None

                                    for label, secs in (("24h", 86_400),
                                                        ("7d", 7 * 86_400),
                                                        ("30d", 30 * 86_400)):
                                        p0 = _price_before(secs)
                                        if p0 and p0 > 0:
                                            out[f"sol_chg_{label}_pct"] = (
                                                sol_now / p0 - 1.0) * 100.0
                except Exception as e:
                    logger.debug(f"[AutoFeed] SOL conditions fetch failed: {e}")

                # -- Solana / pump.fun / PumpSwap daily volume breakdown
                try:
                    async with s.get(LLAMA_DEXS_SOLANA_URL) as r:
                        if r.status == 200:
                            data = await r.json(content_type=None)
                            bd = data.get("totalDataChartBreakdown") or []
                            series = {"total": [], "pumpfun": [], "pumpswap": []}
                            pf_names = {"pump.fun", "pumpfun", "pump-fun"}
                            for pt in bd:
                                try:
                                    ts = int(pt[0])
                                    row = pt[1] or {}
                                except (TypeError, ValueError, IndexError):
                                    continue
                                if not isinstance(row, dict):
                                    continue
                                total = 0.0
                                pumpfun = 0.0
                                pumpswap = 0.0
                                for k, v in row.items():
                                    try:
                                        fv = float(v or 0.0)
                                    except (TypeError, ValueError):
                                        continue
                                    if fv <= 0:
                                        continue
                                    total += fv
                                    lk = str(k).strip().lower()
                                    if lk in pf_names:
                                        pumpfun += fv
                                    elif str(k).strip() == "PumpSwap":
                                        pumpswap += fv
                                series["total"].append((ts, total))
                                series["pumpfun"].append((ts, pumpfun))
                                series["pumpswap"].append((ts, pumpswap))
                            p_total = self._parse_llama_series(series["total"], now)
                            p_pf = self._parse_llama_series(series["pumpfun"], now)
                            p_ps = self._parse_llama_series(series["pumpswap"], now)
                            if p_total:
                                out["solana_dex_vol_24h_usd"] = p_total["vol_usd"]
                                out["solana_dex_vol_baseline_usd"] = p_total["baseline_usd"]
                                out["solana_vol_ratio"] = p_total["ratio"]
                            if p_pf:
                                out["pumpfun_vol_24h_usd"] = p_pf["vol_usd"]
                                out["pumpfun_vol_baseline_usd"] = p_pf["baseline_usd"]
                                out["pumpfun_vol_ratio"] = p_pf["ratio"]
                                out["pumpfun_vol_usd"] = p_pf["vol_usd"]
                            if p_ps:
                                out["pumpswap_vol_24h_usd"] = p_ps["vol_usd"]
                                out["pumpswap_vol_baseline_usd"] = p_ps["baseline_usd"]
                                out["pumpswap_vol_ratio"] = p_ps["ratio"]
                                out["venue_ratio"] = p_ps["ratio"]
                                out["venue_vol_usd"] = p_ps["vol_usd"]
                            try:
                                out["solana_dex_vol_7d_usd"] = float(
                                    data.get("total7d") or 0.0) or None
                            except (TypeError, ValueError):
                                pass
                except Exception as e:
                    logger.debug(f"[AutoFeed] venue volume fetch failed: {e}")
        except Exception as e:
            logger.debug(f"[AutoFeed] market-conditions fetch error: {e}")

        # -- Live token-creation rate (Gecko new_pools / PumpPortal births)
        lr = self._current_launch_rate()
        if lr is not None:
            out["tokens_per_second"] = lr
            out["tokens_created_per_second"] = lr
            out["tokens_per_second_baseline"] = float(self._launch_rate_baseline)

        # Keep a recent prior value for a key an upstream call failed to
        # refresh — a partial outage must not collapse a gate to neutral.
        prev = self._market_conditions or {}
        try:
            prev_age = now - float(prev.get("fetched_at", 0.0))
        except (TypeError, ValueError):
            prev_age = 1e12
        if prev_age <= AUTO_TUNE_MAX_CONDITION_AGE:
            for k, v in prev.items():
                if k in ("fetched_at",) or k.startswith("_") or k in (
                        "heat", "activity_scale", "bundle_pressure", "regime",
                        "solana_vol_ratio", "pumpfun_vol_ratio",
                        "pumpswap_vol_ratio", "launch_rate_ratio",
                        "sol_price_scale", "momentum_adj"):
                    continue
                if out.get(k) is None and v is not None:
                    out[k] = v

        if ("sol_usd" not in out and "venue_ratio" not in out
                and "solana_vol_ratio" not in out):
            return None
        return market_regime.describe_conditions(out, now=now)

    @staticmethod
    def _parse_llama_series(rows: list, now: float) -> Optional[dict]:
        """(ts, volume) daily series → latest projected volume + 7d ratio."""
        return market_regime.parse_llama_series(
            rows, now, baseline_days=AUTO_TUNE_BASELINE_DAYS)

    @staticmethod
    def _parse_llama_breakdown(rows: list, now: float) -> Optional[dict]:
        """(ts, pumpswap_vol) daily rows → legacy venue_ratio inputs."""
        parsed = AutoFeed._parse_llama_series(rows, now)
        if not parsed:
            return None
        return {"venue_vol_usd": parsed["vol_usd"],
                "venue_ratio": parsed["ratio"]}

    @staticmethod
    def _motion_scale(conditions: Optional[dict]) -> float:
        """Overall activity/heat multiplier from the normalized regime."""
        if not conditions:
            return 1.0
        return float(market_regime.compute_regime(conditions)["heat"])

    @staticmethod
    def _compute_tuned_gates(
        conditions: Optional[dict],
        cf: "AutofeedConfig",
        now: Optional[float] = None,
    ) -> dict:
        """Map live market conditions → every effective discovery gate.

        Pure wrapper around market_regime.compute_discovery_gates: anchors
        come from the user's config (defaults = reference profile), scaled by
        SOL price, Solana/pump.fun/PumpSwap volume and tokens created/sec.
        Missing/empty conditions return the user's static gates exactly.
        """
        gates = market_regime.compute_discovery_gates(conditions, cf, now=now)
        return AutoFeed._resolve_5m_floor(gates)

    @staticmethod
    def _resolve_5m_floor(gates: dict) -> dict:
        """Resolve 0-valued 5 m overrides from the effective 1 h floors."""
        out = dict(gates)
        if float(out.get("min_live_volume_5m_usd") or 0.0) <= 0:
            out["min_live_volume_5m_usd"] = float(out["min_volume_usd"]) / 12.0
        if int(out.get("min_live_swaps_5m") or 0) <= 0:
            out["min_live_swaps_5m"] = max(1, int(out["min_swaps"]) // 12)
        return out

    def effective_gates(self) -> dict:
        """The gates actually enforced right now (regime-scaled when live).

        Stale conditions (older than AUTO_TUNE_MAX_CONDITION_AGE) fall back to
        the user's static gates — a dead price feed must never freeze tuning
        at an old SOL level or starve the feed.
        """
        cf = self.config
        user_gates = market_regime.user_discovery_gates(cf)
        if (not cf.auto_tune_enabled or not self._market_conditions
                or not self._conditions_fresh()):
            return self._resolve_5m_floor(user_gates)
        gates = market_regime.compute_discovery_gates(
            self._market_conditions, cf)
        return self._resolve_5m_floor(gates)

    def live_flow_floor_5m(self) -> tuple[float, int]:
        """Current-activity (5 m) floors: explicit scaled override, else the
        effective 1 h floors ÷12 (which already carry the regime scaling)."""
        eff = self.effective_gates()
        return float(eff["min_live_volume_5m_usd"]), int(eff["min_live_swaps_5m"])

    def _native_market_enabled(self) -> bool:
        raw = getattr(self.config, "enabled_markets", None)
        if not raw:
            return True
        if isinstance(raw, str):
            ids = [x.strip().lower() for x in raw.split(",") if x.strip()]
        else:
            ids = [str(x).strip().lower() for x in raw if str(x).strip()]
        if not ids:
            return True
        return any(x in ("pumpfun", "all") for x in ids)

    def _plugin_effective_gates(self, market: str) -> dict:
        """Regime-scaled discovery gates for one plugin market.

        EVM adapters own their chain conditions and guard profile; other
        adapters fall back to the native effective gates.  Stale/missing
        conditions fall back to static user gates.
        """
        try:
            adapter = self._plugin_adapter_for(market)
        except Exception:
            adapter = None
        fn = getattr(adapter, "effective_discovery_gates", None) if adapter else None
        if callable(fn):
            try:
                gates = fn(self.config)
                if gates:
                    return gates
            except Exception as e:
                logger.debug(f"[AutoFeed] {market} effective gates failed: {e}")
        return self.effective_gates()

    async def _refresh_plugin_conditions(self, adapters=None, *,
                                         force: bool = False) -> bool:
        """Refresh per-market conditions for enabled plugin adapters."""
        if not self.config.auto_tune_enabled:
            return False
        if adapters is None:
            adapters = self._enabled_plugin_adapters()
        if not adapters:
            return False
        now = time.time()
        refresh_s = max(30.0, float(
            getattr(self.config, "auto_tune_refresh_seconds", 300.0) or 300.0))
        updated = False
        for adapter in adapters:
            mid = str(adapter.spec.id)
            cached = self._plugin_conditions.get(mid)
            last_at = float(self._plugin_conditions_at.get(mid, 0.0) or 0.0)
            if not force and cached and (now - last_at) < refresh_s:
                continue
            fn = getattr(adapter, "market_conditions", None)
            if not callable(fn):
                continue
            try:
                if force:
                    try:
                        coro = fn(refresh=True)
                    except TypeError:
                        coro = fn()
                else:
                    try:
                        coro = fn()
                    except TypeError:
                        coro = fn(refresh=False)
                cond = await asyncio.wait_for(coro, timeout=20.0)
            except Exception as e:
                # Retry a failed market after 60 s instead of the full
                # refresh interval (the adapter keeps any prior snapshot).
                self._plugin_conditions_at[mid] = (
                    now - refresh_s + min(60.0, refresh_s))
                logger.debug(f"[AutoFeed] {mid} market_conditions failed: {e}")
                continue
            if not cond:
                self._plugin_conditions_at[mid] = (
                    now - refresh_s + min(60.0, refresh_s))
                continue
            cond = dict(cond)
            cond.setdefault("market_id", mid)
            cond.setdefault("fetched_at", time.time())
            cond = market_regime.describe_conditions(cond)
            self._plugin_conditions[mid] = cond
            self._plugin_conditions_at[mid] = time.time()
            try:
                adapter._market_conditions = cond
                adapter._market_conditions_at = time.time()
            except Exception:
                pass
            regime = market_regime.compute_regime(cond)
            self._plugin_regimes[mid] = regime
            updated = True
            try:
                feed_store.record_market_context(cond)
            except Exception:
                pass
            logger.info(
                f"[AutoFeed] EVM regime [{mid}/{cond.get('regime', '?')}]: "
                f"{cond.get('native_symbol', '?')}=${cond.get('native_usd', 0) or 0:.2f} "
                f"24h={cond.get('sol_chg_24h_pct', 0) or 0:+.1f}% "
                f"chain_vol×{cond.get('chain_vol_ratio', 1):.2f} "
                f"launch×{cond.get('launch_rate_ratio', 1):.2f} "
                f"heat={regime.get('heat', 1):.2f} "
                f"pressure={regime.get('bundle_pressure', 1):.2f}")
        return updated

    async def refresh_market_conditions(self) -> bool:
        """Fetch fresh conditions + recompute effective gates/screen/tape.

        Native Pump.fun uses Solana market conditions; EVM plugin markets
        refresh their own chain conditions (native price/momentum, chain DEX
        volume, launch rate) independently.  When only plugin markets are
        enabled, the Solana fetch is skipped so its environment is never
        applied to another chain's thresholds.
        """
        if not self.config.auto_tune_enabled:
            return False
        plugin_ok = False
        adapters = self._enabled_plugin_adapters()
        if adapters:
            try:
                plugin_ok = await self._refresh_plugin_conditions(
                    adapters, force=True)
            except Exception as e:
                logger.debug(f"[AutoFeed] plugin regime refresh failed: {e}")
        if not self._native_market_enabled():
            return plugin_ok
        try:
            cond = await self._fetch_market_conditions()
        except Exception as e:
            logger.warning(f"[AutoFeed] auto-tune conditions fetch failed: {e}")
            return plugin_ok
        if not cond:
            return plugin_ok
        cond = market_regime.describe_conditions(cond)
        self._market_conditions = cond
        self._last_regime = market_regime.compute_regime(cond)
        gates = self._compute_tuned_gates(cond, self.config)
        scale = self._motion_scale(cond)
        self._last_tuned_gates = gates
        self._last_tune_at = time.time()
        self._sync_screen_config()
        # Tune history ring (cap 50) — audit how gates moved with the market.
        self._tune_history.append({
            "ts": self._last_tune_at, "conditions": cond, "scale": scale,
            "regime": self._last_regime, "gates": gates,
            "screen": self._screen_config().to_dict(),
            "tape": asdict(self.effective_quality_config()),
        })
        if len(self._tune_history) > 50:
            self._tune_history = self._tune_history[-50:]
        try:
            feed_store.record_market_context(cond)
        except Exception:
            pass
        logger.info(
            f"[AutoFeed] Auto-tune [{cond.get('regime', '?')}]: "
            f"SOL=${cond.get('sol_usd', 0):.1f} "
            f"24h={cond.get('sol_chg_24h_pct', 0) or 0:+.1f}% "
            f"sol_vol×{cond.get('solana_vol_ratio', 1):.2f} "
            f"pumpfun×{cond.get('pumpfun_vol_ratio', 1):.2f} "
            f"pumpswap×{cond.get('pumpswap_vol_ratio', cond.get('venue_ratio', 1)):.2f} "
            f"tokens/s={cond.get('tokens_per_second', 0) or 0:.2f} "
            f"scale={scale:.2f} → "
            f"mcap≥${gates['min_mcap_usd']:.0f} liq≥${gates['min_liquidity_usd']:.0f} "
            f"vol≥${gates['min_volume_usd']:.0f} swaps≥{gates['min_swaps']} "
            f"holders≥{gates['min_holders']}"
        )
        return True

    async def tune_now(self) -> dict:
        """Manual refresh hook for POST /api/autofeed/tune_now."""
        ok = await self.refresh_market_conditions()
        per_market = {}
        for adapter in self._enabled_plugin_adapters():
            mid = str(adapter.spec.id)
            try:
                snap = adapter.regime_snapshot(self.config) \
                    if callable(getattr(adapter, "regime_snapshot", None)) else {}
            except Exception:
                snap = {}
            if not snap:
                snap = {
                    "conditions": self._plugin_conditions.get(mid),
                    "regime": self._plugin_regimes.get(mid, {}),
                    "effective_gates": self._plugin_effective_gates(mid),
                }
            per_market[mid] = snap
        primary = next(iter(per_market.values()), None)
        use_native = self._native_market_enabled() or not primary
        return {
            "refreshed": ok,
            "auto_tune_enabled": self.config.auto_tune_enabled,
            "conditions": (self._market_conditions if use_native
                           else primary.get("conditions")),
            "regime": (self._last_regime if use_native
                       else primary.get("regime", {})),
            "effective_gates": (self.effective_gates() if use_native
                                else primary.get("effective_gates", {})),
            "effective_screen": (self._screen_config().to_dict() if use_native
                                 else primary.get("effective_screen", {})),
            "effective_tape": (asdict(self.effective_quality_config())
                               if use_native else primary.get("effective_probe", {})),
            "market_regimes": per_market,
        }

    # Fields every GMGN trending row MUST carry for the organic filter to be
    # meaningful (probed 2026-11-16, gmgn-cli@1.5.2 with GMGN_API_KEY from the
    # repo-root .env — all present 5/5).  A row missing/unparseable for any of
    # these is REJECTED, never passed: under the previous fail-open parsing a
    # single GMGN shape change silently turned every affected gate into a
    # no-op (`0 < x > limit` never fires for a field coerced to 0.0).  That
    # exact regression shipped unnoticed — `insider_rate` was retired upstream
    # and its gate died silently — which is what this fail-closed repair
    # closes.
    # 2026-11-28 (user directive): GMGN's manipulation INDICATORS are out of
    # the filter — the organic screen computes holder forensics from the chain
    # itself.  Required rows now carry only market-shape data, on-chain facts
    # (mint/freeze authority) and the honeypot flag.
    REQUIRED_FIELDS = (
        "market_cap", "liquidity", "holder_count", "smart_degen_count",
        "swaps", "volume", "exchange",
        "is_honeypot", "renounced_mint",
        "renounced_freeze_account", "creation_timestamp",
    )
    # `insider_rate` was retired from trending responses (absent in 5/5 probed
    # rows, 2026-11-16).  Kept as an OPTIONAL gate — enforced only when GMGN
    # returns the field again.
    OPTIONAL_RISK_FIELDS = ("insider_rate",)

    def _to_candidate(self, raw: dict,
                      reject_tally: Optional[dict] = None) -> Optional[Candidate]:
        """Convert a raw discovery row → Candidate.

        Pulse rows (`_source == "pulse"`, the production path since
        2026-12-08) delegate to `_pulse_to_candidate`, which reads only
        DexScreener + RugCheck facts.  The legacy GMGN trending branch below
        is retained for stored-row replays/tests; it is no longer called by
        the live loop.

        Legacy contract (FAIL-CLOSED): a required field missing/unparseable
        (`shape_missing` — ABSENT is treated as NOT organic-verified, never as
        a pass), a risk gate trips, the venue is not a migration exchange,
        motion gates fail, or a boolean gate trips.  `reject_tally` (optional
        dict) accumulates reject-reason counts for the tick shape report
        (`_field_missing:<field>` keys carry per-field detail).
        """
        if raw.get("_source") == "pulse":
            return self._pulse_to_candidate(raw, reject_tally)

        def reject(reason: str) -> None:
            if reject_tally is not None:
                reject_tally[reason] = reject_tally.get(reason, 0) + 1

        mint = (raw.get("address") or raw.get("mint") or raw.get("token_address") or "").strip()
        if not mint or len(mint) < 32 or len(mint) > 44:
            reject("bad_mint")
            return None
        # NOTE: do NOT lower-case.  Solana addresses are base58 and case-sensitive —
        # lower-casing corrupts the encoding (this was causing "Invalid Solana address"
        # errors when the frontend tried to startlive-trading the auto-fed mint).
        # Compare excluded-set case-insensitively so users can type mints either way.
        if mint.lower() in self._excluded_set():
            reject("excluded")
            return None

        # ── Shape validation (fail-closed) ──
        missing = [f for f in self.REQUIRED_FIELDS if raw.get(f) is None]
        if missing:
            reject("shape_missing")
            for f in missing:
                if reject_tally is not None:
                    k = f"_field_missing:{f}"
                    reject_tally[k] = reject_tally.get(k, 0) + 1
            return None

        # Strict readers — absent/unparseable ⇒ reject (never a silent 0.0 pass).
        def fnum(key: str) -> Optional[float]:
            try:
                v = raw.get(key)
                return None if v is None else float(v)
            except (TypeError, ValueError):
                reject(f"shape_missing:{key}")
                return None

        def inum(key: str) -> Optional[int]:
            try:
                v = raw.get(key)
                return None if v is None else int(v)
            except (TypeError, ValueError):
                reject(f"shape_missing:{key}")
                return None

        def breq(key: str) -> Optional[bool]:
            v = raw.get(key)
            if v is None:
                reject(f"shape_missing:{key}")
                return None
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return bool(v)
            s = str(v).strip().lower()
            if s in ("yes", "true", "1"):
                return True
            if s in ("no", "false", "0"):
                return False
            reject(f"shape_missing:{key}")
            return None

        # Tolerant readers for SUPPLEMENTARY fields — absent/unparseable ⇒
        # neutral default, never a reject (these gate only when present).
        def fopt(key: str) -> float:
            try:
                v = raw.get(key)
                return 0.0 if v is None else float(v)
            except (TypeError, ValueError):
                return 0.0

        def iopt(key: str) -> int:
            try:
                v = raw.get(key)
                return 0 if v is None else int(v)
            except (TypeError, ValueError):
                return 0

        def bopt(key: str) -> bool:
            v = raw.get(key)
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return bool(v)
            if isinstance(v, str):
                return v.strip().lower() in ("yes", "true", "1")
            return False

        mcap    = fnum("market_cap")
        liq     = fnum("liquidity")
        holders = inum("holder_count")
        smart   = inum("smart_degen_count")
        swaps   = inum("swaps")
        vol     = fnum("volume")
        # GMGN indicator fields: telemetry only (never gates), so a missing
        # field cannot fail-closed a row that is otherwise market-verifiable.
        top10   = fopt("top_10_holder_rate")
        rug     = fopt("rug_ratio")
        bundler = fopt("bundler_rate")
        rat     = fopt("rat_trader_amount_rate")
        entrap  = fopt("entrapment_ratio")
        bot_degen = fopt("bot_degen_rate")
        created = fnum("creation_timestamp")
        is_wash  = bopt("is_wash_trading")
        is_honey = breq("is_honeypot")
        ren_mint = breq("renounced_mint")
        ren_freeze = breq("renounced_freeze_account")
        # Optional (retired upstream 2026-11-16): gate applies only when present.
        insider = fnum("insider_rate")

        required_vals = (mcap, liq, holders, smart, swaps, vol, created,
                         is_honey, ren_mint, ren_freeze)
        if any(v is None for v in required_vals):
            return None
        exchange = (raw.get("exchange") or "").strip().lower()

        # ── Risk / motion gates (presence already proven — plain compares) ──
        cf = self.config
        eff = self.effective_gates()   # auto-tuned when enabled & conditions live
        if mcap < eff["min_mcap_usd"] or mcap > eff["max_mcap_usd"]:
            reject("mcap_window"); return None
        if liq < eff["min_liquidity_usd"]:
            reject("min_liquidity_usd"); return None
        if eff["min_holders"] > 0 and holders < eff["min_holders"]:
            reject("min_holders"); return None
        if eff["max_holders"] > 0 and holders > eff["max_holders"]:
            reject("max_holders"); return None
        if smart < eff["min_smart_degen_count"]:
            reject("min_smart_degen_count"); return None
        # Indicator gates: OFF by default (None/<=0) — the organic screen's
        # on-chain holder forensics is the authoritative check.  Kept as
        # configurable overrides for cross-checking GMGN's own numbers.
        if cf.max_top10_holder_rate is not None and cf.max_top10_holder_rate > 0 \
                and top10 > cf.max_top10_holder_rate:
            reject("max_top10_holder_rate"); return None
        if cf.max_rug_ratio is not None and cf.max_rug_ratio > 0 \
                and rug > cf.max_rug_ratio:
            reject("max_rug_ratio"); return None
        if cf.max_bundler_rate is not None and cf.max_bundler_rate > 0 \
                and bundler > cf.max_bundler_rate:
            reject("max_bundler_rate"); return None
        if insider is not None and cf.max_insider_rate is not None \
                and cf.max_insider_rate > 0 and insider > cf.max_insider_rate:
            reject("max_insider_rate"); return None
        if cf.max_rat_trader_rate is not None and cf.max_rat_trader_rate > 0 \
                and rat > cf.max_rat_trader_rate:
            reject("max_rat_trader_rate"); return None
        if cf.max_entrapment_ratio is not None and cf.max_entrapment_ratio > 0 \
                and entrap > cf.max_entrapment_ratio:
            reject("max_entrapment_ratio"); return None
        if cf.max_bot_degen_rate is not None and cf.max_bot_degen_rate > 0 \
                and bot_degen > cf.max_bot_degen_rate:
            reject("max_bot_degen_rate"); return None

        # OP: "only pump.fun migrated coins" — verify the current venue is in
        # the migration allow-list (NOT still on pump.fun's bonding curve,
        # which uses exchange="pump").
        if cf.require_migration_exchange:
            allowed = {s.strip().lower() for s in cf.migration_exchanges.split(",") if s.strip()}
            if allowed and exchange not in allowed:
                reject("migration_exchange"); return None

        # OP: "coins that got fed should have lots of motion - trending coins" —
        # motion gates locally too (defense in depth; auto-tuned effective gates).
        if vol < eff["min_volume_usd"]:
            reject("min_volume_usd"); return None
        if swaps < eff["min_swaps"]:
            reject("min_swaps"); return None

        # ── Lifecycle band (2026-11-27 quality fix) ────────────────────────
        # Feed recently-migrated tokens, not hours-old chases.  `open_timestamp`
        # is the pool-open/migration time on PumpSwap rows; fall back to the
        # mint's creation time.  A row with neither is a shape reject.
        open_ts = fopt("open_timestamp") or created
        age_min = (time.time() - open_ts) / 60.0 if open_ts > 0 else -1.0
        if age_min >= 0:
            if eff["min_migrated_age_minutes"] > 0 and age_min < eff["min_migrated_age_minutes"]:
                reject("too_fresh"); return None
            if eff["max_migrated_age_minutes"] > 0 and age_min > eff["max_migrated_age_minutes"]:
                reject("too_old"); return None
            _max_age_h = float(eff.get("pulse_max_token_age_hours") or 0.0)
            if _max_age_h > 0 and age_min > _max_age_h * 60.0:
                reject("too_old"); return None
        if eff["max_price_change_1h_pct"] > 0:
            # FAIL-CLOSED (2026-12-06): the chase gate is the main rug filter,
            # so a row whose price change is absent/unparseable must never
            # silently bypass it (the old `fopt(...) or fopt(...)` coerced a
            # missing field to 0.0 and the gate no-op'd under shape drift).
            raw_chg = raw.get("price_change_percent1h")
            if raw_chg is None:
                raw_chg = raw.get("price_change_percent")
            try:
                chg_1h = float(raw_chg)
            except (TypeError, ValueError):
                reject("shape_missing:price_change_percent1h")
                return None
            if chg_1h > eff["max_price_change_1h_pct"]:
                reject("already_pumped"); return None
        if eff["max_price_change_5m_pct"] > 0:
            # Same fail-closed contract as the 1h cap: a missing short-window
            # change must not silently bypass the blow-off gate.
            try:
                chg_5m = float(raw.get("price_change_percent5m"))
            except (TypeError, ValueError):
                reject("shape_missing:price_change_percent5m")
                return None
            if chg_5m > eff["max_price_change_5m_pct"]:
                reject("already_pumping_5m"); return None

        # ── Setuh tradability tiers (filter pages) ──────────────────────────
        # soon = migrated <=30 min ago (pro >=20, mcap >= $8.5k);
        # migrated (older) = pro >=100, mcap >= $30k.  The user's absolute
        # mcap floor stays as a lower bound.
        if cf.setuh_tiers_enabled and age_min >= 0:
            if age_min <= cf.setuh_soon_max_age_minutes:
                tier, tier_mcap, tier_smart =                     "soon", cf.setuh_soon_min_mcap_usd,                     cf.setuh_soon_min_smart_degen_count
            else:
                tier, tier_mcap, tier_smart =                     "migrated", cf.setuh_migrated_min_mcap_usd,                     cf.setuh_migrated_min_smart_degen_count
            if mcap < max(cf.min_mcap_usd, tier_mcap):
                reject(f"{tier}_mcap"); return None
            if smart < max(cf.min_smart_degen_count, tier_smart):
                reject(f"{tier}_smart"); return None

        # Boolean gates — wash trading & honeypot are non-negotiable rejections.
        if cf.reject_wash_trading and is_wash:
            reject("wash_trading"); return None   # OFF by default (see config)
        if cf.reject_honeypot and is_honey:
            reject("honeypot"); return None
        if cf.require_renounced_mint and not ren_mint:
            reject("not_renounced_mint"); return None
        if cf.require_renounced_freeze and not ren_freeze:
            reject("not_renounced_freeze"); return None

        # Has social — organic validation
        has_social = bool(
            raw.get("twitter_username") or raw.get("telegram") or
            raw.get("website") or raw.get("has_at_least_one_social")
        )
        if cf.require_has_social and not has_social:
            reject("no_social"); return None

        # ── Supplementary risk vector (probed 2026-11-16; optional fields) ──
        dev_team_hold = fopt("dev_team_hold_rate")
        top70_sniper  = fopt("top70_sniper_hold_rate")
        sniper_count  = iopt("sniper_count")
        cto_flag      = bopt("cto_flag")
        tw_create     = iopt("twitter_create_token_count")
        tw_del_post   = iopt("twitter_del_post_token_count")
        tw_rename     = iopt("twitter_rename_count")
        dup_count     = (int(bopt("image_dup")) + int(bopt("telegram_dup"))
                         + int(bopt("website_dup")))
        buy_tax       = fopt("buy_tax")
        sell_tax      = fopt("sell_tax")
        open_source_v = raw.get("is_open_source")
        open_source   = None if open_source_v is None else bopt("is_open_source")
        hist_high_mcap = fopt("history_highest_market_cap")

        # Optional extended gates — default OFF.  None AND 0 both mean
        # disabled: the dashboard sends blank numeric fields as 0, and treating
        # 0 as an active ceiling silently rejected every positive dev/sniper
        # value (2026-12-07 live: 7 of 12 rows dropped before screening).
        if (cf.max_dev_team_hold_rate is not None
                and cf.max_dev_team_hold_rate > 0
                and dev_team_hold > cf.max_dev_team_hold_rate):
            reject("max_dev_team_hold_rate"); return None
        if (cf.max_top70_sniper_hold_rate is not None
                and cf.max_top70_sniper_hold_rate > 0
                and top70_sniper > cf.max_top70_sniper_hold_rate):
            reject("max_top70_sniper_hold_rate"); return None
        if (cf.max_twitter_create_token_count is not None
                and cf.max_twitter_create_token_count > 0
                and tw_create > cf.max_twitter_create_token_count):
            reject("max_twitter_create_token_count"); return None
        if cf.reject_cto_flag and cto_flag:
            reject("cto_flag"); return None
        if (cf.max_buy_sell_tax_pct is not None
                and cf.max_buy_sell_tax_pct > 0
                and max(buy_tax, sell_tax) > cf.max_buy_sell_tax_pct):
            reject("max_buy_sell_tax_pct"); return None

        return Candidate(
            mint=mint,
            name=(raw.get("name") or "").strip(),
            symbol=(raw.get("symbol") or raw.get("ticker") or "").strip(),
            market_cap=mcap, liquidity=liq, holders=holders,
            swaps=swaps, volume=vol,
            price_change_1h=fopt("price_change_percent1h") or fopt("price_change_percent"),
            price_change_5m=fopt("price_change_percent5m"),
            price_change_1m=fopt("price_change_percent1m"),
            top10_pct=top10, rug_ratio=rug, bundler_rate=bundler,
            insider_rate=insider if insider is not None else 0.0,
            rat_trader_rate=rat, entrapment_ratio=entrap,
            bot_degen_rate=bot_degen, is_wash_trading=is_wash, is_honeypot=is_honey,
            renounced_mint=ren_mint, renounced_freeze=ren_freeze,
            smart_degen_count=smart,
            renowned_count=iopt("renowned_count"),
            creator_token_status=raw.get("creator_token_status") or "",
            launchpad_platform=raw.get("launchpad_platform") or "",
            exchange=raw.get("exchange") or "",
            creation_timestamp=created,
            open_timestamp=fopt("open_timestamp") or created,
            twitter=raw.get("twitter_username") or "",
            telegram=raw.get("telegram") or "",
            website=raw.get("website") or "",
            creator=raw.get("creator") or "",
            sniper_count=sniper_count,
            top70_sniper_hold_rate=top70_sniper,
            dev_team_hold_rate=dev_team_hold,
            cto_flag=cto_flag,
            twitter_create_token_count=tw_create,
            twitter_del_post_token_count=tw_del_post,
            twitter_rename_count=tw_rename,
            dup_count=dup_count,
            buy_tax=buy_tax, sell_tax=sell_tax,
            is_open_source=open_source,
            history_highest_market_cap=hist_high_mcap,
            live_metrics=raw.get("_live") or {},
        )

    def _excluded_set(self) -> set[str]:
        raw = (self.config.exclude_mints or "").strip()
        return {x.strip().lower() for x in raw.split(",") if x.strip()}

    # ── Polling loop ────────────────────────────────────────────────────────

    async def _loop(self):
        logger.info("[AutoFeed] Poll loop entered")
        # Prime conditions once at loop start so the very first poll already
        # runs against tuned gates (no partial-config poll before data lands).
        try:
            if await self.refresh_market_conditions():
                self._last_tune_refresh_at = time.time()
        except Exception as e:
            logger.warning(f"[AutoFeed] initial auto-tune refresh failed: {e}")
        while not self._stop_evt.is_set():
            tick_started = time.monotonic()
            try:
                await self._tick()
            except Exception as e:
                logger.error(f"[AutoFeed] tick error: {e}", exc_info=True)
                self.last_error = f"tick error: {e}"
            # Periodic market-condition refresh (auto-tune heartbeat)
            if self.config.auto_tune_enabled and (
                time.time() - self._last_tune_refresh_at >= self.config.auto_tune_refresh_seconds
            ):
                self._last_tune_refresh_at = time.time()
                try:
                    await self.refresh_market_conditions()
                except Exception as e:
                    logger.warning(f"[AutoFeed] periodic auto-tune refresh failed: {e}")
            # Keep the configured cadence measured from TICK START, not from
            # tick END: concurrent probes + holder screens can take >60 s, and
            # sleeping a full interval afterwards silently halved throughput
            # while candidates expired in the pending queue (2026-12-06 live).
            wait_s = max(5.0, float(self.config.poll_seconds)
                         - (time.monotonic() - tick_started))
            try:
                await asyncio.wait_for(self._stop_evt.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass
        logger.info("[AutoFeed] Poll loop exited")

    # ── Pulse discovery (2026-12-08, GMGN-free) ─────────────────────────────

    # One board per 30 s poll (rotating).  GeckoTerminal's free quota is
    # bursty (~3-4 calls / 20 s), so never fetch two boards in one poll.
    # Rotate the fresh 5m/1h boards plus the 6h/24h trending and h24-volume
    # leaderboards.  2026-12-17 restricted this to 5m/1h under the 2 h age
    # cap; 2026-12-20 restored the old boards with the 168 h data-sanity cap
    # — the 6h/24h boards carried the high-quality >6 h gecko cohort the
    # first-100-unseen baseline was fed from (0% 50%+ drawdowns).
    _PULSE_BACKFILL_SOURCES = (
        ("trending", "5m", 1),
        ("trending", "5m", 2),
        ("trending", "5m", 3),
        ("trending", "1h", 1),
        ("trending", "1h", 2),
        ("trending", "1h", 3),
        ("trending", "6h", 1),
        ("trending", "6h", 2),
        ("trending", "24h", 1),
        ("trending", "24h", 2),
        ("top", "h24_volume_usd_desc", 1),
        ("top", "h24_volume_usd_desc", 2),
    )

    # ── Watch persistence (2026-12-13) ────────────────────────────────────
    # The watch buffer used to be memory-only: every restart lost all
    # queued candidates, and recovery depended on the rotating backfill
    # boards re-surfacing them (67f88ZPK/HhRJEB3F lost exactly this way).
    # Entries are now written atomically (tmp + replace) to
    # data/pulse_watch.json, throttled, and restored on start with
    # `first_seen` preserved (expiry still measures OUR watch time) but
    # pair/rug/refesh timestamps reset so a stale snapshot never emits
    # without a live refresh.  Persist failure never breaks the feed.

    def _pulse_watch_persist(self, force: bool = False) -> None:
        if not getattr(self.config, "pulse_watch_persist", True):
            return
        now = time.time()
        interval = max(5.0, float(
            getattr(self.config, "pulse_watch_persist_seconds", 30.0) or 30.0))
        if not force and not self._pulse_watch_dirty:
            return
        if not force and now - self._pulse_watch_last_persist < interval:
            return
        try:
            path = self._pulse_watch_path
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(list(self._pulse_watch.values()), f)
            os.replace(tmp, path)
            self._pulse_watch_last_persist = now
            self._pulse_watch_dirty = False
        except Exception as e:
            logger.debug(f"[AutoFeed] pulse watch persist failed: {e}")

    def _pulse_watch_restore(self) -> int:
        """Restore persisted watch entries.  Returns the count restored.

        Stale/corrupt snapshots degrade to an empty watch (the poll loop
        refills within a minute) — never a crash.  Entries whose watch
        window already expired are dropped by the normal prune.
        """
        self._pulse_restored = 0
        if not getattr(self.config, "pulse_watch_persist", True):
            return 0
        try:
            with open(self._pulse_watch_path) as f:
                rows = json.load(f)
        except FileNotFoundError:
            return 0
        except Exception as e:
            logger.warning(f"[AutoFeed] pulse watch restore failed: {e}")
            return 0
        now = time.time()
        _eff = self.effective_gates()
        watch_h = max(0.1, float(_eff.get("pulse_watch_hours")
                                 or self.config.pulse_watch_hours))
        if not isinstance(rows, list):
            return 0
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            mint = str(entry.get("mint") or "").strip()
            if not mint or mint in self._pulse_watch:
                continue
            first_seen = float(entry.get("first_seen") or now)
            if now - first_seen > watch_h * 3600.0:
                continue  # watch window already expired while offline
            # Never trust a restored snapshot for emission: force a live
            # DexScreener/RugCheck refresh before any row is emitted.
            entry["pair"] = {}
            entry["rug"] = {}
            entry["rug_at"] = 0.0
            entry["dust_pool"] = ""
            entry["next_refresh"] = 0.0
            entry["attempts"] = 0
            entry["first_seen"] = first_seen
            self._pulse_watch[mint] = entry
            self._pulse_restored += 1
        return self._pulse_restored

    def _pulse_direct_dead(self, entry: dict, now: float) -> bool:
        """True when an origin-False (direct) pool can never pass the gates.

        A direct pool must age past `pulse_direct_pool_min_age_hours`, but
        the watch window (and any configured freshness cap) can expire the
        entry before that age is ever reached (2026-12-20: 152 of 184 watch
        entries were permanently dead this way and ate refresh slots).
        """
        if entry.get("pumpfun_origin") is not False:
            return False
        cf = self.config
        eff = self.effective_gates()
        direct_min_h = float(
            eff.get("pulse_direct_pool_min_age_hours") or 0.0)
        if direct_min_h <= 0:
            return False
        created = float(entry.get("created_at") or 0.0)
        age_now_h = max(0.0, (now - created) / 3600.0) if created > 0 else 0.0
        first_seen = float(entry.get("first_seen") or now)
        watch_h = max(0.1, float(eff.get("pulse_watch_hours") or cf.pulse_watch_hours))
        age_at_expiry_h = age_now_h + max(
            0.0, watch_h - (now - first_seen) / 3600.0)
        caps = [age_at_expiry_h]
        if eff.get("max_migrated_age_minutes", 0) > 0:
            caps.append(float(eff["max_migrated_age_minutes"]) / 60.0)
        max_tok_h = float(eff.get("pulse_max_token_age_hours") or 0.0)
        if max_tok_h > 0:
            caps.append(max_tok_h)
        return min(caps) < direct_min_h

    def _pulse_prune(self, now: float) -> None:
        """Drop expired/fed watch entries and enforce the buffer cap.

        Expiry is measured from `first_seen` (how long WE have watched the
        pool), not from `created_at`: a hot-board backfill can legitimately
        nominate a 5-hour-old migration with strong CURRENT tape (26fF,
        2026-12-08), and it must stay watched long enough to pass the gates.
        Token age still feeds the lifecycle band inside the candidate parser.
        """
        _eff = self.effective_gates()
        watch_h = max(0.1, float(_eff.get("pulse_watch_hours")
                                  or self.config.pulse_watch_hours))
        max_age_h = float(_eff.get("pulse_max_token_age_hours") or 0.0)
        _before = len(self._pulse_watch)
        for mint, entry in list(self._pulse_watch.items()):
            if now - float(entry.get("first_seen") or now) > watch_h * 3600.0:
                self._pulse_watch.pop(mint, None)
                continue
            # A token older than the hard age cap can never pass a gate, so
            # stop spending watch slots / DexScreener refreshes on it.
            created = float(entry.get("created_at") or 0.0)
            if max_age_h > 0 and created > 0 and \
                    now - created > max_age_h * 3600.0:
                self._pulse_watch.pop(mint, None)
                continue
            if self._pulse_direct_dead(entry, now):
                self._pulse_watch.pop(mint, None)
                continue
            if mint in self._fed_mints:
                self._pulse_watch.pop(mint, None)
        cap = max(1, int(_eff.get("pulse_max_watch")
                         or self.config.pulse_max_watch))
        if len(self._pulse_watch) > cap:
            # Keep the most active pools: a buffer overflow must not evict a
            # $1M-volume mover in favour of a just-created dust pool.
            ranked = sorted(
                self._pulse_watch.items(),
                key=lambda kv: float(kv[1].get("gecko", {})
                                     .get("volume_1h") or 0.0),
                reverse=True)
            keep = {m for m, _ in ranked[:cap]}
            self._pulse_watch = {m: e for m, e in self._pulse_watch.items()
                                 if m in keep}
        if len(self._pulse_watch) != _before:
            self._pulse_watch_dirty = True
        # Throttled persist: catches up adds (marked dirty in _pulse_add)
        # and prunes at most once per persist interval per prune call.
        self._pulse_watch_persist()

    def _pulse_add(self, p: PulsePool) -> bool:
        """Add a discovered pool to the watch buffer (dedupe by mint)."""
        now = time.time()
        # PumpPortal timestamps are often Unix MILLIseconds; normalise so the
        # lifecycle band never sees a year-57000 creation time.
        created = float(p.created_at or 0.0)
        if created > 1e12:
            created /= 1000.0
        entry = self._pulse_watch.get(p.mint)
        if entry is not None:
            # A later surface may carry the created_at / pool the first
            # surface did not (PumpPortal events only name the mint).
            if p.pool and not entry.get("pool"):
                entry["pool"] = p.pool
            if created and not entry.get("created_at"):
                entry["created_at"] = created
            if p.quote_mint and not entry.get("quote_mint"):
                entry["quote_mint"] = p.quote_mint
            return False
        self._pulse_watch[p.mint] = {
            "mint": p.mint,
            "pool": p.pool,
            "quote_mint": p.quote_mint,
            "created_at": created or p.first_seen,
            "first_seen": now,
            "source": p.source,
            "name": p.name,
            "symbol": p.symbol,
            "gecko": p.to_dict(),
            "pair": {},
            "rug": {},
            "pumpfun_origin": (True if p.source == "pumpportal_migration"
                               else None),
            "pool_owners": [],
            "next_refresh": 0.0,
            "attempts": 0,
        }
        self._pulse_source_tally[p.source] = (
            self._pulse_source_tally.get(p.source, 0) + 1)
        self._pulse_watch_dirty = True
        return True

    async def _pulse_loop(self):
        """Poll GeckoTerminal new pools + the hot-board backfill."""
        logger.info("[AutoFeed] Pulse discovery loop entered")
        while not self._stop_evt.is_set():
            t0 = time.monotonic()
            try:
                await self._pulse_poll()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._pulse_last_error = f"{type(e).__name__}: {e}"
                logger.warning(f"[AutoFeed] pulse poll failed: {e}")
            wait = max(1.0, float(self.config.pulse_poll_seconds)
                       - (time.monotonic() - t0))
            try:
                await asyncio.wait_for(self._stop_evt.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
        logger.info("[AutoFeed] Pulse discovery loop exited")

    async def _pulse_poll(self):
        now = time.time()
        if now < self._pulse_geo_backoff_until:
            return
        self._pulse_last_poll_at = now
        # Alternate the new_pools page poll-to-poll (2026-12-13): fetching
        # pages 1+2 AND a backfill board every 30 s = 3 calls/poll tripped
        # GeckoTerminal's burst quota every poll (logged 429s, silent
        # backfill starvation).  One page per poll keeps 2 calls/30 s — the
        # pre-existing budget — while still covering page 2 every minute,
        # so a burst still cannot push a PumpSwap creation past us.
        _np_pages = max(1, int(self.config.pulse_new_pool_pages))
        if _np_pages >= 2:
            _page = 1 + (getattr(self, "_pulse_np_idx", 0) % _np_pages)
            self._pulse_np_idx = getattr(self, "_pulse_np_idx", 0) + 1
            pools = await self._pulse_client.new_pools(pages=1, page=_page)
        else:
            pools = await self._pulse_client.new_pools(pages=1)
        try:
            self.note_launch_rate(
                getattr(self._pulse_client, "last_new_pool_stats", None))
        except Exception:
            pass
        if int(getattr(self._pulse_client, "last_status", 0) or 0) == 429:
            # GeckoTerminal's public quota is bursty (~3-4 calls / 20 s).
            # Back off for 90 s and skip the backfill call as well; the
            # PumpPortal stream keeps the graduation coverage live meanwhile.
            self._pulse_geo_backoff_until = now + 90.0
            self._pulse_last_error = "geckoterminal 429 — backing off 90s"
            logger.info("[AutoFeed] Pulse: geckoterminal 429 — backoff 90s")
            return
        new = 0
        for p in pools:
            if self._pulse_add(p):
                new += 1
                self.total_pulse_pools += 1
        if new:
            logger.info(
                f"[AutoFeed] PULSE new_pools: +{new} pumpswap "
                f"watch={len(self._pulse_watch)}")
        # Backfill: ONE board per poll, rotating through the hot boards.
        # The old code fetched only trending?duration=1h page 1 (20 pools) —
        # after the first burst the feed starved because that board had no
        # new pumpswap names left (2026-12-08 live audit: 3 feeds then zero
        # for 6+ minutes).  Rotating one of six 20-pool boards per 30 s poll
        # keeps the candidate universe ~6x larger while staying inside
        # GeckoTerminal's burst quota (2 calls / 30 s).
        if (self.config.pulse_backfill_enabled and
                now - self._pulse_last_backfill_at >=
                float(self.config.pulse_backfill_poll_seconds)):
            self._pulse_last_backfill_at = now
            kind, arg, page = self._PULSE_BACKFILL_SOURCES[
                self._pulse_backfill_idx % len(self._PULSE_BACKFILL_SOURCES)]
            self._pulse_backfill_idx += 1
            _eff = self.effective_gates()
            max_age = float(_eff.get("pulse_backfill_max_age_hours", 0.0) or 0.0) * 3600.0
            try:
                if kind == "trending":
                    hot = await self._pulse_client.trending_pools(
                        arg, max_age_seconds=max_age, page=page)
                else:
                    hot = await self._pulse_client.top_pools(
                        arg, max_age_seconds=max_age, page=page)
            except Exception as e:
                hot = []
                self._pulse_last_error = f"backfill: {e}"
            if int(getattr(self._pulse_client, "last_status", 0) or 0) == 429:
                # A backfill-board 429 must back off too — previously only
                # new_pools 429s did, so a quota squeeze silently starved
                # the backfill every poll (2026-12-13 audit).
                self._pulse_geo_backoff_until = now + 90.0
                self._pulse_last_error = "geckoterminal 429 (backfill) — backing off 90s"
                logger.info(
                    "[AutoFeed] Pulse: geckoterminal 429 (backfill) — backoff 90s")
                self._pulse_prune(now)
                return
            added = 0
            for p in hot:
                if self._pulse_add(p):
                    added += 1
                    self.total_pulse_backfill += 1
            if added:
                logger.info(
                    f"[AutoFeed] PULSE backfill {kind}:{arg} p{page} "
                    f"+{added} pumpswap watch={len(self._pulse_watch)}")
        self._pulse_prune(now)

    async def _migration_loop(self):
        """PumpPortal graduation stream → pulse watch (instant lead).

        The event is the first second of a token's PumpSwap life; it names
        only the mint + pool, so it is a lead for the pulse watch, not a
        candidate by itself.  Every gate still runs on DexScreener/RugCheck.
        """
        from pumpfun_client import MigrationStream
        logger.info("[AutoFeed] Migration discovery loop entered")
        stream = MigrationStream()
        try:
            async for ev in stream.stream():
                if self._stop_evt.is_set():
                    break
                mint = str(ev.get("mint") or "").strip()
                if not mint:
                    continue
                now = time.time()
                self.total_migration_events += 1
                self.last_migration_event_at = now
                self._pulse_add(PulsePool(
                    mint=mint,
                    pool=str(ev.get("pool") or ""),
                    created_at=float(ev.get("timestamp") or now),
                    source="pumpportal_migration",
                    first_seen=now))
                self._pulse_prune(now)
                logger.info(
                    f"[AutoFeed] MIGRATION EVENT mint={mint[:8]}… "
                    f"pool={(ev.get('pool') or '?')} "
                    f"watch={len(self._pulse_watch)}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self._pulse_last_error = f"migration stream: {e}"
            logger.warning(f"[AutoFeed] migration stream error: {e}")
        finally:
            stream.stop()
            logger.info("[AutoFeed] Migration discovery loop exited")

    # ── Pulse watch refresh + candidate emission ───────────────────────────

    def _pulse_gate_reasons(self, pair: dict, entry: dict,
                            now: float) -> list[str]:
        """Why a watch entry cannot be fed yet (empty = ready).

        Pure over (pair, entry, config); used by `_pulse_cheap_ok`, the
        refresh tally, and the snapshot so a starved feed is diagnosable.
        """
        reasons: list[str] = []
        try:
            mcap = float(pair.get("marketCap") or 0.0)
            liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
            vol = float((pair.get("volume") or {}).get("h1") or 0.0)
            h1 = (pair.get("txns") or {}).get("h1") or {}
            swaps = int(h1.get("buys") or 0) + int(h1.get("sells") or 0)
            pc = pair.get("priceChange") or {}
            chg_1h = float(pc.get("h1") or 0.0)
            chg_5m = float(pc.get("m5") or 0.0)
            # Current-flow window (2026-12-09).  DexScreener OMITS windows
            # with zero activity: a quiet last-5-min pair has no `volume.m5`
            # (txns.m5 stays {0,0}) and a flat hour has no `priceChange.h1`.
            # A missing window is therefore ZERO flow, not shape drift — it
            # fails the positive 5 m floors below.  Only non-numeric garbage
            # is a shape failure.
            vol_5m = float((pair.get("volume") or {}).get("m5") or 0.0)
            t5 = (pair.get("txns") or {}).get("m5")
            swaps_5m = 0
            if isinstance(t5, dict):
                swaps_5m = int(t5.get("buys") or 0) + int(t5.get("sells") or 0)
        except (TypeError, ValueError):
            return ["pair_shape"]
        cf = self.config
        eff = self.effective_gates()
        dp = str(entry.get("dust_pool") or "")
        if dp:
            reasons.append(dp)
        if mcap < eff["min_mcap_usd"]:
            reasons.append(f"mcap {mcap:.0f}")
        if mcap > eff["max_mcap_usd"]:
            reasons.append(f"mcap_high {mcap:.0f}")
        if liq < eff["min_liquidity_usd"]:
            reasons.append(f"liq {liq:.0f}")
        if vol < eff["min_volume_usd"]:
            reasons.append(f"vol {vol:.0f}")
        if swaps < eff["min_swaps"]:
            reasons.append(f"swaps {swaps}")
        min_vol5, min_swaps5 = self.live_flow_floor_5m()
        if vol_5m < min_vol5:
            reasons.append(f"vol5m {vol_5m:.0f}")
        if swaps_5m < min_swaps5:
            reasons.append(f"swaps5m {swaps_5m}")
        open_ts = float(entry.get("created_at") or 0.0)
        age_min = (now - open_ts) / 60.0 if open_ts > 0 else -1.0
        if age_min >= 0:
            if eff["min_migrated_age_minutes"] > 0 and \
                    age_min < eff["min_migrated_age_minutes"]:
                reasons.append(f"age {age_min:.1f}m")
            if eff["max_migrated_age_minutes"] > 0 and \
                    age_min > eff["max_migrated_age_minutes"]:
                reasons.append(f"age_old {age_min/60:.1f}h")
            max_age_h = float(eff.get("pulse_max_token_age_hours") or 0.0)
            if max_age_h > 0 and age_min > max_age_h * 60.0:
                reasons.append(f"age_cap {age_min/60:.0f}h")
        if eff["max_price_change_1h_pct"] > 0 and \
                chg_1h > eff["max_price_change_1h_pct"]:
            reasons.append(f"chg1h {chg_1h:.0f}%")
        if eff["max_price_change_5m_pct"] > 0 and \
                chg_5m > eff["max_price_change_5m_pct"]:
            reasons.append(f"chg5m {chg_5m:.0f}%")
        ut = int((entry.get("gecko") or {}).get("unique_traders_1h") or 0)
        min_ut = int(eff.get("pulse_min_unique_traders_1h") or 0)
        if min_ut > 0 and ut > 0 and ut < min_ut:
            reasons.append(f"viewers {ut}")
        direct_min_h = float(
            eff.get("pulse_direct_pool_min_age_hours") or 0.0)
        if (entry.get("pumpfun_origin") is False and direct_min_h > 0
                and age_min < direct_min_h * 60.0):
            reasons.append(f"direct_young {age_min/60:.1f}h")
        return reasons

    def _pulse_cheap_ok(self, pair: dict, entry: dict, now: float) -> bool:
        """Market-shaped gates that do not need the holder index."""
        return not self._pulse_gate_reasons(pair, entry, now)

    async def _pulse_refresh(self):
        """Refresh DexScreener stats for due pools; prefetch RugCheck rows.

        Runs in the tick path, not the discovery poll, so a slow indexer
        answer never stalls new-pool ingestion.  A mint reaches the candidate
        parser only with BOTH a fresh DexScreener pair and a RugCheck report
        (totalHolders + mint/freeze authority + creator).
        """
        now = time.time()
        async with self._pulse_lock:
            self._pulse_prune(now)
            now = time.time()
            # Parsed candidates that are not waiting in the pending queue are
            # settled (fed / tape or screen rejected / recorded duplicate):
            # they stay in the watch + `_seen` negative cache until expiry,
            # so refreshing them only burns indexer budget.
            settled = {m for m in self._seen if m not in self._pending_screen}
            due = [e for e in self._pulse_watch.values()
                   if float(e.get("next_refresh") or 0.0) <= now
                   and e["mint"] not in self._fed_mints
                   and e["mint"] not in settled
                   and self._feed_retry_after.get(e["mint"], 0.0) <= now]
            if not due:
                return
            # Never-refreshed entries first (restored snapshots have no
            # pair yet and stale/zero gecko volume — ranking them by that
            # volume starved them behind the whole buffer, 2026-12-13),
            # then by known volume, then newest.
            due.sort(key=lambda e: (0 if not e.get("pair") else 1,
                                    -float((e.get("gecko") or {})
                                           .get("volume_1h") or 0.0),
                                    -float(e.get("created_at") or 0.0)))
            batch = due[:90]
            mints = [e["mint"] for e in batch]
            try:
                from pumpfun_client import get_ds_pairs_by_mints
                pairs = await asyncio.wait_for(
                    get_ds_pairs_by_mints(mints), timeout=25.0)
            except Exception as e:
                self._pulse_last_error = f"dexscreener: {e}"
                for e in batch:
                    e["next_refresh"] = now + 20.0
                return
            try:
                from organic_screen import rugcheck_report
            except Exception as e:       # pragma: no cover - import guard
                logger.warning(f"[AutoFeed] RugCheck import failed: {e}")
                return
            for entry in batch:
                mint = entry["mint"]
                pair = self._best_pumpswap(pairs.get(mint) or [])
                if pair is None:
                    entry["attempts"] = int(entry.get("attempts", 0)) + 1
                    entry["next_refresh"] = now + 30.0
                    continue
                entry["pair"] = pair
                try:
                    created = float(pair.get("pairCreatedAt") or 0.0) / 1000.0
                    if created > 0:
                        entry["created_at"] = created
                except (TypeError, ValueError):
                    pass
                entry["quote_mint"] = str(
                    (pair.get("quoteToken") or {}).get("address") or "")
                entry["pool_owners"] = [
                    str((p or {}).get("pairAddress") or "")
                    for p in (pairs.get(mint) or [])
                    if (p or {}).get("pairAddress")
                ]
                entry["dust_pool"] = self._dust_sibling_reason(
                    pairs.get(mint) or [], pair)
                # Origin gate: the feed targets pump.fun MIGRATIONS (the
                # Axiom "Migrat…" board).  A PumpSwap pool with no pumpfun
                # curve pair and a non-"pump" mint is a DIRECT pool — a
                # different, scam-heavy class (UBF/BXBL, 2026-12-08).
                entry["pumpfun_origin"] = bool(
                    mint.endswith("pump")
                    or any(str((p or {}).get("dexId") or "") == "pumpfun"
                           for p in (pairs.get(mint) or [])))
                if self._pulse_direct_dead(entry, now):
                    self._pulse_watch.pop(mint, None)
                    self._pulse_watch_dirty = True
                    continue
                _reasons = self._pulse_gate_reasons(pair, entry, now)
                if _reasons:
                    _key = _reasons[0].split()[0]
                    self._pulse_gate_tally[_key] = (
                        self._pulse_gate_tally.get(_key, 0) + 1)
                    entry["attempts"] = int(entry.get("attempts", 0)) + 1
                    entry["next_refresh"] = now + float(
                        self.config.pulse_refresh_seconds)
                    continue
                # RugCheck prefetch is cached for 5 min at the watch level:
                # totalHolders/authorities move slowly, and the organic screen
                # makes its own (90 s cached) call at screen time for fresh
                # holder rows.  This keeps the indexer budget bounded when the
                # watch buffer is large.
                if (entry.get("rug")
                        and now - float(entry.get("rug_at") or 0.0) <= 300.0):
                    entry["next_refresh"] = now + float(
                        self.config.pulse_refresh_seconds)
                    continue
                try:
                    rug = await asyncio.wait_for(
                        rugcheck_report(mint), timeout=20.0)
                except Exception:
                    rug = None
                if not rug:
                    entry["attempts"] = int(entry.get("attempts", 0)) + 1
                    entry["next_refresh"] = now + 60.0
                    continue
                entry["rug"] = {
                    "total_holders": int(rug.get("totalHolders") or 0),
                    "creator": str(rug.get("creator") or ""),
                    "mint_authority": rug.get("mintAuthority"),
                    "freeze_authority": rug.get("freezeAuthority"),
                }
                # 0 holders = not indexed yet: retry the indexer every
                # refresh instead of caching the zero for 5 min.
                entry["rug_at"] = now if int(rug.get("totalHolders") or 0) > 0 else 0.0
                entry["next_refresh"] = now + float(
                    self.config.pulse_refresh_seconds)
                entry["attempts"] = 0

    def _pulse_rows(self) -> list[dict]:
        """Emit one raw row per ready watch entry (dedup happens downstream)."""
        now = time.time()
        rows: list[dict] = []
        for mint, entry in list(self._pulse_watch.items()):
            if mint in self._fed_mints:
                continue
            # A settled candidate (not waiting in `_pending_screen`) was
            # already parsed and decided: re-emitting it every tick just
            # inflated `ready=` while `_process_rows` dropped it in the
            # `_seen` dedup (`ready=N parsed=N new=0` forever).
            if mint in self._seen and mint not in self._pending_screen:
                continue
            if self._feed_retry_after.get(mint, 0.0) > now:
                continue
            pair = entry.get("pair") or {}
            rug = entry.get("rug") or {}
            if not pair or not rug:
                continue
            if not self._pulse_cheap_ok(pair, entry, now):
                continue
            rows.append({
                "_source": "pulse",
                "address": mint,
                "mint": mint,
                "_pair": pair,
                "_rug": rug,
                "_gecko": entry.get("gecko") or {},
                "_pool_owners": entry.get("pool_owners") or [],
                "_pumpfun_origin": entry.get("pumpfun_origin"),
            })
        self.total_pulse_emitted += len(rows)
        return rows

    def _pulse_to_candidate(self, raw: dict,
                            reject_tally: Optional[dict] = None
                            ) -> Optional[Candidate]:
        """Build a Candidate from a pulse row (DexScreener + RugCheck).

        No GMGN fields are read.  Mint/freeze authority and total holder count
        are raw chain facts from RugCheck; the holder-distribution verdict is
        still computed by our own organic screen later.
        """
        def reject(reason: str) -> None:
            if reject_tally is not None:
                reject_tally[reason] = reject_tally.get(reason, 0) + 1

        pair = raw.get("_pair") or {}
        rug = raw.get("_rug") or {}
        base = pair.get("baseToken") or {}
        mint = str(base.get("address") or raw.get("mint") or "").strip()
        if not mint or len(mint) < 32 or len(mint) > 44:
            reject("bad_mint")
            return None
        if mint.lower() in self._excluded_set():
            reject("excluded")
            return None
        try:
            mcap = float(pair.get("marketCap") or 0.0)
            liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
            vol = float((pair.get("volume") or {}).get("h1") or 0.0)
            h1 = (pair.get("txns") or {}).get("h1") or {}
            swaps = int(h1.get("buys") or 0) + int(h1.get("sells") or 0)
            pc = pair.get("priceChange") or {}
            chg_1h = float(pc.get("h1") or 0.0)
            chg_5m = float(pc.get("m5") or 0.0)
            created = float(pair.get("pairCreatedAt") or 0.0) / 1000.0
            # Current-flow window (2026-12-09): DexScreener omits zero-activity
            # windows (no `volume.m5`), so a missing window is zero flow and
            # falls through to the positive 5 m floors below.
            vol_5m = float((pair.get("volume") or {}).get("m5") or 0.0)
            t5 = (pair.get("txns") or {}).get("m5")
            swaps_5m = 0
            if isinstance(t5, dict):
                swaps_5m = int(t5.get("buys") or 0) + int(t5.get("sells") or 0)
        except (TypeError, ValueError):
            reject("shape_missing")
            return None
        if created <= 0:
            reject("shape_missing:pairCreatedAt")
            return None
        cf = self.config
        eff = self.effective_gates()
        if mcap < eff["min_mcap_usd"] or mcap > eff["max_mcap_usd"]:
            reject("mcap_window"); return None
        if liq < eff["min_liquidity_usd"]:
            reject("min_liquidity_usd"); return None
        if vol < eff["min_volume_usd"]:
            reject("min_volume_usd"); return None
        if swaps < eff["min_swaps"]:
            reject("min_swaps"); return None
        min_vol5, min_swaps5 = self.live_flow_floor_5m()
        if vol_5m < min_vol5:
            reject("min_volume_5m"); return None
        if swaps_5m < min_swaps5:
            reject("min_swaps_5m"); return None
        age_min = (time.time() - created) / 60.0
        if eff["min_migrated_age_minutes"] > 0 and \
                age_min < eff["min_migrated_age_minutes"]:
            reject("too_fresh"); return None
        if eff["max_migrated_age_minutes"] > 0 and \
                age_min > eff["max_migrated_age_minutes"]:
            reject("too_old"); return None
        max_age_h = float(eff.get("pulse_max_token_age_hours") or 0.0)
        if max_age_h > 0 and age_min > max_age_h * 60.0:
            reject("bad_created_at"); return None
        direct_min_h = float(eff.get("pulse_direct_pool_min_age_hours") or 0.0)
        if (raw.get("_pumpfun_origin") is False and direct_min_h > 0
                and age_min < direct_min_h * 60.0):
            reject("direct_pool_too_young"); return None
        if eff["max_price_change_1h_pct"] > 0 and \
                chg_1h > eff["max_price_change_1h_pct"]:
            reject("already_pumped"); return None
        if eff["max_price_change_5m_pct"] > 0 and \
                chg_5m > eff["max_price_change_5m_pct"]:
            reject("already_pumping_5m"); return None
        ut = int((raw.get("_gecko") or {}).get("unique_traders_1h") or 0)
        min_ut = int(eff.get("pulse_min_unique_traders_1h") or 0)
        if min_ut > 0 and ut > 0 and ut < min_ut:
            reject("min_viewers"); return None
        holders = int(rug.get("total_holders") or 0)
        # A brand-new token may not be indexed yet (totalHolders == 0).  Treat
        # that as UNKNOWN, not as zero holders: the organic screen's
        # distribution checks still run and an unavailable screen keeps the
        # candidate queued, so nothing unscreened can be fed.
        if eff["min_holders"] > 0 and holders > 0 and holders < eff["min_holders"]:
            reject("min_holders"); return None
        if eff["max_holders"] > 0 and holders > eff["max_holders"]:
            reject("max_holders"); return None
        # Renounced authorities: RugCheck returns the chain truth (null =
        # revoked).  Missing keys = shape failure, never a silent pass.
        if "mint_authority" not in rug or "freeze_authority" not in rug:
            reject("shape_missing:authorities"); return None
        mint_auth = rug.get("mint_authority")
        freeze_auth = rug.get("freeze_authority")
        if cf.require_renounced_mint and mint_auth:
            reject("not_renounced_mint"); return None
        if cf.require_renounced_freeze and freeze_auth:
            reject("not_renounced_freeze"); return None
        return Candidate(
            mint=mint,
            name=str(base.get("name") or "").strip(),
            symbol=str(base.get("symbol") or "").strip(),
            market_cap=mcap, liquidity=liq, holders=holders,
            swaps=swaps, volume=vol,
            volume_5m=vol_5m, swaps_5m=swaps_5m,
            price_change_1h=chg_1h, price_change_5m=chg_5m,
            renounced_mint=not bool(mint_auth),
            renounced_freeze=not bool(freeze_auth),
            exchange="pump_amm",
            creation_timestamp=created,
            open_timestamp=created,
            creator=str(rug.get("creator") or ""),
            reason="pulse_" + str(pair.get("dexId") or "pumpswap"),
            discovery_source=("pulse_" + str(
                (raw.get("_gecko") or {}).get("source") or "new_pool")),
            pool_owners=list(raw.get("_pool_owners") or []),
            live_metrics=raw.get("_gecko") or {},
        )

    @staticmethod
    def _best_pumpswap(pairs: list[dict]) -> Optional[dict]:
        """Best PumpSwap pair, preferring WSOL, else max USD liquidity.

        The pricing chain now supports non-WSOL quote legs, so discovery must
        not discard an xStock/WBTC/PUMP pool before the tape probe sees it.
        """
        best, best_key = None, (-1, -1.0)
        for p in pairs or []:
            try:
                if str(p.get("dexId") or "").lower() != "pumpswap":
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                q = str((p.get("quoteToken") or {}).get("address") or "")
                # A WSOL pool is always preferred: stable conversion and the
                # iter94 virtual-quote correction are exact there.
                key = (1 if q == _WSOL_MINT else 0, liq)
                if key > best_key:
                    best, best_key = p, key
            except (TypeError, ValueError):
                continue
        return best

    @staticmethod
    def _dust_sibling_reason(pairs: list[dict],
                             primary: Optional[dict]) -> str:
        """Sibling PumpSwap pool whose 1 h tape is a sub-dollar dust farm.

        2026-12-20 (TENEO): the token carried two PumpSwap pools.  The deep
        pool (8gVRZz, 281 SOL, $220k/h) had the real flow; the sibling
        (FduSZzn, 82 SOL, 17.7% of supply) churned 3,658 swaps/h for $846 =
        $0.23/ticket across thousands of fresh wallets, minting 4,500
        "holders" in 86 min.  200+ swaps/h at a sub-$0.50 average ticket on
        a non-primary PumpSwap pool is holder manufacture, not a market.
        """
        primary_addr = str((primary or {}).get("pairAddress") or "")
        for p in pairs or []:
            if not isinstance(p, dict):
                continue
            try:
                if str(p.get("dexId") or "").lower() != "pumpswap":
                    continue
                addr = str(p.get("pairAddress") or "")
                if not addr or addr == primary_addr:
                    continue
                tx = (p.get("txns") or {}).get("h1") or {}
                swaps = int(tx.get("buys") or 0) + int(tx.get("sells") or 0)
                if swaps < 200:
                    continue
                vol = float((p.get("volume") or {}).get("h1") or 0.0)
                avg = vol / swaps
                if avg < 0.50:
                    return f"dust_pool {addr[:8]} ${avg:.2f}"
            except (TypeError, ValueError, AttributeError):
                continue
        return ""

    # ── Multi-market plugin feed ─────────────────────────────────────────────
    # Every non-native market adapter (registered under backend/markets/<id>/)
    # runs through the SAME gates / probe / screen / forward contract.  The
    # native Pump.fun path above stays byte-identical when enabled_markets is
    # just ["pumpfun"] (the default).
    def _enabled_plugin_adapters(self) -> list:
        raw = getattr(self.config, "enabled_markets", None)
        if not raw:
            return []
        if isinstance(raw, str):
            ids = [s.strip() for s in raw.split(",") if s.strip()]
        else:
            ids = [str(s).strip() for s in raw if str(s).strip()]
        if not ids:
            return []
        try:
            from markets import list_markets
            registered = list_markets()
        except Exception as e:
            self._plugin_last_error = f"registry: {e}"
            return []
        want_all = any(x.lower() == "all" for x in ids)
        out = []
        for adapter in registered:
            mid = adapter.spec.id
            if mid == "pumpfun":
                continue  # native pipeline owns this path
            if not adapter.spec.supports_autofeed:
                continue
            if want_all or mid in ids:
                out.append(adapter)
        return out

    def _plugin_adapter_for(self, market_id: str):
        from markets import get_market
        return get_market(market_id)

    def _plugin_gate_reasons(self, pool) -> list[str]:
        """Cheap venue-neutral gates mirroring the native pulse gates.

        Every threshold comes from the pool market's currently effective
        (regime-scaled) gates, so each chain follows its own live conditions.
        """
        cf = self.config
        eff = self._plugin_effective_gates(getattr(pool, "market", "") or "")
        reasons: list[str] = []
        mcap = float(pool.market_cap_usd or 0.0)
        if mcap <= 0:
            reasons.append("no_mcap")
        elif mcap < float(eff.get("min_mcap_usd", cf.min_mcap_usd)):
            reasons.append("mcap_low")
        max_mcap = float(eff.get("max_mcap_usd", cf.max_mcap_usd or 0.0) or 0.0)
        if max_mcap > 0 and mcap > max_mcap:
            reasons.append("mcap_high")
        if float(pool.liquidity_usd or 0.0) < float(
                eff.get("min_liquidity_usd", cf.min_liquidity_usd)):
            reasons.append("liq_low")
        holders = int((pool.extra or {}).get("holders") or 0)
        min_holders = int(eff.get("min_holders", cf.min_holders) or 0)
        if min_holders and holders and holders < min_holders:
            reasons.append("holders_low")
        max_holders = int(eff.get("max_holders", cf.max_holders) or 0)
        if max_holders and holders and holders > max_holders:
            reasons.append("holders_high")
        if float(pool.volume_1h or 0.0) < float(
                eff.get("min_volume_usd", cf.min_volume_usd)):
            reasons.append("vol1h_low")
        if int(pool.swaps_1h or 0) < int(eff.get("min_swaps", cf.min_swaps)):
            reasons.append("swaps1h_low")
        v5 = float(eff.get("min_live_volume_5m_usd") or 0.0)
        s5 = int(eff.get("min_live_swaps_5m") or 0)
        if v5 > 0 and float(pool.volume_5m or 0.0) < v5:
            reasons.append("vol5m_low")
        if s5 > 0 and int(pool.swaps_5m or 0) < s5:
            reasons.append("swaps5m_low")
        max_1h = eff.get("max_price_change_1h_pct",
                         cf.max_price_change_1h_pct)
        if max_1h is not None and float(pool.price_change_1h or 0.0) > float(max_1h):
            reasons.append("chase_1h")
        max_5m = eff.get("max_price_change_5m_pct",
                         cf.max_price_change_5m_pct)
        if max_5m is not None and float(pool.price_change_5m or 0.0) > float(max_5m):
            reasons.append("chase_5m")
        min_1h = eff.get("min_price_change_1h_pct",
                         cf.min_price_change_1h_pct)
        if min_1h is not None and float(pool.price_change_1h or 0.0) < float(min_1h):
            reasons.append("momentum_1h_low")
        min_5m = eff.get("min_price_change_5m_pct",
                         cf.min_price_change_5m_pct)
        if min_5m is not None and float(pool.price_change_5m or 0.0) < float(min_5m):
            reasons.append("momentum_5m_low")
        max_h = float(eff.get(
            "pulse_max_token_age_hours",
            getattr(cf, "pulse_max_token_age_hours", 0)) or 0.0)
        age_s = (time.time() - float(pool.created_at or 0.0)) if pool.created_at else 0.0
        if max_h > 0 and age_s > max_h * 3600.0:
            reasons.append("too_old")
        min_age_min = float(eff.get(
            "min_migrated_age_minutes",
            getattr(cf, "min_migrated_age_minutes", 0)) or 0.0)
        if min_age_min > 0 and pool.created_at and age_s < min_age_min * 60.0:
            reasons.append("too_young")
        return reasons

    def _plugin_candidate(self, pool, features: dict) -> Candidate:
        ex = dict(pool.extra or {})
        feats = dict(features or {})
        return Candidate(
            mint=pool.mint,
            name=pool.name or pool.symbol,
            symbol=pool.symbol or "",
            market_cap=float(pool.market_cap_usd or pool.fdv_usd or 0.0),
            liquidity=float(pool.liquidity_usd or 0.0),
            holders=int(ex.get("holders") or 0),
            swaps=int(pool.swaps_1h or 0),
            volume=float(pool.volume_1h or 0.0),
            volume_5m=float(pool.volume_5m or 0.0),
            swaps_5m=int(pool.swaps_5m or 0),
            price_change_1h=float(pool.price_change_1h or 0.0),
            price_change_5m=float(pool.price_change_5m or 0.0),
            top10_pct=float(feats.get("top10_pct") or ex.get("top10_pct") or 0.0),
            rug_ratio=float(feats.get("rug_ratio") or 0.0),
            bundler_rate=float(feats.get("bundler_rate") or 0.0),
            insider_rate=float(feats.get("insider_rate") or 0.0),
            is_honeypot=bool(feats.get("is_honeypot") or ex.get("is_honeypot") or False),
            is_wash_trading=bool(feats.get("is_wash_trading") or False),
            buy_tax=float(feats.get("buy_tax") or ex.get("buy_tax") or 0.0),
            sell_tax=float(feats.get("sell_tax") or ex.get("sell_tax") or 0.0),
            renounced_mint=bool(feats.get(
                "renounced_mint", ex.get("renounced_mint", False))),
            renounced_freeze=bool(feats.get(
                "renounced_freeze", ex.get("renounced_freeze", False))),
            creator=str(ex.get("creator") or feats.get("creator") or ""),
            exchange=str(pool.dex or ""),
            launchpad_platform=str(pool.dex or ""),
            creation_timestamp=float(pool.created_at or 0.0),
            open_timestamp=float(pool.created_at or 0.0),
            pool_owners=[pool.pool] if pool.pool else [],
            reason=f"pulse_{pool.dex or pool.market}",
            discovery_source=pool.source or f"plugin_{pool.market}",
            verdict="",
            live_metrics={"probe": feats.get("probe", {}),
                          "screen": feats.get("screen", {})},
            market=pool.market,
            network=pool.network,
            pool_address=pool.pool,
            quote_symbol=pool.quote_symbol or "",
            dex=pool.dex or "",
            venue_extra=ex,
        )

    async def _plugin_tick(self):
        adapters = self._enabled_plugin_adapters()
        if not adapters:
            return
        now = time.time()
        self._plugin_last_tick = now
        # Refresh per-market conditions (throttled by auto_tune_refresh_seconds)
        # before evaluating any candidate; each adapter keeps its own snapshot.
        if self.config.auto_tune_enabled:
            try:
                await self._refresh_plugin_conditions(adapters)
            except Exception as e:
                logger.debug(f"[AutoFeed] plugin regime refresh failed: {e}")
        dedupe_s = max(1.0, float(self.config.dedupe_recent_hours or 0.0) * 3600.0)
        # Restart-safe duplicate guard for plugin markets: the DB corpus is
        # authoritative, unlike the in-memory _plugin_seen/_fed_mints maps
        # which are wiped on restart (a restart previously re-fed recent
        # EVM tokens whose recording rows already existed).
        recent_recorded = {
            str(m or "").lower() for m in self._recently_recorded_mints()
            if m}
        for key, ts in list(self._plugin_seen.items()):
            if now - ts > dedupe_s:
                self._plugin_seen.pop(key, None)
        for key, ts in list(self._feed_retry_after.items()):
            if float(ts or 0.0) <= now:
                self._feed_retry_after.pop(key, None)
        reject_retry = max(30.0, float(
            getattr(self.config, "plugin_reject_retry_seconds", 900.0) or 900.0))
        for key, (pool, ts) in list(self._plugin_pending.items()):
            if str(getattr(pool, "mint", "") or "").lower() in recent_recorded:
                self._plugin_pending.pop(key, None)
                self._plugin_seen[key] = now
                continue
            _eff_ttl = self._plugin_effective_gates(
                getattr(pool, "market", "") or "")
            ttl = float(_eff_ttl.get(
                "feed_candidate_ttl_seconds",
                self.config.feed_candidate_ttl_seconds) or 0.0)
            if ttl > 0 and now - ts > ttl:
                self._plugin_pending.pop(key, None)
                self._feed_retry_after[key] = now + reject_retry

        # Re-inject candidates whose async session spawn was refused (e.g.
        # mint_history_required on a fresh EVM pool) even if they no longer
        # appear on the rotating discovery board.  Bounded retries/age keep a
        # dead token from retrying forever; re-enrichment refreshes metrics.
        for key, (pool, first_ts, attempts) in list(self._plugin_retry_pools.items()):
            if str(getattr(pool, "mint", "") or "").lower() in recent_recorded:
                self._plugin_retry_pools.pop(key, None)
                self._plugin_seen[key] = now
                continue
            if now - first_ts > 3600.0 or attempts >= 12:
                self._plugin_retry_pools.pop(key, None)
                self._plugin_seen[key] = now
                continue
            if float(self._feed_retry_after.get(key, 0.0) or 0.0) > now:
                continue
            self._plugin_retry_pools.pop(key, None)
            if key in self._plugin_pending or key in self._plugin_seen:
                continue
            ex = getattr(pool, "extra", None)
            if isinstance(ex, dict):
                ex.pop("_enriched", None)
            self._plugin_pending[key] = (pool, now)
            self._plugin_tally["retried"] = self._plugin_tally.get("retried", 0) + 1

        # 0) discovery — one pass per enabled adapter
        for adapter in adapters:
            try:
                _disc_to = float(getattr(
                    self.config, "plugin_discover_timeout_seconds", 0.0) or 0.0)
                if _disc_to <= 0:
                    _disc_to = 45.0
                pools = await asyncio.wait_for(
                    adapter.discover(), timeout=_disc_to)
            except Exception as e:
                self._plugin_last_error = f"{adapter.spec.id} discover: {e}"
                logger.warning(f"[AutoFeed] market {adapter.spec.id} discover failed: {e}")
                continue
            added = 0
            for pool in pools or []:
                key = adapter.candidate_key(pool.mint)
                if key in self._plugin_pending or key in self._plugin_seen:
                    continue
                if str(getattr(pool, "mint", "") or "").lower() in recent_recorded:
                    self._plugin_seen[key] = now
                    continue
                if key in self._fed_mints and (now - self._fed_mints[key]) < dedupe_s:
                    continue
                if float(self._feed_retry_after.get(key, 0.0)) > now:
                    continue
                if len(self._plugin_pending) >= int(self.config.plugin_max_pending or 200):
                    break
                self._plugin_pending[key] = (pool, now)
                added += 1
            self.total_pulse_pools += len(pools or [])
            if added:
                self._plugin_tally[adapter.spec.id] = (
                    self._plugin_tally.get(adapter.spec.id, 0) + added)

        if not self._plugin_pending:
            return

        # 1) enrich + cheap gates (bounded per tick)
        budget = max(1, int(self.config.plugin_max_enrich_per_tick or 12))
        items = sorted(
            self._plugin_pending.items(),
            key=lambda kv: (-float(kv[1][0].volume_5m
                                   or kv[1][0].volume_1h or 0.0),
                            -float(kv[1][0].volume_1h
                                   or kv[1][0].market_cap_usd or 0.0)))
        for key, (pool, ts) in items:
            if budget <= 0:
                break
            if (pool.extra or {}).get("_enriched"):
                continue
            budget -= 1
            try:
                adapter = self._plugin_adapter_for(pool.market)
                enriched = await asyncio.wait_for(adapter.enrich(pool), timeout=20.0)
            except Exception as e:
                logger.debug(f"[AutoFeed] plugin enrich error {pool.market}/{pool.mint}: {e}")
                enriched = None
            if enriched is None:
                self._plugin_pending.pop(key, None)
                _fresh_oc = (str(getattr(pool, "source", "") or "")
                             .startswith("onchain_v4")
                             or bool((getattr(pool, "extra", None) or {})
                                     .get("_onchain_metrics")))
                self._feed_retry_after[key] = now + (
                    30.0 if _fresh_oc else reject_retry)
                feed_store.record_event(
                    pool.mint, "autofeed", "rejected", reason="enrich_unavailable",
                    symbol=pool.symbol, market=pool.market,
                    vector={"market": pool.market, "pool": pool.pool})
                continue
            reasons = self._plugin_gate_reasons(enriched)
            if reasons:
                self._plugin_pending.pop(key, None)
                _fresh_oc = (str(getattr(pool, "source", "") or "")
                             .startswith("onchain_v4")
                             or bool((getattr(pool, "extra", None) or {})
                                     .get("_onchain_metrics")))
                self._feed_retry_after[key] = now + (
                    30.0 if _fresh_oc else reject_retry)
                self._plugin_tally["rejected_gates"] = (
                    self._plugin_tally.get("rejected_gates", 0) + 1)
                feed_store.record_event(
                    enriched.mint, "autofeed", "rejected",
                    reason=",".join(reasons), symbol=enriched.symbol,
                    market_cap=enriched.market_cap_usd, market=enriched.market,
                    vector={"market": enriched.market, "pool": enriched.pool,
                            "reasons": reasons,
                            "metrics": {
                                "mcap": enriched.market_cap_usd,
                                "liq": enriched.liquidity_usd,
                                "vol1h": enriched.volume_1h,
                                "vol5m": enriched.volume_5m,
                                "swaps1h": enriched.swaps_1h,
                                "swaps5m": enriched.swaps_5m,
                                "pc1h": enriched.price_change_1h,
                                "pc5m": enriched.price_change_5m,
                                "holders": (enriched.extra or {}).get("holders"),
                                "age_h": ((now - enriched.created_at) / 3600.0
                                          if enriched.created_at else None),
                                "symbol": enriched.symbol,
                                "dex": enriched.dex,
                            }})
                continue
            enriched.extra["_enriched"] = True
            self._plugin_pending[key] = (enriched, ts)

        # 2) tape probe + holder/security screen (bounded per tick)
        retry_s = max(30.0, float(getattr(
            self.config, "tape_quality_retry_seconds", 90.0) or 90.0))
        ready = [(k, v[0]) for k, v in self._plugin_pending.items()
                 if (v[0].extra or {}).get("_enriched")
                 and float(self._plugin_retry_after.get(k, 0.0)) <= now]
        ready.sort(key=lambda kv: (-float(kv[1].volume_5m
                                          or kv[1].volume_1h or 0.0),
                                   -float(kv[1].volume_1h or 0.0)))
        probe_budget = max(1, int(getattr(
            self.config, "tape_quality_max_probes_per_tick", 6) or 6))
        passed: list[tuple[str, object, dict]] = []
        for key, pool in ready[:probe_budget]:
            try:
                adapter = self._plugin_adapter_for(pool.market)
                pv = await asyncio.wait_for(adapter.probe(pool, self.config), timeout=30.0)
            except Exception:
                pv = {"ok": False, "reason": "probe_unavailable", "features": {}}
            if not pv or not pv.get("ok", False):
                preason = str((pv or {}).get("reason") or "tape")
                if preason == "probe_unavailable":
                    # Transient (Gecko 429 / RPC blip): keep the candidate
                    # pending and retry after backoff — never lock a hot pool
                    # out for the full dedupe window.
                    self._plugin_retry_after[key] = time.time() + retry_s
                    self._plugin_tally["probe_unavailable"] = (
                        self._plugin_tally.get("probe_unavailable", 0) + 1)
                    feed_store.record_event(
                        pool.mint, "autofeed", "probe_unavailable",
                        reason=preason, symbol=pool.symbol,
                        market_cap=pool.market_cap_usd, market=pool.market,
                        vector={"market": pool.market, "pool": pool.pool})
                    continue
                self._plugin_pending.pop(key, None)
                _fresh_oc = (str(getattr(pool, "source", "") or "")
                             .startswith("onchain_v4")
                             or bool((getattr(pool, "extra", None) or {})
                                     .get("_onchain_metrics")))
                if preason == "unsupported_pool_interface":
                    self._plugin_seen[key] = now
                else:
                    self._feed_retry_after[key] = now + (
                        30.0 if _fresh_oc else reject_retry)
                self._plugin_tally["rejected_tape"] = (
                    self._plugin_tally.get("rejected_tape", 0) + 1)
                feed_store.record_event(
                    pool.mint, "autofeed", "rejected:tape",
                    reason=preason,
                    symbol=pool.symbol, market_cap=pool.market_cap_usd,
                    market=pool.market,
                    vector={"market": pool.market,
                            "probe": (pv or {}).get("features", {})})
                continue
            try:
                ok, sreason, sfeats = await asyncio.wait_for(
                    adapter.screen(pool, self.config), timeout=25.0)
            except Exception:
                ok, sreason, sfeats = False, "screen_unavailable", {}
            feats = dict(sfeats or {})
            feats["probe"] = pv.get("features", {})
            feats["screen"] = {"ok": bool(ok), "reason": str(sreason or "")}
            if not ok:
                if str(sreason) == "screen_unavailable":
                    self._plugin_retry_after[key] = time.time() + retry_s
                    self._plugin_tally["screen_unavailable"] = (
                        self._plugin_tally.get("screen_unavailable", 0) + 1)
                    feed_store.record_event(
                        pool.mint, "autofeed", "screen_unavailable",
                        reason="screen_unavailable", symbol=pool.symbol,
                        market_cap=pool.market_cap_usd, market=pool.market,
                        vector={"market": pool.market, "features": feats})
                    continue
                self._plugin_pending.pop(key, None)
                self._plugin_seen[key] = now
                self._plugin_tally["rejected_screen"] = (
                    self._plugin_tally.get("rejected_screen", 0) + 1)
                feed_store.record_event(
                    pool.mint, "autofeed", "rejected:screen",
                    reason=str(sreason or "screen"), symbol=pool.symbol,
                    market_cap=pool.market_cap_usd, market=pool.market,
                    vector={"market": pool.market, "features": feats})
                continue
            passed.append((key, pool, feats))

        # 3) forward to the SAME session dispatch as the native feed
        if not passed:
            return
        active = 0
        if self._active_count_fn is not None:
            try:
                active = int(await self._active_count_fn())
            except Exception:
                active = 0
        if active >= int(self.config.max_concurrent_feed):
            return
        market_fed_counts: dict[str, int] = {}
        for key, pool, feats in passed:
            if active >= int(self.config.max_concurrent_feed):
                break
            _eff = self._plugin_effective_gates(getattr(pool, "market", "") or "")
            _market = str(getattr(pool, "market", "") or "")
            _per_tick = max(1, int(
                _eff.get("max_feeds_per_tick", self.config.max_feeds_per_tick) or 1))
            if market_fed_counts.get(_market, 0) >= _per_tick:
                continue
            _cool_min = _eff.get("cooldown_after_feed_minutes")
            if _cool_min is None:
                _cool_min = self.config.cooldown_after_feed_minutes
            cooldown_ok = True
            if self._last_fed_at > 0 and float(_cool_min or 0.0) > 0:
                cooldown_ok = ((time.time() - self._last_fed_at) / 60.0 >=
                               float(_cool_min))
            if not cooldown_ok:
                continue
            if key in self._fed_mints and (time.time() - self._fed_mints[key]) < dedupe_s:
                continue
            if self._forward_fn is None:
                break
            cand = self._plugin_candidate(pool, feats)
            cand.verdict = "fed"
            # Remember the pool snapshot for note_spawn_refused (async
            # calibration refusal happens after this forward returns True).
            self._plugin_last_pool[key] = pool
            try:
                ok = await self._forward_fn(cand)
            except Exception as e:
                logger.warning(f"[AutoFeed] plugin forward error: {e}")
                ok = False
            self._plugin_pending.pop(key, None)
            self._plugin_seen[key] = time.time()
            if ok is False:
                cand.verdict = ""
                self._plugin_seen.pop(key, None)
                self.total_fed_not_started += 1
                feed_store.record_event(
                    cand.mint, "autofeed", "fed_not_started",
                    reason="not_started", symbol=cand.symbol,
                    market_cap=cand.market_cap, market=cand.market)
                continue
            self._fed_mints[key] = time.time()
            self.total_fed += 1
            self._last_fed_at = time.time()
            active += 1
            market_fed_counts[_market] = market_fed_counts.get(_market, 0) + 1
            self._plugin_tally["fed"] = self._plugin_tally.get("fed", 0) + 1
            feed_store.record_event(
                cand.mint, "autofeed", "fed",
                reason=cand.discovery_source or "plugin", symbol=cand.symbol,
                market_cap=cand.market_cap, market=cand.market,
                vector={"candidate": cand.to_dict()})
            logger.info(
                f"[AutoFeed] FED  ${cand.symbol}  mint={cand.mint} "
                f"market={cand.market} pool={cand.pool_address} "
                f"mcap=${cand.market_cap:.0f} liq=${cand.liquidity:.0f} "
                f"vol1h=${cand.volume:.0f}")

    def plugin_status(self) -> dict:
        per_market = {}
        for adapter in self._enabled_plugin_adapters():
            mid = str(adapter.spec.id)
            fn = getattr(adapter, "regime_snapshot", None)
            try:
                snap = fn(self.config) if callable(fn) else None
            except Exception:
                snap = None
            per_market[mid] = snap or {
                "conditions": self._plugin_conditions.get(mid),
                "regime": self._plugin_regimes.get(mid, {}),
                "effective_gates": self._plugin_effective_gates(mid),
            }
        return {
            "enabled_markets": list(getattr(self.config, "enabled_markets", []) or []),
            "pending": len(self._plugin_pending),
            "seen": len(self._plugin_seen),
            "last_tick": self._plugin_last_tick,
            "last_error": self._plugin_last_error,
            "tally": dict(self._plugin_tally),
            "market_regimes": per_market,
        }

    async def _tick(self):
        self.last_poll_at = time.time()
        # Refresh watch stats + RugCheck prefetch (bounded, one batch/tick).
        try:
            await self._pulse_refresh()
        except Exception as e:
            self._pulse_last_error = f"refresh: {e}"
            logger.warning(f"[AutoFeed] pulse refresh failed: {e}")
        rows = self._pulse_rows()
        if rows:
            logger.info(
                f"[AutoFeed] Pulse tick: ready={len(rows)} "
                f"watch={len(self._pulse_watch)}")
        if rows or self._pending_screen:
            await self._process_rows(rows)
        # Multi-market plugin loop (native Pump.fun path above is untouched;
        # enabled_markets defaults to ["pumpfun"] → no-op unless a market
        # adapter is explicitly enabled).
        if self._enabled_plugin_adapters():
            try:
                await self._plugin_tick()
            except Exception as e:
                self._plugin_last_error = f"tick: {e}"
                logger.warning(f"[AutoFeed] plugin tick failed: {e}")

    async def _process_rows(self, rows: list[dict]):
        """Parse + shape-report + dedup + rank + forward one batch of raw rows.

        Split out of `_tick` so tests can drive the full row pipeline (shape
        telemetry, dedup, ranking) without invoking the CLI.
        """
        total_parsed = 0
        new_count = 0
        new_cands: list[Candidate] = []
        _eff = self.effective_gates()
        _ttl_s = float(_eff.get("feed_candidate_ttl_seconds")
                       or self.config.feed_candidate_ttl_seconds or 0.0)
        _cooldown_min = float(_eff.get("cooldown_after_feed_minutes")
                              if _eff.get("cooldown_after_feed_minutes") is not None
                              else self.config.cooldown_after_feed_minutes)
        reject_tally: dict[str, int] = {}
        for row in rows:
            cand = self._to_candidate(row, reject_tally)
            if cand is None:
                continue
            total_parsed += 1
            # Dedup — never re-feed within sane age window
            existing = self._seen.get(cand.mint)
            if existing is not None:
                if existing.age_minutes < max(1.0, _cooldown_min):
                    continue
                # Re-parse after the cooldown: keep the ORIGINAL discovery
                # time so the feed TTL is honest about how long the token has
                # been waiting to start.
                cand.first_discovered = existing.first_discovered
                cand.first_seen = time.time()
                self._seen[cand.mint] = cand
                # Keep the queue entry's metrics fresh (same discovery age).
                if cand.mint in self._pending_screen:
                    self._pending_screen[cand.mint] = cand
                continue
            cand.first_seen = time.time()
            self._seen[cand.mint] = cand
            self.total_seen += 1
            new_count += 1
            new_cands.append(cand)

        # Shape report (fail-closed repair 2026-11-16): track WHY rows were
        # rejected and whether GMGN's response shape drifted.  A missing-field
        # row is a hard reject — if >50% of a tick's rows lack required fields
        # the API shape has drifted and the feed is fail-closed starving.
        field_missing = {k[len("_field_missing:"):]: v
                         for k, v in reject_tally.items() if k.startswith("_field_missing:")}
        reasons = {k: v for k, v in reject_tally.items() if not k.startswith("_field_missing:")}
        shape = {
            "ts": time.time(),
            "raw_rows": len(rows),
            "rows_rejected": len(rows) - total_parsed,
            "rows_missing_required": reasons.get("shape_missing", 0),
            "field_missing_counts": field_missing,
            "reject_reasons": reasons,
        }
        self._shape_report = shape
        self._shape_totals["raw_rows"] += len(rows)
        self._shape_totals["rows_missing_required"] += shape["rows_missing_required"]
        for k, v in reasons.items():
            self._reject_tally_total[k] = self._reject_tally_total.get(k, 0) + v
        if rows and shape["rows_missing_required"] / len(rows) > 0.5:
            logger.warning(
                f"[AutoFeed] SHAPE DRIFT: {shape['rows_missing_required']}/{len(rows)} rows missing "
                f"required fields {field_missing} — GMGN response shape changed; "
                f"feed is fail-closed and starving"
            )
        logger.info(
            f"[AutoFeed] Tick: raw={len(rows)} parsed={total_parsed} new={new_count} "
            f"rejected={shape['rows_rejected']}"
        )
        if rows and total_parsed == 0:
            # Gate starvation is distinct from shape drift: GMGN answered but
            # every row failed our (tightened) quality gates.  Loud so a
            # threshold that is too strict for the current regime is visible.
            logger.warning(
                f"[AutoFeed] GATE STARVATION: 0/{len(rows)} rows passed the "
                f"organic gates — {reasons}")

        new_cands = self._drop_blacklisted(new_cands, self._pending_screen)
        # The tripwire may have ruggled something we queued earlier this run.
        if self._pending_screen:
            self._drop_blacklisted(list(self._pending_screen.values()),
                                   self._pending_screen)
        if not new_cands and not self._pending_screen:
            return

        # Cooldown is evaluated after screening (below): it must gate FEEDING,
        # never the holder-forensics pass, otherwise every feed also delays
        # the pending queue by a minute.

        # Backpressure — `active_count_fn` is async (returns count of live traders).
        # Checked BEFORE the holder screen: spending a GMGN call for a token
        # that cannot start is waste (and risks the shared rate limit).
        if self._active_count_fn is not None:
            try:
                active = int(await self._active_count_fn())
            except Exception:
                active = 0
        else:
            active = 0
        if active >= self.config.max_concurrent_feed:
            for cand in new_cands:
                self._pending_screen[cand.mint] = cand
            return

        budget = max(1, min(
            int(_eff.get("max_feeds_per_tick")
                or self.config.max_feeds_per_tick),
            int(self.config.max_concurrent_feed) - active,
        ))

        # ── Rank BEFORE screening so the holder calls go to the best rows ──
        # Cheap quality proxy first (lower = cleaner), then the freshest
        # migration, then motion.  Volume-first ordering was the pump-chasing
        # bug: the 6-slot feed waited at the top of the volume list and fed
        # whatever was mid-manipulation when a slot freed.
        def _proxy(c: Candidate) -> float:
            return (2.0 * c.rug_ratio + c.bundler_rate
                    + 0.5 * c.top10_pct + 0.25 * c.rat_trader_rate)

        # ── Pending-screen queue ──────────────────────────────────────────
        # The trending list rotates every poll.  Releasing unscreened
        # candidates (the old behaviour) lost them before the per-tick holder
        # budget could reach them: only 4 profiles in 50 min despite 15
        # distinct candidates.  Every Tier0 survivor is kept here until it is
        # screened, fed, rejected, or TTL-expired.
        now = time.time()
        ttl_s = _ttl_s
        for mint, c in list(self._pending_screen.items()):
            if ttl_s > 0 and now - float(c.first_discovered or c.first_seen) > ttl_s:
                self._pending_screen.pop(mint, None)
                self._seen.pop(mint, None)
                self._tape_retry_after.pop(mint, None)
                self._tape_ok_until.pop(mint, None)
                self.total_dropped_stale += 1
        for c in new_cands:
            self._pending_screen[c.mint] = c

        # Rank by CURRENT traded volume first.  The old bundle-score-first
        # order spent the probe budget on quiet, clean-looking names while
        # high-volume movers sat unscreened — the user's exact complaint
        # (2026-12-06).  The tape probe + holder screen remain the quality
        # decision; `_proxy` is only the tie-break among equal-volume names.
        ordered = sorted(
            self._pending_screen.values(),
            key=lambda c: (-float(c.volume or 0.0), _proxy(c),
                           -c.open_timestamp))
        # Venue gate (2026-12-06): a non-WSOL-quoted PumpSwap pool cannot be
        # priced by this pipeline (zero-volume tape + no tick-0 calibration),
        # so never spend a holder-screen call — let alone a feed slot — on it.
        ordered = await self._filter_tradable_pools(ordered)

        # Probe rotation: recently unavailable mints move behind ready ones so
        # the per-tick budget keeps advancing through the queue.  Caches are
        # pruned to live pending candidates so they cannot grow without bound.
        now = time.time()
        self._tape_retry_after = {
            m: t for m, t in self._tape_retry_after.items()
            if t > now and m in self._pending_screen}
        self._tape_ok_until = {
            m: t for m, t in self._tape_ok_until.items()
            if t > now and m in self._pending_screen}
        if self.config.tape_quality_enabled:
            verified = [c for c in ordered
                        if self._tape_ok_until.get(c.mint, 0.0) > now]
            ready = [c for c in ordered
                     if self._tape_retry_after.get(c.mint, 0.0) <= now
                     and self._tape_ok_until.get(c.mint, 0.0) <= now]
            deferred = [c for c in ordered
                        if self._tape_retry_after.get(c.mint, 0.0) > now]
            ordered = verified + ready + deferred

        # ── Probe the next batch CONCURRENTLY ─────────────────────────────
        # Sequential 20 s probes made one tick take minutes and let candidates
        # expire in `_pending_screen` before they were ever checked (2026-12-06
        # live: 4 stale drops before the first feed).  Probe the per-tick batch
        # in parallel; the verdicts are then consumed in queue order below.
        probe_results: dict[str, object] = {}
        probe_batch: list[Candidate] = []
        if self.config.tape_quality_enabled:
            limit = max(1, int(self.config.tape_quality_max_probes_per_tick))
            for cand in ordered:
                if self._tape_retry_after.get(cand.mint, 0.0) > time.time():
                    continue
                if self._tape_ok_until.get(cand.mint, 0.0) > time.time():
                    continue
                if len(probe_batch) >= limit:
                    break
                probe_batch.append(cand)

            _quality_cfg = self.effective_quality_config()

            async def _probe_one(cand: Candidate):
                try:
                    import inspect
                    from market_quality import probe_market_quality
                    _kw = {}
                    try:
                        if "cfg" in inspect.signature(probe_market_quality).parameters:
                            _kw["cfg"] = _quality_cfg
                    except (TypeError, ValueError):
                        _kw = {}
                    return await asyncio.wait_for(
                        probe_market_quality(cand.mint, **_kw),
                        timeout=30.0)
                except Exception as e:
                    logger.debug(
                        f"[AutoFeed] tape probe error {cand.mint[:8]}…: {e}")
                    return None

            if probe_batch:
                verdicts = await asyncio.gather(
                    *(_probe_one(c) for c in probe_batch))
                probe_results = {c.mint: q for c, q in zip(probe_batch, verdicts)}

        # ── Organic holder forensics (Setuh / Padre-style) ────────────────
        # Hard bundle rules enforce; the composite score is logged in shadow
        # until its thresholds are fitted from the outcome loop.
        screened: list[tuple[Candidate, float, bool]] = []
        rejected_mints: set[str] = set()
        screen_fetches = 0
        for cand in ordered:
            if self.config.tape_quality_enabled:
                if self._tape_retry_after.get(cand.mint, 0.0) > time.time():
                    continue
                ok_until = self._tape_ok_until.get(cand.mint, 0.0)
                if ok_until <= time.time():
                    if cand.mint not in probe_results:
                        # Probe budget exhausted for this tick; keep it queued.
                        break
                    q = probe_results[cand.mint]
                    if q is None or q.verdict == "unavailable":
                        # Never feed an unverified tape.  Cool this mint down so
                        # a flaky RPC answer cannot starve the rest of the queue.
                        key = "probe_error" if q is None else ",".join(
                            q.reasons or ["unavailable"])
                        self._tape_unavailable_tally[key] = (
                            self._tape_unavailable_tally.get(key, 0) + 1)
                        logger.info(
                            f"[AutoFeed] TAPE UNAVAILABLE ${cand.symbol} "
                            f"mint={cand.mint[:8]}… reason={key}")
                        self._tape_retry_after[cand.mint] = (
                            time.time() + max(0.0, float(
                                self.config.tape_quality_retry_seconds)))
                        continue
                    if q.verdict == "reject":
                        # Hot-token sample truncation (2026-12-08): the probe
                        # scans the newest pool signatures inside a ~20 s
                        # budget.  On a pool doing >1k swaps/h that sample
                        # covers seconds and wrongly reports thin_tape /
                        # single_actor (RUMORS: 17 swaps in the sample, 23k
                        # tx/1h).  The candidate already passed the 1h
                        # aggregates, so sample-size reasons are not evidence
                        # of a dead tape; keep dust/top-wallet.
                        # 2026-12-13: no_motion_* joins the sample-artifact
                        # family — a truncated burst sample has no span to
                        # judge continuity on (evaluate_trades already skips
                        # the coverage rules there; a stale last print on a
                        # proven 1h mover is still a sample artifact).
                        _sample_only = all(
                            str(r).startswith(("thin_tape", "single_actor_tape",
                                                "no_motion_"))
                            for r in (q.reasons or ["unknown"]))
                        if (_sample_only and cand.swaps >= 1000):
                            logger.info(
                                f"[AutoFeed] TAPE SAMPLE OVERRIDE ${cand.symbol} "
                                f"mint={cand.mint[:8]}… reasons={q.reasons} "
                                f"(1h swaps={cand.swaps} vol=${cand.volume:.0f})")
                            self._tape_ok_until[cand.mint] = (
                                time.time() + max(0.0, float(
                                    self.config.tape_quality_pass_cache_seconds)))
                            # fall through to the organic screen
                        else:
                            self.total_rejected_tape += 1
                            cand.verdict = "rejected:tape"
                            rejected_mints.add(cand.mint)
                            for r in (q.reasons or ["unknown"]):
                                self._tape_reject_tally[r] = \
                                    self._tape_reject_tally.get(r, 0) + 1
                            logger.info(
                                f"[AutoFeed] TAPE REJECT ${cand.symbol} "
                                f"mint={cand.mint[:8]}… reasons={q.reasons} "
                                f"metrics={q.metrics}")
                            feed_store.record_event(
                                cand.mint, "autofeed", "rejected",
                                reason="tape:" + ",".join(q.reasons or []),
                                symbol=cand.symbol, market_cap=cand.market_cap,
                                vector={"candidate": cand.to_dict(),
                                        "tape_quality": q.metrics})
                            self._pending_screen.pop(cand.mint, None)
                            self._tape_ok_until.pop(cand.mint, None)
                            self._tape_retry_after.pop(cand.mint, None)
                            continue
                    if self._tape_ok_until.get(cand.mint, 0.0) <= time.time():
                        self._tape_ok_until[cand.mint] = (
                            time.time() + max(0.0, float(
                                self.config.tape_quality_pass_cache_seconds)))
            if self.config.organic_screen_enabled and screen_fetches >= max(
                    1, int(self.config.organic_screen_max_fetches_per_tick)):
                break
            if self.config.organic_screen_enabled:
                screen_fetches += 1
                try:
                    v = await asyncio.wait_for(
                        self.screen_candidate(
                            cand, creator=cand.creator,
                            pool_owners=set(cand.pool_owners or [])),
                        # holder index + per-holder chain augment
                        timeout=max(90.0, self.config.organic_screen_max_fetches_per_tick * 40.0),
                    )
                except Exception as e:
                    logger.debug(f"[AutoFeed] screen error {cand.mint[:8]}…: {e}")
                    v = None
                if v is not None and getattr(v, "verdict", "") == "reject":
                    self.total_rejected_screen += 1
                    cand.verdict = "rejected:screen"
                    rejected_mints.add(cand.mint)
                    for r in (v.reasons or ["unknown"]):
                        key = r.split("_x")[0] if "_x" in r else r
                        self._screen_reject_tally[key] = \
                            self._screen_reject_tally.get(key, 0) + 1
                    logger.info(
                        f"[AutoFeed] SCREEN REJECT ${cand.symbol} "
                        f"mint={cand.mint[:8]}… score={v.risk_score:.0f} "
                        f"reasons={v.reasons}"
                    )
                    feed_store.record_event(
                        cand.mint, "autofeed", "rejected",
                        reason=",".join(v.reasons or []),
                        symbol=cand.symbol, market_cap=cand.market_cap,
                        risk_score=float(v.risk_score or 0.0),
                        vector={"candidate": cand.to_dict(),
                                "screen": v.metrics, "source": v.source,
                                "screen_params": getattr(v, "params", {}) or {}})
                    # Keep it in `_seen` (negative cache) but never forward
                    # it, and never re-queue it for screening.
                    self._pending_screen.pop(cand.mint, None)
                    continue
                score = float(getattr(v, "risk_score", 0.0) or 0.0) if v else 0.0
                self._screen_scores[cand.mint] = score
                if v is None or getattr(v, "verdict", "") == "unavailable":
                    # FAIL-CLOSED (2026-12-08, user directive: the organic
                    # screen filters the rugs).  An unscreened token is never
                    # fed; keep it queued for a later tick.  A transient
                    # RugCheck/RPC outage must not become a rug exposure.
                    self.total_screen_unavailable += 1
                    self._screen_unavailable_tally[cand.mint] = (
                        self._screen_unavailable_tally.get(cand.mint, 0) + 1)
                    logger.debug(
                        f"[AutoFeed] SCREEN UNAVAILABLE ${cand.symbol} "
                        f"mint={cand.mint[:8]}… — kept queued")
                    continue
                self._pending_screen.pop(cand.mint, None)
                screened.append((cand, score, False))
            else:
                self._pending_screen.pop(cand.mint, None)
                screened.append((cand, 0.0, False))

        # Final rank: screened-and-known first, then holder risk, then the
        # freshest migration, then motion.  An `unavailable` profile must not
        # outrank a verified-clean one just because its score defaults to 0.
        screened.sort(key=lambda t: (t[2], t[1], -t[0].open_timestamp, -t[0].volume))

        cooldown_ok = True
        if self._last_fed_at > 0:
            cooldown_ok = ((time.time() - self._last_fed_at) / 60.0
                           >= _cooldown_min)

        fed_mints: set[str] = set()
        _dedupe_h = float(getattr(self.config, "dedupe_recent_hours", 0) or 0)
        _now = time.time()
        for cand, score, _unavail in screened:
            if not cooldown_ok:
                break
            if _dedupe_h > 0 and (_now - self._fed_mints.get(cand.mint, 0.0)) < _dedupe_h * 3600.0:
                continue
            if active >= self.config.max_concurrent_feed:
                break
            if len(fed_mints) >= budget:
                break
            if self._forward_fn is None:
                continue
            # Stale-candidate guard: if it waited past its TTL, the pump it was
            # selected for is over.  Do not start a session on a dead chase.
            waited = time.time() - float(cand.first_discovered or cand.first_seen)
            if _ttl_s > 0 and waited > _ttl_s:
                self.total_dropped_stale += 1
                cand.verdict = "dropped_stale"
                feed_store.record_event(
                    cand.mint, "autofeed", "dropped_stale",
                    reason=f"waited_{waited:.0f}s", symbol=cand.symbol,
                    market_cap=cand.market_cap, risk_score=score,
                    vector={"candidate": cand.to_dict()})
                self._seen.pop(cand.mint, None)
                continue
            # Mark before the push: `_autofeed_forward` serializes the
            # candidate for the WS panel, so the fed badge must already be set.
            cand.verdict = "fed"
            try:
                ok = await self._forward_fn(cand)
            except Exception as e:
                logger.warning(f"[AutoFeed] forward_fn error: {e}")
                cand.verdict = ""
                self._seen.pop(cand.mint, None)
                continue
            if ok is False:
                cand.verdict = ""
                # The backend refused / failed to start the session.  Do NOT
                # count it as fed (the old bug: 26 fed vs 7 recordings) and
                # release it so a later tick can retry after the cooldown.
                self.total_fed_not_started += 1
                reason = "not_started"
                self._fed_not_started_tally[reason] = \
                    self._fed_not_started_tally.get(reason, 0) + 1
                feed_store.record_event(
                    cand.mint, "autofeed", "fed_not_started",
                    reason=reason, symbol=cand.symbol, market_cap=cand.market_cap,
                    risk_score=score, vector={"candidate": cand.to_dict()})
                self._seen.pop(cand.mint, None)
                # Do not re-hit the spawn path every tick: retry after the
                # configured backoff (the mint may still accrue history).
                self._feed_retry_after[cand.mint] = (
                    time.time() + max(30.0, float(
                        self.config.feed_retry_seconds or 0.0)))
                continue
            fed_mints.add(cand.mint)
            self._fed_mints[cand.mint] = time.time()
            self.total_fed += 1
            self._last_fed_at = time.time()
            feed_store.record_event(
                cand.mint, "autofeed", "fed",
                reason=(cand.discovery_source
                        or ("organic_screen" if self.config.organic_screen_enabled
                            else "gate_only")),
                symbol=cand.symbol, market_cap=cand.market_cap,
                risk_score=score, vector={"candidate": cand.to_dict()})
            logger.info(
                f"[AutoFeed] FED  ${cand.symbol}  mint={cand.mint[:8]}… "
                f"src={cand.discovery_source or 'legacy'} "
                f"mcap=${cand.market_cap:.0f} liq=${cand.liquidity:.0f} "
                f"holders={cand.holders} vol1h=${cand.volume:.0f} "
                f"swaps1h={cand.swaps} risk={score:.0f}"
            )
            active += 1

        # Candidates the concurrency cap / per-tick budget kept out of this
        # tick stay in the pending-screen queue (not dropped): the next tick
        # can feed the best of them.  Screen-rejected mints are never
        # re-queued (the negative verdict is authoritative for the cooldown).
        for cand, _score, _unavail in screened:
            if cand.mint not in fed_mints and cand.mint not in rejected_mints:
                self._pending_screen[cand.mint] = cand

        # Drop stale tracked candidates from `_seen` cache
        if len(self._seen) > 200:
            self._seen = {k: v for k, v in self._seen.items() if v.age_minutes < 60}
        if len(self._screen_scores) > 500:
            self._screen_scores = dict(list(self._screen_scores.items())[-200:])

    # ── Async spawn outcomes (main.py callback) ─────────────────────────────

    def note_spawn_refused(self, mint: str, reason: str = "not_started") -> None:
        """Release a mint whose detached session spawn was REFUSED/FAILED.

        `_autofeed_forward` returns True when the spawn is enqueued, so a
        later calibration refusal (`mint_history_required` on a brand-new
        token) or a capacity failure used to leave the mint booked as fed for
        `dedupe_recent_hours`.  Releasing it lets the pulse re-emit the same
        token after it has accrued enough pre-session tape for a per-coin
        calibration — WITHOUT ever falling back to population/default
        parameters (the live V2 spawn still refuses those).  Retry is bounded
        by `feed_retry_seconds`, so a token with no recoverable history
        cannot turn into a per-tick chain-walk storm.

        NOTE (vs the 2026-12-04 parallel-branch spec): that version kept
        `_fed_mints` for 6 h to avoid retry storms; this build RELEASES the
        mint with a backoff because the pulse now feeds very fresh
        migrations, and a 6 h lockout would skip exactly the tokens whose
        pre-session tape only just became sufficient for mintcal.
        """
        mint = str(mint or "").strip()
        if not mint:
            return
        self.total_fed_not_started += 1
        # Stable tally key (`mint_history_required source=…` → the reason
        # class), never the per-token detail string.
        reason_key = str(reason or "not_started").split()[0][:80]
        self._fed_not_started_tally[reason_key] = (
            self._fed_not_started_tally.get(reason_key, 0) + 1)
        self.total_fed = max(0, self.total_fed - 1)
        self._fed_mints.pop(mint, None)
        self._seen.pop(mint, None)
        self._screen_scores.pop(mint, None)
        # Plugin markets use namespaced keys (market:mint); release them too.
        self._plugin_seen.pop(mint, None)
        pending_entry = self._plugin_pending.pop(mint, None)
        pool = None
        if isinstance(pending_entry, tuple) and pending_entry:
            pool = pending_entry[0]
        if pool is None:
            pool = self._plugin_last_pool.pop(mint, None)
        if pool is not None:
            prev = self._plugin_retry_pools.get(mint)
            first_ts = float(prev[1]) if prev else time.time()
            attempts = int(prev[2]) if prev else 0
            self._plugin_retry_pools[mint] = (pool, first_ts, attempts + 1)
        retry = max(30.0, float(self.config.feed_retry_seconds or 0.0))
        self._feed_retry_after[mint] = time.time() + retry
        entry = self._pulse_watch.get(mint)
        if entry is not None:
            entry["next_refresh"] = self._feed_retry_after[mint]
        if self._last_fed_at > 0:
            self._last_fed_at = 0.0      # the failed feed must not hold the cooldown
        # Plugin keys are namespaced "market:0x…"; log the real mint so
        # feed_events joins (outcomes/audits) match by token address.
        if ":" in mint and not mint.startswith("0x"):
            ev_market, ev_mint = mint.split(":", 1)
        else:
            ev_market, ev_mint = "pumpfun", mint
        feed_store.record_event(
            ev_mint, "autofeed", "fed_not_started", reason=reason_key,
            market=ev_market, vector={"retry_after_s": retry})
        logger.info(
            f"[AutoFeed] RELEASED {mint[:8]}… ({reason_key}) — "
            f"retry in {retry:.0f}s")

    # Back-compat alias (main.py used the older name during the 2026-12-08
    # rollout; both call sites now use `note_spawn_refused`).
    note_spawn_failure = note_spawn_refused

    # ── Snapshot (REST/WS UI) ────────────────────────────────────────────────

    def _tape_motion_snapshot(self) -> dict:
        q = self.effective_quality_config()
        return {
            "bucket_seconds": q.motion_bucket_seconds,
            "min_bucket_coverage": q.motion_min_bucket_coverage,
            "max_quiet_bucket_run": q.motion_max_quiet_bucket_run,
            "max_recency_seconds": q.motion_max_recency_seconds,
            "min_span_seconds": q.motion_min_span_seconds,
            "min_swaps": q.min_swaps,
            "min_unique_traders": q.min_unique_traders,
            "min_buy_volume_share": q.min_buy_volume_share,
            "min_median_trade_sol": q.min_median_trade_sol,
            "max_dust_share": q.max_dust_share,
            "max_top_wallet_volume_share": q.max_top_wallet_volume_share,
            "lookback_seconds": q.lookback_seconds,
        }

    def snapshot(self) -> dict:
        per_market_adaptive: dict = {}
        for adapter in self._enabled_plugin_adapters():
            mid = str(adapter.spec.id)
            fn = getattr(adapter, "regime_snapshot", None)
            try:
                snap = fn(self.config) if callable(fn) else None
            except Exception:
                snap = None
            if not snap:
                snap = {
                    "conditions": self._plugin_conditions.get(mid),
                    "regime": self._plugin_regimes.get(mid, {}),
                    "effective_gates": self._plugin_effective_gates(mid),
                    "effective_probe": {},
                    "effective_screen": {},
                }
            if not snap.get("conditions") and self._plugin_conditions.get(mid):
                snap["conditions"] = self._plugin_conditions.get(mid)
            if not snap.get("regime") and self._plugin_regimes.get(mid):
                snap["regime"] = self._plugin_regimes.get(mid)
            per_market_adaptive[mid] = snap
        _native_on = self._native_market_enabled()
        _primary_adapt = (next(iter(per_market_adaptive.values()), {})
                          if not _native_on else {})
        _adaptive_gates = (_primary_adapt.get("effective_gates")
                           if _primary_adapt else None)
        return {
            "enabled":   self.config.enabled,
            "is_running": self.is_running(),
            "discovery_source": "pulse (GeckoTerminal new_pools + PumpPortal)",
            # Legacy GMGN UI fields: kept for schema compatibility, but the
            # feed is GMGN-free since 2026-12-08.
            "cli_version": "retired",
            "cli_command": "pulse",
            "cli_configured": True,
            "pulse_discovery_enabled": self.config.pulse_discovery_enabled,
            "pulse_poll_seconds": self.config.pulse_poll_seconds,
            "pulse_refresh_seconds": self.config.pulse_refresh_seconds,
            "pulse_watch_hours": self.config.pulse_watch_hours,
            "pulse_watch": len(self._pulse_watch),
            "pulse_max_watch": self.config.pulse_max_watch,
            "pulse_watch_persist": bool(
                getattr(self.config, "pulse_watch_persist", True)),
            "pulse_watch_restored": int(getattr(self, "_pulse_restored", 0)),
            "pulse_last_poll_at": self._pulse_last_poll_at,
            "pulse_last_backfill_at": self._pulse_last_backfill_at,
            "pulse_last_error": self._pulse_last_error,
            "pulse_source_tally": dict(self._pulse_source_tally),
            "pulse_gate_tally": dict(self._pulse_gate_tally),
            "pulse_min_unique_traders_1h": self.config.pulse_min_unique_traders_1h,
            "pulse_direct_pool_min_age_hours": self.config.pulse_direct_pool_min_age_hours,
            # Current-flow (5 m) gate: 0 = derived from the effective 1 h
            # floors (÷12); the resolved floors are reported alongside.
            "min_live_volume_5m_usd": self.config.min_live_volume_5m_usd,
            "min_live_swaps_5m": self.config.min_live_swaps_5m,
            "effective_min_volume_5m_usd": self.live_flow_floor_5m()[0],
            "effective_min_swaps_5m": self.live_flow_floor_5m()[1],
            "total_pulse_pools": self.total_pulse_pools,
            "total_pulse_backfill": self.total_pulse_backfill,
            "total_pulse_emitted": self.total_pulse_emitted,
            "poll_seconds": self.config.poll_seconds,
            "interval":  self.config.interval,
            "platforms": [s.strip() for s in (self.config.platforms or "").split(",") if s.strip()],
            "exclude_mints": [s.strip() for s in (self.config.exclude_mints or "").split(",") if s.strip()],
            "min_mcap_usd": self.config.min_mcap_usd,
            "max_mcap_usd": self.config.max_mcap_usd,
            "min_liquidity_usd": self.config.min_liquidity_usd,
            "min_holders": self.config.min_holders,
            "max_holders": self.config.max_holders,
            "min_smart_degen_count": self.config.min_smart_degen_count,
            "min_volume_usd": self.config.min_volume_usd,
            "min_swaps": self.config.min_swaps,
            "live_min_volume_usd": self.config.live_min_volume_usd,
            "live_min_swaps": self.config.live_min_swaps,
            "spike_ratio_max": self.config.spike_ratio_max,
            "order_by": self.config.order_by,
            "require_migration_exchange": self.config.require_migration_exchange,
            "migration_exchanges": [s.strip() for s in (self.config.migration_exchanges or "").split(",") if s.strip()],
            "max_top10_holder_rate": self.config.max_top10_holder_rate,
            "max_rug_ratio": self.config.max_rug_ratio,
            "max_bundler_rate": self.config.max_bundler_rate,
            "max_insider_rate": self.config.max_insider_rate,
            "max_rat_trader_rate": self.config.max_rat_trader_rate,
            "max_entrapment_ratio": self.config.max_entrapment_ratio,
            "max_bot_degen_rate": self.config.max_bot_degen_rate,
            # Optional extended risk gates (fail-closed repair 2026-11-16)
            "max_dev_team_hold_rate": self.config.max_dev_team_hold_rate,
            "max_top70_sniper_hold_rate": self.config.max_top70_sniper_hold_rate,
            "max_twitter_create_token_count": self.config.max_twitter_create_token_count,
            "reject_cto_flag": self.config.reject_cto_flag,
            "max_buy_sell_tax_pct": self.config.max_buy_sell_tax_pct,
            "require_renounced_mint": self.config.require_renounced_mint,
            "require_renounced_freeze": self.config.require_renounced_freeze,
            "reject_wash_trading": self.config.reject_wash_trading,
            "reject_honeypot": self.config.reject_honeypot,
            "require_has_social": self.config.require_has_social,
            "max_created_age": self.config.max_created_age,
            "min_migrated_age_minutes": self.config.min_migrated_age_minutes,
            "max_migrated_age_minutes": self.config.max_migrated_age_minutes,
            "max_price_change_1h_pct": self.config.max_price_change_1h_pct,
            "max_price_change_5m_pct": self.config.max_price_change_5m_pct,
            "max_concurrent_feed": self.config.max_concurrent_feed,
            "max_feeds_per_tick": self.config.max_feeds_per_tick,
            "feed_candidate_ttl_seconds": self.config.feed_candidate_ttl_seconds,
            "cooldown_after_feed_minutes": self.config.cooldown_after_feed_minutes,
            # Graduation-frontier mcap (the live floor target), for the UI.
            "grad_mcap_usd": (
                GRAD_MCAP_USD_PER_SOL * float((self._market_conditions or {})["sol_usd"])
                if (self._native_market_enabled()
                    and (self._market_conditions or {}).get("sol_usd")) else None),
            # Organic holder forensics (Setuh / Padre-style bundle checks)
            "organic_screen": self._screen.snapshot(),
            "total_rejected_screen": self.total_rejected_screen,
            "total_screen_unavailable": self.total_screen_unavailable,
            "screen_unavailable_tally": dict(self._screen_unavailable_tally),
            "total_rejected_tape": self.total_rejected_tape,
            "tape_reject_tally": dict(self._tape_reject_tally),
            "tape_unavailable_tally": dict(self._tape_unavailable_tally),
            "tape_quality_enabled": self.config.tape_quality_enabled,
            "tape_quality_max_probes_per_tick": self.config.tape_quality_max_probes_per_tick,
            # Continuity / order-flow probe config — regime-scaled live.
            "tape_motion": self._tape_motion_snapshot(),
            "effective_tape_config": (
                asdict(self.effective_quality_config())
                if _native_on or not _primary_adapt
                else _primary_adapt.get("effective_probe", {})),
            "migration_discovery_enabled": self.config.migration_discovery_enabled,
            "total_migration_events": self.total_migration_events,
            "last_migration_event_at": self.last_migration_event_at,
            "completed_trenches_enabled": False,   # retired with GMGN
            "total_trenches_seen": self.total_trenches_seen,
            "total_trenches_queued": self.total_trenches_queued,
            "last_trenches_error": self.last_trenches_error,
            "total_fed_not_started": self.total_fed_not_started,
            "feed_retry_seconds": self.config.feed_retry_seconds,
            "total_dropped_stale": self.total_dropped_stale,
            "total_dropped_blacklist": self.total_dropped_blacklist,
            "total_dropped_recorded": self.total_dropped_recorded,
            "total_dropped_non_sol": self.total_dropped_non_sol,
            "mcap_floor_frac": self.config.mcap_floor_frac,
            "setuh_tiers_enabled": self.config.setuh_tiers_enabled,
            "setuh_soon_min_smart_degen_count": self.config.setuh_soon_min_smart_degen_count,
            "setuh_migrated_min_smart_degen_count": self.config.setuh_migrated_min_smart_degen_count,
            "screen_reject_tally": dict(self._screen_reject_tally),
            "fed_not_started_tally": dict(self._fed_not_started_tally),
            # Auto-tune block — conditions, effective gates, and provenance
            "auto_tune_enabled": self.config.auto_tune_enabled,
            "auto_tune_refresh_seconds": self.config.auto_tune_refresh_seconds,
            "auto_tune_mcap_grad_discount": self.config.auto_tune_mcap_grad_discount,
            "market_conditions": (
                self._market_conditions if _native_on or not _primary_adapt
                else _primary_adapt.get("conditions")),
            "regime": (
                (self._last_regime or (
                    market_regime.compute_regime(self._market_conditions)
                    if self._market_conditions else {}))
                if _native_on or not _primary_adapt
                else _primary_adapt.get("regime", {})),
            "effective_gates": (
                self.effective_gates() if _native_on or not _primary_adapt
                else (_adaptive_gates or self.effective_gates())),
            "effective_screen": (
                self._screen_config().to_dict()
                if _native_on or not _primary_adapt
                else _primary_adapt.get("effective_screen", {})),
            "market_regimes": per_market_adaptive,
            "plugin_conditions": dict(self._plugin_conditions),
            "launch_rate_current": self._current_launch_rate(),
            "launch_rate_baseline": self._launch_rate_baseline,
            "launch_rate_samples": len(self._launch_samples),
            "last_tune_at": self._last_tune_at,
            "tune_history": self._tune_history[-10:],
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "total_seen": self.total_seen,
            "total_fed":  self.total_fed,
            "active_tracked": len(self._seen),
            "pending_screen": len(self._pending_screen),
            "pending_candidates": [c.to_dict() for c in
                                   list(self._pending_screen.values())[:10]],
            "recent_candidates": [c.to_dict() for c in list(self._seen.values())[-10:]],
            # Shape/health telemetry (fail-closed repair 2026-11-16)
            "last_shape_report": self._shape_report,
            "shape_totals": dict(self._shape_totals),
            "reject_tally_total": dict(self._reject_tally_total),
        }
