"""session_calibrator.py — Physics-based SDE coefficient calibration (iter84b).

Estimates all 13 free SDE coefficients from the *observed token population*:
the last N completed recordings before the current session start.  This is the
ground truth about what the engine will actually trade — not global macro signals.

Every coefficient has a closed-form relationship to observable candle statistics
(log-return autocorrelation, order-flow diffusion, pool-SOL dynamics), derived
by inverting each SDE's stationary distribution equations.

Public API
----------
    # Sync (backtests — reads DB, no network):
    overrides = calibrate_from_history(recording_started_at_unix)

    # Async (live sessions — runs DB query in executor thread):
    overrides = await calibrate_async()

Both return a dict ready to merge into engine_kwargs.  Falls back to
_ALWAYS_EXPLICIT (no SDE changes, production stack byte-parity) on any error.

Architecture invariants
-----------------------
1. Pure function of recording-corpus candle history (price_data.db + the
   unseen corpus, pooled by default); no network calls.
2. Backtest-safe: uses only recordings with started_at < before_unix.
3. Fallback on any DB error / insufficient data → _ALWAYS_EXPLICIT only.
4. The 5 delay/gate knobs (_ALWAYS_EXPLICIT) are always included to prevent
   pop-fallback drift (AGENTS.md invariant 4).
5. All estimators are clipped to physically plausible ranges to prevent
   degenerate coefficient vectors from noise in thin populations.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import sqlite3
import time
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

# ── DB paths ─────────────────────────────────────────────────────────────────
# Active recording corpus (live sessions + default mint-history reads) — the
# same corpus selector data_store exposes to the backtester UI.  It is the
# "unseen" corpus (live + holdout) by default.
_DB_PATH = os.environ.get("PUMPCHART_PRICE_DB") or os.path.join(
    os.path.dirname(__file__), "data", "unseen_database.db")
# Frozen paper cohort (the original 3,567-tape DB).  Independent of the active
# corpus so calibration can pool both without collapsing them.
_ORIGINAL_DB_PATH = os.environ.get("PUMPCHART_ORIGINAL_DB") or os.path.join(
    os.path.dirname(__file__), "data", "price_data.db")

# ── iter102c: population source ──────────────────────────────────────────────
# "pool_all" (default) merges BOTH recording corpora into one population:
#   unseen   — backend/data/unseen_database.db (live/holdout corpus),
#              relocatable with PUMPCHART_PRICE_DB
#   original — backend/data/price_data.db (frozen paper cohort),
#              relocatable with PUMPCHART_ORIGINAL_DB
# "selected" reproduces the pre-iter102c behaviour byte-exactly (the single
# db_path passed by the caller, LIMIT n_recs).

# Audit of the last population calibration call (diagnostics / tests).
_last_population_audit: dict = {}


def _corpus_paths() -> dict[str, str]:
    """Resolve the two recording corpora for a pooled calibration.

    Read at call time so PUMPCHART_PRICE_DB / PUMPCHART_ORIGINAL_DB relocations
    (and test monkeypatching) are honoured.
    """
    unseen = os.environ.get("PUMPCHART_PRICE_DB") or _DB_PATH
    original = os.environ.get("PUMPCHART_ORIGINAL_DB") or _ORIGINAL_DB_PATH
    return {"unseen": unseen, "original": original}


def _select_corpora(source: str, db_path: str) -> dict[str, str]:
    """Map a popcal source selector to {corpus_name: db_path}."""
    if source == "selected":
        return {"selected": str(db_path)}
    if source == "pool_all":
        return _corpus_paths()
    raise ValueError(f"unknown population source {source!r}")

# ── Number of recent recordings to use as population sample ──────────────────
N_POPULATION_RECS = 50
# NOTE (2026-12-01): a fixed per-corpus quota (25/25) was tried and REVERTED.
# It lowers last night's loss only by forcing outdated Jul-Oct tapes into the
# calibration sample of Nov sessions (every traded tape had >=52 live
# recordings before its cutoff, so the newest-50 pool is pure era-matched
# live tapes; q10 and q40 both collapse to the same 40/10 mix and the 25/25
# "win" is a 4-tape in-sample lottery — per-tape winners differ between
# coefficient sets).  The newest-50 merge IS the era-first rule: it uses the
# live corpus when it can fill the sample and backfills from the frozen OG
# corpus only while the live corpus is small.  Calibrating old physics into
# new tapes is not a fix; fixing the TAPES is (see the autofeed dual-window
# selection).

# ── Minimum recordings required to output calibrated values ──────────────────
MIN_RECS_REQUIRED = 10

# ── Always-explicit knobs (invariant 4: prevent pop-fallback drift) ───────────
_ALWAYS_EXPLICIT: dict = {
    "v2_exit_delay_seconds":     20.0,
    "v2_exit_delay_armed_only":   1.0,
    "v2_entry_delay_seconds":     0.0,
    "v2_holder_flow_entry_block": 0.0,
    "v2_holder_flow_exit_enable": 0.0,
}

# ── Clipping bounds for each estimated coefficient ────────────────────────────
# (lo, hi) — derived from the SDE physics: values outside these ranges would
# make the filter either degenerate (collapse) or useless (pure noise).
#
# STABILITY RULE: process-noise floors set to ≥ DEFAULT/2.
# A floor below DEFAULT/2 causes UKF overconfidence (P too tight → ill-conditioned
# Cholesky → sigma-point degeneration → catastrophic state collapse).
# This was empirically verified by binary-search isolation on crash recordings.
_CLIP: dict[str, tuple[float, float]] = {
    "sigma_mu":   (0.05, 0.50),   # drift shock — floor 0.05 (phi-saturation stability)
    "lambda_mu":  (0.02, 0.80),   # drift OU rate
    "kappa_mu":   (0.01, 0.20),   # flow→drift coupling
    "sigma_phi":  (0.05, 0.15),   # phi noise — ceiling=DEFAULT (phi→mu→h cascade risk)
    "alpha":      (0.05, 1.00),   # order-flow OU rate
    "beta":       (0.50, 3.00),   # volume→flow coupling
    "eta":        (0.02, 0.50),   # log-var OU rate
    "sigma_h":    (0.10, 0.35),   # vol-of-vol — floor 0.10 (overconfident h crashes)
    "theta":      (0.02, 0.50),   # liquidity OU rate
    "sigma_ell":  (0.05, 0.50),   # liquidity diffusion — floor 0.05 (overconfident ell crashes)
    "zeta":       (0.15, 1.00),   # liq jump magnitude — floor 0.15 (zeta=0.05 alone crashes)
    "lambda_0":   (1/86400, 1/120),
    "tau_max":    (10, 60),
}

# KDE memory is a structural engine hyperparameter (tw_window_seconds=14400),
# not a duration that can be inferred from a short pre-session sample.  The
# previous calibration set lambda_0=1/sample-span, which on thin surfaces
# collapsed the volume-KDE memory from 4 h to ~2 min and measurably clipped
# winners on the recent tapes (2026-12-21 ablation).  Treat sample duration as
# evidence only after 172800 s (2 days): below that, retain the engine's 4 h
# memory; above it, preserve the population estimate.  tau_max likewise came
# from a VR statistic returned as None below 300 candles, then legacy/clipping
# forced the 10 s floor on thin samples; require direct VR evidence before
# accepting a 10 s horizon, otherwise retain the structural 30 s default.
LAMBDA0_MIN_EVIDENCE_DURATION_S = 172800.0
TAU_VR_MIN_CANDLES = 300


# ── SQL: fetch last N completed recordings before a timestamp ─────────────────
_REC_QUERY = """
SELECT id, started_at, stopped_at
FROM recordings
WHERE status='completed'
  AND stopped_at IS NOT NULL
  AND stopped_at <= ?
  AND started_at < ?
  AND started_at > 0
