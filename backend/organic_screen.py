"""
Organic screen — on-chain holder/cluster forensics for AutoFeed candidates.

Implements the four bundle checks from Setuh's "Memecoin Blueprint Day 2"
(holder distribution, funding source, SOL-balance similarity, wallet
clustering/fresh wallets) plus the launch-window / co-buy checks that
Padre/Terminal-style terminals surface as "bundled launch".

Data path (2026-12-08, GMGN retired)
------------------------------------
Raw holder rows: RugCheck's public `/report` (`topHolders` + `totalHolders`
+ `creator` + `mintAuthority`/`freezeAuthority`, no key).  The old free-RPC
`getTokenLargestAccounts` head is dead (403/429 on every public endpoint), so
RugCheck is the indexer — but ONLY as raw data: its `insider` flags and risk
score are discarded.

Chain augment (always ours): `getSignaturesForAddress` gives each token
account's first-buy time and each wallet's birth; `getTransaction` on a young
wallet's oldest signature gives the funding parent.  `getMultipleAccounts`
fills the SOL balances (and filters LP/PDA vaults via the system-owned test).

Every threshold (top1/top10, clusters, funders, fresh wallets, launch window,
dev share, union cap) is computed by `evaluate_holders`.  No third-party
INDICATOR reaches a verdict (user directive 2026-11-28).

The screen is FAIL-CLOSED in the feed: a `holder_data_unavailable` verdict
leaves the candidate queued and it is never fed unscreened.

Everything here is a pure function of the holder rows + config so it can be
unit-tested offline.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, asdict
from typing import Awaitable, Callable, Optional

import feed_store
import rate_limiter as rl

logger = logging.getLogger("organic_screen")

# Tags that mark a wallet as part of the manipulation complex.
FLAG_TAGS = ("bundler", "sniper", "rat_trader", "bot", "sniper_bot")
# A shared CEX withdrawal hot wallet is NOT a bundle: thousands of unrelated
# users are funded from Coinbase/Kraken/etc.  Only address-level funders count.
EXCHANGE_FUNDER_TOKENS = (
    "coinbase", "kraken", "binance", "okx", "bybit", "kucoin", "gate",
    "mexc", "bitget", "crypto.com", "fixedfloat", "changenow", "simpleswap",
    "robinhood", "revolut", "bitfinex", "htx", "upbit", "bithumb",
)
# Only supply-moving manipulation tags are hard rejects; "sniper" alone is
# common on every launch and is handled by the score.
HARD_FLAG_TAGS = ("bundler", "rat_trader", "bot")


@dataclass
class ScreenConfig:
    enabled: bool = True
    # Hard rules (enforced unless enforce_hard=False)
    enforce_hard: bool = True
    # Composite score: logged in shadow by default (enforce_score=False).
    enforce_score: bool = False
    score_threshold: float = 70.0

    # ── Setuh's exact thresholds (Day 2: Bundles) ──────────────────────────
    # "never buy anything where somebody is holding 4%" (top holder, LP
    # excluded); "four to five percent clusters [are] really not that bad"
    # vs "multiple different wallets holding 6% clusters" = bad; identical
    # top-10 holdings (2.5/2.5/2.5) = "stay away immediately"; all top
    # holders at ~1 SOL = bundle; all funded from the same place = bundle.
    #
    # 2026-12-06 policy (user directive: "I am fine with slightly clustered /
    # bundled as long as it doesn't govern the entire price dynamics"):
    # a SINGLE coordination fingerprint up to 22% of supply is allowed; what
    # rejects is a coordinated complex that TOGETHER controls the float
    # (`union_cluster_max_supply`, computed over the top-20 window) or one
    # holder/dev that can single-handedly move price.  The old 15% caps
    # rejected 15.1-17.6% clusters — measured benign for these tapes: all 14
    # fed rug tapes had cluster supplies ≤15% and were pump-apex dumps, so
    # the bundle caps were costing feed volume without preventing rugs.
    max_top1_pct: float = 0.10            # price-control: single holder >10%
    max_top10_pct: float = 0.50           # (no Setuh number; safety net)
    dominant_cluster_supply: float = 0.22  # one fingerprint may hold ≤22%
    # Axiom translation (user config 2026-12-08): Dev Holding % Max = 12,
    # Insiders % Max = 10.  Axiom's holder table excludes the mint creator's
    # bag from the public float (its "dev 0%" rows while the creator wallet
    # holds 38% on-chain, e.g. Poppy) — we mirror that by excluding the
    # creator's row from the distribution and evaluating it separately.
    max_dev_hold_pct: float = 0.12        # dev >12% is a dump risk
    # 2026-12-08 market audit: Poppy's Axiom row showed dev 0% while its mint
    # creator wallet held 38.44% on-chain — that bag dumped the token -82% and
    # drained liquidity within 20 min.  The raw creator holding is
    # authoritative; do NOT hide it behind Axiom's display.
    exclude_creator_holdings: bool = False
    max_insider_supply_pct: float = 0.10  # launch-window co-buy supply ≤10%
    # Axiom "100% bundle" translation: share of the visible top-10 holders
    # that belong to ANY coordination fingerprint (identical / similar
    # balance / shared funder / launch-window).  A launched bundle keeps its
    # wallets in the top 10 even when the supply per wallet is small; an
    # organic table has a few flagged wallets, not 8-10 of 10.
    max_bundle_holder_share: float = 0.80
    # 2026-12-24 feed-rate relaxation (user directive): holder-count alone
    # rejected dust clusters whose combined supply could not move the price
    # (SC 3.7%, QSOLC 12.1%, JUNE 18.9% union).  The bundle-holder-share test
    # only fires when the union coordination supply is also material — at
    # least this share (reference anchor 0.22 = the single-fingerprint cap).
    # 0 disables the floor (legacy membership-only behavior).
    bundle_holder_min_supply: float = 0.0
    # Young-token dispersed-bundle heuristic (2026-12-08): a 10-minute-old
    # token with thousands of holders whose top-10 is <5% is a bundled launch
    # that has already dispersed (BITCAT: 3,733 holders in 13 min, top10 3%).
    young_bundle_max_age_hours: float = 2.0
    young_bundle_top10_max: float = 0.05
    young_bundle_min_holders: int = 1000
    identical_min_holders: int = 3        # 2.5/2.5/2.5 = "stay away immediately"
    identical_rel_tol: float = 0.02

    # ── Uniform-bag fingerprint (2026-12-20, NCAA) ─────────────────────────
    # A bundled launch distributes near-equal SMALL bags across many wallets.
    # NCAA: 18 of 19 top holders at 0.78-1.07% while entry times spanned 18
    # min and SOL balances 0.6-15.6 — organic buying cannot produce equal
    # TOKEN amounts from unequal SOL at different prices.  The old 2%
    # identical tolerance only chained triples; this widens the "equal bag"
    # notion to a band and feeds the union / top-10 share test (Axiom "100%
    # bundle"), not a new supply cap.  0 disables.
    uniform_bag_min_holders: int = 6
    uniform_bag_rel_tol: float = 0.40
    uniform_bag_min_pct: float = 0.002    # ignore dust below 0.2%
    uniform_bag_max_pct: float = 0.02     # bags are small; whales are not bags

    # ── Setuh check 2: funding source ─────────────────────────────────────
    funder_cluster_min: int = 3           # >=3 holders from one funder ...
    # 2026-12-06 consistency: same 22% single-fingerprint bound as
    # identical/balance/launch/fresh.  The 35% UNION cap remains the actual
    # price-control test; 15-20% shared funding is a slight cluster allowed
    # by the user directive.
    funder_cluster_max_supply: float = 0.22
    funding_burst_window_s: float = 600.0
    funding_burst_min: int = 3            # >=3 funded inside 10 min
    # ── Setuh check 3: SOL-balance similarity ─────────────────────────────
    # 2026-12-20 (TENEO): 1% / 5 SOL was blind to funded bot wallets at
    # 7-10.5 SOL (top-10 balances 6.89-10.50; two exactly 10.48074735 →
    # bundle_holders_9/10).  Historical audit: 3 of 592 fed profiles flip
    # (TENEO, CSM, QOGE) and all three are rugs (-95% / dead).  2% / 25 SOL
    # keeps the fingerprint tight while seeing funded clusters.
    balance_cluster_min: int = 3
    balance_rel_tol: float = 0.02
    balance_max_sol: float = 25.0
    # ── Setuh check 4 / launch bundle ─────────────────────────────────────
    launch_window_s: float = 60.0
    launch_bundle_min: int = 4
    launch_bundle_max_supply: float = 0.22
    # ── Fresh wallets ─────────────────────────────────────────────────────
    fresh_min_pct: float = 0.015          # each fresh wallet holds >=1.5%
    fresh_min_count: int = 4              # "a fuck ton of leaves" in the top 10
    fresh_max_supply: float = 0.22
    # ── Union cluster (price control) ─────────────────────────────────────
    # The price-control test: the UNION of every qualified coordination group
    # (identical / balance / funder / launch / fresh) over the top-20 holders,
    # each wallet counted once.  Individual fingerprints below the cap are
    # fine; a coordinated complex above `union_cluster_max_supply` can dump
    # enough of the float to own the price dynamic — rejected.
    union_cluster_window: int = 20
    union_cluster_max_supply: float = 0.35
    # ── Aged-token scaling: on a week-old token the top holders are
    # legitimately recent wallets and accumulated whales, so the dominance
    # limits relax further.  Coordination evidence stays score-only at every
    # age; cluster dominance tightens slightly (aged supply is more settled).
    aged_token_hours: float = 24.0
    aged_top1_pct: float = 0.10
    aged_top10_pct: float = 0.65
    aged_dominant_cluster_supply: float = 0.25
    aged_fresh_min_count: int = 6
    aged_fresh_max_supply: float = 0.25
    aged_union_cluster_max_supply: float = 0.40

    # ── Data path ─────────────────────────────────────────────────────────
    require_holder_data: bool = False
    # Durable reject memory (2026-12-10, TOWN): a token the screen rejected
    # stays rejected for this many hours even if its launch cohort later
    # sells out of the visible top-20 and a fresh snapshot would pass.
    # The screen has no memory of its own (organic_profiles is a 10-min
    # cache overwritten by the next pass); the append-only feed_events
    # ledger is the memory.  0 disables.  Memory-hit rejects do not extend
    # the window (they are excluded from the lookup).
    reject_memory_hours: float = 24.0
    # 2026-11-28: GMGN's precomputed indicators are out of the filter; the
    # chain reader is primary.  GMGN holder rows remain available as an
    # availability fallback (they carry the same primitives precomputed).
    allow_gmgn_fallback: bool = True
    holder_limit: int = 100
    max_fetches_per_tick: int = 3
    fetch_timeout_s: float = 50.0
    # GMGN's per-IP budget banned after ~4 rapid holder calls (2026-11-27
    # probe); one call per tick + a 5 s floor stays inside it.
    min_seconds_between_calls: float = 5.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScreenVerdict:
    mint: str
    verdict: str = "unavailable"          # pass | reject | unavailable | error
    risk_score: float = 0.0
    reasons: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    source: str = ""                      # gmgn | rpc | cache | ""
    payload: dict = field(default_factory=dict)
    hard_reject: bool = False
    # Threshold fingerprint that produced this verdict.  Persisted on the
    # feed event so reject memory survives config changes correctly: a
    # prior reject blocks only while the current params still match.
    params: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


# ── holder-row normalisation ────────────────────────────────────────────────

def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def normalise_holders(rows: list[dict], creator: str = "") -> list[dict]:
    """GMGN holder rows → canonical rows, pool/vault rows removed.

    A pool/vault row is any row carrying an `exchange` venue tag (GMGN tags
    the LP/vault account with the DEX) or `addr_type == 2`.  Everything else
    is a wallet holding the token.
    """
    out: list[dict] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        owner = (r.get("address") or "").strip()
        if not owner:
            continue
        pct = _f(r.get("amount_percentage"))
        # GMGN sometimes returns percent, sometimes fraction.
        if pct > 1.5:
            pct = pct / 100.0
        if pct < 0:
            pct = 0.0
        exchange = (r.get("exchange") or "").strip()
        addr_type = _i(r.get("addr_type"), 0)
        if exchange or addr_type == 2:
            continue                          # LP / vault / AMM account
        nt = r.get("native_transfer") or {}
        if not isinstance(nt, dict):
            nt = {}
        tags = []
        for k in ("tags", "maker_token_tags"):
            v = r.get(k)
            if isinstance(v, list):
                tags.extend(str(x).lower() for x in v)
        out.append({
            "owner": owner,
            "token_account": (r.get("account_address") or "").strip(),
            "pct": pct,
            "sol": _f(r.get("native_balance")) / 1e9,
            "is_new": bool(r.get("is_new")),
            "tags": tags,
            "funder": (nt.get("from_address") or "").strip(),
            "funder_name": (nt.get("name") or "").strip(),
            "funded_at": _f(nt.get("timestamp")),
            "start_holding_at": _f(r.get("start_holding_at")),
            "buy_count": _i(r.get("buy_tx_count_cur")),
            "is_creator": bool(creator) and owner == creator,
        })
    return out


def _cluster_by(values: list[float], rel_tol: float) -> list[list[int]]:
    """Group indices whose values are within rel_tol of the cluster anchor."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    clusters: list[list[int]] = []
    for i in order:
        v = values[i]
        if clusters:
            anchor = values[clusters[-1][0]]
            if anchor > 0 and abs(v - anchor) / anchor <= rel_tol:
                clusters[-1].append(i)
                continue
            if anchor == 0 and v == 0:
                clusters[-1].append(i)
                continue
        clusters.append([i])
    return clusters


