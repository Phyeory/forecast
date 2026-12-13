"""Bounded public-chain history for pre-session calibration.

Callers must freeze ``before_unix`` at session start / the first replay candle.
Only complete seconds in [ceil(before - lookback), floor(before)) are retained;
the current wall-clock second is also excluded. Defaults freeze now once and
use a 24-hour lookback (the public-RPC retention bound; was 6000 s before
2026-12-04). Signature cursors walk backwards from the provider's
head to the requested historical window, independently of the transaction cap.

Coverage is best effort, NOT a claim of complete mint history: public RPCs may
prune history, and today's DexScreener address discovery may miss retired pools.
An account scan with an internal GAP (failed page/transaction, unknown block
Time, repeated cursor) contributes no candles.  A window with more transactions
than ``_MAX_SIGS`` is TRUNCATED at its left edge (the newest transactions are
kept) instead of being dropped — a left-edge truncation is not a gap, and hot
mints otherwise yielded nothing at all. Other successfully scanned accounts may
still contribute. Missing seconds are not filled. Only transaction-era balances
are used; current pool liquidity is never copied into historical candles.
Persisted rows are shared inputs, not a guarantee that historical data existed
in this application's cache at session start. Callers retain their DB/population
fallback and apply the same fixed bounds when loading cached rows.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import sqlite3
import time
from typing import Iterable, Optional

import aiohttp

import data_store

logger = logging.getLogger(__name__)

# Healthy public endpoints only.  rpc.ankr.com/solana was removed 2026-11-23:
# it answers every call with 403 ("API key is not allowed to access
# blockchain"), and the old pool treated ANY failed leg as a failed scan, so
# a single dead endpoint silently zeroed every chain calibration fetch
# (129/138 live sessions recorded chain_inserted=0).  `_rpc_call` now fails
# over across the list, so one bad endpoint can never fail the scan.
_SOLANA_RPCS = [
    "https://solana-rpc.publicnode.com",
    "https://api.mainnet-beta.solana.com",
]

# Indexed methods are served by a provider-maintained signature/account index,
# NOT by the same machinery as getTransaction.  publicnode answers some of
# these with an HTTP-200 EMPTY page for accounts that demonstrably have
# thousands of signatures (measured 2026-12-06: a hot token's bonding curve
# returned 0 from publicnode and 1000 from mainnet-beta at the same second).
# An empty page from a degraded leg must never be accepted as "no history",
# or the whole tick-0 calibration falls through to the population prior — the
# exact cause of the `mint_history_required` live refusals.
_INDEXED_METHODS = frozenset({
    "getSignaturesForAddress",
    "getTokenLargestAccounts",
    "getProgramAccounts",
    "getTokenAccountsByOwner",
})

# Public RPCs prune signatures (~2 days).  A calibration cutoff older than
# this cannot be reconstructed from chain history — callers fall through to
# the DB/population layers instead of walking hundreds of empty pages.
_RETENTION_SECONDS = 2 * 24 * 3600.0

# PumpSwap protocol virtual-quote-reserves fallback (measured constant).
# Only used when the per-pool resolver is unavailable; log-return statistics
# are invariant to this additive quote offset.
_PUMPSWAP_VR_FALLBACK_SOL = 17.584505637

# pump.fun curve constants (memory: 1B supply, ~85.0054 SOL graduation)
_PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
_VIRTUAL_SOL = 85.0054
_SUPPLY_TOKENS = 1_000_000_000.0

_MAX_SIGS = 6000          # in-window transaction cap per account (2026-12-13:
# was 1000, and the calibration caller passed 700 — with one-by-one fetches
# behind a 0.08 s pacing slot the 90 s budget cut the newest gap-free prefix
# to a few dozen candles on hot curves; Dec-12 live audits: median 44)
_MAX_SIGNATURE_PAGES = 256  # in-window pages per account (2026-12-13: was 64;
# post-window pages are waived — see _fetch_account_history)
_SIG_PAGE_LIMIT = 1000  # provider-capped page size (limit>1000 rejected)
_DEFAULT_LOOKBACK_SECONDS = 86400.0
_FETCH_CONCURRENCY = 16   # parallel getTransaction singles (2026-12-13; was 4)
_TX_TIMEOUT = 8.0
# Transaction fetch pacing (2026-12-13): the old semaphore-4 + 0.08 s slot
# pool capped throughput at ~10 tx/s — measured on publicnode directly:
# concurrency 4/16/32 all land at 9.8-10.8 tx/s (semaphore-4 was NOT the
# binding constraint; the endpoint's own quota is).  JSON-RPC batches are
# refused by both free legs (publicnode: max 1 getTransaction per batch;
# mainnet-beta: 429 per item), so throughput must come from concurrency +
# retries, not batching.  The walk stays newest-first contiguous — the
# estimator wants a DENSE recent tail, not a sparse stride sample.
_TX_BATCH_SIZE = 25       # single-call fallback chunk size (batch path kept
                          # for endpoints that accept it; see _rpc_batch)


def _history_bounds(before_unix: Optional[float],
                    lookback_seconds: float) -> tuple[int, int]:
    now = time.time()
    before = now if before_unix is None else float(before_unix)
    lookback = float(lookback_seconds)
    if not math.isfinite(before) or not math.isfinite(lookback) or lookback <= 0:
        raise ValueError("History cutoff must be finite and lookback positive")
    return math.ceil(before - lookback), math.floor(min(before, now))


def _within_bounds(rows: list[dict], lower: int, upper: int) -> list[dict]:
    # A fractional timestamp is not a complete, second-aligned candle.
    return [r for r in rows if lower <= r["time"] < upper
            and r["time"] == int(r["time"])]

_DB_PATH = os.environ.get("PUMPCHART_PRICE_DB") or str(data_store.PRICE_DB)


def _bonding_curve_pda(mint: str) -> Optional[str]:
    try:
        from solders.pubkey import Pubkey
        program = Pubkey.from_string(_PUMP_PROGRAM)
        mint_pk = Pubkey.from_string(mint)
        pda, _ = Pubkey.find_program_address([b"bonding-curve", bytes(mint_pk)], program)
        return str(pda)
    except Exception:
        return None


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mint_history_candles (
            mint TEXT NOT NULL,
            time INTEGER NOT NULL,
            open REAL NOT NULL, high REAL NOT NULL,
            low REAL NOT NULL, close REAL NOT NULL,
            volume REAL NOT NULL, buy_volume REAL NOT NULL,
            sell_volume REAL NOT NULL, pool_sol REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'chain',
            fetched_at INTEGER NOT NULL,
            PRIMARY KEY (mint, time, source)
        )
    """)


