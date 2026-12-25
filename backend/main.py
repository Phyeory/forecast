import asyncio
import json
import logging
import os
import time
from pathlib import Path

# Load .env from backend/ AND project root (both merged) early — used
# by autofeed/holder_flow to find GMGN_API_KEY.  dotenv does NOT override
# env vars already set in the process.  backend/.env wins on conflicts.
try:
    from dotenv import load_dotenv
    _backend_dir = Path(__file__).parent
    _root_dir = _backend_dir.parent
    # Load root first, then backend overlay (no override=False semantics:
    # first-loaded wins).  Old code `break`ed after backend/.env, so a root
    # GMGN_API_KEY was silently never loaded.
    for _candidate in (_root_dir / ".env", _backend_dir / ".env"):
        if _candidate.exists():
            load_dotenv(_candidate, override=False)
except ImportError:
    pass
from typing import Optional

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from candle_aggregator import CandleAggregator, TIMEFRAME_SECONDS
from pumpfun_client import DexScreenerPollClient, PumpFunWSClient, PumpSwapRPCClient, get_historical_candles, get_token_info, resolve_input, get_ds_pair_by_mint, SUB_MINUTE_TFS, _sol_usd_spot
from forward_tester import ForwardTester
from live_trader import (LiveTrader, keypair_from_private_key,
                         SOLANA_RPC_PRIMARY, BUY_SLIPPAGE_BPS, trade_mcap_usd)
from autofeed import AutoFeed, AutofeedConfig, Candidate
from newpairs import NewPairsFeed, NewPairsConfig, NewPairCandidate
import data_store
import newpairs_store
from backtester import run_backtest, run_backtest_batch
from holder_flow import HolderFlowMonitor, get_shared_monitor
from session_calibrator import calibrate_async
from markets import get_market, list_markets, market_specs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  [%(name)s]  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pump-chart")

# Limit how many tokens can run resolve_input / get_historical_candles
# concurrently.  Without this, N parallel tokens all hammer DexScreener /
# pump.fun v3 simultaneously, causing timeouts that look like connect failures.
_resolve_sem = asyncio.Semaphore(8)

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

app = FastAPI(title="pump-chart")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


KEY_FILE_PATH = Path(__file__).parent / "data" / "live_key.json"


def _save_backend_private_key(pk: str):
    try:
        KEY_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        KEY_FILE_PATH.write_text(json.dumps({"private_key": pk}), encoding="utf-8")
    except Exception as e:
        logger.warning(f"[LIVE] Failed to persist private key to disk: {e}")


def _clear_backend_private_key():
    try:
        if KEY_FILE_PATH.exists():
            KEY_FILE_PATH.unlink()
    except Exception as e:
        logger.warning(f"[LIVE] Failed to remove persistent private key file: {e}")


def _load_backend_private_key() -> str:
    try:
        if KEY_FILE_PATH.exists():
            data = json.loads(KEY_FILE_PATH.read_text(encoding="utf-8"))
            return data.get("private_key", "")
    except Exception as e:
        logger.warning(f"[LIVE] Failed to read persistent private key file: {e}")
    return ""


# ── Live trade settings: single-source-of-truth store ─────────────────────
# The dashboard's Trading Configuration fields are the ONLY source of live
# trade sizing / fees.  The frontend pushes their values here
# (POST /api/live/trade_settings); every session-creation path (WS connect,
# autofeed server-side spawn) reads them from this store.  There is
# deliberately NO buy-size default — creation without a user-supplied size is
# refused instead of guessing one.  Fee defaults exist only inside
# LiveTrader (buy 3500 bps, priority 100_000 µ-lamports/CU) so a session
# created without fee fields behaves exactly as it historically did.
LIVE_SETTINGS_PATH = Path(__file__).parent / "data" / "live_settings.json"
LIVE_SETTINGS_KEYS = (
    "buy_size",
    "buy_slippage_bps",
    "sell_slippage_bps",
    "priority_fee_microlamports",
)


def _save_live_settings(settings: dict):
    try:
        LIVE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        LIVE_SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
    except Exception as e:
        logger.warning(f"[LIVE] Failed to persist trade settings to disk: {e}")


def _load_live_settings() -> dict:
    try:
        if LIVE_SETTINGS_PATH.exists():
            data = json.loads(LIVE_SETTINGS_PATH.read_text(encoding="utf-8"))
            return {k: data[k] for k in LIVE_SETTINGS_KEYS if k in data}
    except Exception as e:
        logger.warning(f"[LIVE] Failed to read persistent trade settings file: {e}")
    return {}


def _get_live_settings() -> dict:
    """Current dashboard-pushed settings (in-memory first, disk fallback)."""
    settings = dict(getattr(app.state, "lt_settings", None) or {})
    if not settings:
        settings = _load_live_settings()
        if settings:
            app.state.lt_settings = dict(settings)
    return settings


def _update_live_settings(patch: dict) -> dict:
    """Validate/persist a settings patch and keep the legacy buy-size mirror."""
    current = _get_live_settings()
    for key in LIVE_SETTINGS_KEYS:
        if key not in patch:
            continue
        try:
            value = float(patch[key])
        except (TypeError, ValueError):
            continue
        if value < 0:
            continue
        if value == 0 and key == "buy_size":
            continue
        current[key] = value
    app.state.lt_settings = current
    if "buy_size" in current:
        app.state.lt_buy_size = current["buy_size"]
    _save_live_settings(current)
    return current


def _get_live_buy_size() -> Optional[float]:
    """Current user-supplied buy size (in-memory first, disk fallback).

    Returns None when the dashboard has never pushed a valid value — callers
    must treat that as 'refuse to trade', never as 'use a default'."""
    size = _get_live_settings().get("buy_size")
    if isinstance(size, (int, float)) and size > 0:
        return float(size)
    # Legacy in-memory mirror (set by an older POST /api/live/buy_size path).
    legacy = getattr(app.state, "lt_buy_size", None)
    if isinstance(legacy, (int, float)) and legacy > 0:
        _update_live_settings({"buy_size": float(legacy)})
        return float(legacy)
    return None


@app.on_event("startup")
async def startup_load_live_key():
    pk = _load_backend_private_key()
    if pk:
        pub = _derive_key_pubkey(pk)
        if pub:
            app.state.lt_private_key = pk
            app.state.lt_wallet_connected = True
            logger.info(
                f"[LIVE] Restored server-side private key for wallet {pub[:8]}…")
        else:
            logger.warning("[LIVE] Saved private key file invalid (Solana/EVM)")


@app.get("/")
async def index():
    p = FRONTEND_DIR / "index.html"
    if not p.exists():
        return JSONResponse({"status": "ok"})
    return FileResponse(
        str(p),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        }
    )

@app.get("/static/js/{filename}")
async def serve_js(filename: str):
    """Serve JS files with no-cache headers to prevent stale code being loaded."""
    p = FRONTEND_DIR / "js" / filename
    if not p.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(
        str(p),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        }
    )


def _session_key(market: Optional[str], mint: str) -> str:
    """Registry key for a live session.

    Native Pump.fun sessions keep the bare mint key (byte-identical legacy
    lookups); every other market is namespaced ``<market>:<mint>`` so two
    chains can never collide on an address.
    """
    mid = str(market or "pumpfun").strip() or "pumpfun"
    m = str(mint or "")
    return m if mid == "pumpfun" else f"{mid}:{m}"


@app.get("/api/markets")
async def markets_endpoint():
    """Registered market pipelines (native pumpfun + self-registered adapters)."""
    return JSONResponse({"markets": market_specs()})


@app.get("/api/token/{mint}")
async def token_info_endpoint(mint: str, market: str = Query(default="pumpfun")):
    if (market or "pumpfun") != "pumpfun":
        try:
            info = await get_market(market).resolve(mint)
        except Exception as e:
            logger.warning(f"[LIVE] token resolve failed for market={market}: {e}")
            info = None
        return JSONResponse(info) if info else JSONResponse({"error": "not found"}, status_code=404)
    _, info = await resolve_input(mint)
    return JSONResponse(info) if info else JSONResponse({"error": "not found"}, status_code=404)



# ── Active recorder state ────────────────────────────────────────────────────

_active_recorders: dict[int, dict] = {}
# Live-session recordings (created by _create_live_session).  The stale
# scanner must never finalize these: a fresh recording legitimately has zero
# candles for its first seconds, and live sessions keep writing until their
# own teardown finalizes them (2026-11-27 Split rec-77 race).
_active_live_recording_ids: set[int] = set()

# ── Recording API ────────────────────────────────────────────────────────────

@app.post("/api/recorder/start")
async def recorder_start(body: dict = Body(...)):
    """Start recording price data for a coin."""
    global _active_recorders

    mint = body.get("mint", "").strip()
    timeframe = body.get("timeframe", "1s")
    market_id = str(body.get("market") or "pumpfun").strip() or "pumpfun"
    pool_address = str(body.get("pool_address") or body.get("pool") or "").strip()
    adapter = get_market(market_id) if market_id != "pumpfun" else None
    if not mint:
        return JSONResponse({"error": "mint is required"}, status_code=400)
    if timeframe not in TIMEFRAME_SECONDS:
        return JSONResponse({"error": f"Unknown timeframe: {timeframe}"}, status_code=400)

    for rec in _active_recorders.values():
        if (rec["mint"] == mint and rec["timeframe"] == timeframe
                and rec.get("market", "pumpfun") == market_id):
            return JSONResponse({"error": "Already recording this coin on this timeframe", "recording_id": rec["recording_id"]}, status_code=409)

    # Resolve token info (semaphore: avoid piling up parallel external calls)
    real_mint, token_info = mint, None
    try:
        async with _resolve_sem:
            if adapter is not None:
                token_info = await asyncio.wait_for(
                    adapter.resolve(mint, pool=pool_address), timeout=20.0)
                real_mint = str((token_info or {}).get("mint") or mint)
            else:
                real_mint, token_info = await asyncio.wait_for(
                    resolve_input(mint), timeout=20.0
                )
    except asyncio.TimeoutError:
        logger.warning(f"[Recorder] resolve_input timed out for {mint[:8]} — using raw mint")
        real_mint, token_info = mint, None
    token_name = (token_info or {}).get("name", "")
    token_symbol = (token_info or {}).get("symbol", "")
    if adapter is not None:
        pool_address = pool_address or str((token_info or {}).get("pair_address") or "")
    quote_symbol = (str((token_info or {}).get("quote_symbol") or "")
                    or (adapter.spec.quote_symbol if adapter is not None else "SOL"))

    rec_id = data_store.create_recording(
        real_mint, timeframe, token_name, token_symbol,
        market=market_id,
        network=(adapter.spec.chain if adapter is not None else "solana"),
        pool_address=pool_address,
        quote_symbol=quote_symbol,
    )
    cancelled = asyncio.Event()

    async def _record():
        if adapter is not None:
            ws_client = adapter.stream_client(token_info or {}, timeframe)
        else:
            live_source = (token_info or {}).get("_live_source", "pumpportal")
            live_query = (token_info or {}).get("pair_address") or real_mint
            if live_source == "solana_rpc" and (token_info or {}).get("pair_address"):
                ws_client = PumpSwapRPCClient(live_query)
            elif live_source == "dexscreener":
                poll_seconds = 0.25 if timeframe in {"1s", "5s", "15s"} else 0.5
                ws_client = DexScreenerPollClient(live_query, poll_seconds=poll_seconds)
            else:
                ws_client = PumpFunWSClient(real_mint)

        aggregator = CandleAggregator(timeframe)
        last_candle_time = None

        # ── Holder-flow monitor (records dev/insider wallet sells) ────────
        # Shared process-wide monitor — one GMGN poller regardless of how many
        # recordings/sessions are active (iter36 rate-limit fix).
        holder_monitor = get_shared_monitor() if adapter is None else None
        holder_consumer_task = None
        if holder_monitor is not None:
            await holder_monitor.start()
            # pool_address (iter66) lets the realtime on-chain watcher resolve
            # the dev wallet from the PumpSwap pool account — no GMGN involved.
            _hf_pool = (token_info or {}).get("pair_address") \
                if live_source == "solana_rpc" else None
            holder_monitor.watch_token(real_mint, recording_id=rec_id,
                                       pool_address=_hf_pool)
            # Consume events from the queue so it doesn't fill up
            async def _consume_holder_events():
                while not cancelled.is_set():
                    try:
                        event = await asyncio.wait_for(
                            holder_monitor.event_queue.get(), timeout=1.0
                        )
                        # Event is already persisted to DB by the monitor itself
                        logger.debug(
                            f"[Recorder] Holder-flow event: {event.mint[:8]} "
                            f"{event.side} ${event.amount_usd:.2f} "
                            f"tag={event.tag or 'unknown'}"
                        )
                    except asyncio.TimeoutError:
                        continue
                    except asyncio.CancelledError:
                        break
            holder_consumer_task = asyncio.create_task(_consume_holder_events())

        # Seed with historical candles (also throttled)
        try:
            async with _resolve_sem:
                if adapter is not None:
                    hist = await asyncio.wait_for(
                        adapter.historical_candles(token_info or {}, timeframe),
                        timeout=15.0,
                    )
                else:
                    hist = await asyncio.wait_for(
                        get_historical_candles(real_mint, timeframe), timeout=15.0
                    )
        except asyncio.TimeoutError:
            logger.warning(f"[Recorder] get_historical_candles timed out for {real_mint[:8]}")
            hist = []
        if hist:
            data_store.insert_candles_batch(rec_id, hist)
            last = hist[-1]
            aggregator.process_trade(last["close"], 0.0, float(last["time"]))
            last_candle_time = last["time"]
            logger.info(f"[Recorder] Seeded {len(hist)} historical candles")

        try:
            async for trade in ws_client.stream():
                if cancelled.is_set():
                    break
                is_synthetic = bool(trade.get("synthetic"))
                is_buy_rec: Optional[bool] = None
                if not is_synthetic:
                    tx_rec = trade.get("tx_type", "")
                    if tx_rec == "buy":
                        is_buy_rec = True
                    elif tx_rec == "sell":
                        is_buy_rec = False
                    # iter66: feed the realtime on-chain holder-flow watcher.
                    # Whale-class sells are classified straight off this
                    # stream; dev trades come from the watcher's own ATA
                    # subscription. observe_trade never blocks and is a no-op
                    # for unwatched mints.
                    if holder_monitor is not None:
                        holder_monitor.observe_trade(real_mint, trade)
                candle, is_new = aggregator.process_trade(
                    trade["price"], trade["sol_amount"], trade["timestamp"],
                    synthetic=is_synthetic,
                    is_buy=is_buy_rec,
                    pool_sol=trade.get("pool_sol", 0.0),
                    market_cap_usd=trade.get("market_cap_usd", 0.0),
                )
                # Persist every tick (real or synthetic) so the candle row in
                # the DB always reflects the current accumulated OHLCV state.
                candle_dict = candle.to_dict()
                ct = candle_dict["time"]
                data_store.insert_candle(
                    rec_id, ct,
                    candle_dict["open"], candle_dict["high"],
                    candle_dict["low"], candle_dict["close"],
                    candle_dict.get("volume", 0),
                    candle_dict.get("buy_volume", 0.0),
                    candle_dict.get("sell_volume", 0.0),
                    candle_dict.get("pool_sol", 0.0),
                    candle_dict.get("market_cap_usd", 0.0),
                )
                last_candle_time = ct
        finally:
            ws_client.stop()
            if holder_monitor is not None:
                holder_monitor.unwatch_token(real_mint)
                await holder_monitor.stop()
            if holder_consumer_task is not None:
                holder_consumer_task.cancel()
            data_store.stop_recording(rec_id)
            logger.info(f"[Recorder] Stopped recording {rec_id}")

    task = asyncio.create_task(_record())
    _active_recorders[rec_id] = {
        "recording_id": rec_id,
        "mint": real_mint,
        "token_name": token_name,
        "token_symbol": token_symbol,
        "timeframe": timeframe,
        "market": market_id,
        "quote_symbol": quote_symbol,
        "task": task,
        "cancelled": cancelled,
    }

    return JSONResponse({
        "status": "recording",
        "recording_id": rec_id,
        "mint": real_mint,
        "token_name": token_name,
        "token_symbol": token_symbol,
        "timeframe": timeframe,
        "market": market_id,
        "quote_symbol": quote_symbol,
    })


@app.post("/api/recorder/stop")
async def recorder_stop(body: dict = Body(default={})):
    global _active_recorders
    rec_id = body.get("recording_id")
    if rec_id is None:
        return JSONResponse({"error": "recording_id required to stop a specific recording"}, status_code=400)
    
    rec = _active_recorders.get(rec_id)
    if rec is None:
        return JSONResponse({"error": "No active recording with that id"}, status_code=404)

    rec["cancelled"].set()
    del _active_recorders[rec_id]
    data_store.update_recording_candle_count(rec_id)
    return JSONResponse({"status": "stopped", "recording_id": rec_id})


@app.get("/api/recorder/status")
async def recorder_status():
    global _active_recorders
    if not _active_recorders:
        return {"active": False, "count": 0}

    reqs = []
    for r_id, rec in _active_recorders.items():
        db_rec = data_store.get_recording(r_id)
        reqs.append({
            "recording_id": r_id,
            "mint": rec["mint"],
            "token_name": rec.get("token_name", ""),
            "token_symbol": rec.get("token_symbol", ""),
            "timeframe": rec["timeframe"],
            "market": rec.get("market", "pumpfun"),
            "quote_symbol": rec.get("quote_symbol", "SOL"),
            "candle_count": db_rec["candle_count"] if db_rec else 0
        })

    return {
        "active": True,
        "count": len(_active_recorders),
        "recordings": reqs
    }


# ── Recordings API ───────────────────────────────────────────────────────────

@app.get("/api/recordings_dbs")
async def list_recordings_dbs_endpoint():
    """Available recording corpora for the dashboard DB selector."""
    try:
        return JSONResponse({"databases": data_store.list_recordings_dbs()})
    except Exception as e:
        return JSONResponse({"error": str(e), "databases": []}, status_code=500)


@app.get("/api/recordings")
async def list_recordings_endpoint(recordings_db: Optional[str] = Query(default=None)):
    try:
        return JSONResponse(data_store.list_recordings(recordings_db=recordings_db))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/recordings/{recording_id}")
async def get_recording_endpoint(recording_id: int, recordings_db: Optional[str] = Query(default=None)):
    try:
        rec = data_store.get_recording(recording_id, recordings_db=recordings_db)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not rec:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(rec)


@app.get("/api/recordings/{recording_id}/candles")
async def get_recording_candles_endpoint(recording_id: int, recordings_db: Optional[str] = Query(default=None)):
    try:
        candles = data_store.get_recording_candles(recording_id, recordings_db=recordings_db)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(candles)


@app.post("/api/recordings/finish_stale")
@app.delete("/api/recordings/finish_stale")
async def finish_stale_recordings(stale_seconds: int = 60):
    """Find recordings still marked as `recording` but with no recent candle updates
    and mark them as completed. Useful when a recorder task crashed or the
    process was restarted and left DB rows in a recording state.

    `stale_seconds` defaults to 60s; recordings whose last candle time is
    older than `now - stale_seconds` will be stopped.
    """
    now = time.time()
    fixed = []
    checked = 0
    recs = data_store.list_recordings()
    for r in recs:
        checked += 1
        if r.get("status") != "recording":
            continue
        rid = r.get("id")
        # Do not auto-finish recordings that have an active recorder task
        # (manual recorder OR a live session — the latter writes candles but
        # is not in `_active_recorders`).
        if rid in _active_recorders or rid in _active_live_recording_ids:
            continue
        # Grace period: a just-created recording has no candles yet by design.
        started = float(r.get("started_at") or 0.0)
        if started and now - started < max(30.0, float(stale_seconds)):
            continue
        try:
            candles = data_store.get_recording_candles(rid)
            if not candles:
                # No candles at all — treat as stale
                data_store.stop_recording(rid)
                fixed.append(rid)
                continue
            last_time = candles[-1]["time"]
            if last_time < (now - stale_seconds):
                data_store.stop_recording(rid)
                fixed.append(rid)
        except Exception:
            continue

    return JSONResponse({"fixed": fixed, "checked": checked, "stale_seconds": stale_seconds})


async def _stale_scanner_loop(interval_seconds: int = 60, stale_seconds: int = 60):
    """Background loop: periodically run the stale-finish pass."""
    while True:
        try:
            await finish_stale_recordings(stale_seconds=stale_seconds)
        except Exception:
            logger.exception("stale scanner error")
        await asyncio.sleep(interval_seconds)


async def _feed_outcome_reaper_loop():
    """Join fed events to their finished recordings every 10 min (feed-gate
    calibration evidence; causal 30-min tape-health metrics)."""
    while True:
        try:
            import feed_store
            await asyncio.to_thread(feed_store.run_outcome_reaper)
        except Exception as e:
            logger.debug(f"[FeedStore] outcome reaper loop: {e}")
        await asyncio.sleep(600.0)


