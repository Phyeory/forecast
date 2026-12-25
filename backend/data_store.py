"""
Data Store — SQLite persistence for price recordings and backtest results.

Recording corpora:
  1. unseen_database.db — live sessions + the unseen holdout window. This is
     the default corpus for live recording and for every backtest.
  2. price_data.db      — the frozen 3,567-tape paper cohort (original DB).
Backtest results always go to backtest_data.db.

Set ``PUMPCHART_PRICE_DB`` / ``PUMPCHART_ORIGINAL_DB`` to relocate either
corpus (research/rollback escape hatch).
"""

from __future__ import annotations
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)

# Active recording corpus (live writes + default backtest source).
# ``PUMPCHART_PRICE_DB`` is the rollback / research escape hatch.
PRICE_DB = Path(os.environ.get("PUMPCHART_PRICE_DB") or (DATA_DIR / "unseen_database.db"))
# Frozen paper cohort (the 3,567 original tapes).
ORIGINAL_DB = Path(os.environ.get("PUMPCHART_ORIGINAL_DB") or (DATA_DIR / "price_data.db"))
BACKTEST_DB = DATA_DIR / "backtest_data.db"

# Backtest dataset selector.  "unseen" = live/holdout corpus (default),
# "original" = the paper's 3,567-tape cohort.  Aliases keep older callers
# (and the dormant recordings_db column, which wrote "main") working.
# Branch EVM servers expose their isolated corpus explicitly as "evm" and
# any autofeed DB file in the branch data dir as "db:<filename>".
_RECORDINGS_DB_ALIASES = {
    "unseen": "unseen", "new": "unseen", "live": "unseen", "active": "unseen",
    "original": "original", "main": "original", "paper": "original",
    "archive": "original", "price_data": "original",
    "evm": "evm", "autofeed": "evm", "branch": "evm",
    "new_db": "evm", "newdb": "evm", "new-db": "evm",
}


def normalize_recordings_db(name: Optional[str]) -> str:
    """Map a selector/alias to the canonical corpus key."""
    raw = (name or "unseen").strip()
    if raw.lower().startswith("db:"):
        fn = raw[3:].strip()
        if (not fn or "/" in fn or "\\" in fn or ".." in fn
                or not fn.endswith(".db")):
            raise ValueError(f"invalid recordings DB file {name!r}")
        return f"db:{fn}"
    key = raw.lower()
    if key in ("", "default"):
        return "unseen"
    resolved = _RECORDINGS_DB_ALIASES.get(key)
    if resolved is None:
        raise ValueError(
            f"unknown recordings DB {name!r} (use 'unseen', 'original', "
            f"'evm' or 'db:<filename>')")
    return resolved


def recordings_db_path(name: Optional[str] = None) -> Path:
    """Filesystem path for a recordings corpus selector."""
    key = normalize_recordings_db(name)
    if key == "unseen" or key == "evm":
        return Path(PRICE_DB)
    if key == "original":
        return Path(ORIGINAL_DB)
    if key.startswith("db:"):
        base = Path(PRICE_DB).parent
        p = (base / key[3:]).resolve()
        try:
            p.relative_to(base.resolve())
        except ValueError:
            raise ValueError(f"recordings DB outside branch data dir: {key}")
        if not p.is_file():
            raise ValueError(f"recordings DB not found: {key[3:]}")
        return p
    return Path(ORIGINAL_DB)