def persist_mint_history(mint: str, candles: list[dict],
                         db_path: str = _DB_PATH,
                         source: str = "chain") -> int:
    """INSERT OR IGNORE fetched candles.  Returns rows actually inserted.

    ``source`` distinguishes tick-0 calibration fetches ('chain') from
    screen-phase watch tails ('watch', 2026-12-13): same table (the PK
    includes source, so the two never collide); calibration unions them
    with per-second precedence recordings > chain > watch.
    """
    if not candles:
        return 0
    now = int(time.time())
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        _ensure_table(conn)
        cur = conn.cursor()
        inserted = 0
        for c in candles:
            cur.execute(
                """INSERT OR IGNORE INTO mint_history_candles
                   (mint, time, open, high, low, close, volume,
                    buy_volume, sell_volume, pool_sol, source, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?, ?, ?)""",
                (mint, int(c["time"]), float(c["open"]), float(c["high"]),
                 float(c["low"]), float(c["close"]), float(c["volume"]),
                 float(c["buy_volume"]), float(c["sell_volume"]),
                 float(c.get("pool_sol", 0.0)), str(source), now),
            )
            inserted += cur.rowcount if cur.rowcount > 0 else 0
        conn.commit()
        return inserted
    except Exception as e:
        logger.warning(f"[MintChain] persist error: {e}")
        return 0
    finally:
        conn.close()


def load_chain_candles(mint: str, before_unix: float,
                       db_path: str = _DB_PATH,
                       lookback_seconds: Optional[float] = None) -> list[dict]:
    """Read complete prior seconds; optionally restrict the historical window.

    Omitting lookback preserves the legacy unbounded-lower-edge read.
    """
    lower, upper = _history_bounds(before_unix, lookback_seconds
                                   if lookback_seconds is not None else 1e15)
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        _ensure_table(conn)
        rows = conn.execute(
            """SELECT time, open, high, low, close, volume,
                      buy_volume, sell_volume, pool_sol
               FROM mint_history_candles
               WHERE mint=? AND time >= ? AND time < ? AND source IN ('chain', 'watch')
               ORDER BY time ASC, source DESC""",
            (mint, float(lower), float(upper)),
        ).fetchall()
        return [
            {"time": r[0], "open": r[1], "high": r[2], "low": r[3],
             "close": r[4], "volume": r[5], "buy_volume": r[6],
             "sell_volume": r[7], "pool_sol": r[8]}
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"[MintChain] load error: {e}")
        return []
    finally:
        conn.close()


# ── RPC plumbing ─────────────────────────────────────────────────────────────

class _EndpointPool:
    """Round-robin over the endpoint list with spacing and health cooldowns.

    A leg that answers 403/429/5xx is cooled down instead of being retried on
    every subsequent call: public RPCs have wildly different capabilities
    (e.g. api.mainnet-beta rate-limits getTransaction to a trickle), and a
    scan of hundreds of transactions must not waste half its attempts on the
    throttled leg.
    """

    def __init__(self, endpoints: list[str], min_interval: float = 0.05):
        self.endpoints = list(endpoints)
        # 0.05 s ⇒ a hard ceiling of 20 starts/s (the measured sustainable
        # public-RPC getTransaction rate).  Slots are RESERVED under a lock
        # in acquire(): the old next()+mark() pattern let the 4 concurrent
        # fetchers read the same `_last` and fire as a 4-request burst.
        self.min_interval = min_interval
        self._idx = 0
        self._last: dict[str, float] = {}
        self._fails: dict[str, int] = {}
        self._cooldown: dict[str, float] = {}
        self._reserve_lock: Optional[asyncio.Lock] = None

    def _lock(self) -> asyncio.Lock:
        if self._reserve_lock is None:
            self._reserve_lock = asyncio.Lock()
        return self._reserve_lock

    async def acquire(self, exclude: Iterable[str] = ()) -> tuple[str, float]:
        """Reserve the next request slot (concurrency-safe rate spacing).

        Returns (endpoint, wait_seconds).  ``_last`` is advanced to the
        reserved slot, so N concurrent callers get slots min_interval apart
        instead of all reading the same pre-burst timestamp.  ``exclude``
        lets one call retry a DIFFERENT leg (e.g. after a degraded empty
        indexed page) without touching the pool's health state.
        """
        async with self._lock():
            ep, wait = self.next(exclude=exclude)
            self._last[ep] = time.time() + wait
            return ep, wait

    def next(self, exclude: Iterable[str] = ()):
        now = time.time()
        excluded = set(exclude)
        pool = [e for e in self.endpoints if e not in excluded] or list(self.endpoints)
        # Prefer the FIRST healthy leg and spill onto the others only while it
        # is cooling down.  Round-robin sent half of every scan to
        # api.mainnet-beta — the SAME host that carries the shared price
        # WebSocket hub (SOLANA_RPC_WS) — so the scan's traffic rate-limited
        # the provider by IP and the hub's reconnect was rejected with 429
        # ("server rejected WebSocket connection: HTTP 429"), starving every
        # live session.  Chain calibration must stay on the fetch leg.
        for ep in pool:
            if now >= self._cooldown.get(ep, 0.0):
                wait = self.min_interval - (now - self._last.get(ep, 0.0))
                if wait > 0:
                    # Endpoint is healthy but still spacing; another leg may
                    # be ready sooner — pick the earliest-ready healthy one.
                    best, best_wait = ep, wait
                    for other in pool:
                        if other is ep or now < self._cooldown.get(other, 0.0):
                            continue
                        w = self.min_interval - (now - self._last.get(other, 0.0))
                        if w < best_wait:
                            best, best_wait = other, w
                    return best, max(best_wait, 0.0)
                return ep, 0.0
        # Every leg is cooling down: retry the one that recovers soonest.
        ep = min(pool, key=lambda e: self._cooldown.get(e, 0.0))
        return ep, max(0.0, self._cooldown.get(ep, 0.0) - now)

    def mark(self, ep: str) -> None:
        self._last[ep] = time.time()

    def mark_success(self, ep: str) -> None:
        self._fails.pop(ep, None)
        self._cooldown.pop(ep, None)

    def mark_failure(self, ep: str, backoff: float = 2.0) -> None:
        n = self._fails.get(ep, 0) + 1
        self._fails[ep] = n
        self._cooldown[ep] = time.time() + min(backoff * n, 30.0)