@app.on_event("startup")
async def start_stale_scanner():
    # Run once at startup to catch any stale DB rows from previous crashes
    try:
        await finish_stale_recordings(stale_seconds=60)
    except Exception:
        logger.exception("initial stale finish failed")
    # Start background task to run periodically
    app.state._stale_scanner_task = asyncio.create_task(_stale_scanner_loop())
    app.state._feed_outcome_task = asyncio.create_task(_feed_outcome_reaper_loop())


@app.on_event("shutdown")
async def stop_stale_scanner():
    t = getattr(app.state, "_stale_scanner_task", None)
    if t:
        t.cancel()
    ft = getattr(app.state, "_feed_outcome_task", None)
    if ft:
        ft.cancel()


@app.delete("/api/recordings/{recording_id}")
async def delete_recording_endpoint(recording_id: int):
    data_store.delete_recording(recording_id)
    return JSONResponse({"status": "deleted"})


@app.post("/api/recordings/cleanup")
@app.delete("/api/recordings/cleanup")
async def cleanup_recordings_endpoint(min_candles: int = Query(default=100)):
    deleted_count = data_store.cleanup_small_recordings(min_candles=min_candles)
    return JSONResponse({"status": "cleaned", "deleted_count": deleted_count, "min_candles": min_candles})


# ── Backtest API ─────────────────────────────────────────────────────────────

@app.post("/api/backtest")
async def run_backtest_endpoint(body: dict = Body(...)):
    recording_id = body.get("recording_id")
    if recording_id is None:
        return JSONResponse({"error": "recording_id is required"}, status_code=400)
    engine_params = body.get("engine_params", {})
    engine_version = int(body.get("engine_version", 1))
    recordings_db = body.get("recordings_db") or body.get("dataset") or "unseen"
    try:
        recordings_db = data_store.normalize_recordings_db(recordings_db)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        # Run CPU-bound backtest in thread pool to avoid blocking the event loop
        result = await asyncio.to_thread(
            run_backtest,
            recording_id=int(recording_id),
            engine_params=engine_params,
            buy_size_sol=body.get("buy_size_sol", 0.1),
            priority_fee=float(body.get("priority_fee", 0.0001)),
            bribe_fee=float(body.get("bribe_fee", 0.0)),
            slippage_pct=body.get("slippage_pct", 1.0),
            starting_balance=body.get("starting_balance", 1.0),
            engine_version=engine_version,
            # 2026-08-30 execution model: "instant" (default) fills at the
            # signal-instant price, mirroring the live trader; "legacy"
            # reproduces the old n+1 mid-bar model.  Latency overlays defer
            # fills to t_signal + latency on the recorded price path.
            exec_model=body.get("exec_model", "instant"),
            entry_latency_seconds=float(body.get("entry_latency_seconds", 0.0)),
            exit_latency_seconds=float(body.get("exit_latency_seconds", 0.0)),
            recordings_db=recordings_db,
        )
        return JSONResponse(result)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception as e:
        logger.error(f"Backtest error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/backtest/batch")
async def run_backtest_batch_endpoint(body: dict = Body(default={})):
    """Run backtests on ALL completed recordings in parallel.

    Optional filters in the request body:
      - ``recording_ids``: explicit list of recording IDs to run.
      - ``last_night``: if true, restrict to recordings started between
        10:00 PM local time of the previous day and 12:00 PM (noon) local
        time of the current day.
      - ``last_days``: if > 0, restrict to recordings started within the
        last N days (rolling window ending at the moment the batch runs).
    """
    engine_params = body.get("engine_params", {})
    engine_version = int(body.get("engine_version", 1))
    batch_id = str(int(time.time() * 1000))
    recording_ids = body.get("recording_ids")
    if recording_ids is not None:
        recording_ids = [int(r) for r in recording_ids]
    last_night = bool(body.get("last_night", False))
    last_12h = bool(body.get("last_12h", False))
    last_days = float(body.get("last_days") or 0)
    recordings_db = body.get("recordings_db") or body.get("dataset") or "unseen"
    try:
        recordings_db = data_store.normalize_recordings_db(recordings_db)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        results = await asyncio.to_thread(
            run_backtest_batch,
            engine_params=engine_params,
            max_workers=os.cpu_count() or 8,
            buy_size_sol=body.get("buy_size_sol", 0.1),
            priority_fee=float(body.get("priority_fee", 0.0001)),
            bribe_fee=float(body.get("bribe_fee", 0.0)),
            slippage_pct=body.get("slippage_pct", 1.0),
            starting_balance=body.get("starting_balance", 1.0),
            batch_id=batch_id,
            engine_version=engine_version,
            recording_ids=recording_ids,
            last_night=last_night,
            last_12h=last_12h,
            last_days=last_days,
            exec_model=body.get("exec_model", "instant"),
            entry_latency_seconds=float(body.get("entry_latency_seconds", 0.0)),
            exit_latency_seconds=float(body.get("exit_latency_seconds", 0.0)),
            recordings_db=recordings_db,
        )
        succeeded = [r for r in results if "error" not in r]
        failed = [r for r in results if "error" in r]
        return JSONResponse({
            "total": len(results),
            "succeeded": len(succeeded),
            "failed": len(failed),
            "results": results,
        })
    except Exception as e:
        logger.error(f"Batch backtest error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/backtests")
async def list_backtests_endpoint(market_type: Optional[str] = None):
    rows = data_store.list_backtests()
    if market_type:
        rows = [r for r in rows if (r.get("market_type") or "spot") == market_type]
    return JSONResponse(rows)


@app.get("/api/backtests/{backtest_id}")
async def get_backtest_endpoint(backtest_id: int):
    bt = data_store.get_backtest(backtest_id)
    if not bt:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(bt)


@app.delete("/api/backtests/{backtest_id}")
async def delete_backtest_endpoint(backtest_id: int):
    data_store.delete_backtest(backtest_id)
    return JSONResponse({"status": "deleted"})


@app.delete("/api/backtests")
async def delete_all_backtests_endpoint():
    data_store.delete_all_backtests()
    return JSONResponse({"status": "deleted_all"})


@app.delete("/api/backtests/batch/{batch_id}")
async def delete_backtest_batch_endpoint(batch_id: str):
    data_store.delete_batch(batch_id)
    return JSONResponse({"status": "deleted"})


@app.websocket("/ws/{mint}")
async def chart_ws(
    websocket: WebSocket,
    mint: str,
    timeframe: str = Query(default="1s"),
    params: str = Query(default="{}"),
    buy_size: float = Query(default=0.1),
    slippage_pct: float = Query(default=1.0),
    priority_fee: float = Query(default=0.0001),
    bribe_fee: float = Query(default=0.0),
    engine_version: int = Query(default=1),
    market: str = Query(default="pumpfun"),
):
    # Guard: reject reserved path segments that have dedicated routes.
    # FastAPI matches /ws/{mint} before /ws/live because the wildcard is
    # declared first. Must accept() before close() to avoid a 403.
    # For "autofeed", delegate directly — FastAPI WS routing doesn't fall
    # through, so the dedicated /ws/autofeed endpoint is unreachable.
    if mint == "autofeed":
        await _autofeed_ws_handler(websocket)
        return
    _RESERVED = {"live", "newpairs"}
    if mint in _RESERVED:
        await websocket.accept()
        await websocket.close(code=4004, reason=f"Use /ws/{mint} dedicated endpoint")
        return

    if timeframe not in TIMEFRAME_SECONDS:
        await websocket.close(code=4000, reason="Unknown timeframe")
        return

    await websocket.accept()
    market_id = str(market or "pumpfun").strip() or "pumpfun"
    adapter = get_market(market_id) if market_id != "pumpfun" else None
    logger.info(f"Connect  input={mint[:8]}…  tf={timeframe}  market={market_id}")

    # Resolve the user input (token mint or pair address) to the actual token mint
    # Use the global semaphore so N parallel dashboard connects don't all hit the
    # external APIs simultaneously (which causes connection timeouts).
    try:
        async with _resolve_sem:
            if adapter is not None:
                token_info = await asyncio.wait_for(
                    adapter.resolve(mint), timeout=20.0)
                real_mint = str((token_info or {}).get("mint") or mint)
            else:
                real_mint, token_info = await asyncio.wait_for(
                    resolve_input(mint), timeout=20.0
                )
    except asyncio.TimeoutError:
        logger.warning(f"resolve_input timed out for {mint[:8]} — using raw mint")
        real_mint, token_info = mint, None
    if real_mint != mint:
        logger.info(f"Resolved {mint[:8]} -> {real_mint[:8]}")

    live_source = (token_info or {}).get("_live_source", "pumpportal")
    live_query = (token_info or {}).get("pair_address") or real_mint
    if adapter is not None:
        ws_client = adapter.stream_client(token_info or {}, timeframe)
    elif live_source == "solana_rpc" and (token_info or {}).get("pair_address"):
        logger.info(f"Live source Solana RPC  pair={live_query[:8]}…")
        ws_client = PumpSwapRPCClient(live_query)
    elif live_source == "dexscreener":
        poll_seconds = 0.25 if timeframe in {"1s", "5s", "15s"} else 0.5
        logger.info(f"Live source DexScreener  query={live_query[:8]}…")
        ws_client = DexScreenerPollClient(live_query, poll_seconds=poll_seconds)
    else:
        logger.info(f"Live source PumpPortal  mint={real_mint[:8]}…")
        ws_client = PumpFunWSClient(real_mint)
    aggregator = CandleAggregator(timeframe)
    cancelled  = asyncio.Event()
    last_sent_price = None  # Track to skip unchanged price updates

    try:
        engine_params = json.loads(params)
    except Exception as e:
        logger.error(f"Failed to parse engine params: {e}")
        engine_params = {}

    # Initialize forward tester
    forward_tester = ForwardTester(
        starting_balance=1.0,
        buy_size_sol=buy_size,
        priority_fee=priority_fee,
        bribe_fee=bribe_fee,
        slippage_pct=slippage_pct,
        engine_kwargs=engine_params,
        engine_version=engine_version,
    )

    async def send(obj: dict) -> bool:
        try:
            await websocket.send_json(obj)
            return True
        except Exception:
            return False

    # Send metadata immediately (already fetched during resolution)
    if token_info:
        await send({"type": "token_info", "data": token_info})
    else:
        async def push_metadata():
            info = await get_token_info(real_mint)
            if info:
                await send({"type": "token_info", "data": info})
        asyncio.create_task(push_metadata())

    try:
        async with _resolve_sem:
            hist = await asyncio.wait_for(
                get_historical_candles(real_mint, timeframe), timeout=15.0
            )
    except asyncio.TimeoutError:
        logger.warning(f"get_historical_candles timed out for {real_mint[:8]} — skipping history")
        hist = []
    if hist:
        # Run historical candles through forward tester first
        strategy_results = []
        for candle in hist:
            result = forward_tester.update(
                time=int(candle["time"]),
                o=candle["open"],
                h=candle["high"],
                l=candle["low"],
                c=candle["close"],
                volume=candle.get("volume", 0),
                buy_volume=candle.get("buy_volume", 0.0),
                sell_volume=candle.get("sell_volume", 0.0),
            )
            strategy_results.append(result)

        await send({
            "type": "historical",
            "candles": hist,
            "strategy": strategy_results,
        })
        last = hist[-1]
        aggregator.process_trade(last["close"], 0.0, float(last["time"]))
        logger.info(f"Sent {len(hist)} candles + strategy data")
    else:
        await send(
            {"type": "error", "message": "No historical data found. Waiting for live trades…"}
        )

    async def _process_stream(client) -> bool:
        """Drain a ws_client stream. Returns True if at least one trade was processed."""
        nonlocal last_sent_price
        got_trade = False
        async for trade in client.stream():
            if cancelled.is_set():
                break

            got_trade = True
            is_synthetic = bool(trade.get("synthetic"))

            # Pass synthetic flag so aggregator skips ghost candles when price
            # is flat, but still opens new candle buckets when price moves.
            is_buy_trade: Optional[bool] = None
            if not is_synthetic:
                tx = trade.get("tx_type", "")
                if tx == "buy":
                    is_buy_trade = True
                elif tx == "sell":
                    is_buy_trade = False
            candle, is_new = aggregator.process_trade(
                trade["price"], trade["sol_amount"], trade["timestamp"],
                synthetic=is_synthetic,
                is_buy=is_buy_trade,
                market_cap_usd=trade.get("market_cap_usd", 0.0),
            )

            # Skip if price hasn't changed (dedup rapid-fire identical ticks)
            candle_dict = candle.to_dict()
            current_price = candle_dict["close"]
            if last_sent_price is not None and current_price == last_sent_price and not is_new:
                continue
            last_sent_price = current_price

            # Run strategy engine on new/updated candle
            strategy_result = forward_tester.update(
                time=candle_dict["time"],
                o=candle_dict["open"],
                h=candle_dict["high"],
                l=candle_dict["low"],
                c=candle_dict["close"],
                volume=candle_dict.get("volume", 0),
                buy_volume=candle_dict.get("buy_volume", 0.0),
                sell_volume=candle_dict.get("sell_volume", 0.0),
                market_cap_usd=candle_dict.get("market_cap_usd", 0.0),
            )

            # Only show real trades in the trade feed sidebar (not synthetic price polls)
            trade_payload = None if is_synthetic else {
                "price":      trade["price"],
                "sol_amount": trade["sol_amount"],
                "tx_type":    trade["tx_type"],
                "trader":     trade["trader"],
                "tx_hash":    trade["tx_hash"],
            }

            ok = await send(
                {
                    "type":           "candle",
                    "candle":         candle_dict,
                    "is_new":         is_new,
                    "market_cap_sol": trade.get("market_cap_sol", 0),
                    "market_cap_usd": trade.get("market_cap_usd", 0),
                    "trade":          trade_payload,
                    "strategy":       strategy_result,
                }
            )
            if not ok:
                break
        return got_trade

    async def stream_live():
        got = await _process_stream(ws_client)

        # If the primary client stopped without producing any trades, it likely
        # means the token is non-migrated (no PumpSwap pool). Fall back to
        # PumpPortal WebSocket which handles bonding-curve tokens.
        if (adapter is None and not got and not cancelled.is_set()
                and not isinstance(ws_client, PumpFunWSClient)):
            logger.warning(
                f"Primary client yielded no trades — falling back to PumpPortal for {real_mint[:8]}…"
            )
            fallback = PumpFunWSClient(real_mint)
            try:
                await _process_stream(fallback)
            finally:
                fallback.stop()

    async def keepalive():
        while not cancelled.is_set():
            await asyncio.sleep(15)
            if not await send({"type": "ping"}):
                break

    async def listen():
        try:
            while not cancelled.is_set():
                data = await websocket.receive_text()
                try:
                    json.loads(data)  # pong / future cmds
                except Exception:
                    pass
        except WebSocketDisconnect:
            pass
        finally:
            cancelled.set()
            ws_client.stop()

    async def shutdown():
        await cancelled.wait()
        ws_client.stop()
        try:
            await websocket.close(code=1000, reason="Session stopped")
        except Exception:
            pass

    try:
        await asyncio.gather(stream_live(), keepalive(), listen(), shutdown())
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        cancelled.set()
        ws_client.stop()
        logger.info(f"Disconnect  mint={real_mint[:8]}…")


# ── Live trading state ───────────────────────────────────────────────────
# Live sessions are SERVER-SIDED: they own the trader, the market stream, the
# auto-recording and the holder-flow pump, and keep running independently of
# any browser tab.  Tabs attach as viewers over /ws/live/{mint}; closing a tab
# only detaches that viewer.  A session ends when it is explicitly stopped
# (POST /api/live/stop, the ⏹ Stop button) or a safety stop fires.
_active_live_traders: dict[str, "_LiveSession"] = {}   # keyed by _session_key(market, mint)
_live_session_lock = asyncio.Lock()
# One in-flight creation task per mint.  Autofeed's server-side spawn and the
# browser's own /ws/live connect race on every fed token; both must wait on
# the SAME creation (which includes the slow tick-0 chain calibration)
# instead of running it twice.
_session_create_inflight: dict[str, asyncio.Task] = {}
# ── Global gate on tick-0 calibration ──────────────────────────────────────
# ONE calibration is a chain walk of up to ~1000 getTransaction calls against
# PUBLIC Solana RPCs.  The autofeed nominates up to `max_concurrent_feed`
# candidates per tick and the dashboard opens a /ws/live socket per candidate,
# so session creation arrives in bursts: running a calibration per burst
# member in parallel flood-limited the provider into HTTP 429 — INCLUDING the
# shared price WebSocket hub (SOLANA_RPC_WS) — after which every session
# starved of ticks and was killed by the 120 s no-motion stop ("tokens get fed
# and the websocket gets disconnected", 2026-11-24 00:27).  Two concurrent
# calibration keeps the request rate inside what publicnode/mainnet-beta
# sustain (no paid RPC endpoint is configured; 2 concurrent walks already
# tripped their cooldowns).  Creation (fleet build, registration) stays
# parallel, so a queue of candidates still starts promptly once calibrated.
_CALIBRATION_CONCURRENCY = 1
_calibration_sem: Optional[asyncio.Semaphore] = None
_calibration_sem_loop = None


def _calibration_gate() -> asyncio.Semaphore:
    """Loop-bound semaphore (rebuilt per event loop, e.g. under pytest)."""
    global _calibration_sem, _calibration_sem_loop
    loop = asyncio.get_running_loop()
    if _calibration_sem is None or _calibration_sem_loop is not loop:
        _calibration_sem = asyncio.Semaphore(_CALIBRATION_CONCURRENCY)
        _calibration_sem_loop = loop
    return _calibration_sem

# Persistent session stats and trade events for the current server run
_completed_live_sessions: list[dict] = []
_server_trade_events: list[dict] = []


def _record_server_trade_event(*, mint: str, token_symbol: str, event: str, payload: dict):
    ts = payload.get("timestamp") or time.time()
    sig = payload.get("detail") or ""
    if event == "buy_confirmed":
        ct = payload.get("current_trade") or {}
        _server_trade_events.append({
            "id": len(_server_trade_events) + 1,
            "mint": mint,
            "token_symbol": token_symbol,
            "action": "BUY",
            "timestamp": ts,
            "price": ct.get("entry_price") or 0.0,
            "pnl_sol": 0.0,
            "pnl_pct": 0.0,
            "tx_hash": sig,
            "status": "confirmed",
        })
    elif event == "sell_confirmed":
        ct = payload.get("closed_trade") or payload.get("current_trade") or {}
        _server_trade_events.append({
            "id": len(_server_trade_events) + 1,
            "mint": mint,
            "token_symbol": token_symbol,
            "action": "SELL",
            "timestamp": ts,
            "price": ct.get("exit_price") or 0.0,
            "pnl_sol": ct.get("pnl_sol") or 0.0,
            "pnl_pct": ct.get("pnl_pct") or 0.0,
            # iter95 display truth: wallet-basis cash PnL rides along so
            # the portfolio can show model vs wallet side by side.
            "cash_pnl_sol": ct.get("cash_pnl_sol", ct.get("pnl_sol") or 0.0),
            "tx_hash": sig,
            "status": "confirmed",
        })