# ── pure verdict (Setuh checks) ─────────────────────────────────────────────

def evaluate_holders(
    holders: list[dict],
    *,
    creator: str = "",
    cfg: Optional[ScreenConfig] = None,
    token_age_minutes: Optional[float] = None,
    total_holders: int = 0,
) -> tuple[str, list[str], dict, float]:
    """(verdict, reasons, metrics, risk_score 0-100) from canonical holders.

    Policy (user directive 2026-11-28): SOME bundling is fine.  Coordination
    fingerprints (identical holdings, shared funders, funding bursts, similar
    SOL balances, launch-window co-buys, fresh-wallet clusters) are EVIDENCE
    that feeds the risk score — they are not, by themselves, rejections.  A
    candidate is rejected only when:
      * a coordination cluster (or the top holders) CONTROLS a dominant share
        of the supply, or
      * a single holder is dominant, or
      * the dev holds dominance-level supply, or
      * the composite score crosses the (opt-in) enforce threshold.
    Fake/mechanical volume is the tape tripwire's job (post-feed).
    `holders` must already be normalised (pool rows removed).
    Missing/empty data returns `unavailable` (never a silent pass).
    """
    cfg = cfg or ScreenConfig()
    aged = (token_age_minutes is not None
            and token_age_minutes > cfg.aged_token_hours * 60.0)
    all_hs = [h for h in holders if h.get("pct", 0) > 0]
    creator_rows = [h for h in all_hs if h.get("is_creator")]
    if cfg.exclude_creator_holdings:
        hs = [h for h in all_hs if not h.get("is_creator")]
    else:
        hs = list(all_hs)
    hs.sort(key=lambda h: -h["pct"])
    top = hs[:10]
    reasons: list[str] = []
    metrics: dict = {"holders": len(hs), "top10": len(top), "aged": aged,
                     "total_holders": int(total_holders or 0),
                     "creator_pct": round(sum(h["pct"] for h in creator_rows), 6)}

    if not all_hs:
        return "unavailable", ["no_holders"], metrics, 0.0
    if not hs:
        # Every observed holder is the creator: no public float to trade.
        return "reject", ["creator_only_float"], metrics, 100.0

    max_top1 = cfg.aged_top1_pct if aged else cfg.max_top1_pct
    max_top10 = cfg.aged_top10_pct if aged else cfg.max_top10_pct
    fresh_min = cfg.aged_fresh_min_count if aged else cfg.fresh_min_count
    fresh_supply_cap = cfg.aged_fresh_max_supply if aged else cfg.fresh_max_supply
    cluster_cap = (cfg.aged_dominant_cluster_supply if aged
                   else cfg.dominant_cluster_supply)
    top1 = top[0]["pct"]
    top10_sum = sum(h["pct"] for h in top)
    metrics["top1_pct"] = round(top1, 6)
    metrics["top10_pct"] = round(top10_sum, 6)
    if top1 > max_top1:
        reasons.append(f"top1_{top1*100:.1f}pct")     # Setuh: >4% = avoid
    if top10_sum > max_top10:
        reasons.append(f"top10_{top10_sum*100:.1f}pct")
    # Young + mass of equal small holders + tiny top10 = a bundled launch that
    # already dispersed (the bundle wallets are below the top-20 window).
    if (not aged and token_age_minutes is not None
            and cfg.young_bundle_max_age_hours > 0
            and token_age_minutes <= cfg.young_bundle_max_age_hours * 60.0
            and int(total_holders or 0) >= cfg.young_bundle_min_holders
            and top10_sum < cfg.young_bundle_top10_max):
        reasons.append(
            f"dispersed_bundle_{total_holders}holders_top10_{top10_sum*100:.1f}pct")

    # ── coordination fingerprints (evidence, not rejections) ──────────────
    # identical holdings (Setuh: 2.5/2.5/2.5/2.5)
    pcts = [h["pct"] for h in top]
    ident_clusters = [c for c in _cluster_by(pcts, cfg.identical_rel_tol)
                      if len(c) >= cfg.identical_min_holders]
    identical_max = max((len(c) for c in ident_clusters), default=0)
    identical_supply = max((sum(top[i]["pct"] for i in c)
                            for c in ident_clusters), default=0.0)
    metrics["identical_cluster"] = identical_max
    metrics["identical_supply"] = round(identical_supply, 6)
    # 2026-12-02: identical holdings are evidence only — a small identical
    # cluster is allowed; the dominant-cluster supply cap rejects control.
    # (was: reasons.append, which rejected any 3 identical holdings)

    # uniform small bags (2026-12-20, NCAA): many near-equal small holdings
    # spread across the top window.  Organic buying produces a spread; equal
    # TOKEN amounts despite different entry times/SOL balances is a
    # distribution (bundle) fingerprint and joins the coordination sets.
    bag_pool = [h for h in top
                if cfg.uniform_bag_min_pct <= h["pct"] <= cfg.uniform_bag_max_pct]
    bag_max, bag_supply = 0, 0.0
    bag_owners: set[str] = set()
    if cfg.uniform_bag_min_holders > 0 \
            and len(bag_pool) >= cfg.uniform_bag_min_holders:
        bag_pcts = [h["pct"] for h in bag_pool]
        for c in _cluster_by(bag_pcts, cfg.uniform_bag_rel_tol):
            if len(c) >= cfg.uniform_bag_min_holders:
                bag_max = max(bag_max, len(c))
                bag_supply = max(bag_supply,
                                 sum(bag_pool[i]["pct"] for i in c))
                bag_owners.update(bag_pool[i]["owner"] for i in c)
    metrics["uniform_bag_cluster"] = bag_max
    metrics["uniform_bag_supply"] = round(bag_supply, 6)

    # SOL-balance similarity (Setuh: 1 SOL / 1 SOL / 1 SOL)
    with_sol = [h for h in top if h["sol"] > 0]
    bal_max, bal_supply = 0, 0.0
    if len(with_sol) >= cfg.balance_cluster_min:
        sols = [h["sol"] for h in with_sol]
        for c in (c for c in _cluster_by(sols, cfg.balance_rel_tol)
                  if len(c) >= cfg.balance_cluster_min):
            if min(sols[i] for i in c) <= cfg.balance_max_sol:
                supply = sum(with_sol[i]["pct"] for i in c)
                bal_supply = max(bal_supply, supply)
                bal_max = max(bal_max, len(c))
    metrics["similar_balance_cluster"] = bal_max
    metrics["similar_balance_supply"] = round(bal_supply, 6)
    # 2026-12-02: balance clusters are evidence only (supply gate is the
    # dominant-cluster cap below).  (was: reject at >2% supply)

    # funding-source clusters (Setuh: all funded from the same place)
    by_funder: dict[str, list[dict]] = {}
    for h in top:
        if not h.get("funder"):
            continue
        fname = (h.get("funder_name") or "").lower()
        if any(tok in fname for tok in EXCHANGE_FUNDER_TOKENS):
            continue                       # CEX hot wallet, not a cluster
        by_funder.setdefault(h["funder"], []).append(h)
    funder_max, funder_supply = 0, 0.0
    for funder, group in by_funder.items():
        if len(group) < 2:
            continue          # a single wallet is not a funding CLUSTER
        supply = sum(g["pct"] for g in group)
        funder_max = max(funder_max, len(group))
        funder_supply = max(funder_supply, supply)
    metrics["funder_cluster_max"] = funder_max
    metrics["funder_cluster_supply"] = round(funder_supply, 6)
    if funder_max >= cfg.funder_cluster_min             and funder_supply > cfg.funder_cluster_max_supply:
        reasons.append(f"shared_funder_x{funder_max}_{funder_supply*100:.1f}pct")

    # funding burst: several wallets funded inside one short window
    ts = sorted(h["funded_at"] for h in top if h["funded_at"] > 0)
    burst_max, j = 0, 0
    for i in range(len(ts)):
        while ts[i] - ts[j] > cfg.funding_burst_window_s:
            j += 1
        burst_max = max(burst_max, i - j + 1)
    metrics["funding_burst"] = burst_max          # evidence-only: Setuh's
    # funded-by reject requires the SAME SOURCE (+ time), not time alone

    # launch-window co-buys (same-second/same-slot buys)
    starts = sorted(h["start_holding_at"] for h in top if h["start_holding_at"] > 0)
    launch_supply, launch_max = 0.0, 0
    if starts:
        t0 = starts[0]
        window = [h for h in top
                  if h["start_holding_at"] > 0
                  and h["start_holding_at"] - t0 <= cfg.launch_window_s]
        launch_max = len(window)
        launch_supply = sum(h["pct"] for h in window)
    metrics["launch_window_holders"] = launch_max
    metrics["launch_window_supply"] = round(launch_supply, 6)
    metrics["insider_supply"] = round(launch_supply, 6)
    if launch_max >= cfg.launch_bundle_min \
            and launch_supply > cfg.launch_bundle_max_supply:
        reasons.append(f"launch_bundle_x{launch_max}_{launch_supply*100:.1f}pct")
    # Axiom "Insiders % max 10": the launch-window co-buy supply (creator
    # excluded) above 10% is an insider-controlled float.
    if cfg.max_insider_supply_pct is not None \
            and cfg.max_insider_supply_pct > 0 \
            and launch_supply > cfg.max_insider_supply_pct:
        reasons.append(f"insiders_{launch_supply*100:.1f}pct")

    # fresh wallets (Setuh: "leaves" in the top 10)
    fresh = [h for h in top
             if (h["is_new"] or "fresh_wallet" in h["tags"])
             and h["pct"] >= cfg.fresh_min_pct]
    fresh_supply = sum(h["pct"] for h in fresh)
    metrics["fresh_wallets"] = len(fresh)
    metrics["fresh_supply"] = round(fresh_supply, 6)
    # 2026-12-02: a handful of fresh wallets is fine; only the cluster's
    # SUPPLY SHARE gates (fresh_supply cap + dominant-cluster cap).
    # (was: reasons.append on count >= fresh_min regardless of supply)
    if fresh_supply > fresh_supply_cap:
        reasons.append(f"fresh_supply_{fresh_supply*100:.1f}pct")

    # dev holding: the creator's bag is excluded from the float by default
    # (Axiom semantics).  When included, the max-dev gate applies.
    dev_pct = sum(h["pct"] for h in creator_rows)
    if not dev_pct and creator and not cfg.exclude_creator_holdings:
        dev_pct = max((h["pct"] for h in hs if h["owner"] == creator), default=0.0)
    metrics["dev_pct"] = round(dev_pct, 6)
    if not cfg.exclude_creator_holdings and dev_pct > cfg.max_dev_hold_pct:
        reasons.append(f"dev_hold_{dev_pct*100:.1f}pct")

    # ── Setuh cluster cap: any ONE coordination cluster >6% of supply ──────
    # ("multiple different wallets holding 6% clusters ... going to build up")
    clusters: list[tuple[str, float]] = []
    if identical_max >= cfg.identical_min_holders:
        clusters.append(("identical", identical_supply))
    if cfg.uniform_bag_min_holders > 0 \
            and bag_max >= cfg.uniform_bag_min_holders:
        clusters.append(("uniform", bag_supply))
    if bal_max >= cfg.balance_cluster_min:
        clusters.append(("balances", bal_supply))
    if funder_max >= cfg.funder_cluster_min:
        clusters.append(("funder", funder_supply))
    if launch_max >= cfg.launch_bundle_min:
        clusters.append(("launch", launch_supply))
    if len(fresh) >= fresh_min:
        clusters.append(("fresh", fresh_supply))
    dom_kind, dom_supply = max(clusters, key=lambda t: t[1], default=("", 0.0))
    metrics["dominant_cluster"] = dom_kind
    metrics["dominant_cluster_supply"] = round(dom_supply, 6)
    if dom_supply > cluster_cap:
        reasons.append(
            f"bundle_cluster_{dom_kind}_{dom_supply*100:.1f}pct")

    # ── Union cluster: does the coordinated complex CONTROL the float? ────
    # User policy 2026-12-06: a single small fingerprint is acceptable; what
    # is not acceptable is a coordinated complex that can dump enough supply
    # to own the price dynamic.  Union over the top-N window (default 20 —
    # a bundle can sit just below the top 10), each wallet counted once.
    win = hs[:max(0, int(cfg.union_cluster_window))]
    union_owners: set[str] = set()
    if win:
        # identical holdings
        w_pcts = [h["pct"] for h in win]
        for c in _cluster_by(w_pcts, cfg.identical_rel_tol):
            if len(c) >= cfg.identical_min_holders:
                union_owners.update(win[i]["owner"] for i in c)
        # uniform small bags (2026-12-20, NCAA): scoped to the visible top-10
        # the bundle-share test reads; graded tails below it are not bags.
        if bag_owners:
            union_owners.update(bag_owners)
        # similar SOL balances
        w_sol = [h for h in win if h["sol"] > 0]
        if len(w_sol) >= cfg.balance_cluster_min:
            sols = [h["sol"] for h in w_sol]
            for c in _cluster_by(sols, cfg.balance_rel_tol):
                if len(c) >= cfg.balance_cluster_min \
                        and min(sols[i] for i in c) <= cfg.balance_max_sol:
                    union_owners.update(w_sol[i]["owner"] for i in c)
        # shared funder
        w_by_funder: dict[str, list[dict]] = {}
        for h in win:
            if not h.get("funder"):
                continue
            fname = (h.get("funder_name") or "").lower()
            if any(tok in fname for tok in EXCHANGE_FUNDER_TOKENS):
                continue
            w_by_funder.setdefault(h["funder"], []).append(h)
        for group in w_by_funder.values():
            if len(group) >= cfg.funder_cluster_min:
                union_owners.update(g["owner"] for g in group)
        # launch-window co-buys
        w_starts = sorted(h["start_holding_at"] for h in win
                          if h["start_holding_at"] > 0)
        if w_starts:
            w0 = w_starts[0]
            w_launch = [h for h in win
                        if h["start_holding_at"] > 0
                        and h["start_holding_at"] - w0 <= cfg.launch_window_s]
            if len(w_launch) >= cfg.launch_bundle_min:
                union_owners.update(h["owner"] for h in w_launch)
        # fresh wallets
        w_fresh = [h for h in win
                   if (h["is_new"] or "fresh_wallet" in h["tags"])
                   and h["pct"] >= cfg.fresh_min_pct]
        if len(w_fresh) >= fresh_min:
            union_owners.update(h["owner"] for h in w_fresh)
    union_supply = sum(h["pct"] for h in win if h["owner"] in union_owners)
    union_cap = (cfg.aged_union_cluster_max_supply if aged
                 else cfg.union_cluster_max_supply)
    metrics["union_cluster_members"] = len(union_owners)
    metrics["union_cluster_supply"] = round(union_supply, 6)
    metrics["union_cluster_max_supply"] = union_cap
    if union_supply > union_cap:
        reasons.append(
            f"bundle_union_{len(union_owners)}x_{union_supply*100:.1f}pct")
    # Bundle-holder share (Axiom "100% bundle"): fraction of the visible
    # top-10 wallets inside any coordination set.  RWA 10/10 same funder,
    # UBF 10/10 launch-window, BITCAT 8/10 equal-balance; Poppy/RUMORS 2/10.
    # 2026-12-24: the membership count only gates when the coordinated supply
    # union is material (>= bundle_holder_min_supply) — a dust cluster of
    # tiny launch wallets cannot own the price dynamic.
    if top and cfg.max_bundle_holder_share is not None \
            and cfg.max_bundle_holder_share > 0:
        _top_in = sum(1 for h in top if h["owner"] in union_owners)
        _share = _top_in / len(top)
        _min_supply = float(getattr(cfg, "bundle_holder_min_supply", 0.0) or 0.0)
        metrics["bundle_holder_share"] = round(_share, 4)
        if len(top) >= 5 and _share >= cfg.max_bundle_holder_share \
                and union_supply >= _min_supply:
            reasons.append(f"bundle_holders_{_top_in}/{len(top)}")

    # dev dominance (Setuh: a dev can only naturally buy 3-4%).  Skipped when
    # the creator bag is excluded from the float (Axiom semantics).
    if not cfg.exclude_creator_holdings and dev_pct > cfg.max_dev_hold_pct:
        reasons.append(f"dev_hold_{dev_pct*100:.1f}pct")

    # ── composite risk score (0 = clean, 100 = controlled) ────────────────
    def ratio(v, limit):
        return min(1.0, v / limit) if limit > 0 else 0.0
    score_funder = funder_supply if funder_max >= 2 else 0.0
    score_launch = launch_supply if launch_max >= 2 else 0.0
    score = 100.0 * (
        0.18 * ratio(top1, max_top1)
        + 0.12 * ratio(top10_sum, max_top10)
        + 0.20 * ratio(max(dom_supply, score_funder), cluster_cap)
        + 0.12 * ratio(fresh_supply, fresh_supply_cap)
        + 0.13 * ratio(score_launch, cfg.launch_bundle_max_supply)
        + 0.10 * ratio(identical_supply, cluster_cap)
        + 0.15 * ratio(union_supply, union_cap)
    )
    if bal_max >= cfg.balance_cluster_min:
        score = min(100.0, score + 10.0)
    if burst_max >= cfg.funding_burst_min:
        score = min(100.0, score + 5.0)
    metrics["fresh_min"] = fresh_min
    metrics["fresh_supply_cap"] = fresh_supply_cap
    metrics["cluster_cap"] = cluster_cap
    metrics["risk_score"] = round(score, 1)

    hard = bool(reasons)
    verdict = "reject" if (hard and cfg.enforce_hard) else "pass"
    if not hard and score >= cfg.score_threshold and cfg.enforce_score:
        verdict = "reject"
        reasons.append(f"score_{score:.0f}")
    return verdict, reasons, metrics, score


