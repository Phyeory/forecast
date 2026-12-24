"""Live EVM trade tape (eth_getLogs swap tail) + Gecko pre-session history.

``EvmTapeClient.stream()`` polls the pool's swap logs, decodes them into the
canonical trade dict consumed by CandleAggregator / the engine / recording,
and yields them ordered by ``(block, log_index)``.  USD market cap and pool
depth are refreshed out-of-band (DexScreener/Gecko) so the log loop never
blocks on enrichment.

All emitted price/volume/depth values are normalised to the market's
**canonical native quote** (ETH/BNB, i.e. WETH/WBNB-equivalent units), the
same convention the Solana engine uses (SOL): a stable-quoted pool's quote
amounts are multiplied by ``quote_usd / native_usd``; native-quoted pools
(WETH/WBNB or v4 address(0) native) have ratio 1.  ``market_cap_usd`` stays
USD.  Execution uses the same ratio so live and backtest units match.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Optional

from .dex import (
    TOPIC_V2_SWAP, TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE,
    TOPIC_V4_SWAP, PoolMeta, swap_log_filter,
    decode_swap_log, erc20_balance, format_units, resolve_pool_meta,
)
from .rpc import EvmRpc

logger = logging.getLogger("markets.evm.tape")

MAX_BLOCK_RANGE = 2000          # blocks per eth_getLogs chunk
DEFAULT_REFRESH_S = 25.0        # DexScreener/Gecko snapshot cadence
ZERO_ADDRESS = "0x" + "00" * 20
_NATIVE_QUOTE_SYMBOLS = {"ETH", "BNB", "WETH", "WBNB"}


class EvmTapeClient:
    """Stream client yielding normalised EVM swap trades."""

    def __init__(self, cfg, token_info: dict, rpc=None, gecko_client=None,
                 poll_seconds: float = 1.0, confirmations: int = 0,
                 ds_refresh_seconds: float = DEFAULT_REFRESH_S):
        self.cfg = cfg
        self.token_info = dict(token_info or {})
        self.rpc = rpc
        self.gecko_client = gecko_client
        self.poll_seconds = max(0.01, float(poll_seconds))
        self.confirmations = max(0, int(confirmations))
        self.ds_refresh_seconds = max(1.0, float(ds_refresh_seconds))
        self._owns_rpc = rpc is None
        self._stop = False
        self._meta: Optional[PoolMeta] = None
        self._last_block: Optional[int] = None
        self._seen: set[tuple[str, int]] = set()
        self._block_ts_cache: dict[int, float] = {}
        ti = self.token_info
        self._market_cap_usd = float(ti.get("market_cap_usd") or 0.0)
        self._liquidity_usd = float(ti.get("liquidity_usd") or 0.0)
        self._quote_usd = float(ti.get("quote_usd") or 0.0)
        self._native_usd = float(ti.get("native_usd") or 0.0)
        self._quote_symbol = str(ti.get("quote_symbol") or "")
        self._quote_is_native = self._compute_quote_is_native()
        if self._quote_is_native:
            # WETH/WBNB quote == native asset: ratio is exactly 1 and USD
            # rates are only needed for display consistency.
            if self._quote_usd <= 0 and self._native_usd > 0:
                self._quote_usd = self._native_usd
            if self._native_usd <= 0 and self._quote_usd > 0:
                self._native_usd = self._quote_usd
        elif self._quote_usd <= 0 and self._quote_symbol.upper() in (
                "USDC", "USDT", "USDG", "DAI", "USDS", "FDUSD", "BUSD"):
            self._quote_usd = 1.0
        self._pool_depth_quote = 0.0       # quote-token units
        self._pool_depth_fallback = 0.0    # quote-token units
        self.last_error = ""

    def stop(self) -> None:
        """Stop the stream loop (idempotent)."""
        self._stop = True

    # ── quote / native rate handling ────────────────────────────────────
    def _compute_quote_is_native(self) -> bool:
        ti = self.token_info
        if ti.get("quote_is_native") is not None:
            return bool(ti.get("quote_is_native"))
        cfg = self.cfg
        q_tok = str(ti.get("quote_token") or "").lower()
        wrapped = str(getattr(cfg, "wrapped_native", "") or "").lower()
        if q_tok in (ZERO_ADDRESS, ""):
            # v4 native ETH currency (address 0) or unspecified wrapped quote.
            if q_tok == ZERO_ADDRESS or wrapped:
                return True
        if wrapped and q_tok == wrapped:
            return True
        q_sym = self._quote_symbol.upper()
        native_sym = str(getattr(cfg, "native_symbol", "") or "").upper()
        if q_sym in _NATIVE_QUOTE_SYMBOLS or (native_sym and q_sym == native_sym):
            return True
        return False

    def _ratio_now(self) -> float:
        """Quote→native conversion ratio (1 quote unit = ratio native units)."""
        if self._quote_is_native:
            return 1.0
        if self._quote_usd > 0 and self._native_usd > 0:
            return self._quote_usd / self._native_usd
        return 0.0

    async def _ensure_rates(self) -> Optional[float]:
        if self._quote_is_native:
            return 1.0
        from .discovery import STABLE_SYMBOLS, native_usd_price, token_usd_price
        q_addr = str(self.token_info.get("quote_token")
                     or getattr(self.cfg, "wrapped_native", "") or "")
        if self._quote_usd <= 0:
            if self._quote_symbol.upper() in STABLE_SYMBOLS:
                self._quote_usd = 1.0
            elif q_addr:
                try:
                    self._quote_usd = float(
                        await token_usd_price(self.cfg, q_addr,
                                              self._quote_symbol))
                except Exception:
                    self._quote_usd = 0.0
        if self._native_usd <= 0:
            try:
                self._native_usd = float(await native_usd_price(self.cfg))
            except Exception:
                self._native_usd = 0.0
        ratio = self._ratio_now()
        if ratio <= 0:
            logger.error("[EvmTape] rate unavailable quote_usd=%.4f native_usd=%.4f",
                         self._quote_usd, self._native_usd)
            return None
        self._recompute_depth()
        return ratio

    # ── setup / metadata ────────────────────────────────────────────────
    def _ensure_rpc(self):
        if self.rpc is None:
            self.rpc = EvmRpc(self.cfg.rpc_urls)
            self._owns_rpc = True
        return self.rpc

    async def _ensure_meta(self) -> PoolMeta:
        if self._meta is not None:
            return self._meta
        rpc = self._ensure_rpc()
        ti = self.token_info
        pool = str(ti.get("pair_address") or ti.get("pool") or "")
        pool_id = str(ti.get("pool_id") or "")
        dex_id = str(ti.get("dex") or (self.cfg.dex_ids[0] if self.cfg.dex_ids else ""))
        base_token = str(ti.get("mint") or ti.get("base_token") or "")
        quote_token = str(ti.get("quote_token") or "")
        is_v4 = ("v4" in dex_id.lower() or bool(pool_id)
                 or (bool(getattr(self.cfg, "pool_manager", ""))
                     and pool.lower().startswith("0x") and len(pool) == 66))
        pool_arg = (pool_id or pool) if is_v4 else pool
        if not pool_arg:
            raise ValueError("evm_tape_missing_pool")
        bdec = ti.get("base_decimals", ti.get("decimals"))
        self._meta = await resolve_pool_meta(
            rpc, self.cfg, pool_arg, dex_id, base_token, quote_token,
            base_decimals=None if bdec is None else int(bdec),
            quote_decimals=(None if ti.get("quote_decimals") is None
                            else int(ti["quote_decimals"])),
            base_symbol=str(ti.get("base_symbol") or ti.get("symbol") or ""),
            quote_symbol=str(ti.get("quote_symbol") or ""),
            fee_tier=(None if ti.get("fee_tier") is None
                      else int(ti["fee_tier"])),
            base_is_token0=(None if ti.get("base_is_token0") is None
                            else bool(ti["base_is_token0"])),
        )
        return self._meta

    def _recompute_depth(self) -> None:
        """Depth in quote-token units: liquidity_usd / (2 * quote_usd)."""
        if self._liquidity_usd > 0 and self._quote_usd > 0:
            self._pool_depth_quote = self._liquidity_usd / (2.0 * self._quote_usd)
        elif self._pool_depth_fallback > 0:
            self._pool_depth_quote = self._pool_depth_fallback
        else:
            self._pool_depth_quote = 0.0

    def _pool_depth_native(self) -> float:
        return float(self._pool_depth_quote * self._ratio_now())

    async def _update_depth_from_balances(self, meta: PoolMeta) -> None:
        """Fallback depth: pool's quote-token balance / 2 (v2/v3 only)."""
        if meta.kind == "v4" or not meta.quote_token or not meta.pool:
            return
        try:
            raw = await erc20_balance(self._ensure_rpc(), meta.quote_token,
                                      meta.pool)
            self._pool_depth_fallback = float(
                format_units(raw, meta.quote_decimals)) / 2.0
            self._recompute_depth()
        except Exception as e:
            logger.debug("[EvmTape] depth balance read failed: %s", e)

    async def _refresh_market_snapshot(self) -> None:
        """Refresh mcap/liquidity/quote & native USD rates (cached ~60s)."""
        from .discovery import (
            STABLE_SYMBOLS, fetch_ds_pair, native_usd_price,
            pair_quote_usd, token_usd_price,
        )
        pool = str(self.token_info.get("pair_address")
                   or self.token_info.get("pool")
                   or self.token_info.get("mint") or "")
        pair = None
        if pool:
            try:
                pair = await fetch_ds_pair(self.cfg, pool)
            except Exception as e:
                logger.debug("[EvmTape] DS refresh failed: %s", e)
        if pair:
            base_addr = str((pair.get("baseToken") or {}).get("address") or "").lower()
            pair_addr = str(pair.get("pairAddress") or "").lower()
            mint = str(self.token_info.get("mint") or "").lower()
            my_pool = str(self.token_info.get("pair_address")
                          or self.token_info.get("pool") or "").lower()
            if mint and base_addr and base_addr != mint:
                pair = None
        if pair:
            mcap = float(pair.get("marketCap") or pair.get("fdv") or 0.0)
            if mcap > 0:
                self._market_cap_usd = mcap
            pair_addr = str(pair.get("pairAddress") or "").lower()
            my_pool = str(self.token_info.get("pair_address")
                          or self.token_info.get("pool") or "").lower()
            # Only trust pool liquidity when the DS pair is actually OUR pool
            # (DS falls back to the token's deepest/other pool when a v4 pool
            # id is not indexed, which produced a fake 99.999% depth collapse
            # and terminated O via the pool-drain guard).
            if not pair_addr or not my_pool or pair_addr == my_pool:
                liq = float(((pair.get("liquidity") or {}).get("usd")) or 0.0)
                if liq > 0:
                    self._liquidity_usd = liq
            qusd = pair_quote_usd(pair)
            if qusd > 0:
                self._quote_usd = qusd
                if self._quote_is_native:
                    self._native_usd = qusd
            if self._quote_is_native:
                self._recompute_depth()
                return
        if not self._quote_is_native:
            q_addr = str(self.token_info.get("quote_token")
                         or getattr(self.cfg, "wrapped_native", "") or "")
            q_sym = self._quote_symbol.upper()
            if self._quote_usd <= 0:
                if q_sym in STABLE_SYMBOLS:
                    self._quote_usd = 1.0
                elif q_addr:
                    try:
                        got = await token_usd_price(self.cfg, q_addr, q_sym)
                        if got > 0:
                            self._quote_usd = float(got)
                    except Exception:
                        pass
            try:
                nusd = await native_usd_price(self.cfg)
                if nusd > 0:
                    self._native_usd = float(nusd)
            except Exception:
                pass
            self._recompute_depth()
            return
        # Native-quote pool with no DS pair: try Gecko pool metadata.
        if self.gecko_client is not None and pool:
            try:
                payload = await self.gecko_client.get(
                    f"/networks/{self.cfg.network}/pools/{pool}")
                attrs = (((payload or {}).get("data") or {}).get("attributes")
                         or {})
                fdv = float(attrs.get("fdv_usd") or 0.0)
                if fdv > 0:
                    self._market_cap_usd = fdv
                liq = float(attrs.get("reserve_in_usd") or 0.0)
                if liq > 0:
                    self._liquidity_usd = liq
                self._recompute_depth()
            except Exception as e:
                logger.debug("[EvmTape] gecko refresh failed: %s", e)

    async def _refresh_loop(self) -> None:
        try:
            while not self._stop:
                await asyncio.sleep(self.ds_refresh_seconds)
                if self._stop:
                    break
                try:
                    await self._refresh_market_snapshot()
                except Exception as e:
                    logger.debug("[EvmTape] refresh error: %s", e)
        except asyncio.CancelledError:
            raise

    # ── log helpers ─────────────────────────────────────────────────────
    def _log_filter(self, meta: PoolMeta) -> tuple[str, list]:
        return swap_log_filter(self.cfg, meta)

    async def _block_ts(self, block_number: int) -> float:
        num = int(block_number)
        if num in self._block_ts_cache:
            return self._block_ts_cache[num]
        ts = 0.0
        try:
            ts = float(await self._ensure_rpc().block_timestamp(num))
        except Exception:
            ts = 0.0
        if ts <= 0:
            ts = time.time()
        self._block_ts_cache[num] = ts
        return ts

    # ── stream ──────────────────────────────────────────────────────────
    async def stream(self):
        """Yield normalised trades from the pool's swap logs until stopped."""
        self._stop = False
        rpc = self._ensure_rpc()
        meta = await self._ensure_meta()
        ratio = await self._ensure_rates()
        if ratio is None:
            raise RuntimeError("evm_rate_unavailable")
        self._recompute_depth()
        if self._pool_depth_quote <= 0 and meta.kind != "v4" \
                and self._liquidity_usd <= 0:
            await self._update_depth_from_balances(meta)
        refresh_task = asyncio.create_task(self._refresh_loop())
        try:
            if self._last_block is None:
                latest = int(await rpc.block_number())
                tip = max(0, latest - self.confirmations)
                self._last_block = tip - 1
            address, topics = self._log_filter(meta)
            _cfg_cap = int(getattr(self.cfg, "max_log_range_blocks", 0) or 0)
            block_range = (min(MAX_BLOCK_RANGE, _cfg_cap)
                           if _cfg_cap > 0 else MAX_BLOCK_RANGE)
            while not self._stop:
                try:
                    latest = int(await rpc.block_number())
                    tip = latest - self.confirmations
                    if tip <= self._last_block:
                        await asyncio.sleep(self.poll_seconds)
                        continue
                    cursor = self._last_block + 1
                    while cursor <= tip and not self._stop:
                        end = min(cursor + block_range - 1, tip)
                        logs = await rpc.get_logs(address, topics, cursor, end)
                        rows = []
                        for log in logs or []:
                            if not isinstance(log, dict) or log.get("removed"):
                                continue
                            decoded = decode_swap_log(meta, log)
                            if not decoded:
                                continue
                            txh = str(decoded.get("tx_hash") or "").lower()
                            key = (txh, int(decoded.get("log_index") or 0))
                            if key in self._seen:
                                continue
                            self._seen.add(key)
                            rows.append(decoded)
                        rows.sort(key=lambda r: (int(r.get("block_number") or 0),
                                                 int(r.get("log_index") or 0)))
                        # Batch-fetch timestamps for every new block in this
                        # chunk in one request (RH blocks are ~0.1 s; one
                        # getBlock per block per session tripped its 429).
                        missing = sorted({
                            int(r.get("block_number") or 0) for r in rows
                            if int(r.get("block_number") or 0) > 0
                            and int(r.get("block_number") or 0) not in self._block_ts_cache
                        })
                        if missing:
                            got = await _block_ts_map(rpc, missing)
                            self._block_ts_cache.update(got)
                        for decoded in rows:
                            if self._stop:
                                break
                            conv = self._ratio_now()
                            if conv <= 0:
                                raise RuntimeError("evm_rate_unavailable")
                            bn = int(decoded.get("block_number") or cursor)
                            ts = self._block_ts_cache.get(bn)
                            if ts is None:
                                ts = await self._block_ts(bn)
                            # Use the swap event's indexed sender/recipient
                            # rather than one eth_getTransactionByHash per
                            # swap: free RPCs cap at 1200 req/60s and the
                            # per-swap lookup starved multi-session tapes
                            # (429 storms → sparse candles).
                            trader = str(decoded.get("trader") or "")
                            yield {
                                "mint": str(self.token_info.get("mint")
                                            or meta.base_token),
                                "tx_type": decoded["tx_type"],
                                # canonical native units (quote_amount * ratio)
                                "sol_amount": float(decoded["quote_amount"]) * conv,
                                "token_amount": float(decoded["base_amount"]),
                                # canonical native per base token
                                "price": float(decoded["price"]) * conv,
                                "timestamp": float(ts),
                                "trader": trader,
                                "tx_hash": str(decoded.get("tx_hash") or ""),
                                "market_cap_usd": float(self._market_cap_usd),
                                "market_cap_sol": 0.0,
                                "pool_sol": self._pool_depth_native(),
                                "synthetic": False,
                            }
                        self._last_block = end
                        cursor = end + 1
                    if tip <= self._last_block:
                        await asyncio.sleep(self.poll_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {e}"
                    logger.warning("[EvmTape] poll error: %s", e)
                    msg = str(e)
                    rate_limited = ("429" in msg or "Too Many" in msg
                                    or "rate limit" in msg.lower())
                    await asyncio.sleep(4.0 if rate_limited else
                                        min(5.0, max(self.poll_seconds, 1.0)))
        finally:
            refresh_task.cancel()
            try:
                await refresh_task
            except (asyncio.CancelledError, Exception):
                pass
            if self._owns_rpc:
                try:
                    await rpc.close()
                except Exception:
                    pass


async def pool_history_candles(cfg, pool_address: str, gecko_client,
                               lookback_seconds: float, before_ts: float,
                               native_usd: Optional[float] = None) -> list[dict]:
    """Fetch GeckoTerminal minute OHLCV bars covering a pre-session window.

    Bars are returned oldest→newest as candle dicts
    ``{time, open, high, low, close, volume, buy_volume, sell_volume,
    pool_sol, market_cap_usd}`` with ``time`` in unix seconds and strictly
    ``lower <= time < before_ts``.  Gecko's OHLCV values are USD-denominated;
    when ``native_usd`` is known (given, or fetched via the cached
    DexScreener native-token lookup) prices and volumes are divided by it so
    historical candles use the SAME canonical native price/volume units as
    the live tape.  Bars have no buy/sell split (volume is split 50/50) and
    no per-bar liquidity/mcap (left 0).
    """
    if native_usd is None:
        try:
            from .discovery import native_usd_price
            native_usd = float(await native_usd_price(cfg))
        except Exception:
            native_usd = 0.0
    scale = float(native_usd) if native_usd and float(native_usd) > 0 else 0.0
    before = int(float(before_ts))
    lookback = max(0.0, float(lookback_seconds or 0.0))
    lower = int(math.ceil(before - lookback)) if lookback > 0 else 0
    bars: dict[int, dict] = {}
    cursor = before
    if lookback > 0:
        max_pages = max(1, int(math.ceil((before - lower) / 1000.0)) + 2)
    else:
        max_pages = 10
    max_pages = min(max_pages, 50)
    for _ in range(max_pages):
        if cursor <= lower:
            break
        rows = None
        for attempt in range(3):
            try:
                rows = await gecko_client.pool_ohlcv(
                    pool_address, "minute", aggregate=1, limit=1000,
                    before_timestamp=cursor)
            except Exception as e:
                logger.debug("[EvmTape] pool_ohlcv failed: %s", e)
                rows = None
            if rows:
                break
            status = int(getattr(gecko_client, "last_status", 0) or 0)
            if attempt >= 2 or status not in (0, 429, 500, 502, 503, 504):
                break
            # GeckoPulseClient holds a 45 s 429 backoff; retry AFTER it
            # expires (earlier retries would just bounce off the backoff).
            wait = 48.0 if status == 429 else 4.0 * (attempt + 1)
            logger.info(
                "[EvmTape] pool_ohlcv HTTP %s — retry %d/2 in %.0fs",
                status, attempt + 1, wait)
            await asyncio.sleep(wait)
        if not rows:
            break
        oldest = None
        for row in rows:
            try:
                ts = int(row[0])
                o, h, l, c = (float(row[1]), float(row[2]),
                              float(row[3]), float(row[4]))
                vol = float(row[5]) if len(row) > 5 else 0.0
            except (TypeError, ValueError, IndexError):
                continue
            if ts >= before or (lookback > 0 and ts < lower):
                continue
            if o <= 0 or c <= 0:
                continue
            if oldest is None or ts < oldest:
                oldest = ts
            if ts not in bars:
                if scale > 0:
                    o, h, l, c = o / scale, h / scale, l / scale, c / scale
                    vol = vol / scale
                half = vol * 0.5
                bars[ts] = {
                    "time": ts, "open": o, "high": h, "low": l, "close": c,
                    "volume": vol,
                    "buy_volume": half, "sell_volume": vol - half,
                    "pool_sol": 0.0, "market_cap_usd": 0.0,
                }
        if oldest is None:
            break
        if lower > 0 and oldest <= lower:
            break
        if oldest >= cursor:
            break
        cursor = oldest
    return [bars[t] for t in sorted(bars)]


async def _block_ts_map(rpc, blocks: list[int]) -> dict[int, float]:
    """Fetch block timestamps, batching when the RPC client supports it."""
    out: dict[int, float] = {}
    blocks = sorted({int(b) for b in blocks})
    if not blocks:
        return out
    batch = getattr(rpc, "batch", None)
    if callable(batch):
        for i in range(0, len(blocks), 100):
            part = blocks[i:i + 100]
            try:
                res = await batch(
                    [("eth_getBlockByNumber", [hex(b), False]) for b in part])
            except Exception:
                res = []
            for b, block in zip(part, res or []):
                if isinstance(block, dict) and block.get("timestamp"):
                    try:
                        out[b] = float(int(str(block["timestamp"]), 16))
                    except (TypeError, ValueError):
                        pass
    for b in blocks:
        if b in out:
            continue
        try:
            ts = float(await rpc.block_timestamp(b))
            if ts > 0:
                out[b] = ts
        except Exception:
            pass
    return out


async def pool_history_candles_onchain(
        cfg, token_info: dict, rpc, before_ts: float,
        lookback_seconds: float, *, max_chunks: int = 30,
        chunk_blocks: int = 1000, target_seconds: int = 120) -> list[dict]:
    """Reconstruct 1 s candles from on-chain swap logs (fresh-pool history).

    GeckoTerminal minute OHLCV has <20 bars for a pool younger than ~20 min,
    which makes the live mint-history calibration requirement fail closed.
    On-chain Swap logs carry every executed swap back to pool creation, so
    a fresh pool with ≥20 active seconds can be calibrated immediately from
    its own tape.  Only candles strictly before ``before_ts`` are returned.
    """
    ti = dict(token_info or {})
    if not rpc or not (ti.get("pair_address") or ti.get("pool")):
        return []
    helper = EvmTapeClient(cfg, ti, rpc=rpc)
    try:
        meta = await helper._ensure_meta()
        ratio = await helper._ensure_rates()
    except Exception as e:
        logger.debug("[EvmTape] onchain history meta/rates failed: %s", e)
        return []
    if not meta or not ratio or float(ratio) <= 0:
        return []
    address, topics = swap_log_filter(cfg, meta)
    before = float(before_ts)
    lookback = max(1.0, float(lookback_seconds or 0.0))
    lower = before - lookback
    try:
        latest = int(await rpc.block_number())
    except Exception:
        return []
    min_block = max(0, latest - max_chunks * chunk_blocks)
    end = latest
    trades: list[dict] = []
    seen: set[tuple[str, int]] = set()
    cur_chunk = max(100, int(chunk_blocks))
    _cap = int(getattr(cfg, "max_log_range_blocks", 0) or 0)
    if _cap > 0:
        cur_chunk = min(cur_chunk, _cap)
    chunks_used = 0
    while end >= min_block and chunks_used < max_chunks:
        start = max(min_block, end - cur_chunk + 1)
        try:
            logs = await rpc.get_logs(address, topics, start, end)
        except Exception as e:
            msg = str(e).lower()
            # Provider log-cap (e.g. RH 10k matches, archive range limits):
            # narrow the range and retry a few times before giving up.
            if cur_chunk > 125 and chunks_used < max_chunks:
                cur_chunk = max(100, cur_chunk // 4)
                continue
            logger.debug("[EvmTape] onchain history getLogs failed: %s", e)
            break
        chunks_used += 1
        logs = list(logs or [])
        if logs:
            bns = []
            for lg in logs:
                if not isinstance(lg, dict):
                    continue
                try:
                    bns.append(int(str(lg.get("blockNumber") or "0x0"), 16))
                except (TypeError, ValueError):
                    continue
            ts_map = await _block_ts_map(rpc, bns)
            for lg in logs:
                if not isinstance(lg, dict) or lg.get("removed"):
                    continue
                tr = decode_swap_log(meta, lg)
                if not tr:
                    continue
                txh = str(tr.get("tx_hash") or "").lower()
                key = (txh, int(tr.get("log_index") or 0))
                if key in seen:
                    continue
                try:
                    bn = int(tr.get("block_number") or 0)
                except (TypeError, ValueError):
                    bn = 0
                ts = ts_map.get(bn)
                if ts is None or ts >= before or ts < lower:
                    continue
                seen.add(key)
                trades.append({
                    "ts": float(ts),
                    "bn": bn,
                    "li": int(tr.get("log_index") or 0),
                    "tx_type": str(tr.get("tx_type") or ""),
                    "price": float(tr.get("price") or 0.0) * float(ratio),
                    "vol": float(tr.get("quote_amount") or 0.0) * float(ratio),
                })
            if len({int(t["ts"]) for t in trades}) >= int(target_seconds):
                break
            # If the whole chunk predates the lookback window, stop scanning.
            if ts_map and min(ts_map.values()) < lower:
                break
        end = start - 1
        cur_chunk = max(100, int(chunk_blocks))
    if not trades:
        return []
    trades.sort(key=lambda t: (t["ts"], t["bn"], t["li"]))
    bars: dict[int, dict] = {}
    for t in trades:
        sec = int(t["ts"])
        p = float(t["price"])
        vol = max(0.0, float(t["vol"]))
        if p <= 0:
            continue
        b = bars.get(sec)
        if b is None:
            half = vol * 0.5
            buy_v = vol if t["tx_type"] == "buy" else (0.0 if t["tx_type"] == "sell" else half)
            sell_v = vol - buy_v if t["tx_type"] in ("buy", "sell") else half
            bars[sec] = {
                "time": sec, "open": p, "high": p, "low": p, "close": p,
                "volume": vol, "buy_volume": buy_v, "sell_volume": sell_v,
                "pool_sol": 0.0, "market_cap_usd": 0.0,
            }
        else:
            b["high"] = max(b["high"], p)
            b["low"] = min(b["low"], p)
            b["close"] = p
            b["volume"] += vol
            if t["tx_type"] == "buy":
                b["buy_volume"] += vol
            elif t["tx_type"] == "sell":
                b["sell_volume"] += vol
            else:
                b["buy_volume"] += vol * 0.5
                b["sell_volume"] += vol * 0.5
    return [bars[t] for t in sorted(bars)]


__all__ = ["EvmTapeClient", "pool_history_candles",
           "pool_history_candles_onchain", "MAX_BLOCK_RANGE"]