class _LiveSession:
    """Server-side live-trading session, decoupled from any browser tab.

    The /ws/live/{mint} handler creates one _LiveSession per token and then
    attaches as a viewer.  All trading logic lives in `run()`, a detached
    background task that survives tab closes/reopens.  Viewers receive every
    candle/strategy/trade_update via per-viewer broadcast queues and can send
    control messages (update_config, manual_trade) at any time.
    """

    def __init__(self, *, real_mint: str, token_name: str, token_symbol: str,
                 timeframe: str, trader: LiveTrader, token_info: Optional[dict],
                 engine_version: int = 2,
                 extra_traders: Optional[list[LiveTrader]] = None,
                 engine_versions: Optional[list[int]] = None,
                 creator: str = "",
                 market: str = "pumpfun",
                 adapter=None,
                 quote_symbol: str = "SOL"):
        self.real_mint = real_mint
        self.creator = creator
        self.token_name = token_name
        self.token_symbol = token_symbol
        self.timeframe = timeframe
        self.trader = trader
        self.token_info = token_info
        # Multi-market provenance: market id selects stream/recording/caps;
        # adapter is the MarketAdapter for non-native venues (None = native
        # Pump.fun path, byte-identical legacy behaviour).
        self.market = str(market or "pumpfun")
        self.adapter = adapter if self.market != "pumpfun" else None
        self.quote_symbol = quote_symbol or (self.adapter.spec.quote_symbol if self.adapter else "SOL")
        # iter77 multi-engine fleet: `traders[0]` is the primary (back-compat
        # `self.trader`); extra_traders are sibling engines on the SAME
        # wallet/stream, each with its own engine + position + journal, sized
        # buy_size/len(traders).  Shared-wallet token isolation is enforced
        # by the fleet share registry in live_trader.py.
        self.traders: list[LiveTrader] = [trader] + list(extra_traders or [])
        self.engine_version = engine_version
        self.engine_versions: list[int] = list(
            engine_versions or ([engine_version] * len(self.traders)))
        self.cancelled = asyncio.Event()
        self.warmed = asyncio.Event()      # set once historical warmup finished
        # Trade-volume liveness (2026-12-06): a price-poll stream
        # (DexScreener fallback) emits synthetic ticks forever with ZERO
        # volume while the price jitters, so the no-motion stop never fires
        # and a dead tape is recorded for hours.  An IDLE session that has
        # seen no REAL trade for this many seconds is terminated.  0 disables.
        # DISABLED 2026-12-15 (user directive): a started tape is never
        # terminated for silence/motion reasons — shared-stream stalls made
        # idle sessions time out en masse at 180 s (see _no_motion_watch).
        # Pre-feed tape/motion gates are unaffected; the mcap floor, pool
        # drain and rug tripwire still terminate started sessions.
        self.no_trade_stop_seconds: float = 0.0
        self._last_real_trade_ts: float = time.time()
        self.subscribers: set[asyncio.Queue] = set()
        self.task: Optional[asyncio.Task] = None
        self.rec_id: Optional[int] = None
        self.warmup_candles: list[dict] = []
        self.warmup_strategy: list[dict] = []
        self.last_strategy_result: Optional[dict] = None
        self.stop_reason: str = ""
        # LiveTrader pushes trade_update JSON strings here → fanned out to viewers
        trader.broadcast_fn = self.broadcast_text
        # iter77 fleet: sibling traders broadcast through the same fan-out;
        # their payloads carry per-engine tags (set in _get_or_create_live_session).
        for _tr in self.traders[1:]:
            _tr.broadcast_fn = self.broadcast_text

    # ── viewer fan-out ────────────────────────────────────────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def broadcast(self, obj) -> None:
        """Fan a message out to every attached viewer.  Never blocks the
        trading loop: a slow/full viewer just misses messages."""
        for q in list(self.subscribers):
            try:
                q.put_nowait(obj)
            except asyncio.QueueFull:
                pass

    async def broadcast_text(self, payload: str) -> None:
        # LiveTrader._broadcast_status sends pre-serialised JSON strings
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            if isinstance(data, dict) and data.get("type") == "trade_update":
                evt = data.get("event")
                if evt in ("buy_confirmed", "sell_confirmed"):
                    _record_server_trade_event(
                        mint=self.real_mint,
                        token_symbol=self.token_symbol,
                        event=evt,
                        payload=data,
                    )
        except Exception:
            pass
        self.broadcast(payload)

    def wallet(self) -> str:
        return str(self.trader.keypair.pubkey())

    def stop(self, reason: str = "manual_stop") -> None:
        if not self.cancelled.is_set():
            self.stop_reason = reason
            self.cancelled.set()

    # ── session runner ────────────────────────────────────────────────────

    async def run(self) -> None:
        real_mint = self.real_mint
        live_trader = self.trader          # primary (back-compat references)
        traders = self.traders             # iter77: full fleet (≥1 trader)
        timeframe = self.timeframe
        token_info = self.token_info or {}
        rec_id = self.rec_id
        logger.info(
            f"[LIVE] Session start  mint={real_mint[:8]}…  wallet={self.wallet()[:8]}…  "
            f"tf={timeframe}  engines={self.engine_versions}"
        )

        # Resolve live data source
        live_source = token_info.get("_live_source", "pumpportal")
        live_query = token_info.get("pair_address") or real_mint
        if self.market != "pumpfun" and self.adapter is not None:
            ws_client = self.adapter.stream_client(token_info, timeframe)
        elif live_source == "solana_rpc" and token_info.get("pair_address"):
            ws_client = PumpSwapRPCClient(live_query)
        elif live_source == "dexscreener":
            poll_seconds = 0.25 if timeframe in {"1s", "5s", "15s"} else 0.5
            ws_client = DexScreenerPollClient(live_query, poll_seconds=poll_seconds)
        else:
            ws_client = PumpFunWSClient(real_mint)

        aggregator = CandleAggregator(timeframe)
        last_sent_price = None

        # ── Holder-flow monitor (live dev/insider sell detection) ────────────
        # Watches the token and persists events to the auto-recording's
        # holder_flow table (so the live session is itself backtestable), and
        # feeds the events into the strategy engine so the iter36 entry gate /
        # exit trigger fire in real time.  Parity: the engine checks the same
        # event list the backtester would later replay from the DB.
        # Shared process-wide monitor — one GMGN poller regardless of how many
        # sessions are active (iter36 rate-limit fix).  iter66: the monitor
        # ALSO runs a realtime on-chain dev-sell watcher per token (PumpPortal
        # trade stream × pool-account coin_creator match — no GMGN, no rate
        # limits, no indexing lag); both sources funnel into the same
        # holder_flow table with cross-source tx-hash dedupe, and engine
        # delivery stays exclusively via the id-cursor pump below so the
        # backtester replays exactly what the live engine saw.
        holder_monitor = None
        # Track holder-flow events already pushed into the engine.  iter57
        # parity fix: delivery is by DB row id (lossless), NOT by counting the
        # monitor's in-memory list.  The monitor trims `recent_events` to a
        # 60 s window, so a count-based diff desynchronises the moment an
        # event ages out — every event landing below the stale high-water mark
        # was silently never delivered to the engine (empirically only 8–25 %
        # of events reached it).  The DB rows are persisted at discovery time
        # and are exactly what the backtester later replays, so an id-cursor
        # read makes the live engine's event stream identical to backtest.
        _hf_pump_task = None
        _hf_stop = asyncio.Event()
        _nm_watch_task = None  # no-motion idle-session terminator
        # iter57 parity fix: holder-flow delivery cursor is the last DB row id
        # pushed into the engine (lossless, matches backtest replay exactly).
        _hf_last_id = {"id": 0}

        async def _holder_flow_pump():
            """Background task that pushes new holder-flow events into the engine
            every 1s, decoupled from trade ticks.  Without this, events discovered
            by the GMGN poller sit in the monitor's buffer until the next trade
            arrives — which may be 10s+ on illiquid tokens, making dev_sell_exit
            fire far later than the backtester (which sees events at their exact
            on-chain timestamp)."""
            while not _hf_stop.is_set():
                if holder_monitor is None:
                    await asyncio.sleep(0.5)
                    continue
                try:
                    if rec_id is not None:
                        _new = data_store.get_holder_flow_since(rec_id, _hf_last_id["id"])
                        if _new:
                            _hf_last_id["id"] = _new[-1]["id"]
                            # iter77 fleet: deliver to EVERY engine — each
                            # trader's engine consumes the same event stream,
                            # exactly as separate backtests would.
                            for _tr in traders:
                                try:
                                    _tr.engine.append_holder_flow_events(_new)
                                    # Immediately check if this triggers an immediate dev_sell_exit
                                    exit_reason = _tr.check_immediate_holder_flow_exit()
                                    if exit_reason:
                                        logger.info(f"[HOLDER FLOW] Immediate exit triggered: {exit_reason}")
                                        _tr.immediate_holder_flow_exit(exit_reason)
                                except AttributeError:
                                    pass  # V1 engine has no holder-flow surface
                except Exception:
                    pass
                # Realtime delivery: wake the instant the shared monitor
                # dispatches any event instead of sleeping out a full second.
                # Entry gates and dev_sell exits must see holder-flow data at
                # tick time to match the backtester, which always has events
                # available at their exact on-chain timestamp (the fixed 1 s
                # poll let late-arriving GMGN whales miss buy signals that had
                # already fired).  1 s timeout bounds idle polling.
                try:
                    await asyncio.wait_for(
                        holder_monitor.new_event_signal().wait(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    pass
                except Exception:
                    await asyncio.sleep(0.05)
                else:
                    try:
                        holder_monitor.new_event_signal().clear()
                    except Exception:
                        pass

        try:
            # Holder-flow monitoring is a Solana-specific enrichment layer;
            # non-native market adapters have no holder_flow events (their
            # backtests also run with an empty holder-flow stream → parity).
            holder_monitor = (get_shared_monitor() if self.market == "pumpfun" else None)
            if holder_monitor is not None:
                await holder_monitor.start()
            # pool_address (iter66) lets the realtime on-chain watcher resolve
            # the dev wallet from the PumpSwap pool account — no GMGN involved.
            _hf_pool = token_info.get("pair_address") \
                if live_source == "solana_rpc" else None
            if holder_monitor is not None:
                holder_monitor.watch_token(real_mint, recording_id=rec_id,
                                           pool_address=_hf_pool)
            # Pre-load any holder_flow events already persisted for this
            # recording (e.g. from a prior session on the same token, or events
            # the monitor captured before the session started).  This matches
            # the backtester which calls set_holder_flow_events() with the full
            # event list before the candle loop starts.  The pump's id cursor
            # starts after the newest pre-loaded row so nothing is delivered
            # twice.  (max id, NOT the last row by time — a late-discovered
            # event can carry an earlier chain time than an already-loaded
            # row and would otherwise be re-delivered by the pump.)
            _existing_hf = data_store.get_holder_flow(rec_id)
            if _existing_hf:
                for _tr in traders:
                    try:
                        _tr.engine.set_holder_flow_events(_existing_hf)
                    except AttributeError:
                        pass  # V1 engine has no holder-flow surface
            _hf_last_id["id"] = max((r["id"] for r in _existing_hf), default=0)
            if holder_monitor is not None:
                _hf_pump_task = asyncio.ensure_future(_holder_flow_pump())


            # ── No-motion idle-session terminator ───────────────────────────
            # Companion to the in-stream check in _process_stream below: a
            # coin whose trade feed has gone completely silent never yields
            # another tick, so the stream-loop check would starve exactly
            # when it is needed.  The LiveTrader watchdog (time-driven) sets
            # no_motion_stop_triggered once the coin has had no price motion
            # for no_motion_stop_seconds while fully idle; this 5s poller
            # shuts the session down when it fires.  Identical to the mcap
            # floor stop minus the emergency sell — teardown finalises the
            # auto-recording via data_store.stop_recording().
            def _traders_flat() -> bool:
                """True when no engine holds a position or pending order.

                Mirrors LiveTrader._no_motion_stop_due's idle gate: terminating
                an idle session can never require an emergency sell.
                """
                for _tr in traders:
                    if (getattr(_tr, "current_trade", None) is not None
                            or getattr(_tr, "_pending_buy", None)
                            or getattr(_tr, "_pending_exit", None)
                            or getattr(_tr, "_swap_in_flight", False)):
                        return False
                return True

            async def _no_motion_watch():
                while not self.cancelled.is_set():
                    await asyncio.sleep(5.0)
                    # iter77 fleet: ANY trader's no-motion stop ends the
                    # session (a motionless coin means every engine is idle).
                    for _tr in traders:
                        if _tr.no_motion_stop_triggered:
                            logger.warning(
                                f"[LIVE] No-motion stop triggered for {real_mint[:8]}… — "
                                f"session idle, shutting down"
                            )
                            self.stop("no_motion")
                            return
                    # Trade-volume liveness: no REAL trade for
                    # no_trade_stop_seconds while flat ⇒ the tape is dead
                    # (price-poll-only stream or the pump ended).  Stop before
                    # hours of zero-volume candles are recorded.
                    if (self.no_trade_stop_seconds > 0
                            and time.time() - self._last_real_trade_ts
                            > self.no_trade_stop_seconds
                            and _traders_flat()):
                        logger.warning(
                            f"[LIVE] No-trade stop for {real_mint[:8]}… — "
                            f"no real trade for "
                            f"{self.no_trade_stop_seconds:.0f}s, session idle; "
                            f"the tape is not tradeable")
                        self.stop("no_trade_volume")
                        return

            _nm_watch_task = asyncio.ensure_future(_no_motion_watch())

            # ── Historical warm-up (seeds the recording + the engine) ────────
            try:
                async with _resolve_sem:
                    if self.market != "pumpfun" and self.adapter is not None:
                        hist = await asyncio.wait_for(
                            self.adapter.historical_candles(
                                token_info, timeframe), timeout=15.0
                        )
                    else:
                        hist = await asyncio.wait_for(
                            get_historical_candles(real_mint, timeframe), timeout=15.0
                        )
            except asyncio.TimeoutError:
                logger.warning(f"[LIVE] get_historical_candles timed out for {real_mint[:8]}")
                hist = []
            if hist:
                # Seed the auto-recording with the same historical candles
                data_store.insert_candles_batch(rec_id, hist)

                strategy_results = []
                for candle in hist:
                    # iter77 fleet: every engine warms up on the same tape —
                    # identical to N separate sessions' warmups.
                    for _tr in traders:
                        _tr.update_historical_candle(
                            time_val=int(candle["time"]),
                            o=candle["open"], h=candle["high"],
                            l=candle["low"], c=candle["close"],
                            volume=candle.get("volume", 0),
                            buy_volume=candle.get("buy_volume", 0.0),
                            sell_volume=candle.get("sell_volume", 0.0),
                            market_cap_usd=candle.get("market_cap_usd", 0.0),
                            pool_sol=candle.get("pool_sol", 0.0),
                        )
                    # The chart/UI consumes the PRIMARY engine's result stream.
                    result = live_trader._last_engine_result or {}
                    strategy_results.append(result)

                self.warmup_candles = hist
                self.warmup_strategy = strategy_results
                if strategy_results:
                    self.last_strategy_result = strategy_results[-1]
                last = hist[-1]
                aggregator.process_trade(last["close"], 0.0, float(last["time"]))
                logger.info(f"[LIVE] Warmed up on {len(hist)} historical candles for {real_mint[:8]}")
            self.warmed.set()

            async def _process_stream(client) -> bool:
                nonlocal last_sent_price
                got_trade = False
                async for trade in client.stream():
                    if self.cancelled.is_set():
                        break
                    got_trade = True
                    is_synthetic = bool(trade.get("synthetic"))
                    is_buy_live: Optional[bool] = None
                    if not is_synthetic:
                        # Real trade on the tape — resets the no-trade liveness
                        # clock (see _no_motion_watch in run()).
                        self._last_real_trade_ts = time.time()
                        tx_live = trade.get("tx_type", "")
                        if tx_live == "buy":
                            is_buy_live = True
                        elif tx_live == "sell":
                            is_buy_live = False
                        # iter66: realtime holder-flow watcher feed (same as
                        # the recorder loop — whale sells classified here,
                        # dev trades via the watcher's ATA subscription).
                        if holder_monitor is not None:
                            holder_monitor.observe_trade(real_mint, trade)
                    # PumpPortal / bonding-curve prints carry market_cap_sol
                    # only.  Convert once with the cached SOL spot so the mcap
                    # floor, pool-drain guard, candle, engine, recording and
                    # broadcast all agree (and a reload can anchor the chart
                    # on the recorded market_cap_usd).
                    try:
                        _mcap_sol_live = float(trade.get("market_cap_sol") or 0.0)
                    except (TypeError, ValueError):
                        _mcap_sol_live = 0.0
                    if not trade.get("market_cap_usd") and _mcap_sol_live > 0:
                        _mcap_usd = trade_mcap_usd(trade, await _sol_usd_spot())
                        if _mcap_usd > 0:
                            trade["market_cap_usd"] = _mcap_usd
                    candle, is_new = aggregator.process_trade(
                        trade["price"], trade["sol_amount"], trade["timestamp"],
                        synthetic=is_synthetic,
                        is_buy=is_buy_live,
                        pool_sol=trade.get("pool_sol", 0.0),
                        market_cap_usd=trade.get("market_cap_usd", 0.0),
                    )
                    candle_dict = candle.to_dict()
                    current_price = candle_dict["close"]

                    # Persist candle to the auto-recording (same as standalone recorder)
                    ct = candle_dict["time"]
                    data_store.insert_candle(
                        rec_id, ct,
                        candle_dict["open"], candle_dict["high"],
                        candle_dict["low"], candle_dict["close"],
                        candle_dict.get("volume", 0),
                        candle_dict.get("buy_volume", 0.0),
                        candle_dict.get("sell_volume", 0.0),
                        candle_dict.get("pool_sol", 0.0),
                        candle_dict.get("market_cap_usd", 0.0),
                    )

                    # ── Engine feed (iter57 parity fix) ──────────────────────
                    # live_trader.update() MUST run on EVERY tick, including
                    # same-price ticks.  The update call refreshes the
                    # accumulating-candle buffer (volume / buy / sell split /
                    # mcap / pool_sol); skipping same-price ticks left the
                    # buffer holding a stale snapshot, so the completed candle
                    # was expanded into engine states with understated volume
                    # while the recorded candle (persisted below on every
                    # tick) carried the full volume the backtester replays.
                    # Only the *UI broadcast* is throttled to price changes
                    # and candle boundaries.
                    # iter77 fleet: EVERY trader's engine consumes the tick —
                    # identical to N single-engine sessions on one stream.
                    fleet_results = []
                    for _tr in traders:
                        fleet_results.append(_tr.update(
                            time_val=candle_dict["time"],
                            o=candle_dict["open"], h=candle_dict["high"],
                            l=candle_dict["low"], c=candle_dict["close"],
                            volume=candle_dict.get("volume", 0),
                            buy_volume=candle_dict.get("buy_volume", 0.0),
                            sell_volume=candle_dict.get("sell_volume", 0.0),
                            is_new=is_new,
                            market_cap_usd=candle_dict.get("market_cap_usd", 0.0),
                            pool_sol=candle_dict.get("pool_sol", 0.0),
                        ))
                    # The chart consumes the PRIMARY engine's payload; when a
                    # fleet is active, sibling engines' live_trade blocks are
                    # attached under `fleet` (per-engine positions + stats).
                    strategy_result = fleet_results[0]
                    if len(traders) > 1:
                        strategy_result = dict(strategy_result)
                        strategy_result["fleet"] = [
                            {
                                "engine_version": ev,
                                "live_trade": (fr.get("live_trade") or {}),
                            }
                            for ev, fr in zip(self.engine_versions, fleet_results)
                        ]
                    self.last_strategy_result = strategy_result

                    trade_payload = None if is_synthetic else {
                        "price": trade["price"],
                        "sol_amount": trade["sol_amount"],
                        "tx_type": trade["tx_type"],
                        "trader": trade["trader"],
                        "tx_hash": trade["tx_hash"],
                    }

                    if (last_sent_price is None or current_price != last_sent_price
                            or is_new):
                        self.broadcast({
                            "type": "candle",
                            "candle": candle_dict,
                            "is_new": is_new,
                            "market_cap_sol": trade.get("market_cap_sol", 0),
                            "market_cap_usd": trade.get("market_cap_usd", 0),
                            "trade": trade_payload,
                            "strategy": strategy_result,
                        })
                    last_sent_price = current_price

                    # ── Market-cap safety floor check ─────────────────────────
                    # update_market_cap() blocks until any emergency sell has
                    # fully settled on-chain (or the MCAP_STOP_SELL_TIMEOUT_SECONDS
                    # backstop fires), so by the time it returns True the wallet
                    # is empty and it is safe to terminate immediately — no
                    # grace sleep needed.
                    mcap_usd = trade.get("market_cap_usd", 0)
                    if mcap_usd:
                        _mcap_stop = False
                        for _tr in traders:
                            # iter77 fleet: every engine sees the same mcap
                            # floor; the FIRST breach stops the session after
                            # ALL engines' positions are emergency-sold.
                            # 2026-12-02: pass pool_sol so the fast rug guard
                            # (pool drain) runs on the same tick.
                            if await _tr.update_market_cap(
                                    float(mcap_usd),
                                    pool_sol=float(trade.get("pool_sol") or 0.0)):
                                _mcap_stop = True
                        if _mcap_stop:
                            logger.warning(
                                f"[LIVE] Market cap floor triggered for {real_mint[:8]}… — "
                                f"emergency sell settled, stopping session"
                            )
                            self.stop("mcap_floor")
                            break

                    # ── No-motion stop check ─────────────────────────────────
                    # Only fires when idle (no position, no pending signals) —
                    # never interrupts an active position.
                    if any(_tr.no_motion_stop_triggered for _tr in traders):
                        logger.warning(
                            f"[LIVE] No-motion stop triggered for {real_mint[:8]}… — "
                            f"session idle, shutting down"
                        )
                        self.stop("no_motion")
                        break
                return got_trade

            async def stream_live():
                got = await _process_stream(ws_client)
                if not got and not self.cancelled.is_set() and not isinstance(ws_client, PumpFunWSClient):
                    if self.market != "pumpfun":
                        fallback = (self.adapter.fallback_stream_client(token_info, timeframe)
                                    if self.adapter is not None else None)
                    else:
                        fallback = PumpFunWSClient(real_mint)
                    if fallback is not None:
                        try:
                            await _process_stream(fallback)
                        finally:
                            fallback.stop()

            async def _shutdown():
                await self.cancelled.wait()
                ws_client.stop()

            await asyncio.gather(stream_live(), _shutdown())
            if not self.cancelled.is_set():
                # The market stream itself died (source disconnect).  An
                # unattended position with no data feed must not be held —
                # stop the session; the finally block emergency-sells.
                logger.warning(f"[LIVE] Market stream ended for {real_mint[:8]}… — stopping session")
                self.stop("stream_ended")
        except asyncio.CancelledError:
            # Server shutdown — let the finally block run its cleanup
            if not self.cancelled.is_set():
                self.stop_reason = "server_shutdown"
        except Exception:
            # Unexpected runner crash — mark the reason, teardown still runs
            logger.exception(f"[LIVE] Session runner crashed  mint={real_mint[:8]}…")
            if not self.cancelled.is_set():
                self.stop_reason = "runner_error"
        finally:
            ws_client.stop()

            # Stop the holder-flow background pump
            _hf_stop.set()
            if _hf_pump_task is not None:
                _hf_pump_task.cancel()
                try:
                    await _hf_pump_task
                except (asyncio.CancelledError, Exception):
                    pass

            # Stop the no-motion watcher
            if _nm_watch_task is not None:
                _nm_watch_task.cancel()
                try:
                    await _nm_watch_task
                except (asyncio.CancelledError, Exception):
                    pass

            # Stop the holder-flow monitor for this session
            if holder_monitor is not None:
                try:
                    holder_monitor.unwatch_token(real_mint)
                    await holder_monitor.stop()
                except Exception:
                    pass

            # ── Emergency position cleanup before session teardown ──────────
            # If a position is still open when the session ends, execute an
            # emergency sell to avoid leaving positions unattended.
            # iter77 fleet: cleanup every trader (each may hold its own open
            # position; sell-amount isolation keeps them independent).
            for _tr in traders:
                try:
                    await _tr.cleanup(reason=self.stop_reason or "session_ended")
                except Exception:
                    logger.exception("[LIVE] trader cleanup failed")

            # Finalize the auto-recording so it's available for backtesting
            data_store.stop_recording(rec_id)
            _active_live_recording_ids.discard(rec_id)
            logger.info(f"[LIVE] Finalized recording {rec_id}")

            # Wake up any remaining viewers so their UIs reflect the end
            self.broadcast({"type": "session_ended", "reason": self.stop_reason or "session_ended"})
            # iter77 fleet: completed-session stats aggregate every engine.
            # iter95: wallet-truth fields aggregate alongside the model PnL.
            _fleet_stats = {
                "total_trades": 0, "total_pnl_sol": 0.0,
                "winning_trades": 0, "losing_trades": 0, "engines": [],
                "total_cash_pnl_sol": 0.0, "total_fees_sol": 0.0,
                "total_rent_sol": 0.0, "wallet_delta_sol": 0.0,
                "wallet_delta_ex_rent_sol": 0.0,
            }
            for ev, _tr in zip(self.engine_versions, traders):
                _s = _tr.stats.to_dict()
                _fleet_stats["total_trades"] += int(_s.get("total_trades", 0))
                _fleet_stats["total_pnl_sol"] += float(_s.get("total_pnl_sol", 0.0))
                _fleet_stats["winning_trades"] += int(_s.get("winning_trades", 0))
                _fleet_stats["losing_trades"] += int(_s.get("losing_trades", 0))
                _fleet_stats["total_cash_pnl_sol"] += float(_s.get("total_cash_pnl_sol", 0.0))
                _fleet_stats["total_fees_sol"] += float(_s.get("total_fees_sol", 0.0))
                _fleet_stats["total_rent_sol"] += float(_s.get("total_rent_sol", 0.0))
                _fleet_stats["wallet_delta_sol"] += float(_s.get("wallet_delta_sol", 0.0))
                _fleet_stats["wallet_delta_ex_rent_sol"] += float(
                    _s.get("wallet_delta_ex_rent_sol", 0.0))
                _fleet_stats["engines"].append({"engine_version": ev, "stats": _s})
            _completed_live_sessions.append({
                "mint": real_mint,
                "market": self.market,
                "quote_symbol": self.quote_symbol,
                "token_name": self.token_name,
                "token_symbol": self.token_symbol,
                "stats": _fleet_stats,
                "rec_id": rec_id,
                "ended_at": time.time(),
            })
            _key = _session_key(self.market, real_mint)
            if _active_live_traders.get(_key) is self:
                del _active_live_traders[_key]
            logger.info(
                f"[LIVE] Session ended  mint={real_mint[:8]}…  reason={self.stop_reason or 'session_ended'}"
            )


# ── New Pairs state ─────────────────────────────────────────────────────────
# New-pair sessions are SERVER-SIDED pure recorders for newly-born pump.fun
# tokens (pre-migration / bonding-curve phase).  They mirror _LiveSession's
# detachable-viewer architecture exactly — sessions survive tab closes, tabs
# attach as viewers over /ws/newpairs/{mint} — with three deliberate
# differences:
#   1. NO strategy engine is attached anywhere (no LiveTrader, no ForwardTester,
#      no engine_factory): the runner is stream → CandleAggregator → DB.
#   2. Recordings persist to a SEPARATE database (newpairs_data.db via
#      newpairs_store) so the newborn-token regime never contaminates the
#      migrated-token research corpus in price_data.db.
#   3. Termination policy is the NO-MOTION stop only (default 120 s without a
#      price change).  There is NO market-cap floor — newborn tokens routinely
#      sit below any floor while still printing valid price action.

# Silence-gated DexScreener fallback: PumpPortal per-mint trades can be
# IP-throttled for hours while the birth feed keeps flowing (measured
# 2026-08-30).  When no price change has been seen for this many seconds, the
# fallback poller (below) takes over at a 5 s cadence until trades return.
NP_FALLBACK_AFTER_S = 20.0   # PumpPortal silence gate
NP_FALLBACK_POLL_S = 5.0     # poll cadence once engaged

_active_newpair_sessions: dict[str, "_NewPairSession"] = {}   # keyed by mint
_newpair_session_lock = asyncio.Lock()
_completed_newpair_sessions: list[dict] = []


class _NewPairSession:
    """Server-side recording session for a newly-born pump.fun token.

    Same viewer fan-out / control-socket contract as _LiveSession, minus the
    trading: every candle is broadcast to viewers and persisted to
    newpairs_data.db; the session ends on manual stop, stream end, or the
    no-motion stop (2 minutes without a price change — the ONLY stop policy).
    """

    def __init__(self, *, real_mint: str, token_name: str, token_symbol: str,
                 timeframe: str, token_info: Optional[dict],
                 no_motion_stop_seconds: float = 120.0,
                 birth_meta: Optional[dict] = None):
        self.real_mint = real_mint
        self.token_name = token_name
        self.token_symbol = token_symbol
        self.timeframe = timeframe
        self.token_info = token_info
        self.no_motion_stop_seconds = no_motion_stop_seconds
        self.cancelled = asyncio.Event()
        self.warmed = asyncio.Event()      # set once the (empty) warmup phase passed
        self.subscribers: set[asyncio.Queue] = set()
        self.task: Optional[asyncio.Task] = None
        self.rec_id: Optional[int] = None
        self.warmup_candles: list[dict] = []
        self.stop_reason: str = ""
        # Price-action state surfaced to viewers
        self.last_price: float = 0.0
        self.first_price: float = 0.0
        self.last_candle: Optional[dict] = None
        self.trade_count: int = 0
        self.peak_price: float = 0.0
        self.candle_count: int = 0
        self._last_motion_ts: float = time.time()
        self._last_motion_price: float = 0.0
        self.birth_meta = birth_meta or {}

    # ── viewer fan-out (identical contract to _LiveSession) ────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def broadcast(self, obj) -> None:
        for q in list(self.subscribers):
            try:
                q.put_nowait(obj)
            except asyncio.QueueFull:
                pass

    def stop(self, reason: str = "manual_stop") -> None:
        if not self.cancelled.is_set():
            self.stop_reason = reason
            self.cancelled.set()

    # ── session runner ────────────────────────────────────────────────────

    async def run(self) -> None:
        real_mint = self.real_mint
        timeframe = self.timeframe
        logger.info(
            f"[NEWPAIR] Session start  mint={real_mint[:8]}…  tf={timeframe}  "
            f"no_motion_stop={self.no_motion_stop_seconds:.0f}s"
        )

        # Newborn tokens are on the pump.fun bonding curve by definition —
        # PumpPortal's token-trade stream is the only correct live source
        # (PumpSwap RPC requires a migrated pool; DexScreener rarely indexes
        # second-old tokens).
        ws_client = PumpFunWSClient(real_mint)
        aggregator = CandleAggregator(timeframe)

        # ── Birth-candle seed ───────────────────────────────────────────────
        # The creation event carries the token's first real price and volume
        # (the dev's create-buy).  Emit it as the first candle so every
        # recording starts at birth, even for stillborn tokens that never
        # print another trade.
        _b = self.birth_meta or {}
        _b_price = 0.0
        try:
            _v_sol = float(_b.get("pool_sol", 0.0) or 0.0)
            _b_mcap_sol = float(_b.get("market_cap_sol", 0.0) or 0.0)
            if _b_mcap_sol > 0:
                _b_price = _b_mcap_sol / 1_000_000_000.0
            elif _v_sol > 0:
                _b_price = _v_sol / 793.1   # pump.fun curve: 793.1 SOL fill ≈ $69k graduation
        except (TypeError, ValueError):
            _b_price = 0.0
        if _b_price > 0:
            _b_ts = float(_b.get("first_seen", 0) or time.time())
            candle, is_new = aggregator.process_trade(
                _b_price, float(_b.get("initial_sol", 0.0) or 0.0), _b_ts,
                synthetic=False, is_buy=True,
                pool_sol=_v_sol,
                market_cap_usd=float(_b.get("market_cap_usd", 0.0) or 0.0),
            )
            _cd = candle.to_dict()
            newpairs_store.insert_candle(
                self.rec_id, _cd["time"],
                _cd["open"], _cd["high"], _cd["low"], _cd["close"],
                _cd.get("volume", 0), _cd.get("buy_volume", 0.0),
                _cd.get("sell_volume", 0.0), _cd.get("pool_sol", 0.0),
                _cd.get("market_cap_usd", 0.0),
            )
            self.first_price = _cd["close"]
            self.last_price = _cd["close"]
            self.peak_price = _cd["close"]
            self.trade_count += 1
            self.candle_count += 1
            self.last_candle = _cd
            self._last_motion_ts = time.time()
            self._last_motion_price = _cd["close"]
            self.broadcast({
                "type": "candle",
                "candle": _cd,
                "is_new": True,
                "market_cap_sol": _b.get("market_cap_sol", 0.0),
                "market_cap_usd": _b.get("market_cap_usd", 0.0),
                "trade": None,
            })
            logger.info(f"[NEWPAIR] Birth candle seeded at {_b_price:.3e} SOL for {real_mint[:8]}…")

        # ── No-motion stop (the ONLY termination policy) ────────────────────
        # Fires when no price change has been observed for
        # no_motion_stop_seconds.  Time-driven (not tick-driven) so a token
        # whose trade stream goes completely silent still terminates — a
        # tick-loop-only check would starve exactly when it is needed.
        async def _no_motion_watch():
            while not self.cancelled.is_set():
                await asyncio.sleep(5.0)
                if self.cancelled.is_set():
                    return
                if (time.time() - self._last_motion_ts) > self.no_motion_stop_seconds:
                    logger.warning(
                        f"[NEWPAIR] No-motion stop for {real_mint[:8]}… — "
                        f"no price change for {self.no_motion_stop_seconds:.0f}s, ending session"
                    )
                    self.stop("no_motion")
                    return

        nm_task = asyncio.ensure_future(_no_motion_watch())

        # ── Silence-gated DexScreener fallback poller ───────────────────────
        # Newborns appear on DexScreener ~45–70 s after birth.  This poller
        # only speaks when PumpPortal's trade stream has been silent for
        # _NP_FALLBACK_AFTER_S seconds, so it adds zero overhead whenever
        # PumpPortal delivers trades normally — but when the per-mint trade
        # stream is throttled (measured: births flow while trades deliver
        # nothing), the recording still captures price action.
        async def _ds_fallback_loop():
            import aiohttp
            async with aiohttp.ClientSession() as http:
                while not self.cancelled.is_set():
                    await asyncio.sleep(NP_FALLBACK_POLL_S)
                    if self.cancelled.is_set():
                        return
                    # Gate: only when PumpPortal has been silent.
                    if (time.time() - self._last_motion_ts) < NP_FALLBACK_AFTER_S:
                        continue
                    try:
                        pair = await get_ds_pair_by_mint(http, real_mint)
                        if not pair:
                            continue  # not indexed yet — common for newborns
                        price = float(pair.get("priceNative") or 0)
                        mcap_usd = float(pair.get("marketCap") or pair.get("fdv") or 0)
                        if price <= 0:
                            continue
                        candle, is_new = aggregator.process_trade(
                            price, 0.0, time.time(),
                            synthetic=True, is_buy=None,
                            market_cap_usd=mcap_usd,
                        )
                        _cd = candle.to_dict()
                        newpairs_store.insert_candle(
                            self.rec_id, _cd["time"],
                            _cd["open"], _cd["high"], _cd["low"], _cd["close"],
                            _cd.get("volume", 0), _cd.get("buy_volume", 0.0),
                            _cd.get("sell_volume", 0.0), _cd.get("pool_sol", 0.0),
                            _cd.get("market_cap_usd", 0.0),
                        )
                        if is_new:
                            self.candle_count += 1
                        if self.first_price <= 0:
                            self.first_price = price
                        self.last_price = price
                        self.peak_price = max(self.peak_price, price)
                        self.last_candle = _cd
                        # A REAL price change (even from a poll) is motion —
                        # it refreshes the no-motion clock, because it is the
                        # token's price actually moving.
                        if price != self._last_motion_price:
                            self._last_motion_price = price
                            self._last_motion_ts = time.time()
                        self.broadcast({
                            "type": "candle",
                            "candle": _cd,
                            "is_new": is_new,
                            "market_cap_sol": 0,
                            "market_cap_usd": mcap_usd,
                            "trade": None,
                        })
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        pass  # transient network blip — retry next cycle

        ds_task = asyncio.ensure_future(_ds_fallback_loop())

        # No historical warmup for newborns: second-old tokens have no
        # candlestick history (and none is needed — no engine to warm).
        self.warmed.set()

        try:
            async def _process_stream(client) -> bool:
                got_trade = False
                async for trade in client.stream():
                    if self.cancelled.is_set():
                        break
                    got_trade = True
                    is_synthetic = bool(trade.get("synthetic"))
                    is_buy_np: Optional[bool] = None
                    if not is_synthetic:
                        tx_np = trade.get("tx_type", "")
                        if tx_np == "buy":
                            is_buy_np = True
                        elif tx_np == "sell":
                            is_buy_np = False
                        self.trade_count += 1
                    candle, is_new = aggregator.process_trade(
                        trade["price"], trade["sol_amount"], trade["timestamp"],
                        synthetic=is_synthetic,
                        is_buy=is_buy_np,
                        pool_sol=trade.get("pool_sol", 0.0),
                        market_cap_usd=trade.get("market_cap_usd", 0.0),
                    )
                    candle_dict = candle.to_dict()
                    current_price = candle_dict["close"]

                    # Persist every tick to the auto-recording (same contract
                    # as the live recorder so backtests replay exactly this).
                    ct = candle_dict["time"]
                    newpairs_store.insert_candle(
                        self.rec_id, ct,
                        candle_dict["open"], candle_dict["high"],
                        candle_dict["low"], candle_dict["close"],
                        candle_dict.get("volume", 0),
                        candle_dict.get("buy_volume", 0.0),
                        candle_dict.get("sell_volume", 0.0),
                        candle_dict.get("pool_sol", 0.0),
                        candle_dict.get("market_cap_usd", 0.0),
                    )

                    # Motion tracking (price CHANGE, not mere tick arrival).
                    if self._last_motion_price != current_price:
                        self._last_motion_price = current_price
                        self._last_motion_ts = time.time()

                    # Price-action state for the viewer cards.
                    if self.first_price <= 0:
                        self.first_price = current_price
                    self.last_price = current_price
                    self.peak_price = max(self.peak_price, current_price)
                    self.last_candle = candle_dict
                    if is_new:
                        self.candle_count += 1

                    self.broadcast({
                        "type": "candle",
                        "candle": candle_dict,
                        "is_new": is_new,
                        "market_cap_sol": trade.get("market_cap_sol", 0),
                        "market_cap_usd": trade.get("market_cap_usd", 0),
                        "trade": None if is_synthetic else {
                            "price": trade["price"],
                            "sol_amount": trade["sol_amount"],
                            "tx_type": trade["tx_type"],
                            "trader": trade["trader"],
                            "tx_hash": trade["tx_hash"],
                        },
                    })
                return got_trade

            async def _shutdown():
                await self.cancelled.wait()
                ws_client.stop()

            await asyncio.gather(_process_stream(ws_client), _shutdown())
            if not self.cancelled.is_set():
                # Stream died on its own (source disconnect).
                logger.warning(f"[NEWPAIR] Stream ended for {real_mint[:8]}… — ending session")
                self.stop("stream_ended")
        except asyncio.CancelledError:
            if not self.cancelled.is_set():
                self.stop_reason = "server_shutdown"
        except Exception:
            logger.exception(f"[NEWPAIR] Session runner crashed  mint={real_mint[:8]}…")
            if not self.cancelled.is_set():
                self.stop_reason = "runner_error"
        finally:
            ws_client.stop()
            for t in (nm_task, ds_task):
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

            # Finalize the recording (no position cleanup — nothing was ever
            # traded; recording finalisation is the whole teardown).
            newpairs_store.stop_recording(self.rec_id)

            self.broadcast({"type": "session_ended", "reason": self.stop_reason or "session_ended"})
            _completed_newpair_sessions.append({
                "mint": real_mint,
                "token_name": self.token_name,
                "token_symbol": self.token_symbol,
                "rec_id": self.rec_id,
                "candles": self.candle_count,
                "trades": self.trade_count,
                "ended_at": time.time(),
                "stop_reason": self.stop_reason or "session_ended",
            })
            if _active_newpair_sessions.get(real_mint) is self:
                del _active_newpair_sessions[real_mint]
            logger.info(
                f"[NEWPAIR] Session ended  mint={real_mint[:8]}…  reason={self.stop_reason or 'session_ended'}"
            )


async def _get_or_create_newpair_session(
    *,
    real_mint: str,
    timeframe: str = "1s",
    token_name: str = "",
    token_symbol: str = "",
    token_info: Optional[dict] = None,
    birth_meta: Optional[dict] = None,
) -> tuple[Optional["_NewPairSession"], bool]:
    """Get an existing new-pair recording session or create a new one.

    Returns (session, created_flag).  Unlike live sessions, NO private key and
    NO buy size are required — nothing is traded.  Backpressure (max concurrent
    sessions + per-mint cooldown) is enforced by the caller (feed wrapper or
    the manual-start endpoint).
    """
    async with _newpair_session_lock:
        session = _active_newpair_sessions.get(real_mint)
        if session is not None and not session.cancelled.is_set():
            return session, False

        no_motion = _newpairs_feed.config.no_motion_stop_seconds
        session = _NewPairSession(
            real_mint=real_mint,
            token_name=token_name,
            token_symbol=token_symbol,
            timeframe=timeframe,
            token_info=token_info,
            no_motion_stop_seconds=no_motion if no_motion > 0 else 120.0,
            birth_meta=birth_meta,
        )
        meta = birth_meta or {}
        session.rec_id = newpairs_store.create_recording(
            real_mint, timeframe, token_name, token_symbol,
            creator=meta.get("creator", ""),
            twitter=meta.get("twitter", ""),
            telegram=meta.get("telegram", ""),
            website=meta.get("website", ""),
            initial_sol=float(meta.get("initial_sol", 0.0) or 0.0),
            market_cap_sol0=float(meta.get("market_cap_sol", 0.0) or 0.0),
            global_fees_sol=float(meta.get("global_fees_sol", 0.0) or 0.0),
        )
        logger.info(f"[NEWPAIR] Auto-recording candles → recording {session.rec_id}")
        _active_newpair_sessions[real_mint] = session
        session.task = asyncio.create_task(session.run())
        return session, True


@app.get("/api/live/status")
async def live_status():
    traders = []
    seen_mints = set()

    total_pnl = 0.0
    unrealized_pnl = 0.0
    winning_trades = 0
    losing_trades = 0
    total_trades = 0
    # iter95 display truth: wallet-basis aggregates alongside the model PnL.
    total_cash_pnl = 0.0
    total_fees = 0.0
    total_rent = 0.0

    # 1. Completed sessions in this server run — in-memory only, so the
    # session performance (pnl / winrate) resets whenever the program
    # restarts, but survives a mere page refresh.
    for cs in _completed_live_sessions:
        m = cs.get("mint")
        if m:
            seen_mints.add(m)
        st = cs.get("stats", {})
        total_pnl += st.get("total_pnl_sol", 0.0)
        winning_trades += st.get("winning_trades", 0)
        losing_trades += st.get("losing_trades", 0)
        total_trades += st.get("total_trades", 0)
        total_cash_pnl += st.get("total_cash_pnl_sol", 0.0)
        total_fees += st.get("total_fees_sol", 0.0)
        total_rent += st.get("total_rent_sol", 0.0)

    # 2. Active sessions
    for _skey, session in _active_live_traders.items():
        trader: LiveTrader = session.trader
        st = trader.stats.to_dict()
        mint = session.real_mint
        if _skey:
            seen_mints.add(_skey)
        total_pnl += st.get("total_pnl_sol", 0.0)
        winning_trades += st.get("winning_trades", 0)
        losing_trades += st.get("losing_trades", 0)
        total_trades += st.get("total_trades", 0)
        total_cash_pnl += st.get("total_cash_pnl_sol", 0.0)
        total_fees += st.get("total_fees_sol", 0.0)
        total_rent += st.get("total_rent_sol", 0.0)

        if trader.current_trade and trader._last_price > 0 and trader.current_trade.entry_price > 0:
            upnl = (trader._last_price - trader.current_trade.entry_price) / trader.current_trade.entry_price * trader.current_trade.size_sol
            unrealized_pnl += upnl

        traders.append({
            "mint": mint,
            "token_name": session.token_name,
            "token_symbol": session.token_symbol,
            "timeframe": session.timeframe,
            "engine_version": session.engine_version,
            "status": "running" if not session.cancelled.is_set() else "stopping",
            "recording_id": session.rec_id,
            "viewers": len(session.subscribers),
            "stats": st,
            "current_trade": trader.current_trade.to_dict() if trader.current_trade else None,
            "trade_count": len(trader.trade_history),
            "market": getattr(session, "market", "pumpfun"),
            "quote_symbol": getattr(session, "quote_symbol", "SOL"),
            "pool_address": str((session.token_info or {}).get("pair_address") or ""),
        })

    win_rate = (winning_trades / total_trades * 100.0) if total_trades > 0 else 0.0

    return JSONResponse({
        "traders": traders,
        "count": len(traders),
        "session_summary": {
            "total_pnl_sol": round(total_pnl, 6),
            "unrealized_pnl_sol": round(unrealized_pnl, 6),
            "winning_trades": winning_trades,
            "losing_trades": losing_trades,
            "total_trades": total_trades,
            "win_rate": round(win_rate, 2),
            "tokens_traded": len(seen_mints),
            # iter95 display truth: wallet-basis aggregates.  total_pnl_sol
            # is the backtest-basis model PnL; wallet_delta_sol is the
            # all-in wallet change (cash − fees − net rent); the ex-rent
            # form (display surface, user directive 2026-10-03) drops the
            # stranded ATA rent the user reclaims manually.
            "total_cash_pnl_sol": round(total_cash_pnl, 6),
            "total_fees_sol": round(total_fees, 6),
            "total_rent_sol": round(total_rent, 6),
            "wallet_delta_sol": round(total_cash_pnl - total_fees - total_rent, 6),
            "wallet_delta_ex_rent_sol": round(total_cash_pnl - total_fees, 6),
        },
        "trades": _server_trade_events,
    })


def _load_ledger_sessions(limit: int = 20) -> list[dict]:
    """Recent completed live-trading sessions with their closed trades.

    Read from each session's physical trades.jsonl ledger (survives restarts
    and sessions that ended before the page was opened).  Feeds /api/portfolio
    only — the Live Execution tab deliberately does NOT consume this (2026-09-27:
    its trade history is the in-memory current-run list and must clear on
    server restart).  The ledgers themselves stay on disk as the audit trail
    (parity guard, fill forensics).
    """
    from live_session_logger import LOG_ROOT
    sessions = []
    if LOG_ROOT.is_dir():
        dirs = sorted(
            (p for p in LOG_ROOT.iterdir()
             if p.is_dir() and (p / "trades.jsonl").exists()),
            key=lambda p: p.name, reverse=True,
        )[:limit]
        for d in dirs:
            meta = {"token_mint": "", "wallet": ""}
            trades = []
            try:
                with open(d / "trades.jsonl", "r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        event = rec.get("event")
                        if event == "session_open":
                            meta["token_mint"] = rec.get("token_mint", meta["token_mint"])
                            meta["wallet"] = rec.get("wallet", meta["wallet"])
                        elif event == "trade_closed":
                            t = rec.get("trade") or {}
                            if isinstance(t, dict) and t.get("status") == "closed":
                                trades.append({
                                    "event_ts": rec.get("ts"),
                                    **t,
                                })
            except Exception:
                pass
            sessions.append({
                "session_id": d.name,
                "token_mint": meta["token_mint"] or d.name.split("_", 2)[-1],
                "wallet": meta["wallet"],
                "trades": trades,
            })
    return sessions


@app.get("/api/live/history")
async def live_history(limit: int = Query(20, ge=1, le=100)):
    """Recent completed live-trading sessions with their closed trades."""
    sessions = _load_ledger_sessions(limit)
    return JSONResponse({"sessions": sessions, "count": len(sessions)})


async def _fetch_wallet_sol_balance(pubkey: str) -> Optional[float]:
    """Standalone wallet SOL balance via the primary public RPC — used when
    no live session is running (active sessions expose their own cached
    balance, so no extra RPC is spent while trading)."""
    import aiohttp
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "getBalance",
        "params": [pubkey, {"commitment": "confirmed"}],
    }
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=3.0)
        ) as http:
            async with http.post(SOLANA_RPC_PRIMARY, json=payload) as resp:
                data = await resp.json(content_type=None)
                lamports = (data.get("result") or {}).get("value") or 0
                return float(lamports) / 1e9
    except Exception as e:
        logger.warning(f"[PORTFOLIO] Wallet balance fetch failed: {e}")
        return None