ORDER BY started_at DESC
LIMIT ?
"""

# ── SQL: get candles for a set of recording IDs ───────────────────────────────
# Requires only that close > 0 (pool_sol may be 0 for pre-vault-diff recordings;
# the per-recording estimator handles missing pool data gracefully).
# Causal guard: only candles with time < before_unix are read, so a recording
# that was still running at the calibration cutoff can never leak its tail.
_CANDLE_QUERY = """
SELECT recording_id, open, high, low, close, volume, buy_volume, sell_volume, pool_sol
FROM candles
WHERE recording_id IN ({placeholders})
  AND time < ?
  AND close > 0
  AND open > 0
ORDER BY recording_id, rowid
"""


# ── iter90d: variance-ratio decision horizon (τ) ─────────────────────────────
# The legacy tau formula (clamp(1/lambda_mu, 10, min(60, duration/8))) conflates
# the drift mean-reversion timescale with the DECISION HORIZON and saturates at
# its floor (tau=10) on ~100% of sessions.  The VR estimator instead measures
# the horizon H* at which directional variance per unit time peaks — the coin's
# trend-resolution timescale.  H* differentiates coins bimodally (chop-dominant
# H*=15 vs trend-dominant H*≥30; measured on 40 snapshot recordings): chop
# coins should keep the engine conservative (short horizon → high P⁰ mass),
# trend coins reward commitment (long horizon → decisive P±).
TAU_VR_LADDER = (15, 30, 60, 120, 240, 480)
# Default scale mapping H* → tau_max; screened by campaign cells.
TAU_VR_SCALE = 0.25


def _tau_vr_from_closes(closes: "np.ndarray") -> Optional[float]:
    """Argmax horizon of directional variance per unit time (None if too thin)."""
    n = len(closes)
    if n < 300:
        return None
    lc = np.log(np.maximum(np.asarray(closes, dtype=float), 1e-30))
    best_h, best_v = None, -1.0
    for H in TAU_VR_LADDER:
        if n <= H + 10:
            break
        r = lc[H:] - lc[: n - H]
        v = float(np.var(r)) / H
        if v > best_v:
            best_v, best_h = v, float(H)
    return best_h


# ── Per-recording statistics ──────────────────────────────────────────────────

def _safe_lag1_autocorr(arr: np.ndarray) -> float:
    """Lag-1 autocorrelation, returns 0.0 on degenerate input."""
    if len(arr) < 4:
        return 0.0
    x = arr[:-1]
    y = arr[1:]
    mx, my = x.mean(), y.mean()
    cov = float(np.mean((x - mx) * (y - my)))
    vx = float(np.mean((x - mx) ** 2))
    vy = float(np.mean((y - my) ** 2))
    denom = math.sqrt(max(vx * vy, 1e-30))
    rho = cov / denom
    return float(np.clip(rho, -0.9999, 0.9999))


def _compute_rec_stats(candles: np.ndarray, duration_s: float) -> Optional[dict]:
    """Compute statistics for one recording from its candle array.

    Parameters
    ----------
    candles : ndarray shape (N, 9) — [rec_id, open, high, low, close,
              volume, buy_volume, sell_volume, pool_sol]
    duration_s : float — recording duration in seconds

    Returns None if too few candles.
    """
    if len(candles) < 20:
        return None

    closes   = candles[:, 4].astype(float)
    volumes  = candles[:, 5].astype(float)
    buy_vol  = candles[:, 6].astype(float)
    sell_vol = candles[:, 7].astype(float)
    pool_sol = candles[:, 8].astype(float)

    # Log-returns (1-second candles → Δt = 1s)
    lr = np.diff(np.log(np.maximum(closes, 1e-30)))
    if len(lr) < 4:
        return None

    # ── sigma_mu: std of second-difference of log-returns ────────────────────
    # The second difference removes linear drift, isolating the innovation.
    # For OU: Var(Δ²r) ≈ 2·sigma_mu²·dt at short lags.
    if len(lr) >= 3:
        d2r = np.diff(lr)
        sigma_mu_est = float(np.std(d2r)) / math.sqrt(2.0)
    else:
        sigma_mu_est = float(np.std(lr))

    # ── lambda_mu: drift OU rate ──────────────────────────────────────────────
    # At 1-second candle resolution, individual log-returns are near-random
    # (lag-1 autocorr ≈ 0), so the tick-level autocorrelation estimator
    # collapses to the clip ceiling.  Instead, estimate from the coarser
    # 10-candle smoothed return series to capture the economically meaningful
    # drift persistence timescale.
    SMOOTH_W = 10
    if len(closes) >= SMOOTH_W * 2:
        coarse_lr = np.array([
            math.log(max(closes[i + SMOOTH_W], 1e-30) / max(closes[i], 1e-30))
            for i in range(0, len(closes) - SMOOTH_W, SMOOTH_W)
        ])
        rho1_coarse = _safe_lag1_autocorr(coarse_lr)
        abs_rho1 = max(abs(rho1_coarse), 1e-6)
        # ρ_1(coarse) = exp(-lambda_mu * SMOOTH_W) → lambda_mu = -log(ρ)/SMOOTH_W
        lambda_mu_est = max(-math.log(abs_rho1) / SMOOTH_W, 0.0)
    else:
        rho1_price = _safe_lag1_autocorr(lr)
        abs_rho1 = max(abs(rho1_price), 1e-6)
        lambda_mu_est = max(-math.log(abs_rho1), 0.0)

    # ── kappa_mu: order-flow → drift coupling ─────────────────────────────────
    # Estimate as cov(Δr, Δφ) / var(Δφ), the regression coeff.
    # φ = normalized buy-sell imbalance
    tot_vol = np.maximum(volumes, 1e-9)
    phi_series = (buy_vol - sell_vol) / tot_vol
    if len(phi_series) >= 4:
        dphi = np.diff(phi_series)
        dlr  = lr[:len(dphi)]
        dphi_var = float(np.var(dphi))
        if dphi_var > 1e-12:
            kappa_mu_est = float(np.cov(dlr, dphi)[0, 1]) / dphi_var
        else:
            kappa_mu_est = 0.05
    else:
        kappa_mu_est = 0.05

    # ── sigma_phi: order-flow diffusion coefficient ───────────────────────────
    # The observed std of φ = stationary std = sigma_phi / sqrt(2*alpha).
    # Invert: sigma_phi_sde = obs_std * sqrt(2*alpha).
    # We compute alpha_est below; for the first pass use a provisional alpha
    # from coarse autocorrelation.  After alpha_est is finalised we recompute.
    obs_phi_std = float(np.std(phi_series)) if len(phi_series) > 1 else 0.15

    # ── alpha: order-flow OU rate ─────────────────────────────────────────────
    # φ is also near-random at tick level; use same coarse-smoothing approach.
    if len(phi_series) >= SMOOTH_W * 2:
        coarse_phi = np.array([
            float(np.mean(phi_series[i:i + SMOOTH_W]))
            for i in range(0, len(phi_series) - SMOOTH_W, SMOOTH_W)
        ])
        rho1_phi_c = _safe_lag1_autocorr(coarse_phi)
        abs_rho1_phi = max(abs(rho1_phi_c), 1e-6)
        alpha_est = max(-math.log(abs_rho1_phi) / SMOOTH_W, 0.0)
    else:
        rho1_phi = _safe_lag1_autocorr(phi_series)
        abs_rho1_phi = max(abs(rho1_phi), 1e-6)
        alpha_est = max(-math.log(abs_rho1_phi), 0.0)

    # ── sigma_phi: phi process noise (unmodeled residual in the OU update) ─────
    # In the engine, phi propagates deterministically: phi_{t+1} = phi_t*(1-alpha*dt)
    # + beta*obs_ratio*dt.  sigma_phi is the Q-matrix entry for phi — the
    # filter's uncertainty about how much unmodeled noise phi has each step.
    # Estimator: std of the first-difference Δphi ≈ tick-to-tick phi change,
    # which upper-bounds the residual (includes the OU + observed-flow components).
    # The SDE diffusion coefficient must remain modest (< 0.20) to avoid
    # large Kalman gains in phi that cascade through kappa_mu → mu → h blowup.
    if len(phi_series) >= 4:
        dphi_innov = np.diff(phi_series)
        sigma_phi_est = float(np.std(dphi_innov))
    else:
        sigma_phi_est = 0.15

    # ── beta: volume → flow coupling ─────────────────────────────────────────
    # The engine feeds beta*(buy-sell)/(vol+eps) into the phi observation step.
    # We want typical flow inputs to have magnitude ~ obs_phi_std.
    # imbalance_ratio = (buy-sell)/(vol+eps) is dimensionless ±1.
    # So beta ≈ obs_phi_std / std(imbalance_ratio); clipped to [0.50, 3.00].
    imbalance_ratio = (buy_vol - sell_vol) / np.maximum(volumes, 1e-9)
    std_ratio = float(np.std(imbalance_ratio)) if len(imbalance_ratio) > 1 else 1.0
    # Use observed phi std (not SDE diffusion coeff) for beta scaling
    beta_est = obs_phi_std / max(std_ratio, 1e-6)

    # ── eta: log-variance OU rate ─────────────────────────────────────────────
    # Use coarse smoothing for the same reason as lambda_mu.
    lr_sq = lr ** 2
    lr_sq_safe = np.maximum(lr_sq, 1e-20)
    log_r2 = np.log(lr_sq_safe)
    if len(log_r2) >= SMOOTH_W * 2:
        coarse_log_r2 = np.array([
            float(np.mean(log_r2[i:i + SMOOTH_W]))
            for i in range(0, len(log_r2) - SMOOTH_W, SMOOTH_W)
        ])
        rho1_h_c = _safe_lag1_autocorr(coarse_log_r2)
        abs_rho1_h = max(abs(rho1_h_c), 1e-6)
        eta_est = max(-math.log(abs_rho1_h) / SMOOTH_W, 0.0)
    else:
        rho1_h = _safe_lag1_autocorr(log_r2)
        abs_rho1_h = max(abs(rho1_h), 1e-6)
        eta_est = max(-math.log(abs_rho1_h), 0.0)

    # ── sigma_h: vol-of-vol ───────────────────────────────────────────────────
    # Estimate from EWMA variance series rather than raw log(r²).
    # Raw log(r²) hits -46 on near-zero-return candles, making Δlog(r²)
    # enormous and always pushing sigma_h to the clip ceiling → filter blowup.
    # Instead: compute a 10-tick EWMA of r² (smoothed realised variance),
    # then take the IQR-normalised std of its log-differences.
    if len(lr) >= 20:
        ewma_var = np.zeros(len(lr))
        a_ewma = 2.0 / (SMOOTH_W + 1)   # span-10 EWMA decay factor
        ewma_var[0] = lr[0] ** 2
        for i in range(1, len(lr)):
            ewma_var[i] = a_ewma * lr[i] ** 2 + (1 - a_ewma) * ewma_var[i - 1]
        ewma_var = np.maximum(ewma_var, 1e-20)
        log_ewma = np.log(ewma_var)
        delta_lv = np.diff(log_ewma)
        # IQR-based robust std (÷ 1.349 converts IQR to σ for normal)
        q25, q75 = np.percentile(delta_lv, [25, 75])
        iqr = q75 - q25
        sigma_h_est = float(iqr / 1.349) if iqr > 0 else 0.20
    else:
        sigma_h_est = 0.20

    # ── Liquidity parameters — only from candles with real pool data ──────────
    pool_mask = pool_sol > 0
    pool_valid = pool_sol[pool_mask]
    vol_valid  = volumes[pool_mask]

    if np.sum(pool_mask) >= 20:
        log_pool = np.log(np.maximum(pool_valid, 1e-9))

        # theta: pool-SOL OU rate (coarse-smoothed)
        if len(log_pool) >= SMOOTH_W * 2:
            coarse_pool = np.array([
                float(np.mean(log_pool[i:i + SMOOTH_W]))
                for i in range(0, len(log_pool) - SMOOTH_W, SMOOTH_W)
            ])
            rho1_ell_c = _safe_lag1_autocorr(coarse_pool)
            abs_rho1_ell = max(abs(rho1_ell_c), 1e-6)
            theta_est = max(-math.log(abs_rho1_ell) / SMOOTH_W, 0.0)
        else:
            rho1_ell = _safe_lag1_autocorr(log_pool)
            abs_rho1_ell = max(abs(rho1_ell), 1e-6)
            theta_est = max(-math.log(abs_rho1_ell), 0.0)

        # sigma_ell: std of Δlog(pool_sol), trimmed
        if len(log_pool) >= 3:
            dlog_pool = np.diff(log_pool)
            dlog_pool_clip = dlog_pool[np.abs(dlog_pool) < 3.0]
            sigma_ell_est = float(np.std(dlog_pool_clip)) if len(dlog_pool_clip) > 1 else 0.10
        else:
            sigma_ell_est = 0.10

        # zeta: median |Δlog(pool_sol)| on high-volume spikes
        med_vol = float(np.median(vol_valid)) if len(vol_valid) > 0 else 0.0
        if med_vol > 0 and len(log_pool) > 1:
            spike_mask = vol_valid[:-1] > 3.0 * med_vol  # align to diff
            dlog = np.diff(log_pool)
            spike_vals = dlog[spike_mask[:len(dlog)]]
            zeta_est = float(np.median(np.abs(spike_vals))) if len(spike_vals) > 0 else 0.30
        else:
            zeta_est = 0.30
    else:
        # No pool data for this recording — leave liquidity params as None
        # so they're excluded from population median and fall back to DEFAULT_CONFIG
        theta_est = None
        sigma_ell_est = None
        zeta_est = None

    stats: dict = {
        "sigma_mu":  sigma_mu_est,
        "lambda_mu": lambda_mu_est,
        "kappa_mu":  kappa_mu_est,
        "sigma_phi": sigma_phi_est,
        "alpha":     alpha_est,
        "beta":      beta_est,
        "eta":       eta_est,
        "sigma_h":   sigma_h_est,
        "duration_s": duration_s,
        "n_candles": int(len(candles)),
    }
    # iter90d: VR decision-horizon statistic (cheap; the OVERRIDES application
    # is gated by the caller's tau_vr flag — OFF keeps the legacy formula).
    tau_vr = _tau_vr_from_closes(closes)
    if tau_vr is not None:
        stats["tau_vr"] = tau_vr
    if theta_est is not None:
        stats["theta"] = theta_est
    if sigma_ell_est is not None:
        stats["sigma_ell"] = sigma_ell_est
    if zeta_est is not None:
        stats["zeta"] = zeta_est
    return stats


# ── Population aggregation (median across recordings) ────────────────────────

def _aggregate_population(rec_stats: list[dict]) -> dict:
    """Aggregate per-recording stats into population-level medians."""
    if not rec_stats:
        return {}

    # Collect all keys that appear across any recording (union)
    all_keys = set()
    for s in rec_stats:
        all_keys.update(s.keys())
    all_keys.discard("duration_s")

    result = {}
    for k in all_keys:
        vals = [
            s[k] for s in rec_stats
            if s.get(k) is not None and math.isfinite(s[k])
        ]
        if vals:
            result[k] = float(np.median(vals))
        # else: key absent → falls back to DEFAULT_CONFIG for that coeff

    durations = [s["duration_s"] for s in rec_stats if s.get("duration_s", 0) > 0]
    if durations:
        result["duration_s"] = float(np.median(durations))

    return result


# ── Formula layer: population stats → coefficient overrides ──────────────────

def _population_to_overrides(pop: dict, tau_vr: bool = False,
                             tau_scale: float = TAU_VR_SCALE,
                             evidence_limited: bool = False) -> dict:
    """Apply physics formulas to translate population medians → SDE coefficients.

    Each formula inverts or maps an estimator derived from the token population
    to the corresponding engine coefficient, then clips to the physical range.

    iter90d: when `tau_vr` is set and the population carries a `tau_vr` median,
    tau_max comes from the variance-ratio horizon (scale × H*) instead of the
    legacy lambda_mu inversion (which saturates at its floor on every tape).

    2026-12-21: when ``evidence_limited`` is true (mint-history / rolling
    per-coin samples whose span is a single tape fragment), do not infer the
    structural KDE memory ``lambda_0`` from a short duration and do not emit a
    10 s ``tau_max`` floor without a real VR horizon.  Omitting a key lets the
    engine retain DEFAULT_CONFIG for it.  Population priors keep the legacy
    mapping (evidence_limited=False).
    """
    overrides: dict = {}

    def clip(key: str, val: float) -> float:
        lo, hi = _CLIP[key]
        return float(np.clip(val, lo, hi))

    # ── sigma_mu: drift shock std (per √s) ───────────────────────────────────
    if "sigma_mu" in pop:
        overrides["sigma_mu"] = clip("sigma_mu", pop["sigma_mu"])

    # ── lambda_mu: drift OU rate ─────────────────────────────────────────────
    if "lambda_mu" in pop:
        lm = pop["lambda_mu"]
        # Very low autocorr → lambda_mu estimate → ∞; cap at 0.80
        # Very high autocorr → lambda_mu → 0; floor at 0.02
        overrides["lambda_mu"] = clip("lambda_mu", lm)

    # ── kappa_mu: order-flow coupling ────────────────────────────────────────
    if "kappa_mu" in pop:
        overrides["kappa_mu"] = clip("kappa_mu", abs(pop["kappa_mu"]))

    # ── sigma_phi: order-flow diffusion ──────────────────────────────────────
    if "sigma_phi" in pop:
        overrides["sigma_phi"] = clip("sigma_phi", pop["sigma_phi"])

    # ── alpha: order-flow OU rate ─────────────────────────────────────────────
    if "alpha" in pop:
        overrides["alpha"] = clip("alpha", pop["alpha"])

    # ── beta: volume → flow coupling ─────────────────────────────────────────
    if "beta" in pop:
        # beta_est = sigma_phi / median_vol; scale so typical flow = sigma_phi
        overrides["beta"] = clip("beta", pop["beta"])

    # ── eta: log-variance OU rate ─────────────────────────────────────────────
    if "eta" in pop:
        overrides["eta"] = clip("eta", pop["eta"])

    # ── sigma_h: vol-of-vol ───────────────────────────────────────────────────
    if "sigma_h" in pop:
        overrides["sigma_h"] = clip("sigma_h", pop["sigma_h"])

    # ── theta: liquidity OU rate ──────────────────────────────────────────────
    if "theta" in pop:
        overrides["theta"] = clip("theta", pop["theta"])

    # ── sigma_ell: liquidity diffusion ────────────────────────────────────────
    if "sigma_ell" in pop:
        overrides["sigma_ell"] = clip("sigma_ell", pop["sigma_ell"])

    # ── zeta: liquidity jump magnitude ────────────────────────────────────────
    if "zeta" in pop:
        overrides["zeta"] = clip("zeta", pop["zeta"])

    # ── lambda_0: KDE decay rate = 1 / evidence duration ─────────────────────
    # 2026-12-21: the previous 1/sample-span mapping manufactured a 120 s KDE
    # memory whenever the pre-session sample was short.  That was the dominant
    # recent-tape failure (ablation: lambda_0 alone removes ~85% of the
    # default-config edge).  lambda_0 is a structural engine window, not a
    # quantity identified by a short sample: only let it move once the
    # evidence duration is at least two days; otherwise omit it so the
    # engine retains DEFAULT_CONFIG's 1/14400 (4 h) decay.
    if "duration_s" in pop and pop["duration_s"] > 0 and (
            not evidence_limited
            or pop["duration_s"] >= LAMBDA0_MIN_EVIDENCE_DURATION_S):
        lo, hi = _CLIP["lambda_0"]
        lambda_0_est = 1.0 / max(float(pop["duration_s"]), 1.0)
        overrides["lambda_0"] = float(np.clip(lambda_0_est, lo, hi))

    # ── tau_max: decision horizon ─────────────────────────────────────────────
    # iter90d VR path: tau_max = clamp(tau_scale × H*, _CLIP) where H* is the
    # variance-ratio argmax horizon — the coin's trend-resolution timescale.
    # The VR statistic is absent below TAU_VR_MIN_CANDLES; in that case omit
    # tau_max entirely (the engine retains its 30 s structural default) rather
    # than forcing the legacy 10 s floor from a thin sample.
    sample_n = pop.get("n_candles") or pop.get("n") or pop.get("count")
    if evidence_limited:
        has_tau_evidence = (
            (tau_vr and "tau_vr" in pop and pop["tau_vr"]
             and (sample_n is None or float(sample_n) >= TAU_VR_MIN_CANDLES))
            or (not tau_vr and sample_n is not None
                and float(sample_n) >= TAU_VR_MIN_CANDLES)
        )
    else:
        has_tau_evidence = True
    if has_tau_evidence and tau_vr and "tau_vr" in pop and pop["tau_vr"]:
        lo, hi = _CLIP["tau_max"]
        tau_raw = float(np.clip(tau_scale * pop["tau_vr"], lo, hi))
        tau_rounded = int(round(tau_raw / 5.0) * 5)
        tau_rounded = max(min(tau_rounded, int(hi)), int(lo))
        overrides["tau_max"] = tau_rounded
    elif (has_tau_evidence and "lambda_mu" in overrides
          and overrides["lambda_mu"] > 0):
        tau_from_lm = 1.0 / overrides["lambda_mu"]
        # Upper-bound by a fraction of session duration (never project > duration/8)
        if "duration_s" in pop and pop["duration_s"] > 0:
            tau_hi = min(60.0, max(10.0, pop["duration_s"] / 8.0))
        else:
            tau_hi = 60.0
        lo, _ = _CLIP["tau_max"]
        tau_raw = float(np.clip(tau_from_lm, lo, tau_hi))
        tau_rounded = int(round(tau_raw / 5.0) * 5)
        tau_rounded = max(min(tau_rounded, int(tau_hi)), int(lo))
        overrides["tau_max"] = tau_rounded

    return overrides


# ── iter90: per-coin harvest-geometry estimation ─────────────────────────────
# WHY A SECOND PARAMETER CHANNEL: the 13 SDE-coefficient estimators saturate at
# their stability floors on ~100% of sessions (init diagnostic 2026-09-18:
# sigma_mu/kappa_mu/sigma_h/theta/sigma_ell/zeta/tau_max all floor-pinned,
# sigma_phi/beta exactly DEFAULT) — after clipping, every session receives the
# same coefficient vector, so the causal calibration stack carries ~zero
# per-coin information and flips no decisions (iter89 screen: 0/96).
# The harvest geometry DOES differentiate coins: median forward-60 s max-up
# spans 2.7%→17.1% (p10→p90) across recordings — real, honest, per-coin signal
# read directly by the exit cascade (gain_retrace arms at +ARM% peak gain).

# Forward window (seconds) for the max-up statistic.
GEOM_RUNUP_WINDOW_S = 60
# Thinness bar, same as the SDE estimators (SMOOTH_W=10 coarse windows).
GEOM_MIN_CANDLES = 120
# arm_pct = GEOM_ARM_SCALE × runup_q50(%) clipped to bounds.
GEOM_ARM_SCALE = 1.0
GEOM_ARM_BOUNDS = (4.0, 14.0)

# Keys produced by the geometry estimator (pipelines treat them like the SDE
# clip keys for calibration-sourcing / audit purposes).
GEOMETRY_KEYS = ("gain_retrace_arm_pct",)


def estimate_geometry_from_candles(
    closes: "np.ndarray",
    highs: "np.ndarray",
    arm_scale: float = GEOM_ARM_SCALE,
    arm_bounds: tuple[float, float] = GEOM_ARM_BOUNDS,
) -> dict:
    """Estimate the harvest-arm threshold from a completed-candle tape.

    For each candle i with at least GEOM_RUNUP_WINDOW_S following candles,
    runup_i = max(high[i+1 .. i+K]) / close_i − 1.  The median runup is the
    tape's typical peak supply; the profit-lock arm tracks it so quiet coins
    arm the lock on their own scale and hot coins keep the wide trail.
    Pure function of past candles — causal by construction.
    Returns {} when the tape is too thin or degenerate.
    """
    c = np.asarray(closes, dtype=float)
    h = np.asarray(highs, dtype=float)
    n = len(c)
    K = GEOM_RUNUP_WINDOW_S
    if n < GEOM_MIN_CANDLES + K:
        return {}
    if not (np.all(np.isfinite(c)) and np.all(np.isfinite(h))):
        return {}
    if np.any(c <= 0) or np.any(h <= 0):
        return {}
    from numpy.lib.stride_tricks import sliding_window_view
    # rows i = highs[i+1 .. i+K] (strictly forward — the current candle's
    # own high is excluded so the statistic never sees the conditioning bar)
    win = sliding_window_view(h, K + 1)[:, 1:]
    fmax = win.max(axis=1)
    runup = fmax / c[: len(fmax)] - 1.0
    runup = runup[np.isfinite(runup)]
    if len(runup) < GEOM_MIN_CANDLES:
        return {}
    q50 = float(np.median(runup)) * 100.0
    if not math.isfinite(q50) or q50 <= 0.0:
        return {}
    arm = float(np.clip(arm_scale * q50, arm_bounds[0], arm_bounds[1]))
    return {"gain_retrace_arm_pct": arm, "runup_q50_pct": q50}


# ── Core calibration function ─────────────────────────────────────────────────

def _fetch_candidate_recordings(
    corpora: dict[str, str], before_unix: float, n_recs: int,
) -> list[dict]:
    """Newest n_recs completed recordings across every corpus (merged pool).

    Recording ids are NOT unique across corpora, so each candidate carries
    the corpus it came from; candles are later read from that same DB.

    The newest-first merge IS the era rule: when the live corpus can fill
    the sample it wins outright (era-matched); the frozen OG corpus is
    backfilled only while the live corpus is smaller than n_recs.  Do not
    add a fixed per-corpus quota (tried 2026-12-01, reverted): forcing
    outdated tapes into new sessions' calibration "improved" one 4-tape
    in-sample night by lottery, not by physics.
    """
    candidates: list[dict] = []
    for corpus, path in corpora.items():
        if not path or not os.path.exists(path):
            logger.info("[SessionCalibrator] corpus %s missing at %s — skipped",
                        corpus, path)
            continue
        conn = sqlite3.connect(path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                _REC_QUERY, (before_unix, before_unix, n_recs)
            ).fetchall()
        finally:
            conn.close()
        for r in rows:
            candidates.append({
                "corpus": corpus,
                "id": r["id"],
                "started_at": float(r["started_at"]),
                "duration_s": max(
                    float(r["stopped_at"] or 0) - float(r["started_at"]), 0.0
                ),
            })
    # Deterministic merge: newest first, corpus/id as tie-breaks (ids collide).
    candidates.sort(key=lambda c: (-c["started_at"], c["corpus"], c["id"]))
    return candidates[:n_recs]


def _fetch_pool_candles(
    corpora: dict[str, str], recs: list[dict], before_unix: float,
) -> list[tuple[str, sqlite3.Row]]:
    """Fetch candles for the pooled recordings, per owning corpus."""
    by_corpus: dict[str, list[int]] = {}
    for c in recs:
        by_corpus.setdefault(c["corpus"], []).append(c["id"])

    out: list[tuple[str, sqlite3.Row]] = []
    for corpus, ids in by_corpus.items():
        conn = sqlite3.connect(corpora[corpus], timeout=10.0)
        try:
            placeholders = ",".join("?" * len(ids))
            rows = conn.execute(
                _CANDLE_QUERY.format(placeholders=placeholders),
                [*ids, before_unix],
            ).fetchall()
        finally:
            conn.close()
        out.extend((corpus, row) for row in rows)
    return out


def calibrate_from_population(
    db_path: str,
    before_unix: float,
    n_recs: int = N_POPULATION_RECS,
    tau_vr: bool = False,
    tau_scale: float = TAU_VR_SCALE,
    source: str = "pool_all",
) -> dict:
    """Estimate SDE coefficients from recent recording population.

    Parameters
    ----------
    db_path : str
        Path to a recording DB. Only used when ``source='selected'``;
        ``pool_all`` reads the two corpora resolved by ``_corpus_paths()``.
    before_unix : float
        Only use recordings that started before this timestamp (backtest-safe).
    n_recs : int
        Number of recent recordings to include in the population sample
        (applied to the merged pool, not per corpus).
    tau_vr : bool
        iter90d: use the variance-ratio horizon for tau_max (default legacy).
    tau_scale : float
        iter90d: H* → tau_max mapping scale.
    source : str
        iter102c: "pool_all" (default) = unseen + original as ONE population;
        "selected" = legacy single-corpus sample (byte-exact revert).

    Returns
    -------
    dict
        Engine kwargs overrides merged with _ALWAYS_EXPLICIT.
        Returns _ALWAYS_EXPLICIT only on any error or thin population.
    """
    global _last_population_audit
    source = str(source or "pool_all")
    _last_population_audit = {
        "source": source, "n_recordings": 0, "per_corpus": {},
    }
    try:
        before_unix = math.floor(float(before_unix))
        corpora = _select_corpora(source, db_path)
        _last_population_audit["per_corpus"] = {k: 0 for k in corpora}

        # 1. Fetch the newest N recordings before the session start, across
        #    every corpus in the pool (one merged window, not N per corpus).
        pool = _fetch_candidate_recordings(corpora, before_unix, n_recs)
        if len(pool) < MIN_RECS_REQUIRED:
            logger.info(
                f"[SessionCalibrator] only {len(pool)} recordings before {before_unix:.0f},"
                f" need {MIN_RECS_REQUIRED} — using defaults"
            )
            return dict(_ALWAYS_EXPLICIT)

        durations = {(c["corpus"], c["id"]): c["duration_s"] for c in pool}

        # 2. Fetch all candles for those recordings (per owning corpus)
        candle_rows = _fetch_pool_candles(corpora, pool, before_unix)
        if not candle_rows:
            logger.info("[SessionCalibrator] no candle data — using defaults")
            return dict(_ALWAYS_EXPLICIT)

        # 3. Group candles by (corpus, recording_id) — ids collide across DBs
        by_rec: dict[tuple[str, int], list] = {}
        for corpus, row in candle_rows:
            by_rec.setdefault((corpus, row[0]), []).append(row)

        # 4. Compute per-recording statistics
        rec_stats: list[dict] = []
        geom_arms: list[float] = []
        for (corpus, rid), crows in by_rec.items():
            arr = np.array(crows, dtype=float)
            dur = durations.get((corpus, rid), 0.0)
            stats = _compute_rec_stats(arr, dur)
            if stats is not None:
                rec_stats.append(stats)
                _last_population_audit["per_corpus"][corpus] = (
                    _last_population_audit["per_corpus"].get(corpus, 0) + 1)
            # iter90: per-recording harvest-geometry estimate (amplitude
            # percentiles are robust on thin tapes where the SDE
            # autocorrelation estimators saturate).
            try:
                geom = estimate_geometry_from_candles(arr[:, 4], arr[:, 2])
            except Exception:
                geom = {}
            if "gain_retrace_arm_pct" in geom:
                geom_arms.append(geom["gain_retrace_arm_pct"])

        _last_population_audit["n_recordings"] = len(rec_stats)

        if len(rec_stats) < MIN_RECS_REQUIRED:
            logger.info(
                f"[SessionCalibrator] only {len(rec_stats)} recs with sufficient candles"
                f" — using defaults"
            )
            return dict(_ALWAYS_EXPLICIT)

        # 5. Aggregate to population medians
        pop = _aggregate_population(rec_stats)

        # 6. Apply physics formulas to get coefficient overrides
        overrides = _population_to_overrides(pop, tau_vr=tau_vr, tau_scale=tau_scale)

        # 6b. iter90: population harvest-geometry override (median arm).
        if geom_arms:
            overrides["gain_retrace_arm_pct"] = float(np.median(geom_arms))

        # 7. Merge with the explicit delay/gate knobs
        result = {**overrides, **_ALWAYS_EXPLICIT}

        logger.info(
            f"[SessionCalibrator] calibrated from {len(rec_stats)} recordings "
            f"[{source}: {_last_population_audit['per_corpus']}] "
            f"(before {before_unix:.0f}): "
            + ", ".join(f"{k}={v:.4g}" for k, v in sorted(overrides.items()))
        )
        return result

    except Exception as e:
        logger.warning(f"[SessionCalibrator] calibrate_from_population error: {e}")
        return dict(_ALWAYS_EXPLICIT)


# ── iter86: mint-history calibration (user proposal — full token picture) ───

# Minimum prior same-mint candles required for a mint-history estimate.
# 2026-12-04 (user directive): use every available pre-session sample rather
# than demanding 120 and falling straight to the population prior.  20 is the
# estimator's hard minimum (_compute_rec_stats needs two 10-candle windows).
# Thin fits are noisier but token-specific, which is the requested policy.
MIN_MINT_CANDLES = 20
# Cap on prior same-mint candles fed to the estimator (rolling tail — the
# most recent history is the relevant physics; also bounds query cost).
# A full 24-hour 1 s history is 86,400 rows; the 2-day public-RPC retention
# is the real upper bound on recoverable history.
MAX_MINT_CANDLES = 86400

_MINT_CANDLE_QUERY = """
SELECT c.time, c.open, c.high, c.low, c.close, c.volume,
       c.buy_volume, c.sell_volume, c.pool_sol