# ── RugCheck holder index (GMGN replacement, 2026-12-08) ────────────────────
#
# The free public Solana RPCs no longer serve `getTokenLargestAccounts`
# (publicnode 403 "indexed requests require a personal token", mainnet-beta
# 429 per-method, ankr 403), so the Tier-2 chain head is dead in production.
# RugCheck's public report API is the raw-holder INDEXER that replaces GMGN:
# it returns the top-20 token accounts plus `totalHolders`, `creator`,
# `mintAuthority` and `freezeAuthority` in ~0.1-0.3 s with no key.
#
# User directive (2026-11-28) still holds: NO third-party INDICATOR may reach
# a verdict.  RugCheck's own risk score/flags are ignored; every threshold
# (top1/top10, clusters, funders, fresh wallets, launch window, dev share) is
# recomputed by `evaluate_holders` from the raw rows + our own chain augment.

RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
_RUGCHECK_CACHE_TTL_S = 90.0
_RUGCHECK_MIN_INTERVAL_S = 0.25
_RUGCHECK_CACHE_MAX = 64
_rugcheck_cache: dict[str, tuple[float, dict]] = {}
_rugcheck_lock: Optional[asyncio.Lock] = None
_rugcheck_last_call: float = 0.0


def _rugcheck_guard() -> asyncio.Lock:
    global _rugcheck_lock
    if _rugcheck_lock is None:
        _rugcheck_lock = asyncio.Lock()
    return _rugcheck_lock