@app.get("/api/portfolio")
async def portfolio_status():
    """Aggregated portfolio state for the Portfolio tab.

    One call returns everything the page renders:
      wallet        — pubkey + on-chain SOL balance (cached when sessions run)
      positions     — open positions across active live sessions
      trades        — durable closed-trade history (session ledgers + this
                      run's confirmed events, deduped by sell tx signature)
      summary       — realized / unrealized / total PnL, win rate, counts
      equity_curve  — cumulative realized PnL over time for the PnL chart
    """
    # ── Wallet ────────────────────────────────────────────────────────────
    pubkey = ""
    sol_balance: Optional[float] = None
    active = [s for s in _active_live_traders.values() if not s.cancelled.is_set()]
    if active:
        pubkey = active[0].wallet()
        try:
            sol_balance = active[0].trader._get_cached_sol_balance()
        except Exception:
            sol_balance = None
    else:
        pk = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
        if pk:
            try:
                pubkey = str(keypair_from_private_key(pk).pubkey())
                sol_balance = await _fetch_wallet_sol_balance(pubkey)
            except Exception:
                pubkey = ""

    # ── Open positions across active sessions ─────────────────────────────
    positions = []
    unrealized_pnl = 0.0
    seen_mints = set()
    for _skey, session in _active_live_traders.items():
        mint = session.real_mint
        seen_mints.add(_skey)
        trader = session.trader
        ct = trader.current_trade
        if ct is None:
            continue
        last = float(getattr(trader, "_last_price", 0.0) or 0.0)
        upnl = upnl_pct = 0.0
        if last > 0 and ct.entry_price > 0:
            upnl_pct = (last - ct.entry_price) / ct.entry_price * 100.0
            upnl = upnl_pct / 100.0 * ct.size_sol
        unrealized_pnl += upnl
        positions.append({
            "mint": mint,
            "market": getattr(session, "market", "pumpfun"),
            "quote_symbol": getattr(session, "quote_symbol", "SOL"),
            "token_name": session.token_name,
            "token_symbol": session.token_symbol,
            "size_sol": ct.size_sol,
            "size_tokens": ct.size_tokens,
            "entry_price": ct.entry_price,
            "last_price": last,
            "unrealized_pnl_sol": upnl,
            "unrealized_pnl_pct": upnl_pct,
            "entry_time": ct.entry_time,
            "entry_reason": ct.entry_reason,
        })

    # ── Closed-trade history: ledger (durable) + this run's events ────────
    closed: list[dict] = []
    seen_sigs: set[str] = set()

    def _add_closed(item: dict) -> None:
        sig = item.get("tx_hash") or ""
        if sig and sig in seen_sigs:
            return
        if sig:
            seen_sigs.add(sig)
        closed.append(item)

    for ev in _server_trade_events:
        if ev.get("action") != "SELL":
            continue
        _add_closed({
            "mint": ev.get("mint", ""),
            "token_symbol": ev.get("token_symbol", ""),
            "ts": ev.get("timestamp"),
            "pnl_sol": ev.get("pnl_sol", 0.0),
            "pnl_pct": ev.get("pnl_pct", 0.0),
            "cash_pnl_sol": ev.get("cash_pnl_sol", ev.get("pnl_sol", 0.0)),
            "tx_hash": ev.get("tx_hash", ""),
        })

    for sess in _load_ledger_sessions(limit=100):
        mint = sess.get("token_mint", "")
        seen_mints.add(mint)
        for t in sess.get("trades", []):
            _add_closed({
                "mint": t.get("token_mint") or mint,
                "token_symbol": "",
                "ts": t.get("exit_time") or t.get("event_ts"),
                "entry_price": t.get("entry_price"),
                "exit_price": t.get("exit_price"),
                "pnl_sol": t.get("pnl_sol", 0.0),
                "pnl_pct": t.get("pnl_pct", 0.0),
                # iter95: wallet-basis cash PnL (ledgers pre-iter91b lack
                # the field — fall back to the booked figure).
                "cash_pnl_sol": t.get("cash_pnl_sol", t.get("pnl_sol", 0.0)),
                "exit_reason": t.get("exit_reason", ""),
                "tx_hash": t.get("tx_hash_sell") or "",
            })

    closed.sort(key=lambda t: t.get("ts") or 0, reverse=True)

    realized_pnl = sum(t.get("pnl_sol", 0.0) for t in closed)
    realized_cash_pnl = sum(t.get("cash_pnl_sol", t.get("pnl_sol", 0.0)) for t in closed)
    winning = sum(1 for t in closed if (t.get("pnl_sol") or 0.0) > 0)
    losing = len(closed) - winning
    win_rate = (winning / len(closed) * 100.0) if closed else 0.0

    # Cumulative realized PnL (chronological) for the PnL curve
    equity_curve = []
    cum = 0.0
    for t in sorted(closed, key=lambda t: t.get("ts") or 0):
        cum += t.get("pnl_sol", 0.0)
        ts = t.get("ts")
        if ts:
            equity_curve.append({"time": int(ts), "value": round(cum, 6)})

    return JSONResponse({
        "wallet": {
            "pubkey": pubkey,
            "connected": bool(pubkey),
            "sol_balance": sol_balance,
        },
        "positions": positions,
        "trades": closed,
        "summary": {
            "realized_pnl_sol": round(realized_pnl, 6),
            "unrealized_pnl_sol": round(unrealized_pnl, 6),
            "total_pnl_sol": round(realized_pnl + unrealized_pnl, 6),
            # iter95 display truth: wallet-basis realized cash PnL.
            "realized_cash_pnl_sol": round(realized_cash_pnl, 6),
            "winning_trades": winning,
            "losing_trades": losing,
            "total_trades": len(closed),
            "win_rate": round(win_rate, 2),
            "tokens_traded": len(seen_mints),
        },
        "equity_curve": equity_curve,
    })


