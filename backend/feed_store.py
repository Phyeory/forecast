"""
Feed Store — SQLite persistence for AutoFeed candidates, organic-screen
verdicts, outcomes, and calibration audit.

Deliberately a SEPARATE database (backend/data/feed_data.db) from both
recording corpora (unseen_database.db / price_data.db): feed telemetry must
never contaminate the research corpora (AGENTS.md invariant 8).  Outcome
computation READS the unseen corpus through data_store's corpus selector so
the join always sees the same tapes the backtests replay.

Ported from branch `new-feed` (2026-11-16) and extended with
`organic_profiles` (the holder/funding forensic payload per mint) so every
gate decision and its evidence is replayable.

Layout:

    feed_events            — every candidate the feed processed, its screen
                             verdict + forward decision (fed / rejected /
                             skipped_dedup / dropped_stale / ...) and the
                             full vector as JSON.
    feed_outcomes          — per fed mint: tape-health metrics from the
                             recording's own first 30 minutes.  CAUSAL: only
                             candles at/after the feed event, only COMPLETED
                             recordings.
    organic_profiles       — raw holder-forensics payload + verdict per mint
                             (cache + audit trail; 10-min feed cache).
    feed_calibration_audit — structured gate-change events for the gate
                             fitter.

Graveyard guard: this is FEED-GATE calibration from TAPE HEALTH, not engine
SDE-coefficient recalibration (iter84b/85: quality up, tail exposure down,
PnL flat — do not resurrect).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

import data_store

logger = logging.getLogger("feed_store")

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)

FEED_DB = Path(os.environ.get("PUMPCHART_FEED_DB")
               or (DATA_DIR / "feed_data.db"))

# Outcome window (seconds after the feed event)
OUTCOME_WINDOW_S = 1800.0
# A recording must be at least this old (since its first candle) before the
# outcome is computed — gives the tape time to finish the window.
OUTCOME_MIN_AGE_S = OUTCOME_WINDOW_S + 120.0
# Recording candidates are joined by mint with this slack around event ts.
JOIN_SLACK_S = 600.0
# Holder-profile cache TTL (organic screen).  Holder state moves, but a
# 10-minute-old funding cluster is still the same cluster.
PROFILE_TTL_S = 600.0


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(FEED_DB), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _get_read_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{FEED_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def init_feed_db() -> None:
    with _get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS feed_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          REAL NOT NULL,
                mint        TEXT NOT NULL,
                source      TEXT NOT NULL,
                decision    TEXT NOT NULL,
                reason      TEXT DEFAULT '',
                symbol      TEXT DEFAULT '',
                market_cap  REAL DEFAULT 0,
                risk_score  REAL DEFAULT 0,
                vector_json TEXT DEFAULT '{}',
                market      TEXT DEFAULT 'pumpfun'
            );
            CREATE INDEX IF NOT EXISTS idx_feed_events_mint_ts
                ON feed_events(mint, ts);
            CREATE INDEX IF NOT EXISTS idx_feed_events_decision
                ON feed_events(decision);

            CREATE TABLE IF NOT EXISTS feed_outcomes (
                mint                   TEXT NOT NULL,
                event_ts               REAL NOT NULL,
                recording_id           INTEGER,
                computed_at            REAL,
                candle_count_window    INTEGER DEFAULT 0,
                max_drawdown_pct_30m   REAL,
                max_1s_dump_pct        REAL,
                price_death            INTEGER DEFAULT 0,
                forward_return_pct_30m REAL,
                PRIMARY KEY (mint, event_ts)
            );

            CREATE TABLE IF NOT EXISTS organic_profiles (
                mint          TEXT PRIMARY KEY,
                fetched_at    REAL NOT NULL,
                source        TEXT DEFAULT '',
                verdict       TEXT DEFAULT '',
                risk_score    REAL DEFAULT 0,
                reasons_json  TEXT DEFAULT '[]',
                metrics_json  TEXT DEFAULT '{}',
                payload_json  TEXT DEFAULT '{}',
                params_json   TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_organic_profiles_fetched
                ON organic_profiles(fetched_at);

            CREATE TABLE IF NOT EXISTS rug_blacklist (
                kind         TEXT NOT NULL,          -- 'creator' | 'mint'
                key          TEXT NOT NULL,
                mint         TEXT DEFAULT '',
                ts           REAL NOT NULL,
                reason       TEXT DEFAULT '',
                PRIMARY KEY (kind, key)
            );

            CREATE TABLE IF NOT EXISTS feed_calibration_audit (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           REAL NOT NULL,
                kind         TEXT NOT NULL,
                payload_json TEXT DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS market_context (
                ts                     REAL PRIMARY KEY,
                fetched_at             REAL NOT NULL,
                sol_usd                REAL,
                sol_chg_24h_pct        REAL,
                sol_chg_7d_pct         REAL,
                sol_chg_30d_pct        REAL,
                pumpswap_vol_24h_usd   REAL,
                pumpswap_vol_7d_usd    REAL,
                solana_dex_vol_24h_usd REAL,
                solana_dex_vol_7d_usd  REAL,
                venue_ratio            REAL,
                venue_share            REAL,
                raw_json               TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_market_context_ts
                ON market_context(ts);
        """)
        # Additive migration for databases created before the threshold-set
        # cache key existed (2026-11-27).
        try:
            cols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(organic_profiles)")}
            if "params_json" not in cols:
                conn.execute(
                    "ALTER TABLE organic_profiles ADD COLUMN params_json TEXT DEFAULT '{}'")
        except Exception:
            pass
        # Additive migration for multi-market feed events (2026-12-22).
        try:
            cols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(feed_events)")}
            if "market" not in cols:
                conn.execute(
                    "ALTER TABLE feed_events ADD COLUMN market TEXT DEFAULT 'pumpfun'")
        except Exception:
            pass