async def rugcheck_report(mint: str, *, ttl_s: float = _RUGCHECK_CACHE_TTL_S,
                          force: bool = False) -> Optional[dict]:
    """Raw RugCheck report (cached).  Never raises; None on failure.

    Used both by the organic screen (holder rows) and by the feed's pulse
    candidate builder (totalHolders / creator / mint+freeze authority), so a
    candidate that reaches the feed does not cost a duplicate indexer call.
    """
    import aiohttp

    global _rugcheck_last_call
    now = time.time()
    cached = _rugcheck_cache.get(mint)
    if not force and cached is not None and now - cached[0] <= ttl_s:
        return cached[1]
    async with _rugcheck_guard():
        wait = _RUGCHECK_MIN_INTERVAL_S - (time.monotonic() - _rugcheck_last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _rugcheck_last_call = time.monotonic()
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(
                        RUGCHECK_URL.format(mint=mint),
                        headers={"Accept": "application/json"}) as r:
                    if r.status != 200:
                        logger.debug(
                            f"[OrganicScreen] rugcheck {mint[:8]}… HTTP {r.status}")
                        return None
                    data = await r.json(content_type=None)
        except Exception as e:
            logger.debug(f"[OrganicScreen] rugcheck {mint[:8]}… failed: {e}")
            return None
    if not isinstance(data, dict) or not data.get("mint"):
        return None
    # Bound the cache: newest 64 reports (~10 MB worst case).
    if len(_rugcheck_cache) >= _RUGCHECK_CACHE_MAX:
        for k, _ in sorted(_rugcheck_cache.items(), key=lambda kv: kv[1][0])[
                :len(_rugcheck_cache) - _RUGCHECK_CACHE_MAX + 1]:
            _rugcheck_cache.pop(k, None)
    _rugcheck_cache[mint] = (time.time(), data)
    return data


def normalise_rugcheck_holders(report: Optional[dict], *,
                               creator: str = "",
                               exclude_owners: Optional[set[str]] = None,
                               limit: int = 20) -> list[dict]:
    """RugCheck ``topHolders`` → canonical rows (raw data only).

    RugCheck returns percentages 0-100 and both the token-account `address`
    and the wallet `owner`.  LP/pool vault rows are excluded by owner match
    against the mint's pool addresses (DexScreener), and by the caller's
    system-owned filter on SOL balances.  RugCheck's `insider` flag is
    discarded — our own chain augment recomputes freshness/funding.
    """
    if not report:
        return []
    exclude = {str(x) for x in (exclude_owners or set()) if x}
    out: list[dict] = []
    for r in report.get("topHolders") or []:
        try:
            owner = str(r.get("owner") or "").strip()
            if not owner or owner in exclude:
                continue
            pct = _f(r.get("pct")) / 100.0        # RugCheck is 0-100
            if pct <= 0:
                continue
            out.append({
                "owner": owner,
                "token_account": str(r.get("address") or "").strip(),
                "pct": min(pct, 1.0),
                "sol": 0.0,
                "is_new": False,
                "tags": [],
                "funder": "",
                "funder_name": "",
                "funded_at": 0.0,
                "start_holding_at": 0.0,
                "buy_count": 0,
                "is_creator": bool(creator) and owner == creator,
            })
        except Exception:
            continue
    out.sort(key=lambda h: -h["pct"])
    return out[:max(1, int(limit))]


async def fetch_rugcheck_holders(mint: str, creator: str = "",
                                 exclude_owners: Optional[set[str]] = None,
                                 limit: int = 20,
                                 call=None) -> list[dict]:
    """Raw holder rows from RugCheck + wallet SOL balances from RPC.

    One indexer call + one `getMultipleAccounts` call.  The same system-owned
    test the RPC reader used keeps LP/PDA vaults out of "top holders"; if the
    balance read fails the rows are still usable (the balance-similarity
    fingerprint is simply skipped: `evaluate_holders` filters sol == 0).
    """
    report = await rugcheck_report(mint)
    rows = normalise_rugcheck_holders(
        report, creator=creator, exclude_owners=exclude_owners, limit=limit)
    if not rows:
        return []
    try:
        import aiohttp
        if call is None:
            call = _default_rpc_call()
        owners = list(dict.fromkeys(h["owner"] for h in rows))
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)) as s:
            bals = await call(s, "getMultipleAccounts",
                              [owners, {"encoding": "jsonParsed"}])
            vals = (bals or {}).get("value") or []
            system_owned: set[str] = set()
            got_any = False
            for ow, a in zip(owners, vals):
                if not a:
                    continue
                got_any = True
                try:
                    if a.get("owner") == "11111111111111111111111111111111":
                        system_owned.add(ow)
                except Exception:
                    pass
                try:
                    for h in rows:
                        if h["owner"] == ow:
                            h["sol"] = float(a.get("lamports") or 0) / 1e9
                except Exception:
                    pass
            if got_any and system_owned:
                rows = [h for h in rows if h["owner"] in system_owned]
    except Exception as e:
        logger.debug(f"[OrganicScreen] rugcheck balances failed: {e}")
    rows.sort(key=lambda h: -h["pct"])
    return rows[:max(1, int(limit))]