FROM candles c
JOIN recordings r ON r.id = c.recording_id
WHERE r.mint = ?
  AND r.started_at > 0
  AND r.started_at < ?
  AND c.time >= ?
  AND c.time < ?
  AND c.close > 0 AND c.open > 0
ORDER BY c.time ASC
"""


def calibrate_from_mint_history(
    mint: str,
    started_at_unix: float,
    db_path: str = _DB_PATH,
    lookback_seconds: float = 86400.0,
    tau_vr: bool = False,
    tau_scale: float = TAU_VR_SCALE,
    min_candles: int = MIN_MINT_CANDLES,
) -> dict:
    """Estimate SDE coefficients from THIS TOKEN's own prior tape.

    The user's proposal: instead of waiting for the live session's own first
    ~120 candles, use the token's real recorded history — the full picture of
    the coin being traded, available at tick 0 of the session.  In backtest
    this reads every candle from prior completed recordings of the SAME mint
    before the session start (deterministic, no lookahead — the session's own
    candles are never touched).  In live, the same-mint recordings in the DB
    play the same role; a chain-fetch path can extend coverage for mints the
    DB has never seen.

    ``min_candles`` defaults to the estimator's 20-sample floor (2026-12-04:
    use as much prior tape as exists instead of requiring 120).  A fit below
    that floor, or an empty history, returns ``{}`` and the caller uses the
    next calibration layer.
    """
    if not mint:
        return {}
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        before = math.floor(float(started_at_unix))
        lower = math.ceil(float(started_at_unix) - float(lookback_seconds))
        if not math.isfinite(lookback_seconds) or lookback_seconds <= 0:
            raise ValueError("lookback_seconds must be positive and finite")
        min_candles = int(min_candles)
        if min_candles < 20:
            min_candles = 20
        rows = conn.execute(
            _MINT_CANDLE_QUERY, (mint, before, lower, before)
        ).fetchall()
        # iter86d: union the persisted chain-fetch candles (live sessions on
        # mints this platform never recorded).  Same table, same filter —
        # live and backtest read identical rows, so parity holds.
        try:
            chain_rows_raw = conn.execute(
                """SELECT time, open, high, low, close, volume,
                          buy_volume, sell_volume, pool_sol, source
                   FROM mint_history_candles
                   WHERE mint=? AND time >= ? AND time < ? AND source IN ('chain', 'watch')
                   ORDER BY time ASC, source DESC""",
                (mint, lower, before),
            ).fetchall()
        except sqlite3.OperationalError:
            chain_rows_raw = []  # table not created yet
        conn.close()
    except Exception as e:
        logger.warning(f"[MintCal] query error: {e}")
        return {}

    has_watch = any(str(cr[9] or '') == 'watch' for cr in chain_rows_raw)
    chain_rows = [tuple(cr[:9]) for cr in chain_rows_raw]

    # union on 9-tuples (time, o, h, l, c, v, bv, sv, pool); dedupe by time —
    # recording candles win over chain candles at the same second
    merged = {r[0]: tuple(r) for r in rows}
    for cr in chain_rows:
        merged.setdefault(cr[0], tuple(cr))
    rows = [merged[t] for t in sorted(merged)]

    if len(rows) < min_candles:
        return {}

    # Keep only the rolling tail (most recent physics), then build the
    # (N, 9) candle array the estimator expects (rec-id column unused here).
    rows = rows[-MAX_MINT_CANDLES:]

    # 2026-12-21: gap-segmentation reverted.  Keeping the longest ≤10 s
    # bridged segment and forward-filling holes onto a 1 s grid shrank the
    # estimator window so duration_s collapsed to minutes: lambda_0 pinned at
    # its 1/120 ceiling, sigma_mu at its 0.05 floor, tau_max at 10 on ~90% of
    # fits (the iter90e VR horizon effectively disabled).  A/B on the unseen
    # first-100 benchmark: +0.5579 -> +0.6462 SOL (+5 trades, WR 69.2->71.6%)
    # over 100 tapes; the audit-100 cohort +0.5244 -> +0.6126.  The
    # pre-12-13 estimator path (full rows + full duration_s) is restored.
    arr = np.array([[0.0] + list(r[1:]) for r in rows], dtype=float)
    duration_s = float(rows[-1][0] - rows[0][0] + 1)

    try:
        stats = _compute_rec_stats(arr, duration_s)
    except Exception as e:
        logger.warning(f"[MintCal] estimator error: {e}")
        return {}
    if stats is None:
        return {}

    # Screen-phase watch tails are short dense fragments; a fit dominated by
    # them cannot identify the structural KDE memory lambda_0 or a 10 s tau
    # floor (2026-12-21).  Pre-watch / chain-only surfaces keep the legacy
    # mapping byte-exactly so older corpora replay unchanged.
    overrides = _population_to_overrides(
        stats, tau_vr=tau_vr, tau_scale=tau_scale,
        evidence_limited=has_watch)

    # iter90: harvest geometry from the same prior tape (the token's own
    # peak supply at tick 0).  Merged into the same overrides dict so it
    # rides the same calibration-sourcing / audit path as the coefficients.
    try:
        geom = estimate_geometry_from_candles(
            np.array([r[4] for r in rows], dtype=float),   # close
            np.array([r[2] for r in rows], dtype=float),   # high
        )
    except Exception as e:
        logger.warning(f"[MintCal] geometry estimator error: {e}")
        geom = {}
    # copy ONLY the override keys (runup_q50_pct is a diagnostic, not an
    # engine parameter — layer outputs must stay within the _CLIP/GEOMETRY
    # key contract)
    for gk in GEOMETRY_KEYS:
        if gk in geom:
            overrides[gk] = geom[gk]

    if not overrides:
        return {}

    logger.info(
        f"[MintCal] {mint[:8]} calibrated from {len(rows)} prior same-mint "
        f"candles: "
        + ", ".join(f"{k}={v:.4g}" for k, v in sorted(overrides.items()))
    )
    return overrides


# ── Public backtest path (sync) ───────────────────────────────────────────────

def calibrate_from_history(started_at_unix: float) -> dict:
    """Return override dict for a recording starting at `started_at_unix`.

    Reads the pooled recording corpora (unseen + original) — no network calls.

    Parameters
    ----------
    started_at_unix : float
        The recording's `started_at` Unix timestamp.

    Returns
    -------
    dict
        Engine kwargs overrides (only _ALWAYS_EXPLICIT if population too thin).
    """
    return calibrate_from_population(_DB_PATH, float(started_at_unix))


# ── iter85: per-coin online estimation ──────────────────────────────────────

# Minimum candles of THIS coin's own tape before a per-coin estimate is
# trusted.  Below this the tape is too thin for the autocorrelation/
# vol-of-vol estimators (SMOOTH_W=10 coarse windows need ≥~60 points).
MIN_SESSION_CANDLES = 120

# Rec-ids are irrelevant for per-coin estimation (single "recording");
# _compute_rec_stats indexes candles[:, 0] only for grouping.
_PERCOIN_REC_ID = -1


def estimate_from_session_arrays(
    closes: "np.ndarray",
    volumes: "np.ndarray",
    buy_volumes: "np.ndarray",
    sell_volumes: "np.ndarray",
    pool_sols: "np.ndarray",
    duration_s: float,
    tau_vr: bool = False,
    tau_scale: float = TAU_VR_SCALE,
    evidence_limited: bool = False,
) -> dict:
    """Estimate SDE coefficients from ONE coin's own candle tape.

    iter85 per-coin precision calibration: the "population" is the coin's
    rolling session window rather than the historical recording population.
    Same physics formulas, same _CLIP stability bounds, deterministic
    (pure numpy, no RNG).

    Returns {} when the tape is too thin or degenerate — callers keep their
    current coefficients (no partial updates).
    """
    n = len(closes)
    if n < MIN_SESSION_CANDLES:
        return {}

    # Degenerate-tape guard: a flat/ossified price series (std of log-returns
    # ~ 0) gives autocorrelation estimators pure noise — every coefficient
    # would clip to a bound.  Keep current coefficients instead.
    lr = np.diff(np.log(np.maximum(np.asarray(closes, dtype=float), 1e-30)))
    if len(lr) < 4 or float(np.std(lr)) < 1e-6:
        return {}

    candles = np.column_stack([
        np.full(n, float(_PERCOIN_REC_ID)),
        closes, closes, closes, closes,          # o/h/l/c (stats use close only)
        volumes, buy_volumes, sell_volumes, pool_sols,
    ])
    try:
        stats = _compute_rec_stats(candles, float(max(duration_s, 1.0)))
    except Exception as e:
        logger.warning(f"[PerCoinCal] estimator error: {e}")
        return {}
    if stats is None:
        return {}

    overrides = _population_to_overrides(
        stats, tau_vr=tau_vr, tau_scale=tau_scale,
        evidence_limited=evidence_limited)
    if not overrides:
        return {}
    return overrides


# ── Public live path (async) ──────────────────────────────────────────────────

_live_cache: dict = {"ts": 0.0, "overrides": None}
_LIVE_CACHE_TTL = 300.0  # 5 minutes


async def calibrate_async(force_refresh: bool = False) -> dict:
    """Return override dict by querying recent recordings from the DB.

    Runs the DB query in a thread-pool executor so it doesn't block the
    asyncio event loop.  Caches the result for 5 minutes.

    Parameters
    ----------
    force_refresh : bool
        If True, bypass the in-process cache.

    Returns
    -------
    dict
        Engine kwargs overrides.
    """
    global _live_cache
    now = time.time()
    if not force_refresh and _live_cache["overrides"] is not None:
        if now - _live_cache["ts"] < _LIVE_CACHE_TTL:
            return dict(_live_cache["overrides"])

    loop = asyncio.get_event_loop()
    overrides = await loop.run_in_executor(
        None,
        calibrate_from_population,
        _DB_PATH,
        now,  # before_unix = now: use all completed recordings
        N_POPULATION_RECS,
    )

    _live_cache["ts"] = now
    _live_cache["overrides"] = overrides
    return dict(overrides)


# ── Diagnostic helper ──────────────────────────────────────────────────────────

def summarize_population(before_unix: Optional[float] = None) -> dict:
    """Return raw population statistics (for diagnostics / smoke test).

    Returns the per-coeff medians before the physics formula layer,
    plus the number of recordings used.
    """
    if before_unix is None:
        before_unix = time.time()
    before_unix = math.floor(float(before_unix))
    try:
        conn = sqlite3.connect(_DB_PATH, timeout=10.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        rows = cur.execute(_REC_QUERY, (before_unix, before_unix, N_POPULATION_RECS)).fetchall()
        if not rows:
            conn.close()
            return {"n_recs": 0}
        rec_ids   = [r["id"] for r in rows]
        durations = {
            r["id"]: max(float(r["stopped_at"] or 0) - float(r["started_at"]), 0)
            for r in rows
        }
        placeholders = ",".join("?" * len(rec_ids))
        candle_rows = cur.execute(
            _CANDLE_QUERY.format(placeholders=placeholders), [*rec_ids, before_unix]
        ).fetchall()
        conn.close()
        by_rec: dict[int, list] = {}
        for row in candle_rows:
            by_rec.setdefault(row[0], []).append(row)
        rec_stats = []
        for rid, crows in by_rec.items():
            arr = np.array(crows, dtype=float)
            dur = durations.get(rid, 0.0)
            stats = _compute_rec_stats(arr, dur)
            if stats is not None:
                rec_stats.append(stats)
        pop = _aggregate_population(rec_stats)
        overrides = _population_to_overrides(pop)
        return {
            "n_recs": len(rec_stats),
            "population_medians": pop,
            "coefficient_overrides": overrides,
        }
    except Exception as e:
        return {"error": str(e)}