# ── writes ───────────────────────────────────────────────────────────────────

def record_event(
    mint: str,
    source: str,
    decision: str,
    reason: str = "",
    symbol: str = "",
    market_cap: float = 0.0,
    risk_score: float = 0.0,
    vector: Optional[dict] = None,
    ts: Optional[float] = None,
    market: str = "pumpfun",
) -> None:
    """Persist one feed decision.  Never raises — telemetry must not break the
    feed path."""
    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT INTO feed_events (ts, mint, source, decision, reason, symbol,"
                " market_cap, risk_score, vector_json, market) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ts if ts is not None else time.time(), mint, source, decision, reason,
                 symbol, market_cap, risk_score, json.dumps(vector or {}, default=str),
                 market or "pumpfun"),
            )
    except Exception as e:
        logger.warning(f"[FeedStore] record_event failed: {e}")


def record_profile(
    mint: str,
    *,
    source: str,
    verdict: str,
    risk_score: float,
    reasons: list,
    metrics: dict,
    payload: Optional[dict] = None,
    params: Optional[dict] = None,
    fetched_at: Optional[float] = None,
) -> None:
    """Persist the organic-screen evidence + verdict for one mint."""
    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO organic_profiles (mint, fetched_at, source,"
                " verdict, risk_score, reasons_json, metrics_json, payload_json,"
                " params_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (mint, fetched_at if fetched_at is not None else time.time(),
                 source, verdict, risk_score,
                 json.dumps(reasons or [], default=str),
                 json.dumps(metrics or {}, default=str),
                 json.dumps(payload or {}, default=str),
                 json.dumps(params or {}, default=str)),
            )
    except Exception as e:
        logger.warning(f"[FeedStore] record_profile failed: {e}")


def load_profile(mint: str, ttl_s: float = PROFILE_TTL_S,
                 params: Optional[dict] = None) -> Optional[dict]:
    """Fresh profile row (verdict + metrics + payload) or None.

    `params` is the threshold set that produced the verdict.  A cached row
    evaluated under DIFFERENT thresholds is a cache miss: changing the screen
    config must not keep re-applying an old verdict (2026-11-27).
    """
    try:
        with _get_read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM organic_profiles WHERE mint=?", (mint,)).fetchone()
        if row is None:
            return None
        if time.time() - float(row["fetched_at"]) > ttl_s:
            return None
        if params is not None:
            stored = json.loads(row["params_json"] or "{}")
            if stored != params:
                return None
        return {
            "mint": row["mint"],
            "fetched_at": row["fetched_at"],
            "source": row["source"],
            "verdict": row["verdict"],
            "risk_score": row["risk_score"],
            "reasons": json.loads(row["reasons_json"] or "[]"),
            "metrics": json.loads(row["metrics_json"] or "{}"),
            "payload": json.loads(row["payload_json"] or "{}"),
            "params": json.loads(row["params_json"] or "{}"),
        }
    except Exception as e:
        logger.debug(f"[FeedStore] load_profile failed: {e}")
        return None