# ── GMGN fetch (legacy) ─────────────────────────────────────────────────────
#
# Retired from the live feed path (2026-12-08).  Kept only for the parser's
# unit tests and for an explicit `cli_runner` injection; AutoFeed no longer
# wires a GMGN CLI runner, so this path is unreachable in production.

RunnerFn = Callable[[list[str]], Awaitable[Optional[dict]]]
RpcReaderFn = Callable[[str, str], Awaitable[list[dict]]]


def _default_rpc_call():
    """RPC caller backed by mint_chain_history's endpoint pool.

    Reusing that pool gives the screen the same failover + health cooldowns
    the calibration chain walks use (public RPCs 403/429 legs are cooled down
    instead of retried every call).
    """
    from mint_chain_history import _EndpointPool, _RPC_FAILED, _rpc_call, _SOLANA_RPCS

    pool = _EndpointPool(_SOLANA_RPCS, min_interval=0.08)

    async def call(session, method, params):
        res = await _rpc_call(session, pool, method, params)
        return None if res is _RPC_FAILED else res

    return call


async def fetch_rpc_holders(mint: str, creator: str = "",
                            limit: int = 12,
                            call=None) -> list[dict]:
    """Read every Setuh-check primitive straight from the chain.

    This is the PRIMARY holder source (user directive 2026-11-28: no GMGN
    indicators in the filter).  Bounded to ~30 RPC calls:
      4   largest accounts + supply + token-account owners + owner lamports
      2/h first-buy time (token account) + wallet birth (owner signatures)
      1/h funding parent (getTransaction) for FRESH wallets only
    `call` is injectable for tests; production uses the shared endpoint pool.
    Public RPCs only; never raises (returns [] on failure).
    """
    import aiohttp

    if call is None:
        call = _default_rpc_call()

    # Public RPCs throttle hard (mainnet-beta + publicnode both 429 under the
    # backend's own load).  Retry the HEAD of the read with backoff before
    # giving up; per-holder calls degrade gracefully instead (distribution /
    # balance checks still run without them).
    result: list[dict] = []
    for attempt in range(2):
        result = await _fetch_rpc_holders_once(mint, creator, limit, call)
        if result:
            return result
        if attempt < 1:
            await asyncio.sleep(4.0)
    return result


