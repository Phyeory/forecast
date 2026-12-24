"""On-chain Uniswap v4 PoolManager discovery and rolling pool metrics.

When ``EvmMarketConfig.onchain_v4_watch`` is enabled, the shared EVM adapter
watches ``Initialize`` logs from the singleton PoolManager to learn fresh
pools at block speed and aggregates recent ``Swap`` logs into the same
canonical metrics shape used by GeckoTerminal/DexScreener discovery.

Everything here is shared EVM toolkit code: no per-market assumptions beyond
:class:`EvmMarketConfig`.  The watch map is in-memory; nothing is persisted.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Optional

from ..base import MarketPool
from .dex import (
    TOPIC_V4_INITIALIZE, TOPIC_V4_SWAP, PoolMeta,
    decode_initialize_log, decode_string, decode_swap_log, encode_call,
    erc20_info, erc20_name, format_units, price_from_sqrt_price_x96,
)
from .discovery import STABLE_SYMBOLS, native_usd_price, token_usd_price
from .rpc import decode_abi

logger = logging.getLogger("markets.evm.v4_watch")

ZERO_ADDRESS = "0x" + "00" * 20
WATCH_WINDOW_S = 7200.0          # revisit fresh pools for 2 h
WINDOW_5M_S = 300.0
WINDOW_1H_S = 3600.0
MAX_LOG_CAP = 10_000             # provider eth_getLogs result cap
MAX_WATCH_POOLS = 120
MAX_BLOCK_TS_CACHE = 5000
SWAP_POOL_ID_CHUNK = 40
TOKEN_BATCH_SIZE = 8             # tokens per JSON-RPC batch (4 calls each)
BLOCK_BATCH_SIZE = 20            # blocks per batch (RH caps big batches)
RPC_BATCH_CONCURRENCY = 6        # parallel JSON-RPC batches (public nodes ~1 s each)
TX_SENDER_BATCH = 20
MAX_TX_SENDER_LOOKUPS = 300
INIT_FALLBACK_BLOCKS = 50_000
SWAP_FALLBACK_BLOCKS = 50_000

_NATIVE_QUOTE_SYMBOLS = ("WETH", "WBNB")


def _addr(value) -> str:
    return str(value or "").strip().lower()


def _int(v, default: int = 0) -> int:
    if v is None:
        return default
    if isinstance(v, int):
        return v
    try:
        s = str(v).strip()
        return int(s, 16) if s.startswith(("0x", "0X")) else int(s)
    except (TypeError, ValueError):
        return default


def _block_number(log: dict, default: int = 0) -> int:
    return _int(log.get("blockNumber", log.get("block_number")), default)


def _log_index(log: dict) -> int:
    return _int(log.get("logIndex", log.get("log_index")), 0)


def normalize_pool_id(pool_id) -> str:
    s = str(pool_id or "").strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) != 64:
        return ""
    try:
        int(s, 16)
    except ValueError:
        return ""
    return "0x" + s


def pad_topic_address(address) -> str:
    a = _addr(address)
    if a.startswith("0x"):
        a = a[2:]
    return "0x" + a.rjust(64, "0")


def _topic_pool_id(pool_id: str) -> str:
    return normalize_pool_id(pool_id)


def v4_dex_id(cfg) -> str:
    """Configured Uniswap-v4 Gecko/DexScreener dex id for this market."""
    dex_ids = tuple(getattr(cfg, "dex_ids", ()) or ())
    routers = dict(getattr(cfg, "routers", None) or {})
    for dex in dex_ids:
        spec = routers.get(dex) or {}
        if ("v4" in str(dex).lower()
                or bool(spec.get("v4"))
                or str(spec.get("kind") or "").lower() == "v4"):
            return str(dex)
    for dex, spec in routers.items():
        if isinstance(spec, dict) and (
                bool(spec.get("v4"))
                or str(spec.get("kind") or "").lower() == "v4"):
            return str(dex)
    return str(dex_ids[0]) if dex_ids else "uniswap-v4"


def _wrapped_quote_symbol(cfg) -> str:
    native = str(getattr(cfg, "native_symbol", "") or "").strip()
    wrapped = str(getattr(cfg, "wrapped_native", "") or "").strip()
    for sym in (getattr(cfg, "quote_symbols", ()) or ()):
        s = str(sym or "").strip()
        up = s.upper()
        if up in _NATIVE_QUOTE_SYMBOLS or (native and up == native.upper()):
            return s
    q = str(getattr(cfg, "quote_symbol", "") or "").strip()
    if q:
        return q
    if wrapped:
        return native or "WETH"
    return native or (str((getattr(cfg, "quote_symbols", ()) or ("WETH",))[0]))


def quote_address_map(cfg) -> dict[str, str]:
    """Address (lower) -> quote symbol map (wrapped native + optional cfg)."""
    out: dict[str, str] = {}
    wrapped = _addr(getattr(cfg, "wrapped_native", ""))
    if len(wrapped) == 42:
        out[wrapped] = _wrapped_quote_symbol(cfg)
    for k, v in (getattr(cfg, "quote_token_addresses", None) or {}).items():
        ks = str(k or "").strip()
        vs = str(v or "").strip()
        if ks.lower().startswith("0x") and len(ks) == 42:
            addr, sym = ks.lower(), vs
        else:
            addr, sym = vs.lower(), ks
        if len(addr) == 42 and sym:
            out[addr] = sym
    return out


def _quote_symbol_set(cfg) -> set[str]:
    covered = {
        str(s).strip().upper()
        for s in (getattr(cfg, "quote_symbols", ()) or ())
        if str(s).strip()
    }
    covered |= set(STABLE_SYMBOLS)
    for sym in (getattr(cfg, "native_symbol", ""),
                getattr(cfg, "quote_symbol", ""),
                _wrapped_quote_symbol(cfg)):
        s = str(sym or "").strip().upper()
        if s:
            covered.add(s)
    return covered


async def _block_timestamps(rpc, blocks, cache: dict[int, float]) -> dict[int, float]:
    """Batch-fetch block timestamps for ``blocks``, filling ``cache``."""
    out: dict[int, float] = {}
    wanted = sorted({int(b) for b in blocks if int(b) > 0})
    missing = [b for b in wanted if b not in cache]
    if missing:
        batch = getattr(rpc, "batch", None)
        if callable(batch):
            parts = [missing[i:i + BLOCK_BATCH_SIZE]
                     for i in range(0, len(missing), BLOCK_BATCH_SIZE)]
            sem = asyncio.Semaphore(RPC_BATCH_CONCURRENCY)

            async def _one(part):
                async with sem:
                    try:
                        res = await batch(
                            [("eth_getBlockByNumber", [hex(b), False])
                             for b in part])
                    except Exception:
                        res = []
                    rows = []
                    for b, blk in zip(part, res or []):
                        if isinstance(blk, dict) and blk.get("timestamp") is not None:
                            ts = float(_int(blk.get("timestamp"), 0))
                            if ts > 0:
                                rows.append((b, ts))
                    return rows

            for res in await asyncio.gather(
                    *[_one(part) for part in parts], return_exceptions=True):
                if isinstance(res, list):
                    for b, ts in res:
                        out[b] = ts
        for b in missing:
            if b in out:
                continue
            try:
                ts = float(await rpc.block_timestamp(b))
                if ts > 0:
                    out[b] = ts
            except Exception:
                pass
        for b, ts in out.items():
            cache[b] = ts
        if len(cache) > MAX_BLOCK_TS_CACHE:
            for b in list(cache.keys())[:len(cache) - MAX_BLOCK_TS_CACHE]:
                cache.pop(b, None)
    for b in wanted:
        if b in cache:
            out[b] = cache[b]
    return out


async def get_logs_adaptive(rpc, address, topics, from_block: int,
                            to_block: int, *, initial_span: Optional[int] = None,
                            max_logs: int = MAX_LOG_CAP,
                            max_span: int = 0) -> list[dict]:
    """Eth_getLogs over a range with adaptive chunking + provider cap handling.

    Providers vary wildly (RH accepts wide ranges; others reject ranges or cap
    results at 10k logs).  Start with one wide request when allowed, then
    shrink the span by 4x on an error or on a capped result and retry.  When
    a single block still fails repeatedly, abort the scan (returning any
    partial rows) instead of walking thousands of blocks one call at a time.
    """
    start = max(0, int(from_block))
    end_all = int(to_block)
    if end_all < start:
        return []
    total = end_all - start + 1
    span = max(1, min(int(initial_span or total), total))
    max_span = int(max_span or 0)
    if max_span > 0:
        span = min(span, max_span)
    cur = start
    out: list[dict] = []
    single_fail = 0
    while cur <= end_all:
        end = min(cur + span - 1, end_all)
        try:
            logs = await rpc.get_logs(address, topics, cur, end)
            single_fail = 0
        except Exception as e:
            if span > 1:
                span = max(1, span // 4)
                continue
            single_fail += 1
            logger.debug("[V4Watch] getLogs failed at block %s: %s", cur, e)
            if single_fail >= 4:
                break
            cur = end + 1
            continue
        logs = [x for x in (logs or []) if isinstance(x, dict)]
        if len(logs) >= max_logs and span > 1:
            span = max(1, span // 4)
            continue
        out.extend(logs)
        cur = end + 1
    return out


async def _prefetch_token_metadata(rpc, tokens, cache: dict[str, dict]) -> None:
    """Batch/cache ERC-20 decimals/symbol/name/totalSupply for ``tokens``."""
    wanted = []
    for t in tokens or ():
        a = _addr(t)
        if (len(a) == 42 and a != ZERO_ADDRESS and a not in cache
                and a not in wanted):
            wanted.append(a)
    if not wanted:
        return
    batch = getattr(rpc, "batch", None)
    pending: list[str] = []
    if callable(batch):
        parts = [wanted[i:i + TOKEN_BATCH_SIZE]
                 for i in range(0, len(wanted), TOKEN_BATCH_SIZE)]
        sem = asyncio.Semaphore(RPC_BATCH_CONCURRENCY)

        async def _one(part):
            async with sem:
                calls = []
                order = []
                for tok in part:
                    for sig, field in (("decimals()", "decimals"),
                                       ("symbol()", "symbol"),
                                       ("totalSupply()", "total_supply"),
                                       ("name()", "name")):
                        calls.append(("eth_call", [
                            {"to": tok, "data": encode_call(sig)}, "latest"]))
                        order.append((tok, field))
                try:
                    res = await batch(calls)
                except Exception:
                    res = None
                if not isinstance(res, list) or len(res) != len(calls):
                    return list(part)
                rows: dict[str, dict] = {tok: {} for tok in part}
                for (tok, field), raw in zip(order, res):
                    try:
                        if field == "decimals":
                            vals = decode_abi(["uint8"], raw)
                            if vals:
                                rows[tok]["decimals"] = int(vals[0])
                        elif field == "total_supply":
                            vals = decode_abi(["uint256"], raw)
                            if vals:
                                rows[tok]["total_supply"] = int(vals[0])
                        else:
                            rows[tok][field] = decode_string(raw)
                    except Exception:
                        continue
                failed: list[str] = []
                for tok in part:
                    row = rows.get(tok) or {}
                    if row.get("decimals") is None:
                        failed.append(tok)
                        continue
                    info = {
                        "decimals": int(row["decimals"]),
                        "symbol": str(row.get("symbol") or ""),
                        "name": str(row.get("name") or ""),
                        "total_supply": int(row.get("total_supply") or 0),
                    }
                    cache[tok] = info
                    # Populate dex's own cache so later erc20_info calls are free.
                    erc_cache = getattr(rpc, "_erc20_info_cache", None)
                    if isinstance(erc_cache, dict):
                        erc_cache[tok] = {
                            "decimals": info["decimals"],
                            "symbol": info["symbol"],
                            "total_supply": info["total_supply"],
                        }
                    name_cache = getattr(rpc, "_erc20_name_cache", None)
                    if isinstance(name_cache, dict):
                        name_cache[tok] = info["name"]
                return failed

        for res in await asyncio.gather(
                *[_one(part) for part in parts], return_exceptions=True):
            if isinstance(res, list):
                pending.extend(res)
    else:
        pending = wanted

    if pending:
        sem = asyncio.Semaphore(8)

        async def _one(tok: str):
            async with sem:
                info = {"decimals": 18, "symbol": "", "name": "",
                        "total_supply": 0}
                try:
                    raw = await erc20_info(rpc, tok)
                    info["decimals"] = int(raw.get("decimals", 18))
                    info["symbol"] = str(raw.get("symbol") or "")
                    info["total_supply"] = int(raw.get("total_supply") or 0)
                except Exception as e:
                    logger.debug("[V4Watch] token info failed %s: %s", tok, e)
                try:
                    info["name"] = await erc20_name(rpc, tok)
                except Exception:
                    pass
                cache[tok] = info

        await asyncio.gather(*[_one(t) for t in pending])


async def _prefetch_tx_senders(rpc, tx_hashes) -> dict[str, str]:
    """Best-effort batched tx.from lookup (never one call per swap)."""
    hashes = []
    for h in tx_hashes or ():
        hh = str(h or "").strip().lower()
        if hh and hh not in hashes:
            hashes.append(hh)
    if not hashes:
        return {}
    batch = getattr(rpc, "batch", None)
    if not callable(batch):
        return {}
    out: dict[str, str] = {}
    sample = hashes[:MAX_TX_SENDER_LOOKUPS]
    parts = [sample[i:i + TX_SENDER_BATCH]
             for i in range(0, len(sample), TX_SENDER_BATCH)]
    sem = asyncio.Semaphore(RPC_BATCH_CONCURRENCY)

    async def _one(part):
        async with sem:
            try:
                res = await batch(
                    [("eth_getTransactionByHash", [h]) for h in part])
            except Exception:
                return []
            rows: list[tuple[str, str]] = []
            for h, tx in zip(part, res or []):
                if isinstance(tx, dict) and tx.get("from"):
                    rows.append((h, str(tx["from"]).lower()))
            return rows

    for res in await asyncio.gather(
            *[_one(part) for part in parts], return_exceptions=True):
        if isinstance(res, list):
            for h, sender in res:
                out[h] = sender
    return out


def estimate_liquidity_usd(entry: dict, sqrt_price_x96, liquidity_L,
                           quote_usd: float, native_usd: float) -> tuple[float, float]:
    """Virtual-reserve depth from the last swap's sqrtPriceX96 + liquidity L.

    For a concentrated position at price sqrtP = sqrt(token1_raw/token0_raw),
    the virtual reserves are x0 = L / sqrtP (token0 raw) and
    x1 = L * sqrtP (token1 raw).  The pool's quote-side reserve is whichever
    side is the quote asset; total pool value (both sides) is twice that
    reserve's USD value.
    """
    try:
        L = int(liquidity_L or 0)
        sqrt_i = int(sqrt_price_x96 or 0)
    except (TypeError, ValueError):
        return 0.0, 0.0
    if L <= 0 or sqrt_i <= 0 or quote_usd <= 0:
        return 0.0, 0.0
    sqrtp = float(sqrt_i) / float(2 ** 96)
    if sqrtp <= 0:
        return 0.0, 0.0
    d0 = int(entry.get("token0_decimals", 18))
    d1 = int(entry.get("token1_decimals", 18))
    if entry.get("base_is_token0"):
        # quote is token1
        quote_reserve = float(L) * sqrtp / (10.0 ** d1)
    else:
        # base is token1, quote is token0
        quote_reserve = float(L) / sqrtp / (10.0 ** d0)
    liq_usd = 2.0 * quote_reserve * float(quote_usd)
    liq_native = liq_usd / native_usd if native_usd > 0 else 0.0
    return liq_usd, liq_native


def aggregate_watch_metrics(entry: dict, swaps: list[dict], *,
                            ref_ts: float, quote_usd: float,
                            native_usd: float,
                            sender_by_hash: Optional[dict] = None) -> dict:
    """Aggregate decoded v4 swap records into 5m/1h rolling pool metrics."""
    sender_by_hash = sender_by_hash or {}
    qusd = float(quote_usd or 0.0)
    nusd = float(native_usd or 0.0)
    is_native = bool(entry.get("quote_is_native"))
    if is_native:
        qusd = qusd or nusd
        nusd = nusd or qusd
    ratio = 1.0 if is_native else (
        (qusd / nusd) if (qusd > 0 and nusd > 0) else 0.0)

    rows = []
    for s in swaps or []:
        if not isinstance(s, dict):
            continue
        try:
            ts = float(s.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        rows.append(s)
    rows.sort(key=lambda s: (float(s.get("ts") or 0.0),
                             int(s.get("block_number") or 0),
                             int(s.get("log_index") or 0)))

    def _window(seconds: float) -> list[dict]:
        lo = float(ref_ts) - float(seconds)
        return [s for s in rows
                if lo <= float(s.get("ts") or 0.0) <= float(ref_ts)]

    def _volumes(win: list[dict]) -> tuple[float, float]:
        quote_sum = sum(float(s.get("quote_amount") or 0.0) for s in win)
        vol_native = quote_sum * ratio if ratio > 0 else (
            quote_sum if is_native else 0.0)
        vol_usd = quote_sum * qusd if qusd > 0 else (
            vol_native * nusd if nusd > 0 else 0.0)
        return float(vol_native), float(vol_usd)

    def _unique_traders(win: list[dict]) -> int:
        seen: set[str] = set()
        for s in win:
            h = str(s.get("tx_hash") or "").strip().lower()
            key = (sender_by_hash.get(h) or str(s.get("trader") or "").lower()
                   or h)
            if key:
                seen.add(key)
        return len(seen)

    def _price_change(win: list[dict]) -> float:
        if len(win) < 2:
            return 0.0
        ordered = sorted(win, key=lambda s: (
            float(s.get("ts") or 0.0),
            int(s.get("block_number") or 0),
            int(s.get("log_index") or 0)))
        first = float(ordered[0].get("price_quote") or 0.0)
        last = float(ordered[-1].get("price_quote") or 0.0)
        if first <= 0 or last <= 0:
            return 0.0
        return (last - first) / first * 100.0

    win_5m = _window(WINDOW_5M_S)
    win_1h = _window(WINDOW_1H_S)
    vol5_native, vol5_usd = _volumes(win_5m)
    vol1h_native, vol1h_usd = _volumes(win_1h)

    last_swap = rows[-1] if rows else None
    if last_swap is not None:
        price_quote = float(last_swap.get("price_quote") or 0.0)
    else:
        price_quote = float(entry.get("last_price_quote")
                            or entry.get("initial_price_quote") or 0.0)
    if is_native:
        price_native = price_quote
    else:
        price_native = price_quote * ratio if ratio > 0 else 0.0
    price_usd = price_quote * qusd if qusd > 0 else (
        price_native * nusd if nusd > 0 else 0.0)

    sqrt_price = int((last_swap or {}).get("sqrt_price_x96")
                     or entry.get("sqrt_price_x96") or 0)
    liquidity_L = int((last_swap or {}).get("liquidity")
                      or entry.get("liquidity_L") or 0)
    liq_usd, liq_native = estimate_liquidity_usd(
        entry, sqrt_price, liquidity_L, qusd, nusd)

    total_supply = int(entry.get("base_total_supply") or 0)
    base_decimals = int(entry.get("base_decimals", 18))
    supply_human = (float(format_units(total_supply, base_decimals))
                    if total_supply > 0 else 0.0)
    mcap_usd = (price_native * supply_human * nusd
                if (price_native > 0 and supply_human > 0 and nusd > 0)
                else 0.0)

    return {
        "source": "onchain_v4_watch",
        "pool_id": entry.get("pool_id", ""),
        "updated_at": float(ref_ts),
        "price_quote": float(price_quote),
        "price_native": float(price_native),
        "price_usd": float(price_usd),
        # Canonical native units (quote converted via quote_usd/native_usd).
        "volume_5m": float(vol5_native),
        "volume_1h": float(vol1h_native),
        # USD twins for DexScreener-compatible gates / display.
        "volume_usd_5m": float(vol5_usd),
        "volume_usd_1h": float(vol1h_usd),
        "swaps_5m": int(len(win_5m)),
        "swaps_1h": int(len(win_1h)),
        "unique_traders_5m": int(_unique_traders(win_5m)),
        "unique_traders_1h": int(_unique_traders(win_1h)),
        "price_change_5m": float(_price_change(win_5m)),
        "price_change_1h": float(_price_change(win_1h)),
        "market_cap_usd": float(mcap_usd),
        "fdv_usd": float(mcap_usd),
        "liquidity_usd": float(liq_usd),
        "liquidity_native": float(liq_native),
        "total_supply": int(total_supply),
        "total_supply_human": float(supply_human),
        "quote_usd": float(qusd),
        "native_usd": float(nusd),
        "sqrt_price_x96": int(sqrt_price),
        "liquidity_L": int(liquidity_L),
        "last_price_quote": float(price_quote),
        "last_block": int((last_swap or {}).get("block_number") or 0),
    }


def _onchain_metrics_payload(entry: dict, metrics: dict, dex_id: str) -> dict:
    oc = dict(metrics or {})
    oc.update({
        "pool_id": entry.get("pool_id", ""),
        "base_token": entry.get("base_token", ""),
        "quote_token": entry.get("quote_token", ""),
        "base_symbol": entry.get("base_symbol", ""),
        "base_name": entry.get("base_name", ""),
        "base_decimals": int(entry.get("base_decimals", 18)),
        "quote_symbol": entry.get("quote_symbol", ""),
        "quote_decimals": int(entry.get("quote_decimals", 18)),
        "quote_is_native": bool(entry.get("quote_is_native")),
        "fee_tier": entry.get("fee_tier"),
        "tick_spacing": entry.get("tick_spacing"),
        "hooks": entry.get("hooks", ZERO_ADDRESS),
        "created_at": float(entry.get("created_at") or 0.0),
        "created_block": int(entry.get("created_block") or 0),
        "base_is_token0": bool(entry.get("base_is_token0")),
        "currency0": entry.get("currency0", ""),
        "currency1": entry.get("currency1", ""),
        "dex": dex_id,
    })
    return oc


def candidate_from_watch(cfg, entry: dict, metrics: Optional[dict] = None,
                         dex_id: Optional[str] = None) -> MarketPool:
    """Build a MarketPool candidate from a watched v4 pool + metrics."""
    dex = dex_id or v4_dex_id(cfg)
    m = dict(metrics or entry.get("metrics") or {})
    oc = _onchain_metrics_payload(entry, m, dex)
    base_symbol = str(entry.get("base_symbol") or "")
    base_name = str(entry.get("base_name") or "")
    quote_symbol = str(entry.get("quote_symbol") or "")
    name = base_name or (f"{base_symbol} / {quote_symbol}".strip(" /")
                         if base_symbol else "")
    extra = {
        "creation_block": int(entry.get("created_block") or 0),
        "base_is_token0": bool(entry.get("base_is_token0")),
        "currency0": entry.get("currency0", ""),
        "currency1": entry.get("currency1", ""),
        "fee_tier": entry.get("fee_tier"),
        "tick_spacing": entry.get("tick_spacing"),
        "hooks": entry.get("hooks", ZERO_ADDRESS),
        "quote_usd": float(m.get("quote_usd") or 0.0),
        "native_usd": float(m.get("native_usd") or 0.0),
        "price_usd": float(m.get("price_usd") or 0.0),
        "price_native": float(m.get("price_native") or 0.0),
        "_onchain_metrics": oc,
    }
    return MarketPool(
        market=cfg.market_id,
        mint=str(entry.get("base_token") or "").lower(),
        pool=str(entry.get("pool_id") or ""),
        quote_mint=str(entry.get("quote_token") or "").lower(),
        quote_symbol=quote_symbol,
        dex=dex,
        network=str(getattr(cfg, "network", "") or ""),
        created_at=float(entry.get("created_at") or 0.0),
        name=name,
        symbol=base_symbol,
        source="onchain_v4_watch",
        first_seen=float(entry.get("first_seen") or time.time()),
        market_cap_usd=float(m.get("market_cap_usd") or 0.0),
        fdv_usd=float(m.get("fdv_usd") or m.get("market_cap_usd") or 0.0),
        liquidity_usd=float(m.get("liquidity_usd") or 0.0),
        # Autofeed plugin gates compare against *_usd floors (matching
        # DexScreener/Gecko rows); native canonical twins stay in metrics.
        volume_1h=float(m.get("volume_usd_1h") or 0.0),
        volume_5m=float(m.get("volume_usd_5m") or 0.0),
        swaps_1h=int(m.get("swaps_1h") or 0),
        swaps_5m=int(m.get("swaps_5m") or 0),
        unique_traders_1h=int(m.get("unique_traders_1h") or 0),
        price_change_1h=float(m.get("price_change_1h") or 0.0),
        price_change_5m=float(m.get("price_change_5m") or 0.0),
        extra=extra,
    )


def token_info_from_watch(cfg, entry: dict, metrics: Optional[dict] = None,
                          dex_id: Optional[str] = None) -> dict:
    """Build the complete ``resolve()`` token_info dict for a watched pool."""
    dex = dex_id or entry.get("dex") or v4_dex_id(cfg)
    m = dict(metrics or entry.get("metrics") or {})
    base = str(entry.get("base_token") or "").lower()
    quote = str(entry.get("quote_token") or "").lower()
    base_symbol = str(entry.get("base_symbol") or "")
    base_name = str(entry.get("base_name") or "")
    mcap = float(m.get("market_cap_usd") or 0.0)
    return {
        "mint": base,
        "pair_address": str(entry.get("pool_id") or ""),
        "pool": str(entry.get("pool_id") or ""),
        "token_name": base_name,
        "token_symbol": base_symbol,
        "name": base_name,
        "symbol": base_symbol,
        "base_symbol": base_symbol,
        "base_name": base_name,
        "_live_source": "evm_rpc",
        "market": cfg.market_id,
        "chain": cfg.chain,
        "chain_id": cfg.chain_id,
        "network": cfg.network,
        "dex": dex,
        "base_token": base,
        "quote_token": quote,
        "quote_symbol": str(entry.get("quote_symbol") or ""),
        "quote_is_native": bool(entry.get("quote_is_native")),
        "decimals": int(entry.get("base_decimals", 18)),
        "base_decimals": int(entry.get("base_decimals", 18)),
        "quote_decimals": int(entry.get("quote_decimals", 18)),
        "fee_tier": entry.get("fee_tier"),
        "tick_spacing": entry.get("tick_spacing"),
        "hooks": entry.get("hooks", ZERO_ADDRESS),
        "pool_id": str(entry.get("pool_id") or ""),
        "base_is_token0": bool(entry.get("base_is_token0")),
        "currency0": entry.get("currency0", ""),
        "currency1": entry.get("currency1", ""),
        "creation_block": int(entry.get("created_block") or 0),
        "quote_usd": float(m.get("quote_usd") or 0.0),
        "native_usd": float(m.get("native_usd") or 0.0),
        "price_usd": float(m.get("price_usd") or 0.0),
        "price": float(m.get("price_native") or 0.0),
        "market_cap_usd": mcap,
        "fdv_usd": float(m.get("fdv_usd") or mcap),
        "liquidity_usd": float(m.get("liquidity_usd") or 0.0),
        "volume_1h": float(m.get("volume_usd_1h") or 0.0),
        "volume_5m": float(m.get("volume_usd_5m") or 0.0),
        "volume_1h_native": float(m.get("volume_1h") or 0.0),
        "volume_5m_native": float(m.get("volume_5m") or 0.0),
        "swaps_1h": int(m.get("swaps_1h") or 0),
        "swaps_5m": int(m.get("swaps_5m") or 0),
        "unique_traders_1h": int(m.get("unique_traders_1h") or 0),
        "price_change_1h": float(m.get("price_change_1h") or 0.0),
        "price_change_5m": float(m.get("price_change_5m") or 0.0),
        "created_at": float(entry.get("created_at") or 0.0),
        "source": "onchain_v4_watch",
    }


class OnchainV4Watcher:
    """In-memory PoolManager Initialize + Swap log watcher/metrics engine."""

    def __init__(self, cfg, rpc):
        self.cfg = cfg
        self.rpc = rpc
        self.dex_id = v4_dex_id(cfg)
        self.pools: dict[str, dict] = {}
        self._init_cursor: Optional[int] = None
        self._block_ts_cache: dict[int, float] = {}
        self._token_cache: dict[str, dict] = {}
        self._quote_map = quote_address_map(cfg)
        self._quote_symbols = _quote_symbol_set(cfg)
        self._bps = 0.0
        self._bps_at = 0.0
        self.last_error = ""

    # ── lookup / cache helpers ──────────────────────────────────────────
    def get_pool(self, pool_id: str) -> Optional[dict]:
        pid = normalize_pool_id(pool_id)
        return self.pools.get(pid) if pid else None

    def find_by_mint(self, mint: str) -> Optional[dict]:
        m = _addr(mint)
        if not m:
            return None
        for entry in self.pools.values():
            if str(entry.get("base_token") or "").lower() == m:
                return entry
        return None

    def _window_s(self) -> float:
        try:
            v = float(getattr(self.cfg, "onchain_v4_watch_window_s", 0.0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        return v if v > 0 else WATCH_WINDOW_S

    async def _latest_ts(self, latest: int) -> float:
        try:
            ts = await self.rpc.block_timestamp(int(latest))
            if ts and float(ts) > 0:
                self._block_ts_cache[int(latest)] = float(ts)
                return float(ts)
        except Exception:
            pass
        return time.time()

    async def _span_for_seconds(self, seconds: float, latest: int,
                                fallback: int) -> int:
        now = time.time()
        if self._bps > 0 and now - self._bps_at < 300.0:
            return max(100, int(math.ceil(seconds * self._bps * 1.15)) + 50)
        try:
            if int(latest) > 10:
                probe = min(1000, int(latest))
                b1 = await self.rpc.get_block(int(latest))
                b0 = await self.rpc.get_block(int(latest) - probe)
                t1 = _int((b1 or {}).get("timestamp"), 0)
                t0 = _int((b0 or {}).get("timestamp"), 0)
                if t1 > t0 and probe > 0:
                    self._bps = float(probe) / float(t1 - t0)
                    self._bps_at = now
                    return max(100, int(math.ceil(
                        seconds * self._bps * 1.15)) + 50)
        except Exception as e:
            logger.debug("[V4Watch] block rate probe failed: %s", e)
        return max(1, int(fallback))

    # ── Initialize scanning / watch registration ────────────────────────
    async def _scan_initialize(self, latest: int) -> None:
        manager = str(getattr(self.cfg, "pool_manager", "") or "")
        if not manager:
            return
        if self._init_cursor is None:
            span = await self._span_for_seconds(
                self._window_s(), latest, INIT_FALLBACK_BLOCKS)
            from_block = max(0, int(latest) - span)
        else:
            from_block = int(self._init_cursor) + 1
        if from_block > int(latest):
            return
        try:
            logs = await get_logs_adaptive(
                self.rpc, manager, [TOPIC_V4_INITIALIZE], from_block,
                int(latest), initial_span=int(latest) - from_block + 1,
                max_span=int(getattr(self.cfg, "max_log_range_blocks", 0) or 0))
        except Exception as e:
            self.last_error = f"initialize_logs: {e}"
            logger.debug("[V4Watch] Initialize log scan failed: %s", e)
            return
        self._init_cursor = int(latest)
        await self._register_initialize_logs(logs)

    async def _fetch_initialize_logs(self, *, pool_id: Optional[str] = None,
                                     token: Optional[str] = None,
                                     latest: Optional[int] = None) -> None:
        """Targeted Initialize log lookup (poolId / currency topic filters)."""
        manager = str(getattr(self.cfg, "pool_manager", "") or "")
        if not manager:
            return
        latest = int(latest if latest is not None else
                     await self.rpc.block_number())
        span = await self._span_for_seconds(
            self._window_s(), latest, INIT_FALLBACK_BLOCKS)
        from_block = max(0, latest - span)
        logs: list[dict] = []
        try:
            if pool_id:
                pid = normalize_pool_id(pool_id)
                if not pid:
                    return
                logs = await get_logs_adaptive(
                    self.rpc, manager, [TOPIC_V4_INITIALIZE, pid],
                    from_block, latest,
                    initial_span=latest - from_block + 1,
                    max_span=int(getattr(self.cfg, "max_log_range_blocks", 0) or 0))
            elif token:
                pad = pad_topic_address(token)
                for topics in (
                        [TOPIC_V4_INITIALIZE, None, pad, None],
                        [TOPIC_V4_INITIALIZE, None, None, pad]):
                    try:
                        part = await get_logs_adaptive(
                            self.rpc, manager, topics, from_block, latest,
                            initial_span=latest - from_block + 1,
                            max_span=int(getattr(self.cfg, "max_log_range_blocks", 0) or 0))
                    except Exception:
                        part = []
                    logs.extend(part or [])
        except Exception as e:
            self.last_error = f"initialize_targeted: {e}"
            logger.debug("[V4Watch] targeted Initialize fetch failed: %s", e)
            return
        await self._register_initialize_logs(logs)

    async def _register_initialize_logs(self, logs: list[dict]) -> None:
        decoded: list[dict] = []
        seen: set[str] = set()
        for raw in sorted(
                [x for x in (logs or []) if isinstance(x, dict)
                 and not x.get("removed")],
                key=lambda x: (_block_number(x), _log_index(x))):
            row = decode_initialize_log(raw)
            if not row:
                continue
            pid = row["pool_id"]
            if pid in self.pools or pid in seen:
                continue
            seen.add(pid)
            decoded.append(row)
        if not decoded:
            return
        wrapped = _addr(getattr(self.cfg, "wrapped_native", ""))
        # Only quote-paired pool shapes are tradable here; test token pairs
        # (~2/3 of Base Initialize logs) are dropped BEFORE any RPC metadata
        # calls so a 2 h boot scan stays cheap.
        known_quotes = {ZERO_ADDRESS, wrapped} | set(self._quote_map)
        quote_paired: list[dict] = []
        for row in decoded:
            c0, c1 = row["currency0"], row["currency1"]
            e0 = wrapped if (c0 == ZERO_ADDRESS and wrapped) else c0
            e1 = wrapped if (c1 == ZERO_ADDRESS and wrapped) else c1
            if e0 in known_quotes or e1 in known_quotes:
                quote_paired.append(row)
        decoded = quote_paired[-MAX_WATCH_POOLS:]
        if not decoded:
            return
        tokens: list[str] = []
        for row in decoded:
            for c in (row["currency0"], row["currency1"]):
                eff = wrapped if (c == ZERO_ADDRESS and wrapped) else c
                if eff and eff != ZERO_ADDRESS and eff not in tokens:
                    tokens.append(eff)
        await _prefetch_token_metadata(self.rpc, tokens, self._token_cache)
        blocks = [r.get("block_number") or 0 for r in decoded]
        ts_map = await _block_timestamps(
            self.rpc, blocks, self._block_ts_cache)
        for row in decoded:
            pid = row["pool_id"]
            if pid in self.pools:
                continue
            ts = ts_map.get(int(row.get("block_number") or 0), 0.0)
            entry = self._build_entry(row, float(ts or 0.0))
            if entry is None:
                continue
            entry["first_seen"] = time.time()
            entry["metrics"] = None
            if len(self.pools) >= MAX_WATCH_POOLS:
                self._evict_oldest()
            self.pools[pid] = entry

    def _evict_oldest(self) -> None:
        if not self.pools:
            return
        oldest = min(
            self.pools.items(),
            key=lambda kv: float(kv[1].get("created_at") or 0.0)
            or float(kv[1].get("first_seen") or 0.0))
        self.pools.pop(oldest[0], None)

    def _token_info(self, token: str, raw: str = "") -> dict:
        wrapped = _addr(getattr(self.cfg, "wrapped_native", ""))
        if raw and raw.lower() == ZERO_ADDRESS and not wrapped:
            return {"decimals": 18,
                    "symbol": str(getattr(self.cfg, "native_symbol", "") or ""),
                    "name": str(getattr(self.cfg, "native_symbol", "") or ""),
                    "total_supply": 0}
        t = _addr(token)
        info = self._token_cache.get(t)
        if info:
            return dict(info)
        return {"decimals": 18, "symbol": "", "name": "", "total_supply": 0}

    def _side_is_quote(self, raw: str, eff: str, info: dict) -> bool:
        if raw.lower() == ZERO_ADDRESS:
            return True
        if eff and eff in self._quote_map:
            return True
        sym = str(info.get("symbol") or "").strip().upper()
        if not sym:
            return False
        return sym in self._quote_symbols or sym in STABLE_SYMBOLS

    def _build_entry(self, row: dict, created_at: float) -> Optional[dict]:
        cfg = self.cfg
        wrapped = _addr(getattr(cfg, "wrapped_native", ""))
        c0_raw, c1_raw = _addr(row.get("currency0")), _addr(row.get("currency1"))
        eff0 = wrapped if (c0_raw == ZERO_ADDRESS and wrapped) else c0_raw
        eff1 = wrapped if (c1_raw == ZERO_ADDRESS and wrapped) else c1_raw
        if not eff0 or not eff1 or eff0 == eff1:
            return None
        info0 = self._token_info(eff0, c0_raw)
        info1 = self._token_info(eff1, c1_raw)
        q0 = self._side_is_quote(c0_raw, eff0, info0)
        q1 = self._side_is_quote(c1_raw, eff1, info1)
        if q0 and q1:
            return None                 # stable-stable / quote-quote
        if not q0 and not q1:
            return None
        if q1:
            base_side, quote_side = 0, 1
        else:
            base_side, quote_side = 1, 0
        base_raw = c0_raw if base_side == 0 else c1_raw
        base_eff = eff0 if base_side == 0 else eff1
        base_info = info0 if base_side == 0 else info1
        quote_raw = c0_raw if quote_side == 0 else c1_raw
        quote_eff = eff0 if quote_side == 0 else eff1
        quote_info = info0 if quote_side == 0 else info1
        if base_raw == ZERO_ADDRESS or base_eff == ZERO_ADDRESS:
            return None
        quote_is_native = bool(
            quote_raw == ZERO_ADDRESS
            or (wrapped and quote_eff == wrapped)
            or str(quote_info.get("symbol") or "").upper()
            in _NATIVE_QUOTE_SYMBOLS)
        quote_symbol = str(quote_info.get("symbol") or "").strip()
        if not quote_symbol:
            quote_symbol = (self._quote_map.get(quote_eff)
                            or (_wrapped_quote_symbol(cfg)
                                if quote_is_native
                                else (cfg.quote_symbols[0]
                                      if cfg.quote_symbols
                                      else cfg.native_symbol)))
        base_symbol = str(base_info.get("symbol") or "").strip()
        base_name = str(base_info.get("name") or "").strip()
        base_decimals = int(base_info.get("decimals", 18))
        quote_decimals = int(quote_info.get("decimals", 18))
        base_total_supply = int(base_info.get("total_supply") or 0)
        c0_decimals = int(info0.get("decimals", 18))
        c1_decimals = int(info1.get("decimals", 18))
        base_is_token0 = (base_side == 0)
        token0 = eff0 if eff0 else ZERO_ADDRESS
        token1 = eff1 if eff1 else ZERO_ADDRESS
        quote_token = quote_eff if quote_eff else ZERO_ADDRESS
        meta = PoolMeta(
            pool=_addr(getattr(cfg, "pool_manager", "") or row["pool_id"]),
            dex=self.dex_id,
            kind="v4",
            pool_id=row["pool_id"],
            token0=token0,
            token1=token1,
            token0_decimals=c0_decimals,
            token1_decimals=c1_decimals,
            base_token=base_eff,
            quote_token=quote_token,
            base_decimals=base_decimals,
            quote_decimals=quote_decimals,
            base_is_token0=base_is_token0,
            fee_tier=int(row.get("fee") or 0),
            quote_symbol=quote_symbol,
        )
        initial_price = price_from_sqrt_price_x96(
            meta, row.get("sqrt_price_x96") or 0)
        return {
            "pool_id": row["pool_id"],
            "currency0": c0_raw,
            "currency1": c1_raw,
            "base_token": base_eff,
            "base_symbol": base_symbol,
            "base_name": base_name,
            "base_decimals": base_decimals,
            "base_total_supply": base_total_supply,
            "quote_token": quote_token,
            "quote_symbol": quote_symbol,
            "quote_decimals": quote_decimals,
            "quote_is_native": quote_is_native,
            "fee_tier": int(row.get("fee") or 0),
            "tick_spacing": int(row.get("tick_spacing") or 0),
            "hooks": _addr(row.get("hooks") or ZERO_ADDRESS),
            "sqrt_price_x96": int(row.get("sqrt_price_x96") or 0),
            "tick": int(row.get("tick") or 0),
            "liquidity_L": 0,
            "base_is_token0": base_is_token0,
            "token0": token0,
            "token1": token1,
            "token0_decimals": c0_decimals,
            "token1_decimals": c1_decimals,
            "dex": self.dex_id,
            "created_block": int(row.get("block_number") or 0),
            "created_at": float(created_at or 0.0),
            "initial_price_quote": float(initial_price),
            "last_price_quote": float(initial_price),
            "last_price_usd": 0.0,
            "meta": meta,
        }

    # ── Swap log query / metric refresh ─────────────────────────────────
    async def _quote_rates(self, entries: list[dict], native_usd: float):
        native_usd = float(native_usd or 0.0)
        nonnative: dict[str, str] = {}
        for e in entries:
            if bool(e.get("quote_is_native")):
                continue
            tok = str(e.get("quote_token") or "").lower()
            if tok:
                nonnative[tok] = str(e.get("quote_symbol") or "")
        rates: dict[str, float] = {}

        async def _rate(tok: str, sym: str) -> float:
            try:
                return float(await token_usd_price(self.cfg, tok, sym))
            except Exception:
                return 0.0

        if nonnative:
            vals = await asyncio.gather(
                *[_rate(tok, sym) for tok, sym in nonnative.items()],
                return_exceptions=True)
            for (tok, sym), val in zip(nonnative.items(), vals):
                rates[tok] = float(val) if isinstance(val, (int, float)) else 0.0
        out: dict[str, tuple[float, float]] = {}
        for e in entries:
            if bool(e.get("quote_is_native")):
                qusd = native_usd
                nusd = native_usd
            else:
                tok = str(e.get("quote_token") or "").lower()
                qusd = float(rates.get(tok, 0.0))
                if qusd <= 0:
                    sym = str(e.get("quote_symbol") or "").upper()
                    if sym in STABLE_SYMBOLS:
                        qusd = 1.0
                nusd = native_usd
            out[str(e.get("pool_id") or "")] = (qusd, nusd)
        return out

    async def refresh_metrics(self, pool_ids: Optional[list[str]] = None,
                              latest: Optional[int] = None,
                              ref_ts: Optional[float] = None) -> list[dict]:
        """Query recent swaps for watched pools and update their metrics."""
        cfg = self.cfg
        manager = str(getattr(cfg, "pool_manager", "") or "")
        if not manager or not self.pools:
            return []
        if latest is None:
            latest = int(await self.rpc.block_number())
        latest = int(latest)
        if ref_ts is None:
            ref_ts = await self._latest_ts(latest)
        ref_ts = float(ref_ts)
        if pool_ids is None:
            selected = list(self.pools.values())
        else:
            wanted = {normalize_pool_id(p) for p in pool_ids}
            selected = [self.pools[p] for p in wanted if p in self.pools]
        selected = [e for e in selected if isinstance(e, dict)]
        if not selected:
            return []
        span = await self._span_for_seconds(
            WINDOW_1H_S, latest, SWAP_FALLBACK_BLOCKS)
        base_from = max(0, latest - span)
        min_created = min(
            [int(e.get("created_block") or 0) for e in selected
             if int(e.get("created_block") or 0) > 0] or [base_from])
        from_block = max(base_from, min_created)
        from_block = min(from_block, latest)

        raw_logs: list[dict] = []
        ids = [str(e.get("pool_id") or "") for e in selected]
        for i in range(0, len(ids), SWAP_POOL_ID_CHUNK):
            part = [p for p in ids[i:i + SWAP_POOL_ID_CHUNK] if p]
            if not part:
                continue
            topics: list = [TOPIC_V4_SWAP,
                            part[0] if len(part) == 1 else part]
            try:
                chunk_logs = await get_logs_adaptive(
                    self.rpc, manager, topics, from_block, latest,
                    initial_span=latest - from_block + 1,
                    max_span=int(getattr(self.cfg, "max_log_range_blocks", 0) or 0))
            except Exception as e:
                self.last_error = f"swap_logs: {e}"
                logger.debug("[V4Watch] swap log query failed: %s", e)
                chunk_logs = []
            raw_logs.extend(chunk_logs or [])

        watched = {str(e.get("pool_id") or ""): e for e in selected}
        dedup: dict[tuple, dict] = {}
        for lg in raw_logs:
            if not isinstance(lg, dict) or lg.get("removed"):
                continue
            topics = list(lg.get("topics") or [])
            if len(topics) < 2:
                continue
            if str(topics[0] or "").lower() != TOPIC_V4_SWAP:
                continue
            pid = normalize_pool_id(topics[1])
            if pid not in watched:
                continue
            txh = str(lg.get("transactionHash") or lg.get("tx_hash") or "").lower()
            key = (pid, txh, _log_index(lg))
            dedup[key] = lg
        if not dedup:
            # Still refresh metrics (rate/mcap) for no-swap pools.
            await self._apply_metrics(selected, {}, {}, latest, ref_ts)
            return selected

        # Exact per-block timestamp lookups for every swap log cost hundreds
        # of RPC batches on an active launch board.  Block timestamps are
        # linear enough over the 1 h window: anchor at the exact latest block
        # timestamp and interpolate with the measured block rate.  (The initial
        # registration already fetched exact timestamps for pool creation.)
        if self._bps <= 0:
            try:
                await self._span_for_seconds(60.0, latest, SWAP_FALLBACK_BLOCKS)
            except Exception:
                pass
        sec_per_block = (1.0 / self._bps) if self._bps > 0 else 2.0
        swaps_by_pool: dict[str, list[dict]] = {pid: [] for pid in watched}
        all_tx_hashes: list[str] = []
        for (pid, txh, _li), lg in dedup.items():
            entry = watched[pid]
            meta = entry.get("meta")
            if meta is None:
                continue
            try:
                dec = decode_swap_log(meta, lg)
            except Exception:
                dec = None
            if not dec:
                continue
            bn = int(dec.get("block_number") or _block_number(lg) or 0)
            ts = self._block_ts_cache.get(bn)
            if ts is None:
                ts = ref_ts - max(0, latest - bn) * sec_per_block
            if ts is None or float(ts) <= 0:
                continue
            if float(ts) > ref_ts + 5.0:
                # Latest block timestamp is the reference; tolerate tiny
                # provider skew but never count far-future rows.
                if float(ts) > ref_ts + 60.0:
                    continue
            h = str(dec.get("tx_hash") or txh or "").lower()
            if h and h not in all_tx_hashes:
                all_tx_hashes.append(h)
            swaps_by_pool[pid].append({
                "ts": float(ts),
                "price_quote": float(dec.get("price") or 0.0),
                "quote_amount": float(dec.get("quote_amount") or 0.0),
                "base_amount": float(dec.get("base_amount") or 0.0),
                "tx_type": str(dec.get("tx_type") or ""),
                "trader": str(dec.get("trader") or ""),
                "tx_hash": h,
                "block_number": bn,
                "log_index": int(dec.get("log_index") or _log_index(lg)),
                "sqrt_price_x96": int(dec.get("sqrt_price_x96") or 0),
                "liquidity": int(dec.get("liquidity") or 0),
            })
        sender_map = await _prefetch_tx_senders(self.rpc, all_tx_hashes)
        await self._apply_metrics(selected, swaps_by_pool, sender_map,
                                  latest, ref_ts)
        return selected

    async def _apply_metrics(self, selected: list[dict],
                             swaps_by_pool: dict[str, list[dict]],
                             sender_map: dict[str, str],
                             latest: int, ref_ts: float) -> None:
        try:
            native_usd = float(await native_usd_price(self.cfg))
        except Exception:
            native_usd = 0.0
        rates = await self._quote_rates(selected, native_usd)
        for entry in selected:
            pid = str(entry.get("pool_id") or "")
            qusd, nusd = rates.get(pid, (native_usd, native_usd))
            metrics = aggregate_watch_metrics(
                entry, swaps_by_pool.get(pid, []),
                ref_ts=ref_ts, quote_usd=qusd, native_usd=nusd,
                sender_by_hash=sender_map)
            entry["metrics"] = metrics
            if metrics["swaps_1h"] > 0 or metrics["swaps_5m"] > 0:
                entry["last_price_quote"] = metrics["price_quote"]
                entry["last_price_usd"] = metrics["price_usd"]
                entry["sqrt_price_x96"] = metrics["sqrt_price_x96"]
                entry["liquidity_L"] = metrics["liquidity_L"]

    def _prune(self, ref_ts: float) -> None:
        now_ref = ref_ts if ref_ts and ref_ts > 0 else time.time()
        for pid, entry in list(self.pools.items()):
            created = float(entry.get("created_at") or 0.0)
            first_seen = float(entry.get("first_seen") or 0.0)
            age_base = created if created > 0 else first_seen
            if age_base > 0 and now_ref - age_base > self._window_s():
                self.pools.pop(pid, None)
        while len(self.pools) > MAX_WATCH_POOLS:
            self._evict_oldest()

    # ── public API ──────────────────────────────────────────────────────
    async def poll(self, latest: Optional[int] = None) -> list[MarketPool]:
        """One discovery tick: scan Initialize + recent swaps → candidates."""
        if latest is None:
            latest = int(await self.rpc.block_number())
        latest = int(latest)
        await self._scan_initialize(latest)
        ref_ts = await self._latest_ts(latest)
        self._prune(ref_ts)
        if not self.pools:
            return []
        await self.refresh_metrics(latest=latest, ref_ts=ref_ts)
        out: list[MarketPool] = []
        for entry in self.pools.values():
            m = entry.get("metrics") or {}
            if int(m.get("swaps_1h") or 0) <= 0 and int(m.get("swaps_5m") or 0) <= 0:
                continue
            out.append(candidate_from_watch(
                self.cfg, entry, m, self.dex_id))
        out.sort(key=lambda p: (p.volume_5m, p.volume_1h,
                                p.liquidity_usd), reverse=True)
        return out

    async def ensure_pool(self, *, pool_id: Optional[str] = None,
                          mint: Optional[str] = None,
                          latest: Optional[int] = None) -> Optional[dict]:
        """Return a watched pool, reconstructing it from state if needed."""
        pid = normalize_pool_id(pool_id) if pool_id else ""
        if pid and pid in self.pools:
            return self.pools[pid]
        if mint:
            entry = self.find_by_mint(mint)
            if entry is not None:
                return entry
        if latest is None:
            latest = int(await self.rpc.block_number())
        if pid:
            await self._fetch_initialize_logs(pool_id=pid, latest=latest)
        elif mint:
            await self._fetch_initialize_logs(token=mint, latest=latest)
            if self.find_by_mint(mint) is None and self._init_cursor is None:
                await self._scan_initialize(latest)
        entry = self.pools.get(pid) if pid else self.find_by_mint(mint)
        if entry is not None and entry.get("metrics") is None:
            await self.refresh_metrics(
                pool_ids=[entry["pool_id"]], latest=latest)
        return entry


__all__ = [
    "OnchainV4Watcher", "TOPIC_V4_INITIALIZE", "TOPIC_V4_SWAP",
    "WATCH_WINDOW_S", "MAX_LOG_CAP", "MAX_WATCH_POOLS",
    "v4_dex_id", "normalize_pool_id", "decode_initialize_log",
    "aggregate_watch_metrics", "estimate_liquidity_usd",
    "candidate_from_watch", "token_info_from_watch",
    "get_logs_adaptive", "quote_address_map",
]