def recent_screen_reject(mint: str, since_ts: float,
                         params: Optional[dict] = None) -> Optional[dict]:
    """Newest prior organic-screen reject for `mint` at/after `since_ts`.

    Durable reject memory (2026-12-10, TOWN case): the holder screen is a
    current-top-holders snapshot, so a bundled token can "clean up" simply by
    letting its launch cohort sell out of the top-20 window and then pass.
    The append-only `feed_events` ledger remembers the original reject for
    `reject_memory_hours` even though `organic_profiles` (10-min cache,
    INSERT OR REPLACE) has long been overwritten by the later pass.

    Only genuine screen rejects count: `decision='rejected'` autofeed events
    whose vector carries the screen metrics, excluding tape-probe rejects
    (`tape:*`) and excluding prior-memory pseudo-rejects
    (`prior_screen_reject...`) so a blocked retry cannot extend its own
    window.  When the stored event carries a `screen_params` fingerprint and
    it differs from the caller's current params, the reject is ignored (the
    user intentionally changed thresholds); legacy rejects without a
    fingerprint still block within the window.
    """
    try:
        with _get_read_conn() as conn:
            rows = conn.execute(
                "SELECT ts, reason, risk_score, vector_json FROM feed_events "
                "WHERE mint=? AND source='autofeed' AND decision='rejected' "
                "AND ts>=? ORDER BY ts DESC LIMIT 50",
                (mint, float(since_ts))).fetchall()
    except Exception as e:
        logger.debug(f"[FeedStore] recent_screen_reject failed: {e}")
        return None
    for row in rows:
        reason = str(row["reason"] or "")
        if reason.startswith("tape:") or reason.startswith("prior_screen_reject"):
            continue
        try:
            vector = json.loads(row["vector_json"] or "{}")
        except ValueError:
            vector = {}
        if not isinstance(vector, dict) or "screen" not in vector:
            continue
        stored_params = vector.get("screen_params")
        if params is not None and isinstance(stored_params, dict) \
                and stored_params and stored_params != params:
            continue
        return {
            "mint": mint,
            "ts": float(row["ts"]),
            "reasons": [r for r in reason.split(",") if r],
            "risk_score": float(row["risk_score"] or 0.0),
            "screen_params": stored_params if isinstance(stored_params, dict) else {},
        }
    return None


def blacklist_add(kind: str, key: str, *, mint: str = "",
                  reason: str = "") -> None:
    """Persist a rug verdict (creator or mint) so the feed never re-feeds it.

    Fully self-computed: the source of truth is OUR OWN tape verdict
    (tape_integrity rug_pull), never a third-party score."""
    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO rug_blacklist (kind, key, mint, ts, reason)"
                " VALUES (?,?,?,?,?)",
                (kind, key, mint, time.time(), reason),
            )
    except Exception as e:
        logger.warning(f"[FeedStore] blacklist_add failed: {e}")


def blacklist_all() -> dict[str, set[str]]:
    """{'creator': {...}, 'mint': {...}} — loaded once per feed tick."""
    out: dict[str, set[str]] = {"creator": set(), "mint": set()}
    try:
        with _get_read_conn() as conn:
            for row in conn.execute("SELECT kind, key FROM rug_blacklist"):
                if row["kind"] in out:
                    out[row["kind"]].add(row["key"])
    except Exception as e:
        logger.debug(f"[FeedStore] blacklist_all failed: {e}")
    return out


def record_outcome(
    mint: str,
    event_ts: float,
    recording_id: Optional[int],
    metrics: dict,
) -> None:
    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO feed_outcomes (mint, event_ts, recording_id,"
                " computed_at, candle_count_window, max_drawdown_pct_30m, max_1s_dump_pct,"
                " price_death, forward_return_pct_30m) VALUES (?,?,?,?,?,?,?,?,?)",
                (mint, event_ts, recording_id, time.time(),
                 metrics.get("candle_count_window"),
                 metrics.get("max_drawdown_pct_30m"),
                 metrics.get("max_1s_dump_pct"),
                 1 if metrics.get("price_death") else 0,
                 metrics.get("forward_return_pct_30m")),
            )
    except Exception as e:
        logger.warning(f"[FeedStore] record_outcome failed: {e}")