@app.post("/api/live/stop")
async def live_stop(body: dict = Body(...)):
    mint = body.get("mint", "").strip()
    market = str(body.get("market") or "pumpfun").strip() or "pumpfun"
    session = _active_live_traders.get(_session_key(market, mint))
    if session is None and market == "pumpfun":
        # Legacy callers may send a key that already includes a market prefix.
        session = _active_live_traders.get(mint)
    if not mint or session is None:
        return JSONResponse({"error": "No active trader for this mint"}, status_code=404)
    # Signals the session runner to stop.  The runner performs the emergency
    # position cleanup + recording finalization asynchronously and removes
    # itself from _active_live_traders when done.
    session.stop("manual_stop")
    return JSONResponse({"status": "stopping", "mint": mint})


@app.post("/api/live/stop_all")
async def live_stop_all():
    n = 0
    for session in list(_active_live_traders.values()):
        session.stop("manual_stop")
        n += 1
    return JSONResponse({"status": "all_stopped", "count": n})


# ── Post-feed tape-integrity tripwire (2026-11-27) ─────────────────────────
# A pre-feed holder screen cannot see a bundle that starts dumping after the
# session opens.  The iter103 tape rules are the backstop: every 60 s for the
# first SESSION minutes, score the recording's own candles and stop the
# session on a physical-manipulation fingerprint (pool destroyed, activity
# padding, fixed-size bot, mechanical ladder).  The recording is left on disk
# — quarantine stays a manual, reversible analysis step.
_TRIPWIRE_TASKS: set[asyncio.Task] = set()
# 2026-11-28 (ZK6900): the 15-min window expired five minutes BEFORE that
# token's dev pulled the pool (clean holder table at feed time — no pre-feed
# screen can predict a late dev pull).  The tripwire now runs for the FULL
# session lifetime: it stops the recording/entry soon after any collapse.
TRIPWIRE_INTERVAL_S = 60.0


async def _tape_tripwire(session, recording_id: int) -> None:
    try:
        import tape_integrity
    except Exception as e:                      # pragma: no cover - import guard
        logger.debug(f"[Tripwire] tape_integrity unavailable: {e}")
        return

    def _score():
        candles = data_store.get_recording_candles(recording_id)
        if len(candles) < 20:
            return None, [], []
        feats = tape_integrity.features_from_dicts(candles)
        reasons = tape_integrity.classify(feats)
        kill = [r for r in reasons if r in tape_integrity.LIVE_KILL_REASONS]
        # classify() early-returns on short tapes (<100 candles) and never
        # reaches the rug rule — score the rug directly so a pool pull on a
        # young tape still kills the session.
        if "rug_pull" not in kill and tape_integrity.is_rug(feats):
            kill.append("rug_pull")
        return feats, reasons, kill

    def _record(feats, reasons, kill, final_pass: bool) -> None:
        try:
            import feed_store
            feed_store.record_event(
                session.real_mint, "tripwire", "stopped",
                reason=",".join(kill), symbol=session.token_symbol or "",
                vector={"reasons": reasons, "features": feats,
                        "recording_id": recording_id,
                        "final_pass": final_pass})
            if "rug_pull" in kill:
                # Self-computed blacklist: never re-feed this mint, and never
                # feed another launch by the same creator.
                feed_store.blacklist_add("mint", session.real_mint,
                                         mint=session.real_mint,
                                         reason="rug_pull:" + ",".join(kill))
                creator = getattr(session, "creator", "") or ""
                if creator:
                    feed_store.blacklist_add("creator", creator,
                                             mint=session.real_mint,
                                             reason="rug_pull:" + ",".join(kill))
        except Exception:
            pass

    # 2026-12-06: the drop that kills a session is usually IN ITS FINAL 60 s
    # (all 14 fed rug tapes had the collapse at the tape end).  When another
    # guard wins the race (mcap floor / pool drain), the old loop exited on
    # cancellation before ever scoring the finished tape — 3 of 14 rugs were
    # blacklisted, so the feed could serve them again.  The loop now runs ONE
    # final verdict pass after cancellation and blacklists the tape without
    # needing to stop anything.
    while True:
        await asyncio.sleep(TRIPWIRE_INTERVAL_S)
        cancelled = session.cancelled.is_set()
        try:
            feats, reasons, kill = _score()
        except Exception as e:
            logger.debug(f"[Tripwire] {session.real_mint[:8]}… score error: {e}")
            if cancelled:
                return
            continue
        if feats is None:
            if cancelled:
                return
            continue
        if not kill:
            if cancelled:
                return
            continue
        logger.warning(
            f"[Tripwire] {session.token_symbol or session.real_mint[:8]}… "
            f"{'post-session ' if cancelled else ''}tape integrity {kill} "
            f"(n={feats.get('n')} dd60={feats.get('dd60')} "
            f"ladder={feats.get('ladder_eq')})")
        _record(feats, reasons, kill, final_pass=cancelled)
        if not cancelled:
            session.stop("tape_integrity:" + ",".join(kill))
        return


async def _get_or_create_live_session(
    *,
    real_mint: str,
    private_key: str = "",
    buy_size: Optional[float] = None,
    slippage_bps: int = 1000,
    buy_slippage_bps: Optional[int] = None,
    priority_fee_microlamports: Optional[int] = None,
    skip_sim: bool = True,
    engine_params: Optional[dict] = None,
    engine_version: int = 2,
    engine_versions: Optional[list[int]] = None,
    timeframe: str = "1s",
    token_name: str = "",
    token_symbol: str = "",
    token_info: Optional[dict] = None,
    reserved_spawn: bool = False,
    creator: str = "",
    market: str = "pumpfun",
    network: str = "",
    pool_address: str = "",
    quote_symbol: str = "",
) -> tuple[Optional["_LiveSession"], bool]:
    """Get an existing server-side live session or create a new one.

    Returns (session, created_flag). If no session exists and no valid private
    key is provided or stored in backend memory, returns (None, False).
    ``buy_size`` has NO default: creating a session without an explicit,
    user-supplied size (> 0, sourced from the dashboard input field) is
    refused — a hard-coded size must never be traded.

    Concurrency contract (2026-11-23): mint resolution and tick-0 calibration
    are SLOW (calibration can fetch on-chain history for tens of seconds), so
    neither may run under ``_live_session_lock`` — that serialized every
    session start and blocked the /ws/live handshake and the autofeed poll
    loop.  Resolution runs pre-lock, calibration runs pre-lock, and concurrent
    callers for the SAME mint share ONE creation task (autofeed server spawn
    races the browser's own connect on every fed token).
    """
    market_id = str(market or "pumpfun").strip() or "pumpfun"
    adapter = None
    if market_id != "pumpfun":
        try:
            adapter = get_market(market_id)
        except KeyError:
            logger.warning(f"[LIVE] Unknown market {market_id!r} for {real_mint[:8]}…")
            return None, False
    skey = _session_key(market_id, real_mint)
    session = _active_live_traders.get(skey)
    if session is not None and not session.cancelled.is_set():
        return session, False

    # ── Attach-only guard — never spawn a new session at defaults ─────
    # Re-attaching viewers (page reload, tab sleep, /api/live/status
    # re-probe) never pass a private key.  Without this guard, the
    # stored-key fallback below silently CREATED a new session at
    # endpoint defaults whenever the intended session had ended between
    # the status probe and this connect — the "live trades always enter
    # a hard-coded size" bug.  Creating a session therefore requires an
    # explicit key from the caller; a bare attach can only ever attach.
    if not private_key:
        return None, False

    # Buy size must come from the dashboard input field (pushed through
    # the WS query param or the /api/live/buy_size store for autofeed).
    # No fallback default exists or ever may exist here.
    if buy_size is None or buy_size <= 0:
        logger.warning(
            f"[LIVE] Refusing to create session for {real_mint[:8]}… — "
            f"no valid buy_size supplied from the dashboard input field"
        )
        return None, False

    # Fallback to server-side stored private key if none passed in call
    key_str = private_key or getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
    if not key_str:
        return None, False

    try:
        if adapter is not None:
            keypair = adapter.create_signer(key_str)
        else:
            keypair = keypair_from_private_key(key_str)
    except Exception as e:
        logger.warning(f"[LIVE] Invalid private key for session creation: {e}")
        return None, False

    # Keep server-side memory synced with working key
    app.state.lt_private_key = key_str
    app.state.lt_wallet_connected = True

    # ── Resolve BEFORE the lock (bounded by _resolve_sem, up to 20 s) ────
    # Keyed on the resolved mint so an autofeed pair address and the browser's
    # mint address dedupe to the same in-flight creation.
    if token_info is None or not token_name:
        try:
            async with _resolve_sem:
                if adapter is not None:
                    # GeckoTerminal token-pools + DexScreener + RPC metadata;
                    # may queue behind the shared-host Gecko rate gate.
                    fetched_info = await asyncio.wait_for(
                        adapter.resolve(real_mint, pool=pool_address), timeout=60.0)
                    if fetched_info:
                        token_info = token_info or fetched_info
                        real_mint = str(fetched_info.get("mint") or real_mint)
                else:
                    real_mint, fetched_info = await asyncio.wait_for(
                        resolve_input(real_mint), timeout=20.0
                    )
                    token_info = token_info or fetched_info
        except Exception as e:
            if adapter is not None:
                logger.warning(
                    f"[LIVE] {market_id} resolve failed for {real_mint[:8]}… "
                    f"({type(e).__name__}: {e})")

    token_name = token_name or (token_info or {}).get("name", "")
    token_symbol = token_symbol or (token_info or {}).get("symbol", "")
    if adapter is not None:
        # Canonical pool/quote metadata is adapter-supplied; stamp market so
        # stream / recording / session payloads agree.
        token_info = dict(token_info or {})
        token_info.setdefault("mint", real_mint)
        token_info.setdefault("market", market_id)
        token_info.setdefault("chain", adapter.spec.chain)
        pool_address = pool_address or str(token_info.get("pair_address") or "")
        quote_symbol = (quote_symbol or str(token_info.get("quote_symbol") or "")
                        or adapter.spec.quote_symbol)

    skey = _session_key(market_id, real_mint)
    session = _active_live_traders.get(skey)
    if session is not None and not session.cancelled.is_set():
        return session, False

    # ── Autofeed: never record a price-poll-only tape ─────────────────────
    # A DexScreener fallback emits 1 s price snapshots with ZERO trade volume
    # (constant price, volume=0 candles).  The engine cannot trade that tape
    # and the recording lands in the corpus as a "dead coin" (measured
    # 2026-12-06: 5 of 85 recent recordings were zero-volume DexScreener
    # tapes whose sessions idled for hours).  Every autofeed candidate has a
    # PumpSwap pool, so a DexScreener resolution is a transient pair-lookup
    # failure: retry once, then refuse the spawn instead of recording a dead
    # tape.  Interactive starts are never refused here.
    if reserved_spawn and adapter is None and \
            (token_info or {}).get("_live_source") == "dexscreener":
        try:
            async with _resolve_sem:
                _, retry_info = await asyncio.wait_for(
                    resolve_input(real_mint), timeout=20.0)
                token_info = retry_info or token_info
        except Exception:
            pass
        if (token_info or {}).get("_live_source") == "dexscreener":
            logger.warning(
                f"[LIVE] Refusing autofeed session for {real_mint[:8]}… — "
                f"DexScreener price-poll only (no trade stream); a "
                f"zero-volume tape is not tradeable")
            return None, False

    # ── One creator per mint ─────────────────────────────────────────────
    # The creation task is NOT cancelled when the requesting socket goes away
    # (shield): a browser that closes mid-calibration must not abort the
    # autofeed's server-side spawn, and vice versa.
    inflight = _session_create_inflight.get(skey)
    if inflight is not None:
        return await asyncio.shield(inflight)

    # ── Concurrency cap (dashboard "Max Concurrent Feeds") ───────────────
    # The autofeed already stops FEEDING at the cap, but the dashboard's own
    # per-candidate /ws/live connect carries the key and would create a
    # session regardless — that is how a 19-candidate tick produced 19 live
    # sessions at once.  Refuse creation past the cap (attaching to a running
    # session is always allowed; it returned above).
    #
    # 2026-11-27 off-by-one fix: the autofeed increments
    # `_autofeed_pending_spawns` BEFORE creating this task, so this spawn was
    # already part of `_autofeed_active_count()`.  At the cap every spawn was
    # refused by its OWN reservation (live evidence: 26 fed vs 7 recordings),
    # and the candidate was burned (kept in `_seen`, never retried).
    # `reserved_spawn=True` subtracts this task's own reservation.
    cap = int(getattr(_autofeed.config, "max_concurrent_feed", 0) or 0)
    if not _spawn_slot_available(
            cap, len(_active_live_traders), _autofeed_pending_spawns,
            already_reserved=reserved_spawn):
        logger.warning(
            f"[LIVE] Refusing new session for {real_mint[:8]}… — at capacity "
            f"({len(_active_live_traders)} active + "
            f"{_autofeed_pending_spawns} starting / {cap}). "
            f"Raise 'Max Concurrent Feeds' or stop a session."
        )
        return None, False

    inflight = asyncio.ensure_future(_create_live_session(
        keypair=keypair,
        real_mint=real_mint,
        buy_size=buy_size,
        slippage_bps=slippage_bps,
        buy_slippage_bps=buy_slippage_bps,
        priority_fee_microlamports=priority_fee_microlamports,
        skip_sim=skip_sim,
        engine_params=engine_params,
        engine_version=engine_version,
        engine_versions=engine_versions,
        timeframe=timeframe,
        token_name=token_name,
        token_symbol=token_symbol,
        token_info=token_info,
        creator=creator,
        market=market_id,
        network=network or (adapter.spec.chain if adapter is not None else "solana"),
        pool_address=pool_address,
        quote_symbol=quote_symbol,
    ))
    _session_create_inflight[skey] = inflight

    def _finish(t: asyncio.Task, _key: str = skey, _mint: str = real_mint) -> None:
        _session_create_inflight.pop(_key, None)
        if not t.cancelled():
            exc = t.exception()  # consume; logged at the raise site
            if exc is not None:
                logger.error(
                    f"[LIVE] Session creation failed for {_mint[:8]}…: {exc}",
                    exc_info=exc,
                )
    inflight.add_done_callback(_finish)

    try:
        return await asyncio.shield(inflight)
    except asyncio.CancelledError:
        # This caller disappeared; creation continues for the other waiters.
        raise
    except Exception:
        logger.exception(f"[LIVE] Session creation error for {real_mint[:8]}…")
        return None, False