# Distinct from a successful empty result: `_RPC_FAILED` means every
# endpoint failed, `None` means a caller-imposed timeout.  Scans treat both
# as "no data", but only a failed call may indicate endpoint health.
_RPC_FAILED = object()


async def _rpc_call(session: aiohttp.ClientSession, pool: _EndpointPool,
                    method: str, params: list,
                    indexed: Optional[bool] = None):
    """Call ``method``, failing over across every endpoint once.

    Returns the RPC ``result`` on success, ``_RPC_FAILED`` when no endpoint
    produced a result.  A dead leg (403/429/network error/JSON-RPC error)
    must never poison a scan — the Sep-18/Nov-20 regression where one broken
    endpoint silently dropped every historical surface.

    Indexed methods (``_INDEXED_METHODS``) get one extra protection because
    a public provider serves a DEGRADED index: an HTTP-200 EMPTY page is
    treated as suspect — the next endpoint is tried before "no history" is
    accepted, and only a genuinely empty answer from every leg is returned
    as ``[]``.  (2026-12-06: a hot token's bonding curve returned an empty
    page from publicnode while mainnet-beta returned 1000 signatures; the
    scan accepted the empty page and every chain calibration for that mint
    fell through to the population prior.)
    """
    if indexed is None:
        indexed = method in _INDEXED_METHODS
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    attempts = max(1, len(pool.endpoints))
    tried: list[str] = []
    empty_answer = False
    for _ in range(attempts):
        ep, wait = await pool.acquire(exclude=tried)
        if wait > 0:
            await asyncio.sleep(wait)
        tried.append(ep)
        try:
            async with session.post(
                    ep, json=payload,
                    timeout=aiohttp.ClientTimeout(total=_TX_TIMEOUT)) as r:
                if r.status == 429:
                    pool.mark_failure(ep)
                    await asyncio.sleep(0.2)
                    continue
                r.raise_for_status()
                data = await r.json(content_type=None)
                if "error" in data:
                    pool.mark_failure(ep)
                    continue
                result = data.get("result")
                if indexed and isinstance(result, list) and not result:
                    # Degraded indexed leg (publicnode): 200 with an empty
                    # page for an account that has history.  Ask the other
                    # endpoint before concluding there is no history.
                    pool.mark_success(ep)
                    empty_answer = True
                    continue
                pool.mark_success(ep)
                return result
        except Exception:
            pool.mark_failure(ep)
            continue
    if empty_answer:
        return []          # every leg answered, and every answer was empty
    return _RPC_FAILED


async def _rpc_batch(session: aiohttp.ClientSession, pool: _EndpointPool,
                     calls: list[tuple[str, list]]) -> list:
    """JSON-RPC batch: ``calls`` in ONE HTTP request, results in request order.

    One pacing slot per BATCH (not per call) — 25 getTransactions behind the
    old 0.08 s slot cost 2 s of pure waiting; a batch costs one slot.  A
    429/5xx/transport failure fails over to the next healthy leg and retries
    the whole batch there; per-item ``error`` entries come back as ``None``
    (the single-call path treats a failed transaction as a gap to retry, the
    batch path leaves the slot empty and the caller decides).  Returns a list
    aligned with ``calls``, or ``None`` when every leg failed.
    """
    payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p}
               for i, (m, p) in enumerate(calls)]
    tried: list[str] = []
    for _ in range(max(1, len(pool.endpoints))):
        ep, wait = await pool.acquire(exclude=tried)
        if wait > 0:
            await asyncio.sleep(wait)
        tried.append(ep)
        try:
            async with session.post(
                    ep, json=payload,
                    timeout=aiohttp.ClientTimeout(total=_TX_TIMEOUT)) as r:
                if r.status == 429:
                    pool.mark_failure(ep)
                    await asyncio.sleep(0.2)
                    continue
                r.raise_for_status()
                data = await r.json(content_type=None)
                if not isinstance(data, list):
                    pool.mark_failure(ep)
                    continue
                by_id = {item.get("id"): item.get("result")
                         for item in data if isinstance(item, dict)}
                pool.mark_success(ep)
                return [by_id.get(i) for i in range(len(calls))]
        except Exception:
            pool.mark_failure(ep)
            continue
    return None