def list_recordings_dbs() -> list[dict]:
    """Selectable recording corpora for the dashboard Backtest dropdown.

    Always includes the active corpus ("unseen"), the frozen paper cohort
    ("original") and — when the server runs on a branch-isolated EVM DB — an
    explicit "evm" entry plus every autofeed price DB in the branch data dir
    as "db:<filename>" so the new-token databases are visibly accessible.
    """
    out: list[dict] = []
    price_name = Path(PRICE_DB).name
    active_evm = (price_name.startswith("autofeed_")
                  or bool(os.environ.get("PUMPCHART_PRICE_DB")))
    if active_evm:
        out.append({
            "key": "evm",
            "label": f"New EVM DB — {price_name} (new tokens)",
            "path": str(PRICE_DB),
        })
    out.append({
        "key": "unseen",
        "label": (f"Unseen DB — live + holdout ({price_name})"
                  if active_evm else "Unseen DB — live + holdout"),
        "path": str(PRICE_DB),
    })
    orig_name = Path(ORIGINAL_DB).name
    if orig_name.startswith("autofeed_"):
        orig_label = f"Original DB — {orig_name}"
    else:
        orig_label = "Original DB — 3,567 paper tapes"
    out.append({"key": "original", "label": orig_label,
                "path": str(ORIGINAL_DB)})
    if active_evm:
        base = Path(PRICE_DB).parent
        try:
            active_rp = Path(PRICE_DB).resolve()
        except Exception:
            active_rp = Path(PRICE_DB)
        try:
            files = sorted(
                base.glob("autofeed_*_price*.db"),
                key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            files = []
        for p in files:
            try:
                if p.resolve() == active_rp:
                    continue
            except Exception:
                pass
            out.append({
                "key": f"db:{p.name}",
                "label": f"EVM DB — {p.name}",
                "path": str(p),
            })
    return out


# ── Price Recording DB ───────────────────────────────────────────────────────

def _get_price_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(PRICE_DB))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _get_price_read_conn(recordings_db: Optional[str] = None) -> sqlite3.Connection:
    """Open a read-only connection for isolated backtest workers.

    ``recordings_db`` selects the active corpus ("unseen", default) or the
    frozen paper cohort ("original" / aliases).
    """
    conn = sqlite3.connect(f"file:{recordings_db_path(recordings_db)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def init_price_db():
    conn = _get_price_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS recordings (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            mint        TEXT NOT NULL,
            token_name  TEXT DEFAULT '',
            token_symbol TEXT DEFAULT '',
            timeframe   TEXT NOT NULL,
            started_at  REAL NOT NULL,
            stopped_at  REAL,
            candle_count INTEGER DEFAULT 0,
            status      TEXT DEFAULT 'recording',
            market      TEXT DEFAULT 'pumpfun',
            network     TEXT DEFAULT 'solana',
            pool_address TEXT DEFAULT '',
            quote_symbol TEXT DEFAULT 'SOL'
        );

        CREATE TABLE IF NOT EXISTS candles (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            recording_id INTEGER NOT NULL,
            time         INTEGER NOT NULL,
            open         REAL NOT NULL,
            high         REAL NOT NULL,
            low          REAL NOT NULL,
            close        REAL NOT NULL,
            volume       REAL DEFAULT 0,
            buy_volume   REAL DEFAULT 0,
            sell_volume  REAL DEFAULT 0,
            pool_sol     REAL DEFAULT 0,
            market_cap_usd REAL DEFAULT 0,
            FOREIGN KEY (recording_id) REFERENCES recordings(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_candles_rec_time ON candles(recording_id, time);

        CREATE TABLE IF NOT EXISTS holder_flow (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            recording_id INTEGER NOT NULL,
            time         INTEGER NOT NULL,
            wallet       TEXT NOT NULL,
            tag          TEXT DEFAULT '',
            side         TEXT NOT NULL,
            amount_usd   REAL DEFAULT 0,
            amount_sol   REAL DEFAULT 0,
            tx_hash      TEXT DEFAULT '',
            FOREIGN KEY (recording_id) REFERENCES recordings(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_holder_flow_rec_time ON holder_flow(recording_id, time);
        CREATE INDEX IF NOT EXISTS idx_holder_flow_wallet ON holder_flow(wallet);
    """)
    # Migrate existing databases that were created before buy/sell volume columns
    for col in ("buy_volume", "sell_volume", "pool_sol", "market_cap_usd"):
        try:
            conn.execute(f"ALTER TABLE candles ADD COLUMN {col} REAL DEFAULT 0")
        except Exception:
            pass  # column already exists
    # Multi-market recording metadata (2026-12-22): each tape carries the
    # venue that produced it so replay applies the correct price basis and
    # backtests / calibration can be scoped by market.  Existing rows default
    # to the native Pump.fun market (byte-identical legacy behaviour).
    for col, ddl in (
        ("market", "TEXT DEFAULT 'pumpfun'"),
        ("network", "TEXT DEFAULT 'solana'"),
        ("pool_address", "TEXT DEFAULT ''"),
        ("quote_symbol", "TEXT DEFAULT 'SOL'"),
    ):
        try:
            conn.execute(f"ALTER TABLE recordings ADD COLUMN {col} {ddl}")
        except Exception:
            pass  # column already exists
    # Migrate existing databases that were created before the holder_flow table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS holder_flow (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            recording_id INTEGER NOT NULL,
            time         INTEGER NOT NULL,
            wallet       TEXT NOT NULL,
            tag          TEXT DEFAULT '',
            side         TEXT NOT NULL,
            amount_usd   REAL DEFAULT 0,
            amount_sol   REAL DEFAULT 0,
            tx_hash      TEXT DEFAULT '',
            FOREIGN KEY (recording_id) REFERENCES recordings(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_holder_flow_rec_time ON holder_flow(recording_id, time)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_holder_flow_wallet ON holder_flow(wallet)")
    conn.commit()
    conn.close()


# ── Tick-0 calibration snapshot cache ────────────────────────────────────────
# Live sessions write the raw initial-calibration layer output they actually
# ran with; replay callers read it so a backtest of that tape starts from the
# identical parameter set.  The on-chain fetch that produced it cannot be
# replayed later (public RPCs prune history after ~2 days), so the snapshot is
# the only faithful record of the live start.
_CALIBRATION_INIT_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS calibration_init_cache (
    cache_key  TEXT PRIMARY KEY,
    mint       TEXT NOT NULL,
    cutoff     REAL NOT NULL,
    source     TEXT NOT NULL,
    overrides  TEXT NOT NULL,
    audit      TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""

# Snapshots are PERMANENT: no TTL, no pruning.  They are the only surviving
# record of a live session's tick-0 physics (the chain window is pruned by the
# RPC within days), so a replay must still find them months later.  Delete
# rows manually (`DELETE FROM calibration_init_cache WHERE ...`) if ever
# needed — the table is the user's, the code never removes rows.


def save_calibration_init_cache(db_path, cache_key: str, mint: str,
                                cutoff: float, source: str,
                                overrides: dict, audit: dict) -> bool:
    """Persist one initial-calibration snapshot.  Never raises.

    ``overrides`` must be the RAW layer output (no `_calibration_sourced` /
    `_geometry_sourced` sentinels) — callers re-derive those per call.
    """
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            conn.execute(_CALIBRATION_INIT_CACHE_DDL)
            conn.execute(
                "INSERT OR REPLACE INTO calibration_init_cache "
                "(cache_key, mint, cutoff, source, overrides, audit, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(cache_key), str(mint or ""), float(cutoff), str(source),
                 json.dumps(overrides, sort_keys=True, default=float),
                 json.dumps(audit, sort_keys=True, default=str),
                 time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.warning("[CalibrationCache] save failed for %s: %s",
                       str(mint or "")[:8], exc)
        return False


def load_calibration_init_cache(db_path, cache_key: str) -> Optional[dict]:
    """Read one snapshot.  Returns None on a missing DB/table/row.  Never raises."""
    try:
        # Read-only: replay workers must never write (or WAL-create) the DB.
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        try:
            row = conn.execute(
                "SELECT mint, cutoff, source, overrides, audit, created_at "
                "FROM calibration_init_cache WHERE cache_key = ?",
                (str(cache_key),),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if not row:
        return None
    try:
        return {
            "mint": row[0],
            "cutoff": float(row[1]),
            "source": str(row[2]),
            "overrides": json.loads(row[3] or "{}"),
            "audit": json.loads(row[4] or "{}"),
            "created_at": float(row[5]),
        }
    except Exception:
        return None


def create_recording(mint: str, timeframe: str, token_name: str = "", token_symbol: str = "",
                     *, started_at: float | None = None,
                     market: str = "pumpfun", network: str = "solana",
                     pool_address: str = "", quote_symbol: str = "SOL") -> int:
    conn = _get_price_conn()
    cur = conn.execute(
        "INSERT INTO recordings (mint, token_name, token_symbol, timeframe, started_at,"
        " market, network, pool_address, quote_symbol) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (mint, token_name, token_symbol, timeframe,
         time.time() if started_at is None else float(started_at),
         market or "pumpfun", network or "solana", pool_address or "",
         quote_symbol or "SOL"),
    )
    rec_id = cur.lastrowid
    conn.commit()
    conn.close()
    return rec_id


def stop_recording(recording_id: int):
    conn = _get_price_conn()
    count = conn.execute("SELECT COUNT(*) FROM candles WHERE recording_id = ?", (recording_id,)).fetchone()[0]
    conn.execute(
        "UPDATE recordings SET stopped_at = ?, candle_count = ?, status = 'completed' WHERE id = ?",
        (time.time(), count, recording_id),
    )
    conn.commit()
    conn.close()


def insert_candle(
    recording_id: int, t: int,
    o: float, h: float, l: float, c: float,
    vol: float,
    buy_vol: float = 0.0,
    sell_vol: float = 0.0,
    pool_sol: float = 0.0,
    market_cap_usd: float = 0.0,
):
    """
    Upsert a single candle row.  We DELETE any existing row for the same
    (recording_id, time) bucket first so only one row ever exists per bucket.
    (The candles table has no UNIQUE constraint on those columns, so a bare
    INSERT OR REPLACE would silently insert a second row instead of replacing.)
    """
    conn = _get_price_conn()
    conn.execute(
        "DELETE FROM candles WHERE recording_id = ? AND time = ?",
        (recording_id, t),
    )
    conn.execute(
        "INSERT INTO candles (recording_id, time, open, high, low, close, volume, buy_volume, sell_volume, pool_sol, market_cap_usd)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (recording_id, t, o, h, l, c, vol, buy_vol, sell_vol, pool_sol, market_cap_usd),
    )
    conn.commit()
    conn.close()


def insert_candles_batch(recording_id: int, candles: list[dict]):
    conn = _get_price_conn()
    conn.executemany(
        "INSERT OR REPLACE INTO candles"
        " (recording_id, time, open, high, low, close, volume, buy_volume, sell_volume, pool_sol, market_cap_usd)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                recording_id,
                c["time"], c["open"], c["high"], c["low"], c["close"],
                c.get("volume", 0),
                c.get("buy_volume", 0.0),
                c.get("sell_volume", 0.0),
                c.get("pool_sol", 0.0),
                c.get("market_cap_usd", 0.0),
            )
            for c in candles
        ],
    )
    conn.commit()
    conn.close()


def insert_holder_flow(
    recording_id: int,
    t: int,
    wallet: str,
    tag: str = "",
    side: str = "sell",
    amount_usd: float = 0.0,
    amount_sol: float = 0.0,
    tx_hash: str = "",
):
    """Insert a single holder-flow event (dev/insider wallet trade)."""
    conn = _get_price_conn()
    conn.execute(
        "INSERT INTO holder_flow (recording_id, time, wallet, tag, side, amount_usd, amount_sol, tx_hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (recording_id, t, wallet, tag, side, amount_usd, amount_sol, tx_hash),
    )
    conn.commit()
    conn.close()


def get_holder_flow(recording_id: int, start_time: Optional[int] = None,
                    end_time: Optional[int] = None,
                    recordings_db: Optional[str] = None) -> list[dict]:
    """Fetch holder-flow events for a recording, optionally filtered by time range."""
    conn = _get_price_read_conn(recordings_db)
    query = "SELECT * FROM holder_flow WHERE recording_id = ?"
    params: list = [recording_id]
    if start_time is not None:
        query += " AND time >= ?"
        params.append(start_time)
    if end_time is not None:
        query += " AND time <= ?"
        params.append(end_time)
    query += " ORDER BY time ASC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_holder_flow_since(recording_id: int, after_id: int, limit: int = 500,
                          recordings_db: Optional[str] = None) -> list[dict]:
    """Fetch holder-flow events with id > after_id (id-cursor incremental read).

    Used by the live session's holder-flow pump: the monitor persists every
    discovered event to this table at discovery time, so an id-cursor read
    returns exactly the events the backtester will later replay — a lossless
    delivery source that cannot drop events the way a count-diff over the
    monitor's 60s-trimmed in-memory list can.
    """
    conn = _get_price_read_conn(recordings_db)
    rows = conn.execute(
        "SELECT * FROM holder_flow WHERE recording_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
        (recording_id, after_id, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_holder_flow_for_window(recording_id: int, center_time: int, window_seconds: int,
                               recordings_db: Optional[str] = None) -> list[dict]:
    """Fetch holder-flow events within ±window_seconds of a center time."""
    return get_holder_flow(recording_id, center_time - window_seconds,
                           center_time + window_seconds, recordings_db=recordings_db)


def list_recordings(recordings_db: Optional[str] = None) -> list[dict]:
    conn = _get_price_read_conn(recordings_db)
    rows = conn.execute("SELECT * FROM recordings ORDER BY started_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_recording(recording_id: int, recordings_db: Optional[str] = None) -> Optional[dict]:
    conn = _get_price_read_conn(recordings_db)
    row = conn.execute("SELECT * FROM recordings WHERE id = ?", (recording_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_recording_candles(recording_id: int, effective_basis: bool = True,
                          recordings_db: Optional[str] = None) -> list[dict]:
    """
    Return one completed candle per time bucket, ordered by time.

    Older recordings may have multiple rows per time bucket (one per tick)
    because the original recorder used INSERT OR REPLACE on a table without a
    UNIQUE constraint, silently inserting new rows on every tick instead of
    updating the existing one.  We deduplicate here by taking the row with the
    highest id (most recently written = most complete accumulated OHLCV state)
    for each time bucket.

    iter94 effective-basis correction: recordings started BEFORE
    PUMPSWAP_VR_FIX_EPOCH store PumpSwap-era prices as the RAW VAULT ratio,
    while executable pricing runs on vault + virtual_quote_reserves.  With
    ``effective_basis`` (default) those recordings are lifted to the
    executable basis at load time using each candle's stored vault depth
    (pool_sol), graduation-aware (curve-era prefix untouched, volumes real).
    Pass ``effective_basis=False`` for a byte-exact phantom-basis replay of
    the pre-iter94 era.
    """
    conn = _get_price_read_conn(recordings_db)
    rows = conn.execute(
        """
        SELECT time, open, high, low, close, volume,
               COALESCE(buy_volume, 0.0)  AS buy_volume,
               COALESCE(sell_volume, 0.0) AS sell_volume,
               COALESCE(pool_sol, 0.0)    AS pool_sol,
               COALESCE(market_cap_usd, 0.0) AS market_cap_usd
        FROM   candles
        WHERE  id IN (
            SELECT MAX(id)
            FROM   candles
            WHERE  recording_id = ?
            GROUP BY time
        )
        ORDER BY time
        """,
        (recording_id,),
    ).fetchall()
    try:
        rec_row = conn.execute(
            "SELECT mint, started_at, market, network, pool_address, quote_symbol"
            " FROM recordings WHERE id = ?",
            (recording_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        # Pre-multi-market DB that was never migrated: legacy native tape.
        rec_row = conn.execute(
            "SELECT mint, started_at FROM recordings WHERE id = ?",
            (recording_id,),
        ).fetchone()
    conn.close()
    candles = [dict(r) for r in rows]
    if rec_row is not None:
        try:
            rec_meta = dict(rec_row)
            market = rec_meta.get("market") or "pumpfun"
            if effective_basis and market == "pumpfun":
                from pool_virtual_reserves import correct_candles_to_effective_basis
                correct_candles_to_effective_basis(
                    candles, rec_row["mint"], float(rec_row["started_at"] or 0.0))
            elif market != "pumpfun":
                from markets import get_market
                get_market(market).correct_candles(candles, rec_meta)
        except Exception:
            pass  # never fail a replay because the basis fix is unavailable
    return candles


def delete_recording(recording_id: int):
    conn = _get_price_conn()
    conn.execute("DELETE FROM candles WHERE recording_id = ?", (recording_id,))
    conn.execute("DELETE FROM recordings WHERE id = ?", (recording_id,))
    conn.commit()
    conn.close()


def update_recording_candle_count(recording_id: int):
    conn = _get_price_conn()
    count = conn.execute("SELECT COUNT(*) FROM candles WHERE recording_id = ?", (recording_id,)).fetchone()[0]
    conn.execute("UPDATE recordings SET candle_count = ? WHERE id = ?", (count, recording_id))
    conn.commit()
    conn.close()


def cleanup_small_recordings(min_candles: int = 100) -> int:
    """
    Delete recordings with fewer than `min_candles` candles (and their associated candles).
    Returns the count of deleted recordings.
    """
    conn = _get_price_conn()
    rows = conn.execute(
        """
        SELECT r.id
        FROM recordings r
        LEFT JOIN (
            SELECT recording_id, COUNT(DISTINCT time) as cnt
            FROM candles
            GROUP BY recording_id
        ) c ON r.id = c.recording_id
        WHERE COALESCE(c.cnt, r.candle_count, 0) < ?
        """,
        (min_candles,),
    ).fetchall()

    deleted_ids = [row[0] for row in rows]
    if deleted_ids:
        placeholders = ",".join("?" * len(deleted_ids))
        conn.execute(f"DELETE FROM candles WHERE recording_id IN ({placeholders})", deleted_ids)
        conn.execute(f"DELETE FROM recordings WHERE id IN ({placeholders})", deleted_ids)
        conn.commit()
    conn.close()
    return len(deleted_ids)


# ── Backtest DB ──────────────────────────────────────────────────────────────

def _get_backtest_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(BACKTEST_DB))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_backtest_db():
    conn = _get_backtest_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS backtests (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            recording_id    INTEGER NOT NULL,
            mint            TEXT NOT NULL,
            token_name      TEXT DEFAULT '',
            token_symbol    TEXT DEFAULT '',
            timeframe       TEXT NOT NULL,
            engine_params   TEXT DEFAULT '{}',
            created_at      REAL NOT NULL,
            total_trades    INTEGER DEFAULT 0,
            win_rate        REAL DEFAULT 0,
            total_pnl       REAL DEFAULT 0,
            max_drawdown    REAL DEFAULT 0,
            final_balance   REAL DEFAULT 1.0,
            summary_json    TEXT DEFAULT '{}',
            batch_id        TEXT
        );

        CREATE TABLE IF NOT EXISTS backtest_candles (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            backtest_id   INTEGER NOT NULL,
            time          INTEGER NOT NULL,
            open          REAL NOT NULL,
            high          REAL NOT NULL,
            low           REAL NOT NULL,
            close         REAL NOT NULL,
            volume        REAL DEFAULT 0,
            regime        TEXT DEFAULT 'idle',
            direction     TEXT DEFAULT 'none',
            signal        TEXT DEFAULT 'none',
            signal_strength REAL DEFAULT 0,
            ema_fast      REAL,
            ema_slow      REAL,
            atr           REAL,
            roc           REAL,
            confidence    REAL DEFAULT 0,
            trade_action  TEXT,
            trade_label   TEXT,
            balance       REAL,
            unrealized_pnl REAL DEFAULT 0,
            FOREIGN KEY (backtest_id) REFERENCES backtests(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS backtest_trades (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            backtest_id   INTEGER NOT NULL,
            entry_time    INTEGER,
            entry_price   REAL,
            exit_time     INTEGER,
            exit_price    REAL,
            size_sol      REAL,
            pnl_sol       REAL DEFAULT 0,
            pnl_pct       REAL DEFAULT 0,
            entry_reason  TEXT DEFAULT '',
            exit_reason   TEXT DEFAULT '',
            fees_paid     REAL DEFAULT 0,
            slippage_cost REAL DEFAULT 0,
            entry_params  TEXT DEFAULT '{}',
            exit_params   TEXT DEFAULT '{}',
            FOREIGN KEY (backtest_id) REFERENCES backtests(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_bt_candles ON backtest_candles(backtest_id, time);
        CREATE INDEX IF NOT EXISTS idx_bt_trades  ON backtest_trades(backtest_id);
    """)

    try:
        conn.execute("ALTER TABLE backtests ADD COLUMN batch_id TEXT;")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE backtests ADD COLUMN recordings_db TEXT DEFAULT 'main';")
    except sqlite3.OperationalError:
        pass  # column already exists

    for col, definition in [
        ("entry_params", "TEXT DEFAULT '{}'"),
        ("exit_params",  "TEXT DEFAULT '{}'"),
    ]:
        try:
            conn.execute(f"ALTER TABLE backtest_trades ADD COLUMN {col} {definition}")
        except sqlite3.OperationalError:
            pass  # column already exists

    conn.commit()
    conn.close()


def create_backtest(recording_id: int, mint: str, token_name: str, token_symbol: str,
                    timeframe: str, engine_params: dict, stats: dict,
                    candle_results: list[dict], trades: list[dict],
                    batch_id: Optional[str] = None,
                    recordings_db: str = "main") -> int:
    """Save a complete backtest run."""
    conn = _get_backtest_conn()
    cur = conn.execute(
        """INSERT INTO backtests
           (recording_id, mint, token_name, token_symbol, timeframe, engine_params,
            created_at, total_trades, win_rate, total_pnl, max_drawdown, final_balance, summary_json, batch_id, recordings_db)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            recording_id, mint, token_name, token_symbol, timeframe,
            json.dumps(engine_params), time.time(),
            stats.get("total_trades", 0),
            stats.get("win_rate", 0),
            stats.get("total_pnl_sol", 0),
            stats.get("max_drawdown_pct", 0),
            stats.get("current_balance", 1.0),
            json.dumps(stats),
            batch_id,
            recordings_db,
        ),
    )
    bt_id = cur.lastrowid

    # Insert candle results
    conn.executemany(
        """INSERT INTO backtest_candles
           (backtest_id, time, open, high, low, close, volume,
            regime, direction, signal, signal_strength,
            ema_fast, ema_slow, atr, roc, confidence,
            trade_action, trade_label, balance, unrealized_pnl)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                bt_id, r["time"], r["open"], r["high"], r["low"], r["close"], r.get("volume", 0),
                r.get("regime", "idle"), r.get("direction", "none"), r.get("signal", "none"),
                r.get("signal_strength", 0),
                r.get("ema_fast"), r.get("ema_slow"), r.get("atr"), r.get("roc"),
                r.get("confidence", 0),
                r.get("trade_action"), r.get("trade_label"),
                r.get("balance"), r.get("unrealized_pnl", 0),
            )
            for r in candle_results
        ],
    )

    # Insert trades
    conn.executemany(
        """INSERT INTO backtest_trades
           (backtest_id, entry_time, entry_price, exit_time, exit_price,
            size_sol, pnl_sol, pnl_pct, entry_reason, exit_reason, fees_paid, slippage_cost,
            entry_params, exit_params)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                bt_id, t.get("entry_time"), t.get("entry_price"),
                t.get("exit_time"), t.get("exit_price"),
                t.get("size_sol", 0), t.get("pnl_sol", 0), t.get("pnl_pct", 0),
                t.get("entry_reason", ""), t.get("exit_reason", ""),
                t.get("fees_paid", 0), t.get("slippage_cost_sol", 0),
                json.dumps(t.get("entry_params", {})),
                json.dumps(t.get("exit_params", {})),
            )
            for t in trades
        ],
    )

    conn.commit()
    conn.close()
    return bt_id


def list_backtests() -> list[dict]:
    conn = _get_backtest_conn()
    rows = conn.execute("SELECT * FROM backtests ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_backtest(backtest_id: int) -> Optional[dict]:
    conn = _get_backtest_conn()
    bt = conn.execute("SELECT * FROM backtests WHERE id = ?", (backtest_id,)).fetchone()
    if not bt:
        conn.close()
        return None

    candles = conn.execute(
        "SELECT * FROM backtest_candles WHERE backtest_id = ? ORDER BY time",
        (backtest_id,),
    ).fetchall()

    trades = conn.execute(
        "SELECT * FROM backtest_trades WHERE backtest_id = ? ORDER BY entry_time",
        (backtest_id,),
    ).fetchall()

    conn.close()

    result = dict(bt)
    result["engine_params"] = json.loads(result.get("engine_params", "{}"))
    result["summary_json"] = json.loads(result.get("summary_json", "{}"))
    result["candles"] = [dict(c) for c in candles]
    decoded_trades = []
    for t in trades:
        td = dict(t)
        td["entry_params"] = json.loads(td.get("entry_params") or "{}")
        td["exit_params"]  = json.loads(td.get("exit_params")  or "{}")
        decoded_trades.append(td)
    result["trades"] = decoded_trades
    return result


def delete_backtest(backtest_id: int):
    conn = _get_backtest_conn()
    conn.execute("DELETE FROM backtest_candles WHERE backtest_id = ?", (backtest_id,))
    conn.execute("DELETE FROM backtest_trades WHERE backtest_id = ?", (backtest_id,))
    conn.execute("DELETE FROM backtests WHERE id = ?", (backtest_id,))
    conn.commit()
    conn.close()


def delete_batch(batch_id: str):
    conn = _get_backtest_conn()
    conn.execute("DELETE FROM backtest_candles WHERE backtest_id IN (SELECT id FROM backtests WHERE batch_id = ?)", (batch_id,))
    conn.execute("DELETE FROM backtest_trades WHERE backtest_id IN (SELECT id FROM backtests WHERE batch_id = ?)", (batch_id,))
    conn.execute("DELETE FROM backtests WHERE batch_id = ?", (batch_id,))
    conn.commit()
    conn.close()


def delete_all_backtests():
    conn = _get_backtest_conn()
    conn.execute("DELETE FROM backtest_candles")
    conn.execute("DELETE FROM backtest_trades")
    conn.execute("DELETE FROM backtests")
    conn.commit()
    conn.close()


# ── Init on import ───────────────────────────────────────────────────────────

init_price_db()
init_backtest_db()