def record_market_context(cond: dict) -> None:
    """Persist one market-regime snapshot (additive extra fields in raw_json)."""
    try:
        fetched = float(cond.get("fetched_at") or time.time())
        ts = fetched
        with _get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO market_context (ts, fetched_at, sol_usd,"
                " sol_chg_24h_pct, sol_chg_7d_pct, sol_chg_30d_pct,"
                " pumpswap_vol_24h_usd, pumpswap_vol_7d_usd,"
                " solana_dex_vol_24h_usd, solana_dex_vol_7d_usd,"
                " venue_ratio, venue_share, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, fetched, cond.get("sol_usd"), cond.get("sol_chg_24h_pct"),
                 cond.get("sol_chg_7d_pct"), cond.get("sol_chg_30d_pct"),
                 cond.get("pumpswap_vol_24h_usd", cond.get("venue_vol_usd")),
                 cond.get("pumpswap_vol_7d_usd"),
                 cond.get("solana_dex_vol_24h_usd"),
                 cond.get("solana_dex_vol_7d_usd"),
                 cond.get("pumpswap_vol_ratio", cond.get("venue_ratio")),
                 cond.get("venue_share"),
                 json.dumps(cond, default=str)),
            )
    except Exception as e:
        logger.debug(f"[FeedStore] record_market_context failed: {e}")


def audit(kind: str, payload: dict) -> None:
    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT INTO feed_calibration_audit (ts, kind, payload_json) VALUES (?,?,?)",
                (time.time(), kind, json.dumps(payload, default=str)),
            )
    except Exception as e:
        logger.warning(f"[FeedStore] audit failed: {e}")


# ── outcome math (pure, testable) ────────────────────────────────────────────

def compute_tape_outcome(candles: list[dict], event_ts: float) -> dict:
    """Tape-health metrics over the first OUTCOME_WINDOW_S after the event.

    `candles`: [{time, open, high, low, close, ...}] ascending, 1 s cadence.
    Baseline = the open of the first candle at/after the event (the price the
    feed decided at).  STRICTLY CAUSAL: candles before the event are ignored.
    """
    window = [c for c in candles if float(c.get("time") or 0) >= event_ts
              and float(c.get("time") or 0) <= event_ts + OUTCOME_WINDOW_S]
    out: dict = {"candle_count_window": len(window), "max_drawdown_pct_30m": None,
                 "max_1s_dump_pct": None, "price_death": False,
                 "forward_return_pct_30m": None}
    if not window:
        return out
    base = float(window[0].get("open") or 0)
    if base <= 0:
        return out

    lows = [float(c.get("low") or 0) for c in window if float(c.get("low") or 0) > 0]
    if lows:
        out["max_drawdown_pct_30m"] = round((min(lows) / base - 1.0) * 100.0, 2)

    worst_1s = None
    flat_streak = 0
    max_flat = 0
    for c in window:
        o, cl = float(c.get("open") or 0), float(c.get("close") or 0)
        if o > 0 and cl > 0:
            chg = (cl / o - 1.0) * 100.0
            worst_1s = chg if worst_1s is None else min(worst_1s, chg)
        if o > 0 and abs(cl - o) / o <= 1e-9 and float(c.get("volume") or 0) == 0:
            flat_streak += 1
            max_flat = max(max_flat, flat_streak)
        else:
            flat_streak = 0
    out["max_1s_dump_pct"] = round(worst_1s, 2) if worst_1s is not None else None
    out["price_death"] = max_flat >= 60

    last = float(window[-1].get("close") or 0)
    if last > 0:
        out["forward_return_pct_30m"] = round((last / base - 1.0) * 100.0, 2)
    return out


# ── reaper (join fed events to recordings, compute outcomes) ─────────────────

def _find_recording_for_event(conn: sqlite3.Connection, mint: str, event_ts: float) -> Optional[int]:
    """Recording whose tape covers the event (mint match, started_at within
    slack before the event).  Reads the UNSEEN corpus (the live feed's corpus)
    through the corpus selector, read-only."""
    rec_id, _meta = _find_recording_meta(mint, event_ts)
    return rec_id


def _find_recording_meta(mint: str, event_ts: float) -> tuple[Optional[int], Optional[dict]]:
    """(recording_id, {status, stopped_at}) for the event's recording."""
    rec_db = data_store.recordings_db_path(data_store.normalize_recordings_db("unseen"))
    try:
        rconn = sqlite3.connect(f"file:{rec_db}?mode=ro", uri=True)
        rconn.row_factory = sqlite3.Row
        try:
            # The recording starts at `calibration_started_at`, which can be
            # minutes AFTER the feed event (autofeed queue + serialized chain
            # walk).  Use the same slack on both sides — the outcome math is
            # still strictly causal (only candles at/after event_ts count).
            row = rconn.execute(
                "SELECT id, status, stopped_at FROM recordings WHERE mint = ? "
                "AND started_at <= ? AND started_at >= ? "
                "ORDER BY started_at DESC LIMIT 1",
                (mint, event_ts + JOIN_SLACK_S, event_ts - JOIN_SLACK_S),
            ).fetchone()
            if row is None:
                return None, None
            return int(row["id"]), {
                "status": str(row["status"] or ""),
                "stopped_at": (float(row["stopped_at"])
                               if row["stopped_at"] is not None else None),
            }
        finally:
            rconn.close()
    except Exception as e:
        logger.debug(f"[FeedStore] recording lookup failed: {e}")
        return None, None