def _parse_swap_tx(tx: dict, curve_pda: str) -> Optional[dict]:
    """Extract (time, price, sol_delta, side) from one jsonParsed tx."""
    try:
        block_time = tx.get("blockTime")
        meta = tx.get("meta")
        if not block_time or not meta:
            return None
        keys = tx["transaction"]["message"]["accountKeys"]
        pubkeys = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
        try:
            curve_idx = pubkeys.index(curve_pda)
        except ValueError:
            return None

        lam = meta.get("preBalances"), meta.get("postBalances")
        if not lam[0] or not lam[1]:
            return None
        sol_pre = lam[0][curve_idx] / 1e9
        sol_post = lam[1][curve_idx] / 1e9
        sol_delta = sol_post - sol_pre  # curve SOL change (buys: +)

        # curve token account: pre/postTokenBalances entry owned by curve PDA
        tok_pre = tok_post = None
        decimals = 6
        for tb in (meta.get("preTokenBalances") or []):
            if tb.get("owner") == curve_pda:
                tok_pre = float(tb["uiTokenAmount"]["amount"])
                decimals = int(tb["uiTokenAmount"].get("decimals", 6))
        for tb in (meta.get("postTokenBalances") or []):
            if tb.get("owner") == curve_pda:
                tok_post = float(tb["uiTokenAmount"]["amount"])
                decimals = int(tb["uiTokenAmount"].get("decimals", 6))
        if tok_pre is None or tok_post is None:
            return None
        tok_delta = (tok_post - tok_pre) / (10 ** max(decimals, 1))  # buys: −
        if abs(tok_delta) < 1.0 or abs(sol_delta) < 1e-9:
            return None  # fee-only / dust / rent tx

        v_tok_tokens = tok_post / (10 ** max(decimals, 1))
        v_sol_sol = sol_post
        price = (v_sol_sol + _VIRTUAL_SOL) / max(_SUPPLY_TOKENS - v_tok_tokens, 1.0)
        side = "buy" if tok_delta < 0 else "sell"
        return {"time": int(block_time), "price": price,
                "sol": abs(sol_delta), "side": side,
                # curve SOL reserve = the same `pool_sol` live recordings
                # persist (liquidity estimators read it)
                "pool_sol": sol_post}
    except Exception:
        return None


_WSOL_MINT = "So11111111111111111111111111111111111111112"


def _parse_pool_swap_tx(tx: dict, token_mint: str,
                        quote_mint: str = _WSOL_MINT,
                        quote_to_sol: float = 1.0,
                        virtual_quote: float = 0.0) -> Optional[dict]:
    """Extract a PumpSwap pool trade from the POOL-OWNED vault balances.

    Post-graduation price is the executable basis (AGENTS invariant 11):
        price = (quote_vault_post + V) / base_vault_post
    with V = the pool's virtual quote reserves.  `pool_sol` is quote depth.
    For WSOL pools `quote_to_sol=1`; xStock/WBTC/PUMP quotes pass their
    DexScreener-derived USD ratio so every emitted price/volume is on the SOL
    basis used by the engine.

    ``pre/postTokenBalances`` contain several entries per mint (the pool's
    vaults AND every taker's ATAs).  Keying them by mint alone — the pre-fix
    behaviour — picked whichever entry came last, so prices were computed
    from a random wallet's balances (~4000x wrong).

    The pool is self-identified from the transaction: it is the one
    NON-SIGNER account that owns both the token and the quote balance entries
    in pre AND post.  Excluding signers removes every taker (buyer or seller
    carries both ATAs).  Ambiguity (0 or >1 candidates) fails closed rather
    than emitting garbage physics.
    """
    try:
        block_time = tx.get("blockTime")
        meta = tx.get("meta")
        if not block_time or not meta:
            return None
        q2s = max(0.0, float(quote_to_sol or 1.0))

        keys = tx["transaction"]["message"]["accountKeys"]
        signers = {
            (k["pubkey"] if isinstance(k, dict) else k)
            for k in keys
            if isinstance(k, dict) and k.get("signer")
        }

        pre_entries = meta.get("preTokenBalances") or []
        post_entries = meta.get("postTokenBalances") or []

        def _owners(entries, mint):
            return {tb.get("owner") for tb in entries
                    if tb.get("mint") == mint and tb.get("owner")}

        candidates = (_owners(pre_entries, token_mint)
                      & _owners(pre_entries, quote_mint)
                      & _owners(post_entries, token_mint)
                      & _owners(post_entries, quote_mint)) - signers
        if len(candidates) != 1:
            return None
        pool = next(iter(candidates))

        def _owned(entries, mint):
            for tb in entries:
                if tb.get("mint") == mint and tb.get("owner") == pool:
                    return tb
            return None

        def amt(entry):
            return float(entry["uiTokenAmount"]["amount"]) / (
                10 ** int(entry["uiTokenAmount"].get("decimals", 9)))

        pre_tok, post_tok = _owned(pre_entries, token_mint), _owned(post_entries, token_mint)
        pre_quote, post_quote = _owned(pre_entries, quote_mint), _owned(post_entries, quote_mint)
        if not (pre_tok and post_tok and pre_quote and post_quote):
            return None  # not this pool / exotic pair — skip

        tok_pre, tok_post = amt(pre_tok), amt(post_tok)
        quote_pre, quote_post = amt(pre_quote), amt(post_quote)
        tok_delta = tok_post - tok_pre   # pool side: + = user sold
        quote_delta = quote_post - quote_pre
        if abs(tok_delta) < 1.0 or abs(quote_delta) < 1e-9:
            return None
        if tok_post <= 0 or quote_post <= 0:
            return None
        v_quote = (virtual_quote if quote_mint != _WSOL_MINT
                   else _pool_v_sol(token_mint))
        price = (quote_post + v_quote) * q2s / tok_post
        side = "sell" if tok_delta > 0 else "buy"
        return {"time": int(block_time), "price": price,
                "sol": abs(quote_delta) * q2s, "side": side,
                "pool_sol": quote_post * q2s}
    except Exception:
        return None


