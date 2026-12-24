"""
Organic holder-forensics screen tests.

Policy (user directive 2026-11-28): SOME bundling is fine — coordination
fingerprints are score-only evidence; the ONLY hard rejects are supply
DOMINANCE (a cluster or top holders controlling a dominant share), extreme
single-holder concentration, dev dominance, and the opt-in score threshold.

Run:  cd backend && python -m pytest test_organic_screen.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

import feed_store
import organic_screen as oscreen
from organic_screen import (OrganicScreen, ScreenConfig, evaluate_holders,
                            normalise_holders)


def _h(owner, pct, *, sol=2.0, funder="", funded_at=0.0, start=1000.0,
       is_new=False, tags=None, creator=False):
    """Canonical holder row (what normalise_holders emits)."""
    return {
        "owner": owner, "pct": pct, "sol": sol, "is_new": is_new,
        "tags": list(tags or []), "funder": funder, "funded_at": funded_at,
        "start_holding_at": start, "buy_count": 1,
        "is_creator": creator,
    }


def _clean(n=10):
    """Diverse percentages / balances / funders / entry times → clean tape."""
    pcts = [0.030, 0.025, 0.020, 0.018, 0.015, 0.012, 0.010, 0.009, 0.008, 0.006]
    out = []
    for i, p in enumerate(pcts[:n]):
        out.append(_h(f"W{i}", p, sol=1.0 + i * 0.37,
                      funder=f"F{i}", funded_at=1_000_000 * (i + 1),
                      start=1000.0 + i * 900))
    return out


# ── normalisation: pool rows never count as holders ─────────────────────────

def test_normalise_excludes_pool_and_vault_rows():
    rows = [
        # LP / pool vault: GMGN tags the DEX, or addr_type == 2
        {"address": "POOL", "amount_percentage": 0.98, "exchange": "pump_amm"},
        {"address": "VAULT", "amount_percentage": 0.01, "addr_type": 2},
        {"address": "WALLET", "amount_percentage": 0.03, "native_balance": "2000000000",
         "native_transfer": {"from_address": "F1", "timestamp": 123},
         "start_holding_at": 1000, "is_new": False, "tags": []},
    ]
    hs = normalise_holders(rows)
    assert [h["owner"] for h in hs] == ["WALLET"]
    assert abs(hs[0]["sol"] - 2.0) < 1e-9
    assert hs[0]["funder"] == "F1"


def test_normalise_accepts_percent_or_fraction():
    hs = normalise_holders([{"address": "W", "amount_percentage": 3.0}])
    assert abs(hs[0]["pct"] - 0.03) < 1e-9


def test_normalise_empty_is_unavailable():
    verdict, reasons, metrics, _ = evaluate_holders([], creator="")
    assert verdict == "unavailable" and reasons == ["no_holders"]


# ── fingerprints are EVIDENCE, not rejections ───────────────────────────────

def test_clean_holder_table_passes():
    verdict, reasons, metrics, score = evaluate_holders(_clean(), creator="")
    assert verdict == "pass", reasons
    assert score < 70


def test_identical_holdings_are_evidence_only():
    """Setuh: 2.5/2.5/2.5 = "stay away immediately".

    2026-12-02 policy (user directive: slight clustering is fine): a SMALL
    identical cluster feeds the risk score and the union test; it is not a
    rejection by itself.  A DOMINANT identical cluster is still rejected by
    the cluster cap (see test_cluster_dominance_via_identical_holdings_rejects).
    """
    hs = [_h(f"W{i}", 0.025, sol=1 + i, funder=f"F{i}", start=1000 + i * 900)
          for i in range(4)]
    verdict, reasons, metrics, score = evaluate_holders(hs)
    assert verdict == "pass"
    assert metrics["identical_cluster"] >= 4
    assert metrics["identical_supply"] > 0 and score > 0


def test_shared_funder_cluster_rejects():
    """Setuh: all funded from the exact same place = bundle.

    2026-12-06: single fingerprints share the 22% cap; the 35% union cap is
    the actual price-control test.  This group is 23.2% from one funder.
    """
    hs = [
        _h("A", 0.058, funder="SAME"),
        _h("B", 0.058, funder="SAME", start=1010),
        _h("C", 0.058, funder="SAME", start=1020),
        _h("D", 0.058, funder="SAME", start=1030),
        _h("E", 0.010, funder="OTHER", start=5000),
    ]
    verdict, reasons, metrics, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("shared_funder_x4") for r in reasons)
    assert metrics["funder_cluster_max"] == 4


def test_funding_burst_is_score_only():
    """Setuh's funded-by reject = SAME SOURCE (+ time).  A time burst alone
    (distinct funders) is evidence, not a rejection."""
    now = 1_800_000_000
    hs = [_h(f"W{i}", 0.005 + i * 0.001, sol=1.0 + i * 0.5, funder=f"F{i}",
             funded_at=now + i * 30, start=1000 + i * 900)
          for i in range(4)]
    verdict, _, metrics, _ = evaluate_holders(hs)
    assert verdict == "pass"
    assert metrics["funding_burst"] >= 4


def test_similar_balances_are_evidence_only():
    """Setuh: all top holders at ~1 SOL each = bundle.

    2026-12-02 policy: the fingerprint is evidence; only supply dominance
    rejects (the balance cluster also enters the union test).
    """
    hs = [
        _h("A", 0.012, sol=1.000),
        _h("B", 0.014, sol=1.001),
        _h("C", 0.016, sol=0.999),
        _h("D", 0.020, sol=4.20),
    ]
    verdict, reasons, metrics, _ = evaluate_holders(hs)
    assert verdict == "pass"
    assert metrics["similar_balance_cluster"] >= 3


def _teneo_rows():
    """TENEO top-20 snapshot 2026-12-20 (RugCheck payload): a coordinated
    launch bundle at 7.2-10.5 SOL with near-equal small bags (two wallets at
    exactly 10.48074735 SOL; six more entered within 5 min of launch)."""
    launch = 1_797_770_970.0
    data = [
        (0.008488975, 8.404229734, 11, False),
        (0.007902481, 7.216456813, 106, False),
        (0.007596490, 7.222135324, 321, False),
        (0.006366896, 7.264643292, 240, False),
        (0.006145106, 7.729658993, 152, False),
        (0.005780946, 7.642629580, 174, False),
        (0.004584923, 10.480747350, 1546, False),
        (0.004578587, 10.500757350, 1393, True),
        (0.004370840, 10.480747350, 1472, False),
        (0.004263584, 6.888982816, 311, False),
        (0.003488003, 7.556458200, 0, False),
        (0.003252217, 7.366776268, 0, False),
        (0.003185346, 7.825678745, 0, False),
        (0.002963988, 7.808471236, 0, False),
        (0.002905648, 7.648832388, 0, False),
        (0.002768521, 8.496885847, 0, False),
        (0.002715541, 7.683860256, 0, False),
        (0.002610384, 8.336808294, 0, False),
    ]
    return [
        _h(f"TENEO{i}", pct, sol=sol,
           start=(launch + t if t else 0.0), is_new=is_new)
        for i, (pct, sol, t, is_new) in enumerate(data)
    ]


def test_funded_balance_cluster_rejects_teneo_bundle():
    """2026-12-20: the 1% / 5 SOL fingerprint missed funded bot wallets at
    7-10.5 SOL; 2% / 25 SOL catches the TENEO bundle (9/10 top wallets)."""
    verdict, reasons, metrics, _ = evaluate_holders(
        _teneo_rows(), creator="", cfg=ScreenConfig())
    assert verdict == "reject", reasons
    assert reasons[0] == "bundle_holders_9/10", reasons
    assert metrics["similar_balance_cluster"] >= 3
    assert metrics["bundle_holder_share"] == 0.9


# ── 2026-12-24 feed-rate relaxation: bundle-holder supply floor + insider cap ─
# User directive: relax autotune on rug/bundler risk without admitting
# fake-volume tapes.  A 10/10 bundle-holder table whose coordinating wallets
# hold only dust (SC 3.7%, QSOLC 12.1%, JUNE 18.9%) no longer rejects; a
# material coordinated supply still does.

def _small_bundle_rows(per_wallet_pct):
    """10 top wallets in one similar-balance cluster (no launch window /
    funder / fresh signal), total supply = 10 * per_wallet_pct."""
    return [
        _h(f"B{i}", per_wallet_pct, sol=7.5 + i * 0.0001,
           funder=f"F{i}", funded_at=1_000_000 * (i + 1),
           start=1000.0 + i * 900)
        for i in range(10)
    ]


def test_bundle_holder_dust_cluster_rejected_only_without_supply_floor():
    """Default ScreenConfig keeps legacy membership-only behavior (0 floor:
    TENEO / NCAA tests pin it); the autotuned reference config requires a
    material coordinated supply before the share test rejects."""
    import market_regime
    hs = _small_bundle_rows(0.004)                    # 4% union
    v_def, r_def, m_def, _ = evaluate_holders(
        hs, creator="", cfg=ScreenConfig())
    assert v_def == "reject" and "bundle_holders_10/10" in r_def, r_def
    assert abs(m_def["union_cluster_supply"] - 0.04) < 1e-6

    ref = market_regime.reference_screen_config()
    assert ref.bundle_holder_min_supply > 0
    v_ref, r_ref, m_ref, _ = evaluate_holders(hs, creator="", cfg=ref)
    assert v_ref == "pass", r_ref
    assert m_ref["bundle_holder_share"] == 1.0
    assert "bundle_holder_min_supply" in ScreenConfig().__dict__


def test_material_union_bundle_still_rejected_with_supply_floor():
    """25% coordinated supply with 10/10 top-10 members still rejects via the
    bundle-holder share test under the relaxed reference config."""
    import market_regime
    hs = _small_bundle_rows(0.025)                    # 25% union
    ref = market_regime.reference_screen_config()
    verdict, reasons, metrics, _ = evaluate_holders(hs, creator="", cfg=ref)
    assert verdict == "reject", reasons
    assert "bundle_holders_10/10" in reasons, reasons
    assert metrics["union_cluster_supply"] >= ref.bundle_holder_min_supply


def test_insider_relaxation_passes_moderate_launch_co_buy():
    """12.7% launch-window co-buy (DENIS): rejected at the old 10% insider
    cap, accepted at the reference 15% anchor; >15% still rejects."""
    import market_regime
    launch = [_h(f"L{i}", 0.0254, sol=1.0 + i * 0.37,
                 funder=f"F{i}", funded_at=1_000_000 * (i + 1),
                 start=1000.0 + i)
              for i in range(5)]                      # 12.7% launch
    clean = [_h(f"N{i}", 0.008, sol=40.0 + i * 7,
                funder=f"G{i}", funded_at=9_000_000 * (i + 1),
                start=90000.0 + i * 900) for i in range(5)]
    v_def, r_def, _, _ = evaluate_holders(
        launch + clean, creator="", cfg=ScreenConfig())
    assert v_def == "reject" and any(
        r.startswith("insiders_12.7pct") for r in r_def), r_def

    ref = market_regime.reference_screen_config()
    assert ref.max_insider_supply_pct > ScreenConfig().max_insider_supply_pct
    v_ref, r_ref, _, _ = evaluate_holders(launch + clean, creator="", cfg=ref)
    assert v_ref == "pass", r_ref

    heavy = [_h(f"L{i}", 0.040, sol=1.0 + i * 0.37, funder=f"F{i}",
                funded_at=1_000_000 * (i + 1), start=1000.0 + i)
             for i in range(5)]                       # 20% launch
    v_heavy, r_heavy, _, _ = evaluate_holders(
        heavy + clean, creator="", cfg=ref)
    assert v_heavy == "reject" and any(
        r.startswith("insiders_") for r in r_heavy), r_heavy


def test_wide_unrelated_balances_do_not_cluster():
    """The wider SOL window only flags wallets whose balances actually
    collide; a spread of distinct balances stays clean."""
    sols = [0.4, 1.3, 2.7, 5.9, 9.8, 16.5, 27.0, 44.0, 73.0, 120.0]
    hs = [_h(f"W{i}", 0.02 - i * 0.001, sol=s, start=1000.0 + i * 900)
          for i, s in enumerate(sols)]
    verdict, reasons, metrics, _ = evaluate_holders(
        hs, creator="", cfg=ScreenConfig())
    assert verdict == "pass", reasons
    assert metrics["similar_balance_cluster"] == 0


def test_launch_window_cobuy_small_passes():
    hs = [
        _h("A", 0.020, sol=1.0, start=1000.0),
        _h("B", 0.022, sol=1.5, start=1010.0),
        _h("C", 0.024, sol=2.0, start=1030.0),
        _h("D", 0.010, sol=2.5, start=9000.0),
    ]
    verdict, _, metrics, _ = evaluate_holders(hs)
    assert verdict == "pass"
    assert metrics["launch_window_holders"] >= 3


def test_fresh_wallet_cluster_rejects():
    """Setuh: a bunch of "leaves" (fresh wallets) in the top 10 = bundle.

    2026-12-06: a handful of fresh wallets is normal churn; >22% of supply in
    fresh wallets is a launch bundle that can own the price dynamic.
    """
    hs = [_h(f"F{i}", 0.020 + i * 0.0005, sol=1.0 + i * 0.2, is_new=True,
             start=1000 + i) for i in range(12)]
    verdict, reasons, metrics, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("fresh_supply_") for r in reasons)
    assert metrics["fresh_wallets"] >= 10


def test_two_fresh_wallets_pass():
    """A couple of leaves is normal churn, not a bundle."""
    hs = [
        _h("A", 0.016, sol=1.0, is_new=True, start=1000),
        _h("B", 0.017, sol=2.0, is_new=True, start=1001),
        _h("C", 0.018, sol=3.0, start=9000),
    ]
    verdict, _, metrics, _ = evaluate_holders(hs)
    assert verdict == "pass" and metrics["fresh_wallets"] == 2


def test_dev_holding_rule():
    """When the creator is part of the float (exclude_creator_holdings=False),
    >12% is a dump risk; less is fine.  Axiom semantics exclude the creator
    by default (Poppy's mint creator holds 38% on-chain while Axiom shows 0%),
    so this test opts back into the dev gate explicitly."""
    cfg = ScreenConfig(exclude_creator_holdings=False)
    hs = _clean() + [_h("DEV", 0.05, creator=True, sol=2.2, funder="FDEV")]
    verdict, _, metrics, _ = evaluate_holders(hs, creator="DEV", cfg=cfg)
    assert verdict == "pass" and metrics["dev_pct"] > 0.02
    hs2 = _clean() + [_h("DEV", 0.13, creator=True, sol=2.2, funder="FDEV")]
    verdict2, reasons2, _, _ = evaluate_holders(hs2, creator="DEV", cfg=cfg)
    assert verdict2 == "reject"
    assert any(r.startswith("dev_hold_") for r in reasons2)


# ── DOMINANCE rejections (the only hard rules) ──────────────────────────────

def test_cluster_dominance_via_identical_holdings_rejects():
    # 4 wallets x 8% = 32% of supply in one identical-amount cluster
    hs = [_h(f"W{i}", 0.080, sol=1 + i, funder=f"F{i}", start=1000 + i * 900)
          for i in range(4)]
    verdict, reasons, metrics, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("bundle_cluster_identical") for r in reasons)


def test_cluster_dominance_via_shared_funder_rejects():
    hs = [
        _h("A", 0.100, sol=1.0, funder="SAME"),
        _h("B", 0.105, sol=2.0, funder="SAME"),
        _h("C", 0.095, sol=3.0, funder="SAME"),
        _h("D", 0.010, sol=4.0, funder="OTHER", start=5000),
    ]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("shared_funder_x3") for r in reasons)
    assert any(r.startswith("bundle_cluster_funder") for r in reasons)


def test_cluster_dominance_via_fresh_wallets_rejects():
    hs = [_h(f"W{i}", 0.05 + i * 0.01, sol=2 + i, is_new=True, start=1000 + i * 900)
          for i in range(5)]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("bundle_cluster_fresh") for r in reasons)


def test_cluster_dominance_via_launch_bundle_rejects():
    hs = [
        _h("A", 0.080, sol=1.0, start=1000.0),
        _h("B", 0.082, sol=1.5, start=1010.0),
        _h("C", 0.084, sol=2.0, start=1030.0),
        _h("D", 0.080, sol=2.5, start=1035.0),
        _h("E", 0.010, sol=3.0, start=9000.0),
    ]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("launch_bundle_x") for r in reasons)
    assert any(r.startswith("bundle_cluster_launch") for r in reasons)


def test_cluster_dominance_via_balances_rejects():
    hs = [
        _h("A", 0.100, sol=1.000, funder="F0", start=1000),
        _h("B", 0.105, sol=1.001, funder="F1", start=2000),
        _h("C", 0.095, sol=0.999, funder="F2", start=3000),
        _h("D", 0.010, sol=4.20, funder="F3", start=9000),
    ]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("bundle_cluster_balances") for r in reasons)


def test_top1_dominance_rejects():
    """Price control: a single holder >10% of supply (2026-12-02 policy)."""
    hs = _clean() + [_h("WHALE", 0.12, sol=9.9, funder="FW", start=9000)]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("top1_") for r in reasons)
    # 9% is inside the price-control band
    hs2 = _clean() + [_h("OKWHALE", 0.09, sol=9.9, funder="FW", start=9000)]
    assert evaluate_holders(hs2)[0] == "pass"


def test_top10_dominance_rejects():
    """No Setuh number for the top-10 sum; 50% is our safety net."""
    hs = [_h(f"W{i}", 0.060, sol=1 + i, funder=f"F{i}", start=1000 + i * 900)
          for i in range(10)]
    verdict, reasons, _, _ = evaluate_holders(hs)
    assert verdict == "reject"
    assert any(r.startswith("top10_") for r in reasons)


def test_dev_dominance_rejects():
    hs = _clean() + [_h("DEV", 0.15, creator=True, sol=2.2, funder="FDEV")]
    verdict, reasons, _, _ = evaluate_holders(
        hs, creator="DEV",
        cfg=ScreenConfig(exclude_creator_holdings=False))
    assert verdict == "reject"
    assert any(r.startswith("dev_hold_") for r in reasons)


def test_enforce_hard_false_downgrades_to_pass():
    cfg = ScreenConfig(enforce_hard=False)
    v, reasons, _, _ = evaluate_holders([_h("A", 0.20)], cfg=cfg)
    assert v == "pass" and any(r.startswith("top1_") for r in reasons)


# ── aged-token scaling ──────────────────────────────────────────────────────

def test_score_is_shadow_by_default_and_enforces_when_asked():
    hs = _clean()
    cfg = ScreenConfig(score_threshold=5.0)
    v_shadow, reasons, metrics, score = evaluate_holders(hs, cfg=cfg)
    assert score > 5 and v_shadow == "pass"        # shadow: logged, not enforced
    cfg2 = ScreenConfig(score_threshold=5.0, enforce_score=True)
    v_enforced, reasons2, _, _ = evaluate_holders(hs, cfg=cfg2)
    assert v_enforced == "reject"
    assert any(r.startswith("score_") for r in reasons2)


# ── fetch path: chain primary, GMGN raw-data fallback, indications wiped ────

_CHAIN_ROWS = [
    {"owner": f"W{i}", "pct": 0.02 + i * 0.001, "sol": 1.0 + i * 0.3,
     "is_new": False, "tags": [], "funder": f"F{i}", "funder_name": "",
     "funded_at": 1000 + i, "start_holding_at": 1000 + i * 900,
     "buy_count": 1, "is_creator": False}
    for i in range(6)
]


def test_screen_uses_chain_first_and_caches(monkeypatch, tmp_path):
    """2026-11-28: the chain reader is PRIMARY — GMGN holders must not be
    called while our own on-chain read succeeds."""
    monkeypatch.setattr(feed_store, "FEED_DB", tmp_path / "feed.db")
    feed_store.init_feed_db()
    monkeypatch.setattr(oscreen.rl, "gmgn_banned", lambda: False)

    gmgn_calls = {"n": 0}

    async def runner(args):
        gmgn_calls["n"] += 1
        return {"list": []}

    chain_calls = {"n": 0}

    async def chain(mint, creator=""):
        chain_calls["n"] += 1
        return [dict(r) for r in _CHAIN_ROWS]

    scr = OrganicScreen(cfg=ScreenConfig(), cli_runner=runner, rpc_reader=chain)
    v1 = asyncio.run(scr.screen("MINT1", creator=""))
    assert v1.verdict in ("pass", "reject") and v1.source == "chain"
    assert chain_calls["n"] == 1 and gmgn_calls["n"] == 0
    v2 = asyncio.run(scr.screen("MINT1", creator=""))
    assert chain_calls["n"] == 1 and gmgn_calls["n"] == 0
    assert v2.source == "cache" and scr.cache_hits == 1


def test_gmgn_fallback_only_when_chain_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(feed_store, "FEED_DB", tmp_path / "feed.db")
    feed_store.init_feed_db()
    monkeypatch.setattr(oscreen.rl, "gmgn_banned", lambda: False)

    gmgn_calls = {"n": 0}

    async def runner(args):
        gmgn_calls["n"] += 1
        return {"list": [
            {"address": f"W{i}", "amount_percentage": 0.02 + i * 0.001,
             "native_balance": str((1 + i) * 1_000_000_000),
             "native_transfer": {"from_address": f"F{i}", "timestamp": 1000 + i},
             "start_holding_at": 1000 + i * 900} for i in range(6)],
        }

    async def empty_chain(mint, creator=""):
        return []

    async def noop_augment(rows):
        return rows

    scr = OrganicScreen(cfg=ScreenConfig(), cli_runner=runner,
                        rpc_reader=empty_chain, chain_augmenter=noop_augment)
    v = asyncio.run(scr.screen("MINT2", creator=""))
    assert v.source == "gmgn" and gmgn_calls["n"] == 1

    # fallback disabled → no GMGN call at all
    gmgn_calls["n"] = 0
    scr2 = OrganicScreen(cfg=ScreenConfig(allow_gmgn_fallback=False),
                         cli_runner=runner, rpc_reader=empty_chain,
                         chain_augmenter=noop_augment)
    v2 = asyncio.run(scr2.screen("MINT3", creator=""))
    assert v2.verdict == "unavailable" and gmgn_calls["n"] == 0


def test_screen_unavailable_when_no_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(feed_store, "FEED_DB", tmp_path / "feed.db")
    feed_store.init_feed_db()
    monkeypatch.setattr(oscreen.rl, "gmgn_banned", lambda: False)

    async def runner(args):
        return {"list": []}

    async def no_rpc(mint, creator=""):
        return []

    scr = OrganicScreen(cfg=ScreenConfig(require_holder_data=True,
                                         allow_gmgn_fallback=False),
                        cli_runner=runner, rpc_reader=no_rpc)
    v = asyncio.run(scr.screen("MINT2", creator=""))
    assert v.verdict == "reject"                 # fail-closed when required
    assert v.reasons == ["holder_data_unavailable"]

    scr2 = OrganicScreen(cfg=ScreenConfig(require_holder_data=False),
                         cli_runner=runner, rpc_reader=no_rpc)
    v2 = asyncio.run(scr2.screen("MINT3", creator=""))
    assert v2.verdict == "unavailable"           # default: don't starve feed


# ── GMGN indications are wiped and recomputed from the chain ────────────────

def test_gmgn_rows_augmented_from_chain(monkeypatch, tmp_path):
    """GMGN's is_new/tags/funding must NOT reach the verdict: the augmenter
    wipes them and self-computes the same primitives from chain signatures."""
    import time as _t

    now = _t.time()
    holders = [
        {"owner": "FRESH", "token_account": "TA_FRESH", "pct": 0.03,
         "sol": 1.0, "is_new": True, "tags": ["bundler"], "funder": "GMGN_F",
         "funded_at": 123, "start_holding_at": 1, "buy_count": 1,
         "is_creator": False},
        {"owner": "OLD", "token_account": "TA_OLD", "pct": 0.02,
         "sol": 9.0, "is_new": False, "tags": ["sniper"], "funder": "GMGN_F2",
         "funded_at": 5, "start_holding_at": 2, "buy_count": 1,
         "is_creator": False},
    ]

    async def fake_call(session, method, params):
        if method == "getSignaturesForAddress":
            acct = params[0]
            if acct == "TA_FRESH":
                return [{"blockTime": int(now) - 30},
                        {"blockTime": int(now) - 60}]
            if acct == "TA_OLD":
                return [{"blockTime": int(now) - 100}]
            if acct == "FRESH":                       # wallet born yesterday
                return [{"blockTime": int(now) - 86400},
                        {"blockTime": int(now) - 90000}]
            if acct == "OLD":                          # ancient wallet, >1000 sigs
                return [{"blockTime": int(now) - 500}] * 1001
        if method == "getTransaction":
            return {"blockTime": int(now) - 90000,
                    "transaction": {"message": {"accountKeys": [
                        {"pubkey": "FRESH"}, {"pubkey": "FUNDING_W"}]}},
                    "meta": {"preBalances": [0, 5_000_000_000],
                             "postBalances": [1_000_000_000, 3_900_000_000]}}
        return None

    out = asyncio.run(oscreen.augment_rows_from_chain(
        holders, call=fake_call))
    fresh, old = out[0], out[1]
    # indications wiped
    assert fresh["tags"] == [] and old["tags"] == []
    assert fresh["funder"] != "GMGN_F" and old["funder"] != "GMGN_F2"
    # self-computed
    assert fresh["is_new"] is True and old["is_new"] is False
    assert fresh["funder"] == "FUNDING_W" and fresh["funded_at"] > 0
    assert fresh["start_holding_at"] == int(now) - 60
    assert old["start_holding_at"] == int(now) - 100


# ── Tier-2 RPC helper ──────────────────────────────────────────────────────

def test_first_funder_picks_largest_outflow():
    tx = {
        "transaction": {"message": {"accountKeys": [
            {"pubkey": "OWNER"}, {"pubkey": "FUNDER"}, {"pubkey": "FEEPAYER"}]}},
        "meta": {"preBalances": [0, 5_000_000_000, 1_000_000_000],
                 "postBalances": [1_000_000_000, 3_900_000_000, 1_099_000_000]},
    }
    assert oscreen._first_funder(tx, "OWNER") == "FUNDER"


def test_first_funder_returns_empty_on_bad_shape():
    assert oscreen._first_funder({}, "OWNER") == ""


# ── 2026-12-06 policy: slight clusters pass, price control rejects ─────────
# User directive: "I am fine with slightly clustered / bundled as long as it
# doesn't govern the entire price dynamics."  Measured on the 7-day feed+tape
# join: all 14 fed rug tapes had cluster supplies <=15% and were pump-apex
# dumps, so the old 15% single-fingerprint caps cost feed volume without
# preventing rugs.  Single fingerprints may now hold <=22%; the union of all
# qualified coordination groups over the top-20 window must stay <=35%.

def test_slight_single_fingerprint_passes():
    hs = [_h(f"FR{i}", 0.025, sol=1.0 + i * 0.37, is_new=True,
             start=5000.0 + i) for i in range(7)]          # 17.5% fresh
    hs += [_h(f"N{i}", p, sol=40.0 + i * 7,
              start=90000.0 + i * 900)
           for i, p in enumerate([0.010, 0.008, 0.006, 0.005])]
    verdict, reasons, metrics, _ = evaluate_holders(
        hs, cfg=ScreenConfig(max_insider_supply_pct=0.0))
    assert verdict == "pass", reasons
    assert abs(metrics["fresh_supply"] - 0.175) < 1e-6


def test_union_of_two_small_clusters_rejects_price_control():
    """Two 20% fingerprints each below their cap, 40% united -> reject."""
    launch = [_h(f"L{i}", 0.0195 + i * 0.0002, sol=1.0 + i * 0.61,
                 start=1000.0 + i) for i in range(10)]     # 19.6% launch
    fresh = [_h(f"FR{i}", 0.0197 + i * 0.0002, sol=40.0 + i * 3.1,
                is_new=True, start=5000.0 + i) for i in range(10)]  # 19.8%
    # Isolate the union-supply cap: the bundle-holder-share heuristic would
    # also reject this table (all 12 wallets are in the launch/fresh sets).
    verdict, reasons, metrics, _ = evaluate_holders(
        launch + fresh, cfg=ScreenConfig(max_bundle_holder_share=0.0))
    assert verdict == "reject"
    assert any(r.startswith("bundle_union_") for r in reasons), reasons
    assert metrics["union_cluster_supply"] > 0.35


def test_union_below_cap_with_two_small_clusters_passes():
    launch = [_h(f"L{i}", 0.014 + i * 0.0002, sol=1.0 + i * 0.61,
                 start=1000.0 + i) for i in range(6)]      # 8.5% launch
    fresh = [_h(f"FR{i}", 0.014 + i * 0.0002, sol=40.0 + i * 3.1,
                is_new=True, start=5000.0 + i) for i in range(6)]   # 8.5%
    # Isolate the union-supply cap: the bundle-holder-share heuristic would
    # also reject this table (all 12 wallets are in the launch/fresh sets).
    verdict, reasons, metrics, _ = evaluate_holders(
        launch + fresh, cfg=ScreenConfig(max_bundle_holder_share=0.0))
    assert verdict == "pass", reasons
    assert metrics["union_cluster_supply"] < 0.35


# ── uniform-bag fingerprint (2026-12-20, NCAA) ─────────────────────────────
# A bundled launch distributes near-equal small bags across many wallets:
# NCAA had 18 of 19 top holders at 0.78-1.07% (entry times spread over 18
# min, SOL balances 0.58-15.6) next to a 9.6% whale.

def _ncaa_rows():
    hs = [_h("WHALE", 0.096, sol=463.0, start=2000.0)]
    pcts = [0.01066, 0.01029, 0.00986, 0.00984, 0.00942, 0.00911,
            0.00888, 0.00884, 0.00863, 0.00839, 0.00837, 0.00834,
            0.00812, 0.00811, 0.00808, 0.00782, 0.00779]
    for i, p in enumerate(pcts):
        hs.append(_h(f"B{i}", p, sol=1.0 + i * 0.13, is_new=True,
                     funder=f"F{i}", funded_at=1000.0 + i * 5000,
                     start=3000.0 + i * 120))
    return hs


def test_uniform_bag_distribution_rejects():
    verdict, reasons, metrics, _ = evaluate_holders(_ncaa_rows(), creator="")
    assert verdict == "reject", reasons
    assert any(r.startswith("bundle_holders_") for r in reasons), reasons
    assert metrics["uniform_bag_cluster"] >= 6
    assert metrics["uniform_bag_supply"] > 0.08


def test_uniform_bag_detector_can_be_disabled():
    verdict, reasons, metrics, _ = evaluate_holders(
        _ncaa_rows(), creator="",
        cfg=ScreenConfig(uniform_bag_min_holders=0))
    assert verdict == "pass", reasons
    assert metrics["uniform_bag_cluster"] == 0


def test_uniform_bag_below_min_holders_passes():
    hs = _ncaa_rows()[:5]              # whale + 4 bags: below the 6-wallet min
    verdict, reasons, metrics, _ = evaluate_holders(hs, creator="")
    assert verdict == "pass", reasons
    assert metrics["uniform_bag_cluster"] == 0


def test_uniform_bags_below_top10_do_not_join_union():
    """Graded tails under the visible top-10 are not the '100% bundle' table
    (2026-12-20 scoping): only top-10 uniform bags enter the coordination set."""
    top = [_h(f"W{i}", 0.030 - i * 0.001, sol=40.0 + i * 7,
              start=5000.0 + i * 900) for i in range(10)]
    tail = [_h(f"T{i}", 0.009 + i * 0.0001, sol=1.0 + i * 0.25,
               start=9000.0 + i * 300) for i in range(8)]
    verdict, reasons, metrics, _ = evaluate_holders(
        top + tail, creator="", cfg=ScreenConfig(max_bundle_holder_share=0.0))
    assert verdict == "pass", reasons
    assert metrics["uniform_bag_cluster"] == 0
    assert metrics["union_cluster_members"] == 0


def test_uniform_bag_partial_top10_falls_below_bundle_share():
    """6 equal bags are a fingerprint, but only 6/10 top wallets -> pass
    (the union/share test is the gate, not a raw count reject)."""
    bags = [_h(f"B{i}", 0.009 + i * 0.0002, sol=1.0 + i * 0.25,
               start=3000.0 + i * 300) for i in range(6)]
    whales = [_h(f"W{i}", p, sol=40.0 + i * 7, start=5000.0 + i * 900)
              for i, p in enumerate([0.030, 0.025, 0.020, 0.018])]
    verdict, reasons, metrics, _ = evaluate_holders(bags + whales, creator="")
    assert verdict == "pass", reasons
    assert metrics["uniform_bag_cluster"] == 6
    assert metrics["bundle_holder_share"] == 0.6


# ── durable reject memory (2026-12-10, TOWN) ─────────────────────────────────
# A screen reject must survive the holder snapshot cleaning up: the launch
# cohort selling out of the top-20 must not turn a rejected token into a
# pass within the memory window.

def _mem_feed(tmp_path, monkeypatch):
    monkeypatch.setattr(feed_store, "FEED_DB", tmp_path / "feed.db")
    feed_store.init_feed_db()
    return feed_store


def _seed_screen_reject(mint, ts, reason="insiders_20.4pct,bundle_holders_10/10",
                        params=None):
    feed_store.record_event(
        mint, "autofeed", "rejected", reason=reason, symbol="TOWN",
        risk_score=56.9, ts=ts,
        vector={"candidate": {"mint": mint}, "screen": {"top10_pct": 0.2},
                "source": "rugcheck",
                "screen_params": params or {}})


def _memory_screen(chain_calls, *, memory_hours=24.0, **cfg_over):
    async def chain(mint, creator=""):
        chain_calls["n"] += 1
        return [dict(r) for r in _CHAIN_ROWS]
    cfg = ScreenConfig(reject_memory_hours=memory_hours, **cfg_over)
    return OrganicScreen(cfg=cfg, rpc_reader=chain)


def test_prior_screen_reject_blocks_within_memory_window(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    scr = _memory_screen({"n": 0})
    _seed_screen_reject("TOWNX", now - 6 * 3600,
                        params=scr._cache_params())
    calls = {"n": 0}
    scr2 = _memory_screen(calls)
    v = asyncio.run(scr2.screen("TOWNX", creator=""))
    assert v.verdict == "reject"
    assert v.reasons and v.reasons[0].startswith("prior_screen_reject_6h:")
    assert "insiders_20.4pct" in v.reasons[0]
    assert calls["n"] == 0           # no holder fetch spent on memory


def test_prior_reject_expires_after_memory_window(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    scr = _memory_screen({"n": 0})
    _seed_screen_reject("TOWNX", now - 25 * 3600,
                        params=scr._cache_params())
    calls = {"n": 0}
    scr2 = _memory_screen(calls)
    v = asyncio.run(scr2.screen("TOWNX", creator=""))
    assert v.verdict != "reject" or not v.reasons[0].startswith("prior_screen_reject")
    assert calls["n"] == 1           # fresh fetch proceeded


def test_memory_hit_does_not_extend_window(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    scr = _memory_screen({"n": 0})
    params = scr._cache_params()
    _seed_screen_reject("TOWNX", now - 23 * 3600, params=params)
    # a memory-hit pseudo-reject one hour later must not extend the window
    _seed_screen_reject("TOWNX", now - 1 * 3600,
                        reason="prior_screen_reject_5h:insiders_20.4pct",
                        params=params)
    hit = feed_store.recent_screen_reject("TOWNX", now - 24 * 3600, params=params)
    assert hit is not None
    assert abs(hit["ts"] - (now - 23 * 3600)) < 1.0


def test_tape_rejects_do_not_create_screen_memory(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    feed_store.record_event(
        "TOWNX", "autofeed", "rejected", reason="tape:thin_tape_3",
        symbol="TOWN", ts=now - 3600,
        vector={"candidate": {"mint": "TOWNX"}, "tape_quality": {}})
    assert feed_store.recent_screen_reject("TOWNX", now - 24 * 3600) is None


def test_fingerprint_mismatch_ignores_prior_reject(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    scr = _memory_screen({"n": 0})
    old_params = dict(scr._cache_params())
    old_params["max_insider_supply_pct"] = 0.05      # thresholds changed
    _seed_screen_reject("TOWNX", now - 3600, params=old_params)
    assert feed_store.recent_screen_reject(
        "TOWNX", now - 24 * 3600, params=scr._cache_params()) is None
    # legacy rejects without a fingerprint still block
    _seed_screen_reject("TOWNY", now - 3600, params={})
    assert feed_store.recent_screen_reject(
        "TOWNY", now - 24 * 3600, params=scr._cache_params()) is not None


def test_force_refresh_bypasses_reject_memory(tmp_path, monkeypatch):
    _mem_feed(tmp_path, monkeypatch)
    now = time.time()
    scr = _memory_screen({"n": 0})
    _seed_screen_reject("TOWNX", now - 3600, params=scr._cache_params())
    calls = {"n": 0}
    scr2 = _memory_screen(calls)
    v = asyncio.run(scr2.screen("TOWNX", creator="", force_refresh=True))
    assert calls["n"] == 1
    assert not (v.reasons and v.reasons[0].startswith("prior_screen_reject"))


def test_outcome_reaper_computes_terminal_short_recordings(tmp_path, monkeypatch):
    """A completed recording shorter than the 30m outcome window must still
    get an outcome (partial window) instead of retrying forever."""
    _mem_feed(tmp_path, monkeypatch)
    db = tmp_path / "unseen.db"
    import sqlite3
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE recordings (id INTEGER PRIMARY KEY, mint TEXT,
            started_at REAL, stopped_at REAL, status TEXT);
        CREATE TABLE candles (recording_id INTEGER, time REAL, open REAL,
            high REAL, low REAL, close REAL, volume REAL);
    """)
    t0 = 1_800_000_000.0
    conn.execute("INSERT INTO recordings VALUES (1,'SHORT',?,?,?)",
                 (t0, t0 + 384, "completed"))
    for i in range(384):
        p = 100.0 * (0.999 ** i)
        conn.execute("INSERT INTO candles VALUES (1,?,?,?,?,?,?)",
                     (t0 + i, p, p, p * 0.999, p, 1.0))
    conn.commit(); conn.close()
    monkeypatch.setattr(feed_store.data_store, "recordings_db_path",
                        lambda sel: db)
    monkeypatch.setattr(feed_store.data_store, "normalize_recordings_db",
                        lambda s: s)
    feed_store.record_event("SHORT", "autofeed", "fed", reason="test",
                            symbol="SHORT", ts=t0 - 100)
    # terminal + short: computed with a partial window
    with monkeypatch.context() as mp:
        mp.setattr(feed_store.time, "time", lambda: t0 + 3600)
        n = feed_store.run_outcome_reaper()
    assert n == 1
    import json as _json
    conn = sqlite3.connect(str(feed_store.FEED_DB))
    conn.row_factory = sqlite3.Row
    out = conn.execute("SELECT candle_count_window, forward_return_pct_30m "
                       "FROM feed_outcomes WHERE mint='SHORT'").fetchone()
    assert out is not None and out["candle_count_window"] == 384
    assert out["forward_return_pct_30m"] < 0
    conn.close()