async def _fetch_rpc_holders_once(mint: str, creator: str, limit: int,
                                  call) -> list[dict]:
    try:
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            largest = await call(s, "getTokenLargestAccounts", [mint])
            vals = (largest or {}).get("value") or []
            if not vals:
                return []
            accounts = [v.get("address") for v in vals[:limit] if v.get("address")]
            supply = await call(s, "getTokenSupply", [mint])
            supply_ui = float(((supply or {}).get("value") or {}).get("uiAmount") or 0)
            if supply_ui <= 0:
                return []
            accs = await call(s, "getMultipleAccounts",
                              [accounts, {"encoding": "jsonParsed"}])
            owners: list[dict] = []
            # getMultipleAccounts echoes results in REQUEST order — zip the
            # known token-account addresses, never a filtered list.
            for addr, a in zip(accounts, ((accs or {}).get("value") or [])):
                try:
                    info = a["data"]["parsed"]["info"]
                    owner = info.get("owner")
                    amt = float((info.get("tokenAmount") or {}).get("uiAmount") or 0)
                    if owner and amt > 0:
                        owners.append({"owner": owner, "amount": amt,
                                       "account": addr})
                except Exception:
                    continue
            if not owners:
                return []
            uniq = list({o["owner"] for o in owners})
            bals = await call(s, "getMultipleAccounts",
                              [uniq, {"encoding": "jsonParsed"}])
            lam: dict[str, float] = {}
            system_owned: set[str] = set()
            for ow, a in zip(uniq, ((bals or {}).get("value") or [])):
                try:
                    lam[ow] = float(a.get("lamports") or 0) / 1e9
                    # A wallet is a System-Program-owned account.  The pool's
                    # token vault is owned by a PDA (PumpSwap program), so
                    # this is how the chain reader excludes the LP from
                    # "top holders" (Setuh check 1: disregard the LP).
                    if a.get("owner") == "11111111111111111111111111111111":
                        system_owned.add(ow)
                except Exception:
                    lam[ow] = 0.0
            now = time.time()
            out: list[dict] = []
            for o in owners[:limit]:
                ow = o["owner"]
                if system_owned and ow not in system_owned:
                    continue
                row = {"owner": ow, "pct": o["amount"] / supply_ui,
                       "sol": lam.get(ow, 0.0), "is_new": False, "tags": [],
                       "funder": "", "funder_name": "", "funded_at": 0.0,
                       "start_holding_at": 0.0, "buy_count": 0,
                       "is_creator": bool(creator) and ow == creator}
                try:
                    # First buy of THIS token = the token account's oldest
                    # signature (Setuh's launch-window / sniper evidence).
                    sighist = await call(s, "getSignaturesForAddress",
                                         [o["account"], {"limit": 1000}])
                    if sighist:
                        row["start_holding_at"] = float(
                            sighist[-1].get("blockTime") or 0)
                        # Full wallet history back to genesis ⇒ age is known.
                        wh = await call(s, "getSignaturesForAddress",
                                        [ow, {"limit": 1000}])
                        if wh and len(wh) < 1000:
                            birth = float(wh[-1].get("blockTime") or 0)
                            if birth and now - birth < 7 * 86400:
                                row["is_new"] = True     # Setuh's "leaf"
                            # Funding parent (Setuh check 2) — only worth one
                            # getTransaction for young wallets; old ones have
                            # too many pages to reach genesis cheaply.
                            if row["is_new"] and wh:
                                tx = await call(
                                    s, "getTransaction",
                                    [wh[-1].get("signature"),
                                     {"encoding": "jsonParsed",
                                      "maxSupportedTransactionVersion": 0}])
                                if tx:
                                    row["funded_at"] = float(
                                        tx.get("blockTime") or 0)
                                    row["funder"] = _first_funder(tx, ow) or ""
                except Exception:
                    pass
                out.append(row)
            return out
    except Exception as e:
        logger.debug(f"[OrganicScreen] chain holders failed: {e}")
        return []


async def augment_rows_from_chain(rows: list[dict], *, call=None,
                                  top_n: int = 10) -> list[dict]:
    """Self-compute the Setuh inputs from chain signatures.

    Wipes GMGN's own indications first (is_new / tags / funding) and replaces
    them with chain-derived values:
      start_holding_at  - the holder's token-account oldest signature
      is_new            - wallet birth < 7 days with full signature history
      funder/funded_at  - getTransaction on the wallet's oldest signature
    Holders are processed CONCURRENTLY (bounded) - the sequential version
    cost 30-60 s per candidate on throttled public RPCs and became the feed's
    throughput bottleneck (2026-11-28).  Failures degrade silently.
    """
    if call is None:
        call = _default_rpc_call()
    targets = rows[:top_n]
    for r in targets:
        # No GMGN indication may survive into the verdict.
        r["tags"] = []
        r["is_new"] = False
        r["funder"] = ""
        r["funder_name"] = ""
        r["funded_at"] = 0.0
        r["start_holding_at"] = 0.0
    if not targets:
        return rows

    sem = asyncio.Semaphore(4)
    now = time.time()

    async def one(r: dict) -> None:
        try:
            async with sem:
                async with _augment_session() as s:
                    ta = r.get("token_account")
                    if ta:
                        hist = await call(s, "getSignaturesForAddress",
                                          [ta, {"limit": 1000}])
                        if hist:
                            r["start_holding_at"] = float(
                                hist[-1].get("blockTime") or 0)
                    wh = await call(s, "getSignaturesForAddress",
                                    [r["owner"], {"limit": 1000}])
                    if wh and len(wh) < 1000:
                        birth = float(wh[-1].get("blockTime") or 0)
                        if birth and now - birth < 7 * 86400:
                            r["is_new"] = True
                            tx = await call(
                                s, "getTransaction",
                                [wh[-1].get("signature"),
                                 {"encoding": "jsonParsed",
                                  "maxSupportedTransactionVersion": 0}])
                            if tx:
                                r["funded_at"] = float(tx.get("blockTime") or 0)
                                r["funder"] = _first_funder(tx, r["owner"]) or ""
        except Exception:
            return

    await asyncio.gather(*(one(r) for r in targets))
    return rows


@asynccontextmanager
async def _augment_session():
    import aiohttp
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15)) as s:
        yield s


def _first_funder(tx: dict, owner: str) -> str:
    """Largest lamport decrease in the wallet's first tx = funding parent."""
    try:
        keys = tx["transaction"]["message"]["accountKeys"]
        pubkeys = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
        meta = tx.get("meta") or {}
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if len(pre) != len(post) or len(pre) != len(pubkeys):
            return ""
        best_i, best_d = None, 0.0
        for i, (a, b) in enumerate(zip(pre, post)):
            if pubkeys[i] == owner:
                continue
            d = a - b
            if d > best_d:
                best_i, best_d = i, d
        return pubkeys[best_i] if best_i is not None else ""
    except Exception:
        return ""