def _load_recording_candles(recording_id: int) -> Optional[list[dict]]:
    rec_db = data_store.recordings_db_path(data_store.normalize_recordings_db("unseen"))
    try:
        rconn = sqlite3.connect(f"file:{rec_db}?mode=ro", uri=True)
        rconn.row_factory = sqlite3.Row
        try:
            rows = rconn.execute(
                "SELECT time, open, high, low, close, volume FROM candles "
                "WHERE recording_id = ? ORDER BY time ASC",
                (recording_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            rconn.close()
    except Exception as e:
        logger.debug(f"[FeedStore] candle load failed: {e}")
        return None


def run_outcome_reaper(limit: int = 200) -> int:
    """Compute outcomes for fed events that lack them and whose window has
    fully elapsed.  Returns the number computed."""
    now = time.time()
    computed = 0
    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT e.id, e.mint, e.ts FROM feed_events e LEFT JOIN feed_outcomes o "
            "ON o.mint = e.mint AND o.event_ts = e.ts "
            "WHERE e.decision = 'fed' AND o.mint IS NULL AND e.ts <= ? "
            "ORDER BY e.ts ASC LIMIT ?",
            (now - OUTCOME_MIN_AGE_S, limit),
        ).fetchall()
        for r in rows:
            rec_id, meta = _find_recording_meta(r["mint"], r["ts"])
            if rec_id is None:
                # no recording covers this event — mark as computed-empty so
                # the reaper doesn't retry forever
                record_outcome(r["mint"], r["ts"], None,
                               {"candle_count_window": 0})
                continue
            candles = _load_recording_candles(rec_id)
            if not candles:
                continue
            last_t = float(candles[-1].get("time") or 0)
            if last_t < r["ts"] + OUTCOME_WINDOW_S:
                # A TERMINAL recording (status 'completed' / stopped_at set)
                # will never cover the full window: compute the outcome over
                # the available causal candles instead of retrying forever
                # (CATCLIPSE #291 ended at +1192s, TOWN #292 at +384s).
                # candle_count_window exposes that the window was partial.
                terminal = bool(meta and (
                    meta.get("status") == "completed"
                    or meta.get("stopped_at") is not None))
                if not terminal:
                    continue   # still running — retry later
            metrics = compute_tape_outcome(candles, r["ts"])
            record_outcome(r["mint"], r["ts"], rec_id, metrics)
            computed += 1
    if computed:
        logger.info(f"[FeedStore] outcome reaper computed {computed} tape outcomes")
    return computed


# ── stats ────────────────────────────────────────────────────────────────────

def stats() -> dict:
    try:
        with _get_read_conn() as conn:
            ev = conn.execute(
                "SELECT COUNT(*) AS n, "
                "SUM(CASE WHEN decision='fed' THEN 1 ELSE 0 END) AS fed "
                "FROM feed_events").fetchone()
            oc = conn.execute("SELECT COUNT(*) AS n FROM feed_outcomes").fetchone()
            last = conn.execute("SELECT MAX(ts) AS t FROM feed_events").fetchone()
            with_outcome = conn.execute(
                "SELECT COUNT(*) AS n FROM feed_events e JOIN feed_outcomes o "
                "ON o.mint = e.mint AND o.event_ts = e.ts WHERE e.decision='fed'"
            ).fetchone()
            prof = conn.execute(
                "SELECT COUNT(*) AS n FROM organic_profiles").fetchone()
            prof_rej = conn.execute(
                "SELECT COUNT(*) AS n FROM organic_profiles WHERE verdict='reject'"
            ).fetchone()
            return {
                "events": ev["n"] or 0,
                "events_fed": ev["fed"] or 0,
                "outcomes": oc["n"] or 0,
                "fed_with_outcome": with_outcome["n"] or 0,
                "profiles": prof["n"] or 0,
                "profiles_rejected": prof_rej["n"] or 0,
                "last_event_ts": last["t"],
                "db": str(FEED_DB),
            }
    except Exception as e:
        return {"error": str(e), "db": str(FEED_DB)}


# init on import (idempotent)
init_feed_db()