async def _create_live_session(
    *,
    keypair,
    real_mint: str,
    buy_size: float,
    slippage_bps: int,
    buy_slippage_bps: Optional[int] = None,
    priority_fee_microlamports: Optional[int] = None,
    skip_sim: bool,
    engine_params: Optional[dict],
    engine_version: int,
    engine_versions,
    timeframe: str,
    token_name: str,
    token_symbol: str,
    token_info: Optional[dict],
    creator: str = "",
    market: str = "pumpfun",
    network: str = "",
    pool_address: str = "",
    quote_symbol: str = "",
) -> tuple[Optional["_LiveSession"], bool]:
    """Slow half of session creation: fleet setup → calibration → register.

    Only the final registration touches ``_live_session_lock``; the tick-0
    calibration (the 20–60 s on-chain fetch) runs outside it so sessions on
    different mints start in parallel.
    """
    market_id = str(market or "pumpfun").strip() or "pumpfun"
    adapter = get_market(market_id) if market_id != "pumpfun" else None
    skey = _session_key(market_id, real_mint)
    # Last-moment race re-check (a sibling creation may have registered).
    session = _active_live_traders.get(skey)
    if session is not None and not session.cancelled.is_set():
        return session, False

    # ── iter77 multi-engine fleet construction ─────────────────────────
    # `engine_versions` (comma-separated or list from the dashboard) runs
    # N engines together on this token: one LiveTrader per engine, all
    # sharing the wallet/stream/recording, each sized buy_size/N so the
    # TOTAL notional matches the dashboard field.  Duplicates collapse;
    # an empty/invalid list falls back to the single `engine_version`.
    fleet_versions = []
    if engine_versions:
        if isinstance(engine_versions, str):
            fleet_versions = [
                int(v) for v in engine_versions.split(",")
                if str(v).strip().isdigit()
            ]
        else:
            fleet_versions = [
                int(v) for v in engine_versions
                if str(v).strip().isdigit()
            ]
    seen = set()
    fleet_versions = [v for v in fleet_versions
                      if not (v in seen or seen.add(v))]
    # Only KNOWN engine versions may join the fleet (1/2/3/4/6) — an
    # unknown digit must fail session creation loudly at the factory,
    # not produce a confusing ValueError inside the runner.
    fleet_versions = [v for v in fleet_versions if v in (1, 2, 3, 4, 6)]
    # The primary engine must appear exactly ONCE — strip it from the
    # fleet list (a duplicate primary would create two same-version
    # traders on split capital).
    fleet_versions = [v for v in fleet_versions if v != engine_version]
    n_engines = 1 + len(fleet_versions)

    from calibration_startup import (
        initialize_calibration, strip_stale_sde_echo)
    from live_session_logger import _code_commit, _code_dirty
    calibration_started_at = time.time()
    primary_kwargs = dict(engine_params or {})
    calibration_audit = {}
    if engine_version == 2 or 2 in fleet_versions:
        # ── iter101 CALIBRATION PARITY: stale-echo strip (live-only) ────
        # See strip_stale_sde_echo (calibration_startup.py): the
        # dashboard mirror echoes the previous session's calibrated SDE
        # coefficients into the launch payload; left in place they win
        # the calibration merge and the session fights the last tape
        # with stale physics (Sep-29 divergence, 8/13 coefficients).
        # Production backtests calibrate from `{}` — live now does too.
        # Policy knobs (delays, gates, gain_retrace_arm_pct) untouched.
        # Venue-specific engine defaults (e.g. EVM cost model) sit below
        # explicit dashboard/calibration params; backtester merges the same
        # adapter defaults so live and replay start from identical physics.
        if adapter is not None:
            _ed = getattr(adapter, "engine_defaults", None)
            if callable(_ed):
                try:
                    for _k, _v in (_ed() or {}).items():
                        primary_kwargs.setdefault(_k, _v)
                except Exception as _e:
                    logger.debug("[Calibration] engine_defaults merge failed: %s", _e)
        _primary_kwargs, _stripped = strip_stale_sde_echo(primary_kwargs)
        # persist_result=True: this is the LIVE resolution — the raw
        # layer output is snapshotted into calibration_init_cache under
        # the same anchor the auto-recording stores as started_at, so a
        # later replay of this tape starts from identical physics even
        # after the RPC has pruned the chain history.
        # The gate bounds how many chain walks hit the public RPCs at once
        # (see _calibration_gate) — the fetch is the expensive, rate-limited
        # part; everything around it stays concurrent.
        async with _calibration_gate():
            if adapter is not None:
                # Market adapters persist their own pre-session history (e.g.
                # GeckoTerminal OHLCV → mint_history_candles) before the same
                # calibration ladder runs — live≡BT snapshot semantics hold.
                primary_kwargs, calibration_audit = await adapter.calibrate(
                    str(real_mint), calibration_started_at, _primary_kwargs,
                    token_info=token_info or {}, persist_result=True)
            else:
                primary_kwargs, calibration_audit = await initialize_calibration(
                    str(real_mint), calibration_started_at, _primary_kwargs,
                    persist_result=True,
                )
        # 2026-12-04 / 2026-12-08 (user directive): live V2 may NOT trade a
        # token on the cross-population prior or on defaults.  This is a LIVE
        # POLICY, not a dashboard-switchable knob: a stale browser mirror can
        # echo `v2_mintcal_require: 0` from an old backtest payload, and the
        # pulse now feeds brand-new migrations where the difference matters.
        # Backtests keep the configurable knob (they replay the fallback
        # ladder); this path always requires a same-mint fit.
        _payload_require = primary_kwargs.get("v2_mintcal_require", None)
        if _payload_require is not None and not bool(_payload_require):
            logger.warning(
                "[Calibration] %s payload tried to disable mintcal "
                "(v2_mintcal_require=%s) — ignoring for a LIVE session",
                real_mint[:8], _payload_require)
        if calibration_audit.get("source") != "mint_history":
            logger.warning(
                "[Calibration] %s REFUSING live session: mint-history required "
                "but source=%s (chain_attempted=%s chain_inserted=%s, "
                "min_candles=%s, lookback=%ss) — no population-prior trading",
                real_mint[:8], calibration_audit.get("source"),
                calibration_audit.get("chain_attempted"),
                calibration_audit.get("chain_inserted"),
                calibration_audit.get("min_mint_candles"),
                calibration_audit.get("cutoff", 0)
                - calibration_audit.get("window_start", 0))
            raise RuntimeError(
                "mint_history_required: no pre-session same-mint calibration "
                f"(source={calibration_audit.get('source')})")
        if _stripped:
            calibration_audit['stripped_stale_echo'] = _stripped
            logger.warning(
                "[Calibration] %s stripped %d stale mirror SDE echo(s) "
                "before calibration: %s", real_mint[:8],
                len(_stripped),
                {k: round(v, 6) if isinstance(v, float) else v
                 for k, v in _stripped.items()})
    logger.info("[Calibration] %s %s", real_mint[:8], calibration_audit)
    # ── iter101 DEPLOY GUARD: stale-code visibility at session open ────
    # The journal already stamps code_commit/code_dirty into
    # session_open; this makes a stale/dirty process LOUD at open time
    # instead of silent (INU Sep-29: a session on dirty pre-iter94 code
    # traded on the raw-vault price basis).  Deliberately does NOT
    # block — the operator decides; the journal records the truth.
    _open_commit, _open_dirty = _code_commit(), _code_dirty()
    if _open_dirty or _open_commit in ("", "unknown"):
        logger.warning(
            "[DEPLOY GUARD] %s session opening with %s CODE "
            "(commit=%s, dirty=%s) — live-vs-BT parity not guaranteed; "
            "restart main.py at HEAD and hard-refresh after every deploy.",
            real_mint[:8],
            "DIRTY" if _open_dirty else "UNKNOWN-COMMIT",
            _open_commit, _open_dirty)
    _mcap_frac = float(getattr(_autofeed.config, "mcap_floor_frac", 0.15) or 0.0)
    # Fee inputs: the dashboard's explicit query/API values win; otherwise the
    # persisted store (what autofeed spawns use); otherwise LiveTrader's
    # historical defaults (3500 bps buy budget / 100_000 µ-lamports per CU).
    _live_settings = _get_live_settings()
    if buy_slippage_bps is None:
        buy_slippage_bps = int(
            _live_settings.get("buy_slippage_bps", BUY_SLIPPAGE_BPS))
    if priority_fee_microlamports is None:
        priority_fee_microlamports = int(
            _live_settings.get("priority_fee_microlamports", 100_000))
    exec_adapter = (adapter.execution_adapter(keypair, token_info or {}, {})
                    if adapter is not None else None)
    live_trader = LiveTrader(
        token_mint=real_mint,
        keypair=keypair,
        exec_adapter=exec_adapter,
        buy_size_sol=buy_size / n_engines,
        slippage_bps=slippage_bps,
        buy_slippage_bps=buy_slippage_bps,
        priority_fee_lamports=priority_fee_microlamports,
        min_market_cap_usd=3_000.0,
        mcap_floor_frac=_mcap_frac,
        engine_kwargs=primary_kwargs,
        skip_simulation=skip_sim,
        engine_version=engine_version,
        # User directives 2026-12-09 + 2026-12-15: BOTH motion terminators
        # are DISABLED for started sessions — no-motion here (0.0), and the
        # no_trade_volume stop in _LiveSession (0.0).  Quiet stretches are
        # normal in these tapes; motion-based termination ended live tapes
        # en masse.  Pre-feed gates and the mcap/pool/tape safety stops
        # (mcap_floor, pool_drain, rug_pull) are unaffected.
        no_motion_stop_seconds=0.0,
        calibration_audit=calibration_audit,
    )
    extra_traders: list[LiveTrader] = []
    for ev in fleet_versions:
        extra_traders.append(LiveTrader(
            token_mint=real_mint,
            keypair=keypair,
            exec_adapter=exec_adapter,
            buy_size_sol=buy_size / n_engines,
            slippage_bps=slippage_bps,
            buy_slippage_bps=buy_slippage_bps,
            priority_fee_lamports=priority_fee_microlamports,
            min_market_cap_usd=3_000.0,
            mcap_floor_frac=_mcap_frac,
            engine_kwargs=dict(primary_kwargs),   # fresh dict per engine
            skip_simulation=skip_sim,
            engine_version=ev,
            no_motion_stop_seconds=0.0,           # disabled (2026-12-09)
            calibration_audit=calibration_audit,
        ))
    live_trader.start_watchdog()
    for _tr in extra_traders:
        _tr.start_watchdog()

    all_versions = [engine_version] + fleet_versions
    session = _LiveSession(
        real_mint=real_mint,
        token_name=token_name,
        token_symbol=token_symbol,
        timeframe=timeframe,
        trader=live_trader,
        token_info=token_info,
        engine_version=engine_version,
        extra_traders=extra_traders,
        engine_versions=all_versions,
        creator=creator,
        market=market_id,
        adapter=adapter,
        quote_symbol=quote_symbol or str((token_info or {}).get("quote_symbol") or "")
                     or (adapter.spec.quote_symbol if adapter is not None else "SOL"),
    )

    # Data-collection opt-in only: production leaves quiet-tape stops
    # disabled (default 0.0).  Isolated research runs may set e.g. 900 to
    # release slots held by a dead post-launch tape.
    _nts = os.environ.get("PUMPCHART_NO_TRADE_STOP_SECONDS")
    if _nts:
        try:
            session.no_trade_stop_seconds = max(0.0, float(_nts))
        except (TypeError, ValueError):
            pass
    session.rec_id = data_store.create_recording(
        real_mint, timeframe, token_name, token_symbol,
        started_at=calibration_started_at,
        market=market_id,
        network=network or (adapter.spec.chain if adapter is not None else "solana"),
        pool_address=pool_address or str((token_info or {}).get("pair_address") or ""),
        quote_symbol=(quote_symbol or str((token_info or {}).get("quote_symbol") or "")
                      or (adapter.spec.quote_symbol if adapter is not None else "SOL")),
    )
    session.calibration_audit = calibration_audit
    _active_live_recording_ids.add(session.rec_id)
    logger.info(f"[LIVE] Auto-recording candles → recording {session.rec_id}")
    live_trader.set_session_meta(
        recording_id=session.rec_id, token_name=token_name,
        token_symbol=token_symbol, timeframe=timeframe,
    )

    # ── register atomically (fast; never held across calibration) ─────
    async with _live_session_lock:
        existing = _active_live_traders.get(skey)
        if existing is not None and not existing.cancelled.is_set():
            return existing, False
        _active_live_traders[skey] = session
    session.task = asyncio.create_task(session.run())
    # Post-feed safety net: kill sessions whose own tape shows a rug/bot
    # fingerprint (does not affect clean recordings).  Native Pump.fun rules
    # are SOL-denominated; a non-native adapter opts in with its own
    # analyze_tape hook via tape_tripwire_enabled().
    if adapter is None or adapter.tape_tripwire_enabled():
        _tw = asyncio.create_task(_tape_tripwire(session, session.rec_id))
        _TRIPWIRE_TASKS.add(_tw)
        _tw.add_done_callback(_TRIPWIRE_TASKS.discard)
    return session, True


# ── AutoFeed state & manager ───────────────────────────────────────────────
# AutoFeed is a *discovery-only* loop that polls gmgn.ai for migrated pump.fun
# tokens (mcap ≥ 15k) and pushes candidate mint addresses to connected Live
# Trading dashboards via /ws/autofeed.  The frontend then opens the SAME
# /ws/live/{mint} WebSocket the manual "Start Trading" button uses — autofeed
# performs no trading itself.

_autofeed: AutoFeed = AutoFeed(AutofeedConfig())
# Per-WS client queue of pending candidates to push
_autofeed_clients: set[asyncio.Queue] = set()
# Server-side spawns run as detached tasks: the poll loop must never block on
# a /ws/live handshake or a 20–60 s tick-0 calibration.
_autofeed_spawn_tasks: set[asyncio.Task] = set()
_autofeed_pending_spawns: int = 0
# Cap concurrent BACKGROUND session creations.  A tick can nominate many
# candidates; each spawn runs a chain calibration (~600–1000 getTransaction
# calls), so an unthrottled burst would rate-limit the public RPCs into
# cooldowns and starve every scan.  Interactive (browser) starts bypass this.
_AUTOFEED_SPAWN_CONCURRENCY = 2
# Calibration is serialized at ONE chain walk (~30-60 s each).  Feeding faster
# than that merely builds a stale queue: candidates whose pump is over by the
# time a calibration slot opens.  Refuse new spawns past this depth (the
# autofeed releases them and retries on a later tick).
_AUTOFEED_MAX_PENDING_SPAWNS = 4
_autofeed_spawn_sem: Optional[asyncio.Semaphore] = None
_autofeed_spawn_sem_loop = None
# Diagnostics (2026-11-27): spawns that were refused/stale/failed must be
# visible — the old path silently burned fed candidates.
_autofeed_spawn_dropped_stale: int = 0
_autofeed_spawn_failed: int = 0
_autofeed_sessions_started: int = 0


def _autofeed_spawn_gate() -> asyncio.Semaphore:
    """Loop-bound semaphore (rebuilt per event loop, e.g. under pytest)."""
    global _autofeed_spawn_sem, _autofeed_spawn_sem_loop
    loop = asyncio.get_running_loop()
    if _autofeed_spawn_sem is None or _autofeed_spawn_sem_loop is not loop:
        _autofeed_spawn_sem = asyncio.Semaphore(_AUTOFEED_SPAWN_CONCURRENCY)
        _autofeed_spawn_sem_loop = loop
    return _autofeed_spawn_sem


def _autofeed_active_count() -> int:
    """Live traders + spawns still calibrating (used for backpressure)."""
    return len(_active_live_traders) + _autofeed_pending_spawns


def _spawn_slot_available(cap: int, n_active: int, n_pending: int,
                          already_reserved: bool = False) -> bool:
    """Pure capacity check for session creation (unit-tested).

    `already_reserved` is True when the caller is itself one of the pending
    spawns (the autofeed increments the counter before creating the task).
    Counting it again made the spawn refuse its own reservation at the cap.
    """
    if cap <= 0:
        return True
    pending = max(0, n_pending - 1) if already_reserved else n_pending
    return n_active + pending < cap