def _candles_from_trades(trades: list[dict]) -> list[dict]:
    """Aggregate per-second trade ticks into 1s candles."""
    if not trades:
        return []
    trades.sort(key=lambda t: t["time"])
    out: dict[int, dict] = {}
    for t in trades:
        sec = t["time"]
        c = out.get(sec)
        if c is None:
            out[sec] = {"time": sec, "open": t["price"], "high": t["price"],
                        "low": t["price"], "close": t["price"],
                        "volume": 0.0, "buy_volume": 0.0, "sell_volume": 0.0,
                        "pool_sol": float(t.get("pool_sol", 0.0) or 0.0)}
            c = out[sec]
        c["high"] = max(c["high"], t["price"])
        c["low"] = min(c["low"], t["price"])
        c["close"] = t["price"]
        c["volume"] += t["sol"]
        if t.get("pool_sol"):
            c["pool_sol"] = float(t["pool_sol"])
        if t["side"] == "buy":
            c["buy_volume"] += t["sol"]
        else:
            c["sell_volume"] += t["sol"]
    return [out[k] for k in sorted(out)]


async def _fetch_account_history(session: aiohttp.ClientSession,
                                 pool: _EndpointPool, account: str,
                                 parse_fn, max_sigs: int,
                                 t0: float, timeout_s: float,
                                 label: str,
                                 before_unix: Optional[float] = None,
                                 lookback_seconds: float =
                                 _DEFAULT_LOOKBACK_SECONDS) -> tuple[list[dict], bool]:
    """Fetch + parse one on-chain account's swap history in [lower, upper).

    Bounded historical scan.  Pagination walks ``before`` cursors backwards
    from the provider's head (present day) until the page's oldest blockTime
    is below ``lower`` — so a historical cutoff still reaches past data —
    with page-count and wall-clock budgets.  Signatures are filtered to the
    window before the ``max_sigs`` transaction-fetch cap applies, so
    present-day volume cannot crowd out the historical window.

    Returns (trades, usable).  The walk is newest-first, so whenever it ends
    early (page budget, a failed/timeout call, an entry with unknown
    blockTime, a repeated cursor) the signatures collected so far are still a
    CONTIGUOUS recent prefix of the account's history.  2026-12-06 user
    directive ("access as much mint history as possible for all tokens"):
    that prefix is kept and ``usable`` stays True — a truncated recent tape
    is exactly what the estimator wants (it keeps the newest
    MAX_MINT_CANDLES seconds anyway), and dropping it is what forced live
    sessions onto the population prior.  ``usable`` is False only when the
    scan produced no data at all.  The ``max_sigs`` cap is likewise a
    left-edge truncation (newest kept), not a gap.  Failed calls
    (``_RPC_FAILED``/``None``) differ from empty pages ([]).
    Provider pruning can still hide older history; that is not an error here.
    """
    lower, upper_eff = _history_bounds(before_unix, lookback_seconds)
    if lower >= upper_eff or max_sigs <= 0:
        return [], True
    sigs: list[str] = []
    seen: set[str] = set()
    cursors: set[str] = set()
    complete = False
    truncated = ""
    before_sig: Optional[str] = None
    pages = 0

    async def call(method, params):
        remaining = timeout_s - (time.time() - t0)
        if remaining <= 0:
            return None
        try:
            return await asyncio.wait_for(
                _rpc_call(session, pool, method, params), remaining)
        except asyncio.TimeoutError:
            return None

    # Signature walk (2026-12-13): providers cap ``limit`` at 1000 and
    # expose no offset/index parameter, so a pre-cutoff window behind a hot
    # head (TA pool: ~70k post-cutoff signatures) can only be reached by
    # paging through it — measured 0.2-0.4 s/page, i.e. ~15-25 s for 70
    # pages.  The page budget therefore counts only pages that can contain
    # in-window signatures; purely post-window pages are bounded by the
    # wall clock (``_collect_deadline``) and a generous absolute cap.
    # Gallop/bisect over page SIZES was tried and reverted: limit>1000 is
    # rejected by both free legs.  Collection is newest-first contiguous,
    # exactly as before.
    async def _sig_page(before, limit):
        q = {"limit": limit, "commitment": "finalized"}
        if before is not None:
            q["before"] = before
        return await call("getSignaturesForAddress", [account, q])

    def _bt(s):
        try: return s.get("blockTime")
        except Exception: return None

    def _sg(s):
        try: return s.get("signature")
        except Exception: return None

    _collect_deadline = t0 + 0.4 * timeout_s
    _post_pages = 0
    _walk_start = time.time()
    # Even a short nonempty page needs a cursor: providers can cap page size.
    while not complete and pages < 256:  # absolute walk cap (post-window pages included)
        if sigs and time.time() > _collect_deadline:
            truncated = "collect_budget"
            break
        if not sigs and time.time() - _walk_start > 0.6 * timeout_s:
            # Still paging post-window volume after 60% of the budget with
            # nothing collected: the remaining 40% cannot both reach the
            # window AND fetch its transactions — fail fast so the sibling
            # surface / population fallback is not starved.
            truncated = "walk_budget"
            break
        page = await _sig_page(before_sig, _SIG_PAGE_LIMIT)
        # Deep walks (70+ post-window pages for a hot pool) intermittently
        # trip sustained 429 cooldowns on both legs; one failed page must
        # not abort the whole surface.  Retry the SAME cursor with backoff
        # (the pool fails over legs and cools the throttled one).
        _retries = 0
        while (page is _RPC_FAILED or page is None) and _retries < 3 \
                and time.time() - t0 <= timeout_s:
            _retries += 1
            await asyncio.sleep(0.5 * _retries)
            page = await _sig_page(before_sig, _SIG_PAGE_LIMIT)
        if page is _RPC_FAILED or page is None:
            truncated = "page_failed"
            break  # failure/timeout, not an empty successful page.
        if not isinstance(page, list):
            truncated = "bad_page"
            break
        if not page:
            complete = True  # provider exhausted (pruning remains possible)
            break
        pages += 1
        if not sigs and not any(lower <= (_bt(s) or 0) < upper_eff for s in page):
            _post_pages += 1
        bad_entry = False
        for s in page:
            bt = s.get("blockTime")
            sig = s.get("signature")
            if bt is None or not sig:
                # Unknown time could hide an in-window swap.  Stop here and
                # keep the newer entries already collected (contiguous prefix)
                # instead of discarding the whole account.
                truncated = "unknown_blocktime"
                bad_entry = True
                break
            if sig not in seen and s.get("err") is None and lower <= bt < upper_eff:
                sigs.append(sig)
            seen.add(sig)
        if bad_entry:
            break
        if len(sigs) >= max_sigs:
            # Newest-first walk: keep the newest max_sigs and stop.  The cap
            # is a LEFT-EDGE truncation (no internal gaps), never a dropped
            # account — an active pump.fun mint prints thousands of sigs in
            # minutes, and discarding the surface meant chain calibration
            # never yielded anything for exactly the tokens worth trading.
            sigs = sigs[:max_sigs]
            complete = True
            break
        if page[-1]["blockTime"] < lower:
            complete = True
            break
        before_sig = page[-1]["signature"]
        if before_sig in cursors:
            truncated = "cursor_repeat"
            break  # provider ignored cursor; keep the prefix collected so far
        cursors.add(before_sig)

    if not complete:
        if not sigs:
            logger.info("[MintChain] %s historical scan incomplete "
                        "(%s) and empty; fallback", label, truncated or "budget")
            return [], False
        # Contiguous newest prefix — usable for calibration (see docstring).
        logger.info("[MintChain] %s historical scan truncated (%s); "
                    "keeping newest %d signatures",
                    label, truncated or "page_budget", len(sigs))
    if not sigs:
        return [], True

    # Concurrent single-transaction fetch (2026-12-13).  The previous
    # semaphore-4 + per-call pacing-slot path capped throughput at ~10 tx/s
    # and spent the 90 s budget on pacing; measured directly on publicnode,
    # concurrency 4/16/32 all land at 9.8-10.8 tx/s — the endpoint quota is
    # the binding constraint, and JSON-RPC batches are refused by both free
    # legs (publicnode caps getTransaction batches at 1; mainnet-beta 429s
    # per item).  So: 16-wide single calls with 429 backoff retries.  A
    # transaction that still fails after retries marks budget_exhausted and
    # the caller keeps the newest gap-free prefix (sigs are newest-first).
    #
    # When the in-window signature list overflows the fetchable budget
    # (``fetched_cap ≈ timeout × ~10 tx/s``), stride-sample the WHOLE list so
    # the budget buys span across 24 h instead of a dense newest tail.  The
    # estimator's coarse windows (SMOOTH_W=10) need span, not density:
    # Dec-12 fits on dense 40 s tails clip-pinned 9/13 coefficients.  The
    # sampled list stays newest-first; budget exhaustion then keeps a
    # newest-first prefix OF THE SAMPLE (still spanning most of the window).
    fetchable = max(_TX_BATCH_SIZE, int(timeout_s * 8))
    sampled = False
    if len(sigs) > fetchable:
        stride = -(-len(sigs) // fetchable)  # ceil
        picked = sigs[::stride]
        # Always keep the endpoints: newest (index 0) is in by construction;
        # append the oldest when the stride misses it.
        if picked and picked[-1] != sigs[-1]:
            picked.append(sigs[-1])
        logger.info("[MintChain] %s stride-sampling %d signatures (stride %d) "
                    "to fit the fetch budget", label, len(picked), stride)
        sigs = picked
        sampled = True
    results: list[Optional[dict]] = [None] * len(sigs)
    # Which signatures had their transaction SUCCESSFULLY fetched (a parsed
    # trade may still be None: non-swap tx, or a tx outside the window).
    # Needed to cut a gap-free newest prefix when the budget runs out.
    fetched: list[bool] = [False] * len(sigs)
    budget_exhausted = False
    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def grab(i: int, sig: str):
        nonlocal budget_exhausted
        async with sem:
            res = None
            for attempt in range(4):
                if time.time() - t0 > timeout_s:
                    budget_exhausted = True
                    return
                res = await call(
                    "getTransaction",
                    [sig, {"encoding": "jsonParsed",
                           # v1 transactions exist on current mainnet; asking
                           # for version 0 rejects them with -32015 and
                           # silently dropped part of every fetched window.
                           "maxSupportedTransactionVersion": 1,
                           "commitment": "finalized"}],
                )
                if res is not _RPC_FAILED and res and res.get("blockTime") is not None:
                    break
                await asyncio.sleep(0.3 * (attempt + 1))
            else:
                budget_exhausted = True
                return
            fetched[i] = True
            if lower <= res["blockTime"] < upper_eff:
                results[i] = parse_fn(res)

    await asyncio.gather(*(grab(i, s) for i, s in enumerate(sigs)))
    if budget_exhausted:
        # Wall-clock budget ran out mid-fetch.  The old behaviour discarded
        # everything, so a busy token (1000 in-window signatures + provider
        # 429 cooldowns) spent the full 90 s and STILL calibrated from
        # population.  Keep the NEWEST gap-free prefix instead: the signature
        # walk is newest-first, so stopping at the first transaction that was
        # not fetched yields a contiguous recent surface — exactly the tail
        # the estimator wants (MIN_MINT_CANDLES=20 since 2026-12-04).  Only a total loss
        # still fails closed.
        keep = 0
        for i in range(len(sigs)):
            if not fetched[i]:
                break
            keep = i + 1
        partial = [t for t in reversed(results[:keep]) if t]
        if not partial:
            return [], False
        logger.info("[MintChain] %s kept newest %d/%d transactions after "
                    "budget exhaustion — partial surface", label, keep, len(sigs))
        return _within_bounds(partial, lower, upper_eff), True
    # RPC signatures are newest-first; reverse before stable candle sorting
    # so within-second open/close follow provider order, not HTTP completion.
    trades = [t for t in reversed(results) if t]
    # Trades carry raw blockTime; keep only complete, in-window seconds.
    return _within_bounds(trades, lower, upper_eff), True


_V_MEMO: dict[str, float] = {}


def _pool_v_sol(mint: str) -> float:
    """Virtual quote reserves for the pool surface (offline, memoized).

    The sidecar written by pool_virtual_reserves is read once per mint per
    process; the measured protocol constant is the fallback.  Log-return
    statistics are invariant to this additive quote offset, so a fallback can
    never distort calibration — only the recorded price level.
    """
    if mint in _V_MEMO:
        return _V_MEMO[mint]
    v = _PUMPSWAP_VR_FALLBACK_SOL
    try:
        from pool_virtual_reserves import _sidecar_load
        info = _sidecar_load(mint)
        if info is not None:
            v = float(info.get("v_sol") or 0.0)
    except Exception:
        pass
    _V_MEMO[mint] = v
    return v


async def fetch_mint_history(mint: str, max_sigs: int = _MAX_SIGS,
                             endpoints: Optional[list[str]] = None,
                             timeout_s: float = 90.0,
                             before_unix: Optional[float] = None,
                             lookback_seconds: float =
                             _DEFAULT_LOOKBACK_SECONDS,
                             v_sol: Optional[float] = None) -> list[dict]:
    """Fetch a bounded historical slice of the mint's on-chain trade history.

    Two surfaces, merged (disjoint in time across the token's life):
      * bonding-curve PDA — pre-graduation trades (reserves-formula price)
      * PumpSwap pool     — post-graduation trades (executable basis
        (quote_vault+V)/base_vault from the POOL-OWNED vaults; pool resolved
        via DexScreener, WSOL preferred, non-WSOL quotes converted to SOL)

    Candles are complete seconds in [ceil(before - lookback), floor(before)),
    where ``before`` defaults to (frozen) now.  Pagination walks backwards
    through newer signatures so a historical cutoff still reaches past data.
    Each surface is bounded by the shared wall-clock budget and KEEPS its
    newest gap-free prefix when the budget/first failure hits; only a
    surface with no data at all is skipped.  A ``max_sigs`` overrun truncates
    the oldest end instead.  Both surfaces are scanned CONCURRENTLY so one
    cannot consume the other's time.
    Successful scans still only cover provider-visible, recognized swaps;
    the existing transaction parsers are not a full transaction indexer.

    Returns candles sorted by time; [] when no account supplies usable data.
    Invalid bounds raise ValueError. Persisted by fetch_and_persist.
    """
    lower, upper = _history_bounds(before_unix, lookback_seconds)
    if lower >= upper or max_sigs <= 0 or timeout_s <= 0:
        return []
    if v_sol is not None:
        try:
            _V_MEMO[mint] = max(0.0, float(v_sol))
        except (TypeError, ValueError):
            pass
    # Equivalent integer window passed to all account scans, frozen once.
    before_unix, lookback_seconds = upper, upper - lower
    curve_pda = _bonding_curve_pda(mint)
    if not curve_pda:
        return []
    eps = endpoints or _SOLANA_RPCS
    rpc_pool = _EndpointPool(eps, min_interval=0.08)
    t0 = time.time()

    try:
        async with aiohttp.ClientSession() as session:
            def _pump(p) -> bool:
                return bool(
                    p and p.get("pairAddress")
                    and p.get("dexId", "pumpswap") == "pumpswap")

            def _pump_wsol(p) -> bool:
                return bool(
                    _pump(p)
                    and p.get("quoteToken", {}).get("address") == _WSOL_MINT)

            # ── Resolve the PumpSwap pool FIRST (one fast indexed call) ────
            # The curve scan can consume the whole wall-clock budget on a hot
            # token; resolving the pool afterwards left `remaining <= 0` and
            # the post-graduation surface was never scanned (2026-12-06: a
            # 40 s curve walk silently dropped every pool-era candle).  The
            # FIRST Solana pair may belong to another DEX (Meteora/Raydium);
            # scanning that with the PumpSwap parser yields garbage, so a
            # pumpswap pair is selected explicitly.  WSOL is preferred; when
            # absent, an xStock/WBTC/PUMP-quoted pool is accepted and its
            # quote converted onto the SOL basis (2026-12-06).
            pool_addr = None
            quote_mint = _WSOL_MINT
            quote_to_sol = 1.0
            try:
                from pumpfun_client import (get_ds_pair_by_mint,
                                            get_ds_pairs_by_mints,
                                            _sol_usd_spot)
                remaining = timeout_s - (time.time() - t0)
                if remaining <= 0:
                    raise asyncio.TimeoutError
                pair = await asyncio.wait_for(
                    get_ds_pair_by_mint(session, mint), remaining)
                if not _pump_wsol(pair):
                    pairs = []
                    try:
                        remaining = timeout_s - (time.time() - t0)
                        if remaining <= 0:
                            raise asyncio.TimeoutError
                        pairs = (await asyncio.wait_for(
                            get_ds_pairs_by_mints([mint]), remaining)).get(mint) or []
                    except Exception:
                        pairs = [pair] if _pump(pair) else []
                    pumps = [p for p in pairs if _pump(p)]
                    pair = next((p for p in pumps if _pump_wsol(p)), None)
                    if pair is None and pumps:
                        pair = max(pumps, key=lambda p: float(
                            (p.get("liquidity") or {}).get("usd") or 0.0))
                if _pump(pair):
                    qm = str((pair.get("quoteToken") or {}).get("address") or "")
                    q2s = 1.0
                    if qm and qm != _WSOL_MINT:
                        qusd = 0.0
                        try:
                            pn = float(pair.get("priceNative") or 0)
                            pu = float(pair.get("priceUsd") or 0)
                            qusd = pu / pn if pn > 0 and pu > 0 else 0.0
                        except (TypeError, ValueError):
                            qusd = 0.0
                        sol_usd = await _sol_usd_spot(session)
                        if qusd > 0 and sol_usd > 0:
                            q2s = qusd / sol_usd
                        else:
                            q2s = 0.0
                    if qm and q2s > 0:
                        pool_addr = pair["pairAddress"]
                        quote_mint = qm
                        quote_to_sol = q2s
            except Exception as e:
                logger.info(f"[MintChain] pool resolution failed for {mint[:8]}…: {e}")

            if pool_addr is None:
                # Sidecar fallback (2026-12-13): DexScreener delists dead
                # pools, so a graduated-and-died token resolves to NO pair
                # exactly when its history matters (TA rec378: 0 pairs today,
                # pool era unscanned).  The VR sidecar persisted the pool
                # address at live-record time — scan it on the WSOL basis.
                # (Quote mint is WSOL for the overwhelming majority of
                # PumpSwap pools; a non-WSOL pool found only here would be
                # mispriced — but a missing surface yields NO history at all,
                # and log-return statistics are quote-scale invariant.)
                try:
                    from pool_virtual_reserves import _sidecar_load
                    _info = _sidecar_load(mint)
                    _addr = (_info or {}).get("pool_address") or ""
                    if _addr:
                        pool_addr = _addr
                        quote_mint = _WSOL_MINT
                        quote_to_sol = 1.0
                        logger.info("[MintChain] %s pool via VR sidecar "
                                    "(DexScreener delisted)", mint[:8])
                except Exception:
                    pass

            # ── Scan both surfaces CONCURRENTLY ───────────────────────────
            # They are disjoint in time and share one rate-limited endpoint
            # pool; running them sequentially let whichever went first eat
            # the budget.  Each scan keeps its own newest gap-free prefix.
            labels = ["curve"] + (["pool"] if pool_addr else [])
            scans = [_fetch_account_history(
                session, rpc_pool, curve_pda,
                lambda res: _parse_swap_tx(res, curve_pda),
                max_sigs, t0, timeout_s, "curve", before_unix, lookback_seconds,
            )]
            if pool_addr:
                scans.append(_fetch_account_history(
                    session, rpc_pool, pool_addr,
                    lambda res: _parse_pool_swap_tx(
                        res, mint, quote_mint, quote_to_sol),
                    max_sigs, t0, timeout_s, "pool", before_unix, lookback_seconds,
                ))
            results = await asyncio.gather(*scans, return_exceptions=True)
            trades: list[dict] = []
            for label, res in zip(labels, results):
                if isinstance(res, Exception):
                    logger.warning(f"[MintChain] {mint[:8]}… {label} scan "
                                   f"error: {res}")
                    continue
                acc_trades, usable = res
                if usable:
                    trades += acc_trades
                else:
                    logger.warning(f"[MintChain] {mint[:8]}… {label} scan "
                                   f"produced no data")

        candles = _within_bounds(_candles_from_trades(trades), lower, upper)
        logger.info(f"[MintChain] {mint[:8]}… fetched → {len(trades)} swaps → "
                    f"{len(candles)} candles "
                    f"[{lower}..{upper}) ({time.time()-t0:.0f}s)")
        return candles
    except ValueError as e:
        logger.warning(f"[MintChain] invalid history bounds for {mint[:8]}…: {e}")
        return []
    except Exception as e:
        logger.warning(f"[MintChain] fetch error for {mint[:8]}…: {e}")
        return []


async def fetch_and_persist(mint: str, max_sigs: int = _MAX_SIGS,
                            timeout_s: float = 90.0,
                            before_unix: Optional[float] = None,
                            lookback_seconds: float =
                            _DEFAULT_LOOKBACK_SECONDS,
                            db_path: str = _DB_PATH) -> int:
    """Fetch a bounded historical slice and persist it.

    ``before_unix`` is the fixed calibration cutoff (session start / first
    replay candle); None freezes the wall clock once, inside these bounds.
    Lookback is clamped to the fixed cutoff — present-day data can never leak
    past ``before_unix``.  Returns the number of rows inserted.
    """
    lower, upper = _history_bounds(before_unix, lookback_seconds)
    if lower >= upper:
        return 0
    # Provider retention: a cutoff older than the RPC's pruning horizon can
    # only return empty pages.  Callers fall through to the DB/population
    # layers (and, for replay, to the tick-0 calibration snapshot).
    if upper < time.time() - _RETENTION_SECONDS:
        logger.info(f"[MintChain] {mint[:8]}… cutoff {upper} is past provider "
                    f"retention ({_RETENTION_SECONDS/86400:.0f}d) — skipping fetch")
        return 0
    candles = await fetch_mint_history(mint, max_sigs=max_sigs,
                                       timeout_s=timeout_s,
                                       before_unix=upper,
                                       lookback_seconds=upper - lower)
    # Defense at the persistence boundary as well as within provider parsing.
    return persist_mint_history(mint, _within_bounds(candles, lower, upper),
                                db_path=db_path)