class OrganicScreen:
    """Holder-forensics screen; the raw holder source is injected.

    Default raw source = RugCheck (GMGN-free since 2026-12-08).  `rpc_reader`
    remains an explicit override for tests/legacy callers, and `cli_runner`
    (GMGN) is never wired by AutoFeed any more.
    """

    def __init__(self, cfg: Optional[ScreenConfig] = None,
                 cli_runner: Optional[RunnerFn] = None,
                 rpc_reader: Optional[RpcReaderFn] = None,
                 chain_augmenter=None,
                 holder_reader=None):
        self.cfg = cfg or ScreenConfig()
        self._cli_runner = cli_runner
        # RugCheck is the production default; an explicit rpc_reader wins so
        # the legacy RPC reader tests keep their injection point.
        self._holder_reader = holder_reader or rpc_reader or fetch_rugcheck_holders
        # Replaces third-party precomputed indications with chain-derived ones.
        self._chain_augmenter = chain_augmenter or augment_rows_from_chain
        self._last_call_at = 0.0
        self._lock = asyncio.Lock()
        self.last_error = ""
        self.fetches = 0
        self.rpc_fetches = 0
        self.cache_hits = 0
        self.verdict_tally: dict[str, int] = {}
        self.reason_tally: dict[str, int] = {}
        self.source_tally: dict[str, int] = {}
        # Circuit breaker: when the holder indexer keeps failing, skip it for
        # a cooldown instead of paying a full timeout per candidate.  With
        # RugCheck this is a network-outage guard, not the old paywall one.
        self._chain_fail_streak: int = 0
        self._chain_skip_until: float = 0.0

    async def _call_holder_reader(self, mint: str, creator: str,
                                  pool_owners: Optional[set[str]]) -> list[dict]:
        """Call the injected reader, passing pool owners only if it accepts them."""
        import inspect
        fn = self._holder_reader
        if fn is None:
            return []
        if pool_owners:
            try:
                params = inspect.signature(fn).parameters
                if "exclude_owners" in params:
                    return await fn(mint, creator,
                                    exclude_owners=set(pool_owners))
            except (TypeError, ValueError):
                pass
        return await fn(mint, creator)

    # -- public ------------------------------------------------------------
    async def screen(self, mint: str, creator: str = "",
                     force_refresh: bool = False,
                     token_age_minutes: Optional[float] = None,
                     pool_owners: Optional[set[str]] = None) -> ScreenVerdict:
        cfg = self.cfg
        if not cfg.enabled:
            return ScreenVerdict(mint=mint, verdict="pass", source="disabled")

        params = self._cache_params(token_age_minutes=token_age_minutes)
        # Durable reject memory (2026-12-10): a token the screen rejected
        # within `reject_memory_hours` stays rejected even if this snapshot
        # would now pass (TOWN: launch cohort sold out of the top-20 between
        # the reject and the feed).  Checked BEFORE the profile cache and
        # BEFORE any holder fetch; memory-hit rejects are excluded from the
        # lookup so retries cannot extend the window.  `force_refresh`
        # bypasses (explicit operator re-screen).
        memory_h = float(getattr(cfg, "reject_memory_hours", 0.0) or 0.0)
        if (not force_refresh and cfg.enforce_hard and memory_h > 0):
            prior = feed_store.recent_screen_reject(
                mint, time.time() - memory_h * 3600.0, params=params)
            if prior is not None:
                age_h = max(0.0, (time.time() - prior["ts"]) / 3600.0)
                v = ScreenVerdict(
                    mint=mint, verdict="reject",
                    risk_score=float(prior.get("risk_score") or 0.0),
                    reasons=[f"prior_screen_reject_{age_h:.0f}h:"
                             + ",".join(prior.get("reasons") or ["unknown"])],
                    metrics={"prior_reject_ts": prior["ts"],
                             "prior_reasons": prior.get("reasons") or []},
                    source="reject_memory", hard_reject=True, params=params)
                return self._record(mint, v)
        cached = (None if force_refresh
                  else feed_store.load_profile(mint, params=params))
        if cached is not None:
            self.cache_hits += 1
            return self._verdict_from_profile(cached)

        holders: list[dict] = []
        source = ""
        payload: dict = {}
        # PRIMARY: raw holder rows from the chain index (RugCheck by default)
        # + our own chain augment for first-buy/fresh/funding.  No third-party
        # INDICATOR (RugCheck insider flag, GMGN tags) is used as a verdict.
        chain_allowed = time.time() >= self._chain_skip_until
        if self._holder_reader is not None and chain_allowed:
            try:
                holders = await asyncio.wait_for(
                    self._call_holder_reader(mint, creator, pool_owners),
                    timeout=self.cfg.fetch_timeout_s + 10.0)
                if holders:
                    reader_name = getattr(self._holder_reader, "__name__", "")
                    source = ("rugcheck" if "rugcheck" in reader_name
                              else "chain")
                    self.rpc_fetches += 1
                    self._chain_fail_streak = 0
                else:
                    self._chain_fail_streak += 1
            except Exception as e:
                self.last_error = f"holder index: {type(e).__name__}: {e}"
                logger.debug(f"[OrganicScreen] {self.last_error}")
                self._chain_fail_streak += 1
            if not holders and self._chain_fail_streak >= 3:
                # 60 s, not the old 10 min: the indexer is the primary source
                # and a short network blip must not disable the screen.
                self._chain_skip_until = time.time() + 60.0
                logger.info(
                    "[OrganicScreen] holder index reads failing "
                    f"(streak {self._chain_fail_streak}) - skipping for 60 s")
        # LEGACY fallback: GMGN holder rows, only when a CLI runner is wired
        # AND the chain/index read failed.  AutoFeed passes no runner, so this
        # is unreachable in production (2026-12-08 GMGN retirement).
        if not holders and self._cli_runner is not None \
                and cfg.allow_gmgn_fallback and not rl.gmgn_banned():
            try:
                rows = await self._fetch_gmgn(mint, creator)
                if rows:
                    holders = rows
                    source = "gmgn"
            except Exception as e:
                self.last_error = f"gmgn holders: {type(e).__name__}: {e}"
                logger.debug(f"[OrganicScreen] {self.last_error}")
        if not holders:
            self.last_error = self.last_error or "no holder rows"
            return self._record(mint, ScreenVerdict(
                mint=mint, verdict="reject" if cfg.require_holder_data else "unavailable",
                reasons=["holder_data_unavailable"] if cfg.require_holder_data else [],
                source="none"))

        # RugCheck rows carry only the raw holder index.  Recompute the
        # freshness/funding primitives from the chain ourselves (first-buy =
        # token-account oldest sig, wallet birth, funding parent) before the
        # verdict.  A failure degrades to distribution-only checks — it never
        # promotes the token (no third-party indicator is trusted instead).
        if source == "rugcheck":
            try:
                holders = await asyncio.wait_for(
                    self._chain_augmenter(holders), timeout=45.0)
            except Exception as e:      # pragma: no cover - live RPC
                logger.debug(f"[OrganicScreen] chain augment failed: {e}")

        # Total holder count (RugCheck) feeds the young dispersed-bundle test;
        # fetch it before the verdict so the heuristic sees it.
        _rep = None
        _total_holders = 0
        if source == "rugcheck":
            _rep = await rugcheck_report(mint)
            if _rep:
                _total_holders = int(_rep.get("totalHolders") or 0)
        verdict, reasons, metrics, score = evaluate_holders(
            holders, creator=creator, cfg=cfg,
            token_age_minutes=token_age_minutes,
            total_holders=_total_holders)
        if source == "rugcheck":
            rep = _rep
            if rep:
                metrics["total_holders"] = int(rep.get("totalHolders") or 0)
                metrics["mint_authority"] = rep.get("mintAuthority")
                metrics["freeze_authority"] = rep.get("freezeAuthority")
                metrics["creator"] = rep.get("creator") or creator
        v = ScreenVerdict(mint=mint, verdict=verdict, risk_score=score,
                          reasons=reasons, metrics=metrics, source=source,
                          payload={"holders": holders[:20]},
                          hard_reject=bool(reasons), params=params)
        return self._record(mint, v)

    def _cache_params(self, token_age_minutes: Optional[float] = None) -> dict:
        """Threshold set that determines the verdict (cache key).

        Keep this to values that actually change hard-rule outcomes; data-path
        knobs (timeouts/cache TTL) do not belong here.
        """
        c = self.cfg
        return {
            "max_top1_pct": c.max_top1_pct,
            "max_top10_pct": c.max_top10_pct,
            "dominant_cluster_supply": c.dominant_cluster_supply,
            "aged_dominant_cluster_supply": c.aged_dominant_cluster_supply,
            "max_dev_hold_pct": c.max_dev_hold_pct,
            "exclude_creator_holdings": c.exclude_creator_holdings,
            "max_insider_supply_pct": c.max_insider_supply_pct,
            "max_bundle_holder_share": c.max_bundle_holder_share,
            "bundle_holder_min_supply": c.bundle_holder_min_supply,
            "young_bundle_max_age_hours": c.young_bundle_max_age_hours,
            "young_bundle_top10_max": c.young_bundle_top10_max,
            "young_bundle_min_holders": c.young_bundle_min_holders,
            "identical_min_holders": c.identical_min_holders,
            "identical_rel_tol": c.identical_rel_tol,
            "uniform_bag_min_holders": c.uniform_bag_min_holders,
            "uniform_bag_rel_tol": c.uniform_bag_rel_tol,
            "uniform_bag_min_pct": c.uniform_bag_min_pct,
            "uniform_bag_max_pct": c.uniform_bag_max_pct,
            "funder_cluster_min": c.funder_cluster_min,
            "funder_cluster_max_supply": c.funder_cluster_max_supply,
            "funding_burst_window_s": c.funding_burst_window_s,
            "funding_burst_min": c.funding_burst_min,
            "balance_cluster_min": c.balance_cluster_min,
            "balance_rel_tol": c.balance_rel_tol,
            "balance_max_sol": c.balance_max_sol,
            "launch_window_s": c.launch_window_s,
            "launch_bundle_min": c.launch_bundle_min,
            "launch_bundle_max_supply": c.launch_bundle_max_supply,
            "fresh_min_pct": c.fresh_min_pct,
            "fresh_min_count": c.fresh_min_count,
            "fresh_max_supply": c.fresh_max_supply,
            "aged_fresh_max_supply": c.aged_fresh_max_supply,
            "aged_fresh_min_count": c.aged_fresh_min_count,
            "union_cluster_window": c.union_cluster_window,
            "union_cluster_max_supply": c.union_cluster_max_supply,
            "aged_union_cluster_max_supply": c.aged_union_cluster_max_supply,
            "enforce_hard": c.enforce_hard,
            "enforce_score": c.enforce_score,
            "score_threshold": c.score_threshold,
            "aged": bool(token_age_minutes is not None
                         and token_age_minutes > c.aged_token_hours * 60.0),
        }

    def _verdict_from_profile(self, p: dict) -> ScreenVerdict:
        return ScreenVerdict(
            mint=p["mint"], verdict=p.get("verdict") or "unavailable",
            risk_score=float(p.get("risk_score") or 0.0),
            reasons=list(p.get("reasons") or []),
            metrics=dict(p.get("metrics") or {}),
            source="cache", payload={},
            hard_reject=bool(p.get("reasons")) and p.get("verdict") == "reject",
            params=dict(p.get("params") or {}),
        )

    # -- fetch -------------------------------------------------------------
    async def _fetch_gmgn(self, mint: str, creator: str) -> list[dict]:
        assert self._cli_runner is not None
        # Global budget: one holder call every N seconds, never during a ban.
        async with self._lock:
            wait = self.cfg.min_seconds_between_calls - (time.time() - self._last_call_at)
            if wait > 0:
                await asyncio.sleep(wait)
            if rl.gmgn_banned():
                return []
            self._last_call_at = time.time()
        args = ["token", "holders", "--chain", "sol", "--address", mint,
                "--limit", str(self.cfg.holder_limit), "--raw"]
        data = await asyncio.wait_for(
            self._cli_runner(args), timeout=self.cfg.fetch_timeout_s)
        self.fetches += 1
        if not isinstance(data, dict):
            return []
        rows = data.get("list")
        if not isinstance(rows, list):
            return []
        norm = normalise_holders(rows, creator=creator)
        # GMGN rows carry raw holder data + their OWN indications.  The
        # indications are wiped and recomputed from the chain (user directive
        # 2026-11-28); the holder list itself is only an indexer fallback for
        # when the free RPCs refuse indexed reads.
        try:
            norm = await asyncio.wait_for(
                self._chain_augmenter(norm), timeout=45.0)
        except Exception as e:
            logger.debug(f"[OrganicScreen] augment timeout/error: {e}")
        return norm

    # -- persistence -------------------------------------------------------
    def _record(self, mint: str, v: ScreenVerdict) -> ScreenVerdict:
        self.verdict_tally[v.verdict] = self.verdict_tally.get(v.verdict, 0) + 1
        self.source_tally[v.source or "none"] = \
            self.source_tally.get(v.source or "none", 0) + 1
        for r in v.reasons:
            key = r.split("_x")[0] if "_x" in r else r
            self.reason_tally[key] = self.reason_tally.get(key, 0) + 1
        feed_store.record_profile(
            mint, source=v.source, verdict=v.verdict,
            risk_score=v.risk_score, reasons=v.reasons,
            metrics=v.metrics, payload=v.payload, params=self._cache_params())
        return v

    def snapshot(self) -> dict:
        return {
            "enabled": self.cfg.enabled,
            "enforce_hard": self.cfg.enforce_hard,
            "enforce_score": self.cfg.enforce_score,
            "score_threshold": self.cfg.score_threshold,
            "require_holder_data": self.cfg.require_holder_data,
            "max_fetches_per_tick": self.cfg.max_fetches_per_tick,
            "max_top1_pct": self.cfg.max_top1_pct,
            "max_top10_pct": self.cfg.max_top10_pct,
            # 2026-12-06 price-control policy: single fingerprints ≤22%,
            # union of the top-20 coordination sets ≤35% (aged: 25%/40%).
            "dominant_cluster_supply": self.cfg.dominant_cluster_supply,
            "uniform_bag_min_holders": self.cfg.uniform_bag_min_holders,
            "uniform_bag_rel_tol": self.cfg.uniform_bag_rel_tol,
            "fresh_max_supply": self.cfg.fresh_max_supply,
            "launch_bundle_max_supply": self.cfg.launch_bundle_max_supply,
            "funder_cluster_max_supply": self.cfg.funder_cluster_max_supply,
            "union_cluster_window": self.cfg.union_cluster_window,
            "union_cluster_max_supply": self.cfg.union_cluster_max_supply,
            "aged_union_cluster_max_supply": self.cfg.aged_union_cluster_max_supply,
            "max_bundle_holder_share": self.cfg.max_bundle_holder_share,
            "bundle_holder_min_supply": self.cfg.bundle_holder_min_supply,
            "fetches": self.fetches,
            "cache_hits": self.cache_hits,
            "last_error": self.last_error,
            "verdict_tally": dict(self.verdict_tally),
            "reason_tally": dict(self.reason_tally),
            "source_tally": dict(self.source_tally),
            "allow_gmgn_fallback": self.cfg.allow_gmgn_fallback,
            "feed_store": feed_store.stats(),
        }