async def _autofeed_forward(cand: Candidate) -> bool:
    """Called by AutoFeed for each accepted candidate.

    Broadcasts to /ws/autofeed clients and auto-starts a live trader
    server-side if a private key is configured.  Returns True only when a
    session spawn was actually ENQUEUED — the feed must not count a refused
    or skipped candidate as fed (2026-11-27 accounting fix).
    """
    global _autofeed_pending_spawns
    payload = {
        "type": "autofeed_candidate",
        "candidate": cand.to_dict(),
        "timestamp": time.time(),
    }
    n_clients = len(_autofeed_clients)
    pushed = 0
    for q in list(_autofeed_clients):
        try:
            q.put_nowait(payload)
            pushed += 1
        except asyncio.QueueFull:
            pass
    logger.info(f"[AutoFeed] Forward ${cand.symbol} to {pushed}/{n_clients} WS clients")

    # If backend has a private key, auto-spawn live trader session server-side.
    # Buy size / fees come exclusively from the dashboard fields (pushed via
    # POST /api/live/trade_settings).  Without a pushed size we skip the
    # spawn — connected dashboards still create the session themselves through
    # /ws/live/{mint} carrying the field value in the query string.
    pk = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
    af_buy_size = _get_live_buy_size()
    if not pk:
        logger.warning(
            "[AutoFeed] No backend private key — skipping server-side spawn "
            "(dashboard is attach-only for fed candidates)")
        return False
    if af_buy_size is None:
        logger.warning(
            "[AutoFeed] No buy size pushed from the dashboard input field "
            "(POST /api/live/trade_settings) — skipping server-side spawn"
        )
        return False
    # Calibration-queue backpressure: serialized walks cannot drain a deep
    # queue, and a candidate that waits through it is stale by definition.
    if _autofeed_pending_spawns >= _AUTOFEED_MAX_PENDING_SPAWNS:
        logger.info(
            f"[AutoFeed] Spawn queue full "
            f"({_autofeed_pending_spawns}/{_AUTOFEED_MAX_PENDING_SPAWNS}) — "
            f"${cand.symbol} released for a later tick")
        return False
    _autofeed_pending_spawns += 1
    task = asyncio.create_task(
        _spawn_autofeed_session(cand, pk, af_buy_size))
    _autofeed_spawn_tasks.add(task)
    task.add_done_callback(_autofeed_spawn_tasks.discard)
    return True


async def _spawn_autofeed_session(cand: Candidate, pk: str, buy_size: float):
    """Create the server-side session for one fed candidate (background task)."""
    global _autofeed_pending_spawns, _autofeed_sessions_started
    global _autofeed_spawn_dropped_stale, _autofeed_spawn_failed
    try:
        async with _autofeed_spawn_gate():
            # Deadline check AFTER the gate wait: the candidate may have sat
            # behind earlier calibrations.  Starting it now would chase a pump
            # that is already over.
            ttl = float(getattr(_autofeed.config, "feed_candidate_ttl_seconds", 0.0) or 0.0)
            discovered = float(getattr(cand, "first_discovered", 0.0) or 0.0)
            waited = time.time() - discovered if discovered else 0.0
            if ttl > 0 and waited > ttl:
                _autofeed_spawn_dropped_stale += 1
                logger.info(
                    f"[AutoFeed] Dropping stale spawn ${cand.symbol} "
                    f"({cand.mint[:8]}…) — waited {waited:.0f}s > {ttl:.0f}s")
                return
            session, created = await _get_or_create_live_session(
                real_mint=cand.mint,
                private_key=pk,
                buy_size=buy_size,
                # Fees are read at spawn time so a mid-queue field change wins.
                slippage_bps=int(_get_live_settings().get(
                    "sell_slippage_bps", 1000)),
                buy_slippage_bps=_get_live_settings().get("buy_slippage_bps"),
                priority_fee_microlamports=_get_live_settings().get(
                    "priority_fee_microlamports"),
                token_name=cand.name or "",
                token_symbol=cand.symbol or "",
                timeframe="1s",
                reserved_spawn=True,
                creator=cand.creator or "",
                market=getattr(cand, "market", "pumpfun") or "pumpfun",
                network=getattr(cand, "network", "") or "",
                pool_address=getattr(cand, "pool_address", "") or "",
                quote_symbol=getattr(cand, "quote_symbol", "") or "",
            )
        if not created and session is None:
            _autofeed_spawn_failed += 1
            logger.warning(
                f"[AutoFeed] {cand.symbol} ({cand.mint[:8]}…) not started — "
                f"at capacity or refused (see [LIVE] warning above)")
            # Release the mint instead of booking it as fed: a transient
            # refusal must not burn it for `dedupe_recent_hours`.
            _cand_key = (cand.mint if getattr(cand, "market", "pumpfun") in ("", "pumpfun")
                         else f"{cand.market}:{cand.mint}")
            _autofeed.note_spawn_refused(_cand_key, "not_started")
        if created:
            _autofeed_sessions_started += 1
            logger.info(f"[AutoFeed] Auto-started server-side session for ${cand.symbol} ({cand.mint[:8]}…)")
            # Tell connected dashboards a session now exists so they can
            # attach a viewer card WITHOUT needing the browser private key.
            # Without this push the UI only discovered sessions by polling
            # /api/live/status (page load / tab switch / WS close), so
            # autofeed sessions stayed invisible while recording candles.
            for q in list(_autofeed_clients):
                try:
                    q.put_nowait({
                        "type": "session_started",
                        "mint": session.real_mint,
                        "market": getattr(session, "market", "pumpfun"),
                        "quote_symbol": getattr(session, "quote_symbol", "SOL"),
                        "pool_address": str((session.token_info or {}).get("pair_address") or ""),
                        "token_name": session.token_name,
                        "token_symbol": session.token_symbol,
                        "timeframe": session.timeframe,
                        "engine_version": session.engine_version,
                        "timestamp": time.time(),
                    })
                except asyncio.QueueFull:
                    pass
    except Exception as e:
        logger.error(f"[AutoFeed] Error auto-starting session for {cand.mint[:8]}…: {e}")
        # The campaign counts this as a FEED the moment the task is enqueued;
        # a calibration refusal (mint_history_required on a very fresh token)
        # or any other creation error must RELEASE the mint so the pulse can
        # retry it once it has enough pre-session tape for a per-coin fit.
        # (Live V2 still refuses population/default calibration — this only
        # changes when the retry happens, never which calibration is legal.)
        try:
            _msg = str(e)
            _reason = ("mint_history_required" if "mint_history_required" in _msg
                       else type(e).__name__)
            _cand_key = (cand.mint if getattr(cand, "market", "pumpfun") in ("", "pumpfun")
                         else f"{cand.market}:{cand.mint}")
            _autofeed.note_spawn_refused(_cand_key, _reason)
        except Exception:
            pass
    finally:
        _autofeed_pending_spawns = max(0, _autofeed_pending_spawns - 1)


@app.get("/api/autofeed/status")
async def autofeed_status():
    snap = _autofeed.snapshot()
    snap["clients_connected"] = len(_autofeed_clients)
    # Spawn/calibration telemetry (2026-11-27): fed vs actually started.
    snap["pending_spawns"] = _autofeed_pending_spawns
    snap["spawn_queue_limit"] = _AUTOFEED_MAX_PENDING_SPAWNS
    snap["spawn_dropped_stale"] = _autofeed_spawn_dropped_stale
    snap["spawn_failed"] = _autofeed_spawn_failed
    snap["sessions_started"] = _autofeed_sessions_started
    snap["plugin"] = _autofeed.plugin_status()
    snap["markets"] = market_specs()
    # Wallet-gate exposed for the frontend toggle state
    pk = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
    snap["wallet_connected"] = bool(pk) or getattr(app.state, "lt_wallet_connected", False)
    return JSONResponse(snap)


@app.post("/api/autofeed/config")
async def autofeed_config(body: dict = Body(...)):
    """Hot-update any config keys (e.g. poll_seconds, min_mcap_usd, gmgn_timeframe).
    Does NOT honor `enabled` here — use /api/autofeed/start + /stop for that gate."""
    safe = {k: v for k, v in body.items() if k != "enabled"}
    if isinstance(safe.get("enabled_markets"), str):
        safe["enabled_markets"] = [
            s.strip() for s in safe["enabled_markets"].split(",") if s.strip()]
    changed = _autofeed.set_config(safe)
    return JSONResponse({"status": "updated", "changed": changed, "snapshot": _autofeed.snapshot()})


@app.post("/api/autofeed/start")
async def autofeed_start(body: dict = Body(default={})):
    """Turn ON the autofeed. Refuses if no private key is set in the backend."""
    private_key = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
    if not private_key:
        return JSONResponse(
            {"error": "Cannot start autofeed without a private key set."},
            status_code=400,
        )
    app.state.lt_private_key = private_key
    app.state.lt_wallet_connected = True
    if body:
        _autofeed.set_config({k: v for k, v in body.items() if k != "enabled"})
    _autofeed.config.enabled = True
    _autofeed.start(forward_fn=_autofeed_forward, active_count_fn=_autofeed_active_count)
    # GMGN budget arbitration: the autofeed (trending + holder screen) shares
    # one per-IP quota with holder_flow.  While the feed runs, its 15 s
    # smartmoney poll is enrichment-only (HF gates OFF) — slow it down so the
    # discovery poll and the screen are not banned (2026-11-27).
    try:
        get_shared_monitor().set_poll_interval(60.0, 120.0)
    except Exception:
        pass
    return JSONResponse({"status": "started", "snapshot": _autofeed.snapshot()})


@app.post("/api/autofeed/stop")
async def autofeed_stop():
    _autofeed.config.enabled = False
    await _autofeed.stop()
    try:
        get_shared_monitor().set_poll_interval(15.0, 30.0)
    except Exception:
        pass
    return JSONResponse({"status": "stopped", "snapshot": _autofeed.snapshot()})


@app.post("/api/autofeed/tune_now")
async def autofeed_tune_now():
    """Force an immediate market-conditions refresh + gate recompute.
    Works while running or idle — the effective gates apply on the next poll."""
    result = await _autofeed.tune_now()
    return JSONResponse({"status": "ok", **result})


# ── New Pairs feed & API ────────────────────────────────────────────────────
# Discovery-only loop over PumpPortal's subscribeNewToken stream.  Every
# accepted newborn token is auto-recorded (NO engine, NO trading) with a
# no-motion-only stop; price action lands in newpairs_data.db.

_newpairs_feed: NewPairsFeed = NewPairsFeed(NewPairsConfig())
_newpairs_clients: set[asyncio.Queue] = set()   # /ws/newpairs/feed viewer queues


def _newpairs_active_count() -> int:
    """Number of currently-recording new-pair sessions (backpressure)."""
    return len(_active_newpair_sessions)


async def _newpairs_notify(cand: NewPairCandidate):
    """Feed callback: broadcast every accepted birth event to /ws/newpairs/feed
    viewers.  Called for ALL births — qualified or still awaiting the
    global-fees check — so the UI shows the full birth stream."""
    payload = {
        "type": "newpair_candidate",
        "candidate": cand.to_dict(),
        "timestamp": time.time(),
    }
    for q in list(_newpairs_clients):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass


async def _newpairs_spawn(cand: NewPairCandidate):
    """Feed callback: spawn a recording session for a QUALIFIED birth (fees
    gate passed, or gate disabled).  Backpressure (max concurrent sessions +
    per-mint cooldown) is enforced by the caller (feed)."""
    try:
        session, created = await _get_or_create_newpair_session(
            real_mint=cand.mint,
            timeframe=_newpairs_feed.config.session_timeframe,
            token_name=cand.name or "",
            token_symbol=cand.symbol or "",
            token_info=None,
            birth_meta=cand.to_dict(),
        )
        if created:
            _newpairs_feed.note_spawned(cand.mint)
            logger.info(
                f"[NewPairs] Recording ${cand.symbol} ({cand.mint[:8]}…) "
                f"dev_buy={cand.initial_sol:.2f} SOL fees_paid={cand.global_fees_sol:.3f} SOL "
                f"mcap≈${cand.market_cap_usd:.0f}"
            )
            for q in list(_newpairs_clients):
                try:
                    q.put_nowait({
                        "type": "session_started",
                        "mint": session.real_mint,
                        "token_name": session.token_name,
                        "token_symbol": session.token_symbol,
                        "timeframe": session.timeframe,
                        "timestamp": time.time(),
                    })
                except asyncio.QueueFull:
                    pass
    except Exception as e:
        logger.error(f"[NewPairs] Error auto-starting session for {cand.mint[:8]}…: {e}")


@app.get("/api/newpairs/status")
async def newpairs_status():
    snap = _newpairs_feed.snapshot()
    snap["clients_connected"] = len(_newpairs_clients)
    snap["active_sessions"] = len(_active_newpair_sessions)
    snap["sessions"] = [{
        "mint": mint,
        "token_name": s.token_name,
        "token_symbol": s.token_symbol,
        "timeframe": s.timeframe,
        "status": "recording" if not s.cancelled.is_set() else "stopping",
        "recording_id": s.rec_id,
        "viewers": len(s.subscribers),
        "trade_count": s.trade_count,
        "last_price": s.last_price,
        "first_price": s.first_price,
        "change_pct": (
            ((s.last_price - s.first_price) / s.first_price * 100.0)
            if s.first_price > 0 and s.last_price > 0 else 0.0
        ),
        "last_motion_ts": s._last_motion_ts,
    } for mint, s in _active_newpair_sessions.items()]
    snap["completed"] = _completed_newpair_sessions[-50:]
    return JSONResponse(snap)


@app.post("/api/newpairs/config")
async def newpairs_config(body: dict = Body(...)):
    """Hot-update any NewPairs config keys. `enabled` is NOT honored here —
    use /api/newpairs/start + /stop for that gate."""
    safe = {k: v for k, v in body.items() if k != "enabled"}
    changed = _newpairs_feed.set_config(safe)
    return JSONResponse({"status": "updated", "changed": changed, "snapshot": _newpairs_feed.snapshot()})


@app.post("/api/newpairs/start")
async def newpairs_start(body: dict = Body(default={})):
    """Turn ON the new-pairs discovery feed.  No wallet key is required —
    this tab never trades, it only records newborn price action."""
    if body:
        _newpairs_feed.set_config({k: v for k, v in body.items() if k != "enabled"})
    _newpairs_feed.config.enabled = True
    _newpairs_feed.start(notify_fn=_newpairs_notify, forward_fn=_newpairs_spawn,
                         active_count_fn=_newpairs_active_count)
    return JSONResponse({"status": "started", "snapshot": _newpairs_feed.snapshot()})


@app.post("/api/newpairs/stop")
async def newpairs_stop():
    """Stop the discovery feed.  Already-recording sessions keep running until
    their own no-motion stop / manual stop — by design, they are decoupled."""
    _newpairs_feed.config.enabled = False
    await _newpairs_feed.stop()
    return JSONResponse({"status": "stopped", "snapshot": _newpairs_feed.snapshot()})


@app.post("/api/newpairs/session/start")
async def newpairs_session_start(body: dict = Body(...)):
    """Manually start a recording session for a specific newborn token
    (no feed required).  Same filters as feed-spawned sessions: per-mint
    cooldown + max-concurrent backpressure, no engine, no-motion-only stop."""
    mint = (body.get("mint") or "").strip()
    if not mint:
        return JSONResponse({"error": "mint is required"}, status_code=400)
    timeframe = body.get("timeframe") or _newpairs_feed.config.session_timeframe
    if timeframe not in TIMEFRAME_SECONDS:
        return JSONResponse({"error": f"Unknown timeframe: {timeframe}"}, status_code=400)
    if not _newpairs_feed.can_spawn_session(mint):
        return JSONResponse({"error": "Session cap reached or mint in cooldown"}, status_code=409)

    # Resolve token info best-effort (newborns often have none).
    try:
        async with _resolve_sem:
            real_mint, token_info = await asyncio.wait_for(
                resolve_input(mint), timeout=20.0
            )
    except Exception:
        real_mint, token_info = mint, None
    token_name = (token_info or {}).get("name", "")
    token_symbol = (token_info or {}).get("symbol", "")

    session, created = await _get_or_create_newpair_session(
        real_mint=real_mint,
        timeframe=timeframe,
        token_name=token_name,
        token_symbol=token_symbol,
        token_info=token_info,
    )
    if session is None:
        return JSONResponse({"error": "Failed to create session"}, status_code=500)
    if created:
        _newpairs_feed.note_spawned(real_mint)
    return JSONResponse({
        "status": "recording" if created else "already_recording",
        "mint": real_mint,
        "recording_id": session.rec_id,
        "timeframe": timeframe,
    })


@app.post("/api/newpairs/session/stop")
async def newpairs_session_stop(body: dict = Body(...)):
    mint = (body.get("mint") or "").strip()
    session = _active_newpair_sessions.get(mint)
    if not mint or session is None:
        return JSONResponse({"error": "No active new-pair session for this mint"}, status_code=404)
    session.stop("manual_stop")
    return JSONResponse({"status": "stopping", "mint": mint})


@app.post("/api/newpairs/session/stop_all")
async def newpairs_session_stop_all():
    n = 0
    for session in list(_active_newpair_sessions.values()):
        session.stop("manual_stop")
        n += 1
    return JSONResponse({"status": "all_stopped", "count": n})


# ── New Pairs recordings REST (separate-DB mirror of /api/recordings) ───────

@app.get("/api/newpairs/recordings")
async def newpairs_list_recordings():
    return JSONResponse(newpairs_store.list_recordings())


@app.get("/api/newpairs/recordings/{recording_id}")
async def newpairs_get_recording(recording_id: int):
    rec = newpairs_store.get_recording(recording_id)
    if not rec:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(rec)


@app.get("/api/newpairs/recordings/{recording_id}/candles")
async def newpairs_get_recording_candles(recording_id: int):
    return JSONResponse(newpairs_store.get_recording_candles(recording_id))


@app.delete("/api/newpairs/recordings/{recording_id}")
async def newpairs_delete_recording(recording_id: int):
    newpairs_store.delete_recording(recording_id)
    return JSONResponse({"status": "deleted"})


@app.post("/api/newpairs/recordings/cleanup")
@app.delete("/api/newpairs/recordings/cleanup")
async def newpairs_cleanup_recordings(min_candles: int = Query(default=30)):
    """Delete new-pair recordings with fewer than min_candles candles.
    Newborns die fast — the default cleanup threshold is lower than the
    migrated-token store's 100."""
    deleted = newpairs_store.cleanup_small_recordings(min_candles=min_candles)
    return JSONResponse({"status": "cleaned", "deleted_count": deleted, "min_candles": min_candles})


# ── New Pairs WebSockets ────────────────────────────────────────────────────

@app.websocket("/ws/newpairs/feed")
async def newpairs_feed_ws(websocket: WebSocket):
    """Status/candidate stream for the New Pairs tab: snapshot on connect,
    then every birth event + session-started push."""
    await websocket.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _newpairs_clients.add(q)
    logger.info(f"[NewPairs WS] Feed client connected (total={len(_newpairs_clients)})")
    try:
        await websocket.send_json({"type": "newpairs_status", "data": _newpairs_feed.snapshot()})
        for cand in list(_newpairs_feed._seen.values())[-5:]:
            await websocket.send_json({
                "type": "newpair_candidate",
                "candidate": cand.to_dict(),
                "timestamp": time.time(),
            })
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=30.0)
                await websocket.send_json(msg)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning(f"[NewPairs WS] Feed error: {e}")
    finally:
        _newpairs_clients.discard(q)
        logger.info(f"[NewPairs WS] Feed client disconnected (total={len(_newpairs_clients)})")


@app.websocket("/ws/newpairs/{mint}")
async def newpairs_session_ws(
    websocket: WebSocket,
    mint: str,
    timeframe: str = Query(default="1s"),
):
    """Viewer socket for a new-pair recording session — the exact
    /ws/live/{mint} viewer contract minus trading: attach to the running
    session (creating one if none exists; no key, no buy size — nothing to
    trade), then replay recorded candles + stream live ones."""
    if mint == "feed":
        await newpairs_feed_ws(websocket)
        return
    if timeframe not in TIMEFRAME_SECONDS:
        await websocket.close(code=4000, reason="Unknown timeframe")
        return

    # Fast path: attach to a running session without any resolver calls.
    session = _active_newpair_sessions.get(mint)
    created = False
    if session is None:
        # Resolve best-effort, then create (manual viewer-initiated start).
        try:
            async with _resolve_sem:
                real_mint, token_info = await asyncio.wait_for(
                    resolve_input(mint), timeout=20.0
                )
        except Exception:
            real_mint, token_info = mint, None
        token_name = (token_info or {}).get("name", "")
        token_symbol = (token_info or {}).get("symbol", "")
        if not _newpairs_feed.can_spawn_session(real_mint):
            await websocket.close(
                code=4009,
                reason="Session cap reached or mint in cooldown",
            )
            return
        session, created = await _get_or_create_newpair_session(
            real_mint=real_mint,
            timeframe=timeframe,
            token_name=token_name,
            token_symbol=token_symbol,
            token_info=token_info,
        )
        if created:
            _newpairs_feed.note_spawned(real_mint)

    if session is None:
        await websocket.close(code=4001, reason="Failed to create session")
        return

    await websocket.accept()
    logger.info(
        f"[NEWPAIR] {'Start' if created else 'Attach'} viewer  mint={session.real_mint[:8]}…  "
        f"tf={session.timeframe}  viewers={len(session.subscribers) + 1}"
    )

    q = session.subscribe()

    async def send(obj: dict) -> bool:
        try:
            await websocket.send_json(obj)
            return True
        except Exception:
            return False

    try:
        if session.cancelled.is_set():
            await send({"type": "session_ended", "reason": session.stop_reason or "session_ended"})
            return

        if session.token_info:
            await send({"type": "token_info", "data": session.token_info})
        await send({
            "type": "session_info",
            "real_mint": session.real_mint,
            "token_name": session.token_name,
            "token_symbol": session.token_symbol,
            "timeframe": session.timeframe,
            "recording_id": session.rec_id,
            "no_motion_stop_seconds": session.no_motion_stop_seconds,
            "created": created,
        })

        # Replay everything recorded so far (engine-free: no strategy array).
        try:
            candles = newpairs_store.get_recording_candles(session.rec_id) if session.rec_id else []
        except Exception:
            candles = []
        if candles:
            await send({"type": "historical", "candles": candles, "strategy": []})
            logger.info(f"[NEWPAIR] Sent {len(candles)} historical candles for {session.real_mint[:8]}")

        async def viewer():
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    if not await send({"type": "ping"}):
                        return
                    continue
                try:
                    if isinstance(msg, str):
                        await websocket.send_text(msg)
                    else:
                        await websocket.send_json(msg)
                except Exception:
                    return

        async def listen():
            # Control channel (detach-only semantics; pong handling).  There is
            # deliberately NO manual_trade — nothing can be traded here.
            while True:
                data = await websocket.receive_text()
                try:
                    msg = json.loads(data)
                except Exception:
                    continue
                # No control messages modify a recording session; only pongs.

        v_task = asyncio.ensure_future(viewer())
        l_task = asyncio.ensure_future(listen())
        try:
            await asyncio.gather(v_task, l_task)
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            for t in (v_task, l_task):
                if not t.done():
                    t.cancel()
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        # Detach only — never terminates the session.
        session.unsubscribe(q)
        logger.info(
            f"[NEWPAIR] Detach viewer  mint={session.real_mint[:8]}…  "
            f"remaining={len(session.subscribers)}"
        )


def _derive_key_pubkey(pk: str) -> str:
    """Wallet address for a stored key — Solana base58 or EVM 0x hex."""
    pk = str(pk or "").strip()
    if not pk:
        return ""
    try:
        return str(keypair_from_private_key(pk).pubkey())
    except Exception:
        pass
    try:
        from eth_account import Account
        raw = pk[2:] if pk.lower().startswith("0x") else pk
        if len(raw) == 64:
            int(raw, 16)  # must be hex
            return Account.from_key("0x" + raw).address
    except Exception:
        pass
    return ""


@app.get("/api/live/private_key")
async def live_get_private_key():
    """Get the current wallet connection status and public key."""
    pk = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
    if pk and not getattr(app.state, "lt_private_key", ""):
        app.state.lt_private_key = pk
        app.state.lt_wallet_connected = True
    pubkey = _derive_key_pubkey(pk) if pk else ""
    return JSONResponse({
        "connected": bool(pk),
        "pubkey": pubkey,
        "autofeed_running": _autofeed.is_running(),
    })


@app.post("/api/live/private_key")
async def live_set_private_key(body: dict = Body(...)):
    """Frontend tells backend it has a private key set (or passes the key to persist)."""
    connected = bool(body.get("connected", False))
    pk = str(body.get("private_key", "")).strip()

    if not connected or (not pk and not getattr(app.state, "lt_private_key", "") and not _load_backend_private_key()):
        app.state.lt_wallet_connected = False
        app.state.lt_private_key = ""
        _clear_backend_private_key()
        _autofeed.config.enabled = False
        await _autofeed.stop()
        return JSONResponse({"connected": False, "autofeed_running": False})

    if pk:
        pubkey = _derive_key_pubkey(pk)
        if not pubkey:
            return JSONResponse(
                {"error": "Invalid private key: expected Solana base58 or EVM 0x hex (64 hex chars)"},
                status_code=400)
        app.state.lt_private_key = pk
        app.state.lt_wallet_connected = True
        _save_backend_private_key(pk)
    else:
        # Re-affirming connected state with key already in memory or disk
        pk = getattr(app.state, "lt_private_key", "") or _load_backend_private_key()
        app.state.lt_private_key = pk
        app.state.lt_wallet_connected = True
        pubkey = _derive_key_pubkey(pk) if pk else ""

    return JSONResponse({
        "connected": True,
        "pubkey": pubkey,
        "autofeed_running": _autofeed.is_running(),
    })


def _apply_live_settings(patch: dict, sessions=None) -> int:
    """Hot-apply a settings patch to running session fleets.

    Fleet sessions split the dashboard buy size across their engines (the
    same contract `_create_live_session` uses), so a mid-session size change
    keeps the TOTAL notional equal to the input field.  ``sessions`` defaults
    to every active session (the POST endpoint); the WS update_config handler
    passes its own session only.
    """
    updated = 0
    targets = list(_active_live_traders.values()) if sessions is None else sessions
    for session in targets:
        traders = list(getattr(session, "traders", None) or [])
        if not traders:
            trader = getattr(session, "trader", None)
            traders = [trader] if trader is not None else []
        if not traders:
            continue
        n_engines = len(traders)
        for trader in traders:
            try:
                if "buy_size" in patch:
                    trader.buy_size_sol = float(patch["buy_size"]) / n_engines
                if "buy_slippage_bps" in patch:
                    trader.buy_slippage_bps = max(0, int(patch["buy_slippage_bps"]))
                if "sell_slippage_bps" in patch:
                    trader.slippage_bps = max(0, int(patch["sell_slippage_bps"]))
                if "priority_fee_microlamports" in patch:
                    trader.priority_fee_lamports = max(
                        0, int(patch["priority_fee_microlamports"]))
            except (TypeError, ValueError, AttributeError):
                continue
        updated += 1
    return updated


@app.get("/api/live/trade_settings")
async def live_get_trade_settings():
    """The dashboard-pushed sizing/fee values currently in force.

    Autofeed server-side spawns read exactly this store, so the UI uses it to
    seed its fields after a reload instead of silently diverging.
    """
    return JSONResponse({
        "settings": _get_live_settings(),
        "defaults": {
            "buy_slippage_bps": BUY_SLIPPAGE_BPS,
            "sell_slippage_bps": 1500,
            "priority_fee_microlamports": 100_000,
        },
    })


@app.post("/api/live/trade_settings")
async def live_set_trade_settings(body: dict = Body(...)):
    """Push the dashboard's Trading Configuration fields.

    Accepts any subset of ``buy_size``, ``buy_slippage_bps``,
    ``sell_slippage_bps``, ``priority_fee_microlamports``.  Values persist for
    autofeed spawns and hot-apply to every running live session (all fleet
    engines) so the fields are always authoritative.
    """
    patch = {k: body[k] for k in LIVE_SETTINGS_KEYS if k in body}
    if not patch:
        return JSONResponse(
            {"error": f"one of {list(LIVE_SETTINGS_KEYS)} is required"},
            status_code=400,
        )
    try:
        if "buy_size" in patch:
            size = float(patch["buy_size"])
            if not size > 0:
                return JSONResponse({"error": "buy_size must be > 0"},
                                    status_code=400)
            patch["buy_size"] = size
        for key, lo, hi, label in (
            ("buy_slippage_bps", 0, 10_000, "buy_slippage_bps"),
            ("sell_slippage_bps", 0, 9_000, "sell_slippage_bps"),
            ("priority_fee_microlamports", 0, 1_000_000_000,
             "priority_fee_microlamports"),
        ):
            if key in patch:
                value = int(float(patch[key]))
                if not (lo <= value <= hi):
                    return JSONResponse(
                        {"error": f"{label} must be between {lo} and {hi}"},
                        status_code=400,
                    )
                patch[key] = value
    except (TypeError, ValueError):
        return JSONResponse(
            {"error": "settings values must be numeric"}, status_code=400)

    settings = _update_live_settings(patch)
    updated = _apply_live_settings(patch)
    logger.info(f"[LIVE] Trade settings set from dashboard: {patch} "
                f"({updated} active session(s) synced)")
    return JSONResponse({
        "status": "updated",
        "settings": settings,
        "sessions_synced": updated,
    })


@app.post("/api/live/buy_size")
async def live_set_buy_size(body: dict = Body(...)):
    """Legacy buy-size-only endpoint (kept for older dashboard builds).

    Delegates to the unified trade-settings store so there is ONE source of
    truth.  New dashboards post all four fields to /api/live/trade_settings.
    """
    try:
        size = float(body.get("buy_size"))
    except (TypeError, ValueError):
        return JSONResponse(
            {"error": "buy_size must be a positive number of SOL"}, status_code=400
        )
    if not size > 0:
        return JSONResponse(
            {"error": "buy_size must be > 0"}, status_code=400
        )

    _update_live_settings({"buy_size": size})
    updated = _apply_live_settings({"buy_size": size})

    logger.info(f"[LIVE] Buy size set from dashboard input field: {size} SOL "
                f"({updated} active session(s) synced)")
    return JSONResponse({"status": "updated", "buy_size": size, "sessions_synced": updated})


async def _autofeed_ws_handler(websocket: WebSocket):
    """Core autofeed WS logic — callable from both the dedicated route and the
    /ws/{mint} wildcard delegation."""
    await websocket.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _autofeed_clients.add(q)
    logger.info(f"[AutoFeed WS] Client connected (total={len(_autofeed_clients)})")
    try:
        await websocket.send_json({"type": "autofeed_status", "data": _autofeed.snapshot()})
        # Send any already-tracked candidates for instant UI population
        for cand in list(_autofeed._seen.values())[-5:]:
            await websocket.send_json({
                "type": "autofeed_candidate",
                "candidate": cand.to_dict(),
                "timestamp": time.time(),
            })
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=30.0)
                await websocket.send_json(msg)
            except asyncio.TimeoutError:
                # Heartbeat
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning(f"[AutoFeed WS] Error: {e}")
    finally:
        _autofeed_clients.discard(q)
        logger.info(f"[AutoFeed WS] Client disconnected (total={len(_autofeed_clients)})")




@app.websocket("/ws/live/{mint}")
async def live_trading_ws(
    websocket: WebSocket,
    mint: str,
    timeframe: str = Query(default="1s"),
    private_key: str = Query(default=""),
    buy_size: Optional[float] = Query(default=None),
    slippage_bps: int = Query(default=1000),
    buy_slippage_bps: Optional[int] = Query(default=None),
    priority_fee_microlamports: Optional[int] = Query(default=None),
    skip_sim: bool = Query(default=True),
    params: str = Query(default="{}"),
    engine_version: int = Query(default=2),
    engine_versions: str = Query(default=""),
    market: str = Query(default="pumpfun"),
    pool: str = Query(default=""),
):
    """Viewer/control socket for a live session.

    If no session exists for the token, one is created (private_key required)
    and this socket becomes its first viewer.  If a session already exists —
    same tab re-opened, second tab, autofeed re-feed — this socket simply
    attaches to it; no private key is needed to view/control an existing
    session because the trader's keypair already lives server-side.  Closing
    the socket only detaches this viewer; the session keeps trading until it
    is stopped via /api/live/stop or a safety stop fires.
    """
    if timeframe not in TIMEFRAME_SECONDS:
        await websocket.close(code=4000, reason="Unknown timeframe")
        return

    # ── Accept BEFORE any slow work ────────────────────────────────────────
    # Session creation resolves the mint (≤20 s) and runs tick-0 calibration
    # (20–60 s on a chain fetch).  Awaiting that before accept() left the
    # browser in CONNECTING past its 25 s connect timer, which closed the
    # socket — and the onclose probe then found no session yet and tore the
    # card down ("tokens get fed and the websocket disconnects").  The
    # handshake must complete immediately; the client shows "warming up"
    # until session_info arrives.
    await websocket.accept()
    market_id = str(market or "pumpfun").strip() or "pumpfun"
    logger.info(f"[LIVE] WS open  input={mint[:8]}…  tf={timeframe}  market={market_id}")

    # Resolve the mint first so we can find an existing session regardless of
    # whether the caller passed a mint / pair address / symbol.
    # Fast path: re-attach to an existing session by its exact registry key
    # WITHOUT hitting external resolvers.  The frontend always sends the key
    # from /api/live/status on attach.  Without this, the handshake queued
    # behind _resolve_sem (held by other sessions' warmups for up to 15s each)
    # and could stall for minutes, leaving the UI stuck at
    # "Re-attaching to running session…" with no data.
    existing = _active_live_traders.get(_session_key(market_id, mint))
    if existing is not None and not existing.cancelled.is_set():
        real_mint, token_info = existing.real_mint, existing.token_info
    elif market_id != "pumpfun":
        real_mint, token_info = mint, None
        try:
            adapter = get_market(market_id)
            async with _resolve_sem:
                info = await asyncio.wait_for(
                    adapter.resolve(mint, pool=pool), timeout=20.0)
            if info:
                token_info = info
                real_mint = str(info.get("mint") or mint)
        except Exception as e:
            logger.warning(f"[LIVE] {market_id} resolve failed for {mint[:8]} ({e}) — using raw id")
    else:
        try:
            async with _resolve_sem:
                real_mint, token_info = await asyncio.wait_for(
                    resolve_input(mint), timeout=20.0
                )
        except asyncio.TimeoutError:
            logger.warning(f"[LIVE] resolve_input timed out for {mint[:8]} — using raw mint")
            real_mint, token_info = mint, None
        except Exception as e:
            # A flaky resolver (rate limit, network blip) must never kill the
            # socket — that sent the frontend into an infinite re-attach loop
            # ("Re-attaching to running session…" with no live data).  Fall back
            # to the raw mint so an existing session keyed under it still attaches.
            logger.warning(f"[LIVE] resolve_input failed for {mint[:8]} ({e}) — using raw mint")
            real_mint, token_info = mint, None

    try:
        engine_params = json.loads(params)
    except Exception:
        engine_params = {}

    # Names resolved above are passed through so the builder does not run a
    # SECOND resolve_input round-trip (belt-and-braces: the pre-lock resolve
    # already bounded the handshake delay; this bounds time-to-session_info).
    try:
        session, created = await _get_or_create_live_session(
            real_mint=real_mint,
            private_key=private_key,
            buy_size=buy_size,
            slippage_bps=slippage_bps,
            buy_slippage_bps=buy_slippage_bps,
            priority_fee_microlamports=priority_fee_microlamports,
            skip_sim=skip_sim,
            engine_params=engine_params,
            engine_version=engine_version,
            engine_versions=engine_versions,
            timeframe=timeframe,
            token_name=(token_info or {}).get("name", "") or "",
            token_symbol=(token_info or {}).get("symbol", "") or "",
            token_info=token_info,
            market=market_id,
            pool_address=pool or str((token_info or {}).get("pair_address") or ""),
            quote_symbol=str((token_info or {}).get("quote_symbol") or ""),
        )
    except Exception:
        # The socket is already accepted; a failed creation must close it with
        # a server-error code rather than leaving the viewer parked forever.
        logger.exception(f"[LIVE] Session creation failed for {real_mint[:8]}…")
        try:
            await websocket.close(code=1011, reason="Session creation failed")
        except Exception:
            pass
        return

    if session is None:
        # Creation was refused.  Distinguish the two causes: a missing
        # key/size is a configuration error, while capacity is the normal
        # outcome when autofeed already holds 'Max Concurrent Feeds' sessions.
        cap = int(getattr(_autofeed.config, "max_concurrent_feed", 0) or 0)
        if cap > 0 and _autofeed_active_count() >= cap:
            await websocket.close(
                code=1013,
                reason=f"At capacity: {cap} live session(s) already running "
                       f"— raise 'Max Concurrent Feeds' to start more",
            )
        else:
            # No key (attach-only guard) or no valid buy_size from the
            # dashboard input field.  There is no default.
            await websocket.close(
                code=4001,
                reason="Session requires a private key and a valid buy_size "
                       "from the dashboard input field",
            )
        return

    # ── Attach as a viewer ─────────────────────────────────────────────────
    logger.info(
        f"[LIVE] {'Start' if created else 'Attach'} viewer  mint={real_mint[:8]}…  "
        f"wallet={session.wallet()[:8]}…  tf={session.timeframe}  "
        f"viewers={len(session.subscribers) + 1}"
    )

    q = session.subscribe()

    async def send(obj: dict) -> bool:
        try:
            await websocket.send_json(obj)
            return True
        except Exception:
            return False

    try:
        if session.cancelled.is_set():
            # Session is already tearing down — tell the viewer instead of
            # leaving it parked on a dead broadcast queue.
            await send({"type": "session_ended", "reason": session.stop_reason or "session_ended"})
            return

        if session.token_info:
            await send({"type": "token_info", "data": session.token_info})
        await send({
            "type": "session_info",
            "real_mint": real_mint,
            "market": getattr(session, "market", "pumpfun"),
            "quote_symbol": getattr(session, "quote_symbol", "SOL"),
            "pool_address": str((session.token_info or {}).get("pair_address") or ""),
            "token_name": session.token_name,
            "token_symbol": session.token_symbol,
            "timeframe": session.timeframe,
            "engine_version": session.engine_version,
            "engine_versions": session.engine_versions,
            "recording_id": session.rec_id,
            "created": created,
        })

        # ── Historical candles for the chart ─────────────────────────────
        if created:
            # The runner is warming up; wait so this viewer gets the same
            # warmup strategy results the old single-tab flow provided.
            try:
                await asyncio.wait_for(session.warmed.wait(), timeout=45.0)
            except asyncio.TimeoutError:
                pass
            candles = session.warmup_candles
            strategy = session.warmup_strategy
        else:
            # Re-attach: replay everything recorded so far.  The engine has
            # already processed these candles — the chart just needs the data.
            try:
                candles = data_store.get_recording_candles(session.rec_id) if session.rec_id else []
            except Exception:
                candles = []
            strategy = [session.last_strategy_result] if session.last_strategy_result else []
        if candles:
            await send({"type": "historical", "candles": candles, "strategy": strategy})
            logger.info(f"[LIVE] Sent {len(candles)} historical candles for {real_mint[:8]}")

        async def viewer():
            """Drain the session broadcast queue → this tab."""
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    # Heartbeat
                    if not await send({"type": "ping"}):
                        return
                    continue
                try:
                    if isinstance(msg, str):
                        await websocket.send_text(msg)
                    else:
                        await websocket.send_json(msg)
                except Exception:
                    return

        async def listen():
            """Control channel from the tab (config updates, manual trades).
            A disconnect here detaches only this viewer — the session itself
            keeps running server-side."""
            while True:
                data = await websocket.receive_text()
                try:
                    msg = json.loads(data)
                except Exception:
                    continue
                msg_type = msg.get("type", "")

                if msg_type == "update_config":
                    # All four knobs are live-editable; invalid/missing values
                    # are ignored (never fall back to a hard-coded size).
                    patch = {}
                    if "buy_size" in msg:
                        try:
                            v = float(msg["buy_size"])
                        except (TypeError, ValueError):
                            v = 0.0
                        if v > 0:
                            patch["buy_size"] = v
                    # `slippage_bps` is the legacy name for sell slippage.
                    if "sell_slippage_bps" in msg:
                        patch["sell_slippage_bps"] = msg["sell_slippage_bps"]
                    elif "slippage_bps" in msg:
                        patch["sell_slippage_bps"] = msg["slippage_bps"]
                    if "buy_slippage_bps" in msg:
                        patch["buy_slippage_bps"] = msg["buy_slippage_bps"]
                    if "priority_fee_microlamports" in msg:
                        patch["priority_fee_microlamports"] = \
                            msg["priority_fee_microlamports"]
                    if patch:
                        applied = _apply_live_settings(patch, sessions=[session])
                        if applied:
                            logger.info(
                                f"[LIVE] update_config {real_mint[:8]}… "
                                f"applied to {applied} session fleet: {patch}")
                elif msg_type == "manual_trade":
                    action = msg.get("action")
                    if action == "buy":
                        await session.trader.force_buy()
                    elif action == "sell":
                        await session.trader.force_sell()
                elif msg_type == "pong":
                    pass

        v_task = asyncio.ensure_future(viewer())
        l_task = asyncio.ensure_future(listen())
        try:
            await asyncio.gather(v_task, l_task)
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            for t in (v_task, l_task):
                if not t.done():
                    t.cancel()
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        # Detach only — never terminates the session.
        session.unsubscribe(q)
        logger.info(
            f"[LIVE] Detach viewer  mint={real_mint[:8]}…  "
            f"remaining={len(session.subscribers)}"
        )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False, log_level="info", access_log=False)

