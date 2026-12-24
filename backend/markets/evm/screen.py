"""EVM token security / holder screen (GoPlus → Blockscout → on-chain logs).

Verdicts are fail-closed on unavailable data, but every available source is
tried in order: GoPlus (Base/BSC), optional Blockscout (Cloudflare-blocked
hosts simply fall through), and a pure on-chain fallback that checks code,
ownership, decimals/supply and reconstructs holder balances from the token's
Transfer logs (bounded block window, chunked eth_getLogs).  Robinhood Chain
has neither working GoPlus nor reachable Blockscout, so the log fallback is
the live path there.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import aiohttp
from eth_utils import keccak

from .rpc import EvmRpc, decode_abi, encode_call

logger = logging.getLogger("markets.evm.screen")

GO_PLUS_URL = "https://api.gopluslabs.io/api/v1/token_security"
ZERO_ADDRESS = "0x" + "00" * 20
TOPIC_TRANSFER = "0x" + keccak(
    text="Transfer(address,address,uint256)").hex()

# Bounded holder reconstruction window (public RPCs cap eth_getLogs ranges).
MAX_HOLDER_SCAN_BLOCKS = 200_000
HOLDER_LOG_CHUNK_BLOCKS = 10_000
MAX_HOLDER_LOGS = 100_000


_GOPLUS_CACHE: dict[tuple[int, str], tuple[float, dict]] = {}
_GOPLUS_CACHE_TTL_S = 600.0
_GOPLUS_MIN_INTERVAL_S = 1.2
_GOPLUS_BACKOFF_UNTIL = 0.0
_GOPLUS_LAST_CALL = 0.0
_GOPLUS_LOCK: Optional[asyncio.Lock] = None


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _rate(v) -> float:
    """GoPlus fraction/percent field → 0..1 rate."""
    if v is None or v == "":
        return 0.0
    if isinstance(v, str) and v.strip().endswith("%"):
        return max(0.0, _f(v.strip()[:-1], 0.0) / 100.0)
    f = _f(v, 0.0)
    if f > 1.0:
        f /= 100.0
    return max(0.0, f)


def _tax_pct(v) -> float:
    """GoPlus tax field (fraction string) → percent number."""
    if v is None or v == "":
        return 0.0
    if isinstance(v, str) and v.strip().endswith("%"):
        return max(0.0, _f(v.strip()[:-1], 0.0))
    f = _f(v, 0.0)
    if f <= 1.0:
        f *= 100.0
    return max(0.0, f)


def _cfg_num(adapter_cfg, name: str, default):
    if adapter_cfg is None:
        return default
    val = getattr(adapter_cfg, name, None)
    return default if val is None else val


def _pool_val(pool, key: str, default=None):
    if isinstance(pool, dict):
        return pool.get(key, default)
    return getattr(pool, key, default)


def _addr_topic(topic) -> str:
    s = str(topic or "").lower()
    if s.startswith("0x"):
        s = s[2:]
    return "0x" + s[-40:].rjust(40, "0")


def _int_log(v, default: int = 0) -> int:
    if v is None:
        return default
    if isinstance(v, int):
        return v
    try:
        s = str(v).strip()
        return int(s, 16) if s.startswith(("0x", "0X")) else int(s)
    except (TypeError, ValueError):
        return default


async def _get_json(url: str, session=None, timeout: float = 8.0):
    """GET JSON; non-JSON (Cloudflare JS challenge/HTML) returns None."""
    if session is not None:
        try:
            async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status != 200:
                    return None
                try:
                    return await r.json(content_type=None)
                except Exception:
                    return None
        except Exception:
            return None
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url) as r:
                if r.status != 200:
                    return None
                try:
                    return await r.json(content_type=None)
                except Exception:
                    return None
    except Exception:
        return None


def reconstruct_holders_from_transfer_logs(
    logs: list[dict], total_supply: int = 0
) -> dict:
    """Reconstruct ERC-20 balances/holder concentration from Transfer logs.

    Handles mint (from 0x0) and burn (to 0x0) events; logs are replayed in
    ``(blockNumber, logIndex)`` order.  Pure/synchronous — unit-tested with
    synthetic logs.
    """
    ordered = sorted(
        (l for l in (logs or []) if isinstance(l, dict)),
        key=lambda l: (_int_log(l.get("blockNumber", l.get("block_number"))),
                       _int_log(l.get("logIndex", l.get("log_index")))))
    balances: dict[str, int] = {}
    first_mint_tx = ""
    for log in ordered:
        topics = list(log.get("topics") or [])
        if len(topics) < 3 or str(topics[0] or "").lower() != TOPIC_TRANSFER:
            continue
        from_addr = _addr_topic(topics[1])
        to_addr = _addr_topic(topics[2])
        raw = str(log.get("data") or "0x")
        value = 0
        try:
            if raw and raw not in ("0x", "0X"):
                vals = decode_abi(["uint256"], raw)
                if vals:
                    value = int(vals[0])
            elif len(topics) >= 4:
                value = int(str(topics[3]), 16)
        except Exception:
            try:
                value = int(str(log.get("data") or "0"), 16)
            except (TypeError, ValueError):
                value = 0
        if value <= 0:
            continue
        if from_addr != ZERO_ADDRESS:
            balances[from_addr] = balances.get(from_addr, 0) - value
        if to_addr != ZERO_ADDRESS:
            balances[to_addr] = balances.get(to_addr, 0) + value
        if from_addr == ZERO_ADDRESS and not first_mint_tx:
            first_mint_tx = str(log.get("transactionHash")
                                or log.get("tx_hash") or "")
    holders = {a: b for a, b in balances.items() if b > 0}
    supply = int(total_supply) if total_supply and total_supply > 0 \
        else int(sum(holders.values()))
    ranked = sorted(holders.values(), reverse=True)
    top1 = (ranked[0] / supply) if ranked and supply > 0 else 0.0
    top10 = (sum(ranked[:10]) / supply) if ranked and supply > 0 else 0.0
    return {
        "balances": holders,
        "holder_count": len(holders),
        "top1_pct": float(top1),
        "top10_pct": float(top10),
        "total_supply": supply,
        "first_mint_tx": first_mint_tx,
    }


# ── GoPlus ───────────────────────────────────────────────────────────────────

async def _evaluate_goplus(cfg, mint: str, adapter_cfg, session, pool=None):
    chain_id = getattr(cfg, "goplus_chain_id", None)
    if not chain_id:
        return None
    url = (f"{GO_PLUS_URL}/{int(chain_id)}?contract_addresses={mint}")
    global _GOPLUS_BACKOFF_UNTIL, _GOPLUS_LAST_CALL, _GOPLUS_LOCK
    key = (int(chain_id), str(mint).lower())
    now = time.monotonic()
    cached = _GOPLUS_CACHE.get(key)
    if cached is not None and now - cached[0] < _GOPLUS_CACHE_TTL_S:
        data = cached[1]
    else:
        if now < _GOPLUS_BACKOFF_UNTIL:
            return None
        if _GOPLUS_LOCK is None:
            _GOPLUS_LOCK = asyncio.Lock()
        async with _GOPLUS_LOCK:
            now2 = time.monotonic()
            if now2 < _GOPLUS_BACKOFF_UNTIL:
                return None
            wait = _GOPLUS_MIN_INTERVAL_S - (now2 - _GOPLUS_LAST_CALL)
            if wait > 0:
                await asyncio.sleep(wait)
            _GOPLUS_LAST_CALL = time.monotonic()
            data = await _get_json(url, session=session)
        if isinstance(data, dict):
            code = data.get("code")
            msg = str(data.get("message") or "").lower()
            if code in (4029, 429) or "too many requests" in msg:
                _GOPLUS_BACKOFF_UNTIL = time.monotonic() + 60.0
                logger.info("[EvmScreen] GoPlus rate limited (%s) — backing off 60s", code)
                return None
            if isinstance(data.get("result"), dict) and data["result"]:
                _GOPLUS_CACHE[key] = (time.monotonic(), data)
    if not isinstance(data, dict):
        return None
    result = data.get("result")
    if not isinstance(result, dict):
        return None
    row = None
    for k, v in result.items():
        if str(k).lower() == mint.lower() and isinstance(v, dict):
            row = v
            break
    if not row:
        return None

    max_tax = float(_cfg_num(adapter_cfg, "max_buy_sell_tax_pct", 5.0))
    min_holders = int(_cfg_num(adapter_cfg, "min_holders", 0) or 0)
    # Top-10 is OFF in the native dashboard default (blank field).  When an
    # adapter config is supplied with max_top10_holder_rate=None, honour that
    # as disabled (0.35 is only the no-config safety default).
    if adapter_cfg is not None and getattr(
            adapter_cfg, "max_top10_holder_rate", "unset") is None:
        max_top10 = None
    else:
        max_top10 = float(_cfg_num(adapter_cfg, "max_top10_holder_rate", 0.35))
    max_dev = float(_cfg_num(adapter_cfg,
                             "organic_screen_max_dev_hold_pct", 0.12))

    is_honeypot = str(row.get("is_honeypot") or "0") == "1"
    buy_tax = _tax_pct(row.get("buy_tax"))
    sell_tax = _tax_pct(row.get("sell_tax"))
    holders = _i(row.get("holder_count"))
    # GoPlus returns the top holders under `holders` on most chains (BSC) and
    # occasionally `top10_holders`; use whichever is present.  Drop the pool
    # itself and tagged LP/router contracts from the concentration window —
    # they are market infrastructure, not holder supply (mirrors the native
    # organic screen dropping PumpSwap pool/vault rows).
    top10_list = row.get("top10_holders") or row.get("holders") or []
    pool_addr = str(_pool_val(pool, "pool", "") or "").lower()
    pool_manager = str(getattr(cfg, "pool_manager", "") or "").lower()
    _LP_TAGS = ("pancake", "uniswap", "aerodrome", "aero", "ramses",
                "sushi", "curve", "metric", "balancer")
    _BURN_ADDRS = {ZERO_ADDRESS,
                   "0x000000000000000000000000000000000000dead"}
    lp_addrs = {
        str(h.get("address") or "").lower()
        for h in (row.get("lp_holders") or [])
        if isinstance(h, dict) and h.get("address")
    }
    top10_pct = 0.0
    if isinstance(top10_list, list):
        ranked_holders = []
        for h in top10_list:
            if not isinstance(h, dict):
                continue
            addr = str(h.get("address") or "").lower()
            tag = str(h.get("tag") or "").strip().lower()
            if addr in _BURN_ADDRS or (addr.startswith("0x0000") and addr.endswith("dead")):
                continue
            if pool_addr and addr == pool_addr:
                continue
            if pool_manager and addr == pool_manager:
                continue
            if addr in lp_addrs:
                continue
            if str(h.get("is_locked") or "0") == "1":
                continue
            if tag and any(t in tag for t in _LP_TAGS):
                continue
            ranked_holders.append(_rate(h.get("percent")))
        ranked_holders.sort(reverse=True)
        top10_pct = sum(ranked_holders[:10])
    creator_pct = _rate(row.get("creator_percent"))
    creator = str(row.get("creator_address") or "")
    mintable = str(row.get("is_mintable") or "0") == "1"
    takeback = str(row.get("can_take_back_ownership") or "0") == "1"
    lp_list = row.get("lp_holders") or []
    lp_locked_pct = None
    lp_is_cl_nft = False
    if isinstance(lp_list, list) and lp_list:
        # Concentrated-liquidity DEXs (Uniswap v3/v4, Slipstream, Pancake v3)
        # report LP positions as PositionManager NFTs in GoPlus (`NFT_list`
        # non-empty) with is_locked=0 — the fungible-LP lock metric does not
        # apply to them and must not reject every CL pool.
        lp_is_cl_nft = any(
            isinstance(h, dict) and h.get("NFT_list")
            for h in lp_list)
        if not lp_is_cl_nft:
            lp_locked_pct = 0.0
            for h in lp_list:
                if isinstance(h, dict) and str(h.get("is_locked") or "0") == "1":
                    lp_locked_pct += _rate(h.get("percent"))

    features = {
        "holders": holders,
        "top10_pct": float(top10_pct),
        "creator": creator,
        "creator_pct": float(creator_pct),
        "buy_tax": float(buy_tax),
        "sell_tax": float(sell_tax),
        "is_honeypot": bool(is_honeypot),
        "renounced_mint": not mintable,
        "renounced_freeze": not takeback,
        "lp_locked_pct": lp_locked_pct,
        "lp_is_cl_nft": lp_is_cl_nft,
        "source": "goplus",
    }
    if is_honeypot:
        return False, "honeypot", features
    if max(buy_tax, sell_tax) > max_tax + 1e-9:
        return False, "max_buy_sell_tax_pct", features
    if mintable:
        return False, "mintable", features
    if takeback:
        return False, "ownership_takeback", features
    if min_holders > 0 and holders < min_holders:
        return False, "min_holders", features
    if max_top10 is not None and top10_pct > max_top10 + 1e-12:
        return False, "max_top10_holder_rate", features
    if creator_pct > max_dev + 1e-12:
        return False, "dev_hold", features
    if lp_locked_pct is not None and lp_locked_pct < 0.5:
        return False, "lp_unlocked", features
    return True, "", features


# ── Blockscout holders ───────────────────────────────────────────────────────

async def _holders_from_blockscout(cfg, mint: str, total_supply: int,
                                   session) -> Optional[dict]:
    base = str(getattr(cfg, "blockscout_base", "") or "").rstrip("/")
    if not base:
        return None
    tok = await _get_json(f"{base}/tokens/{mint}", session=session)
    if not isinstance(tok, dict):
        return None
    hold = await _get_json(f"{base}/tokens/{mint}/holders", session=session)
    if not isinstance(hold, dict):
        return None
    items = hold.get("items")
    if items is None:
        items = hold.get("holders")
    if not isinstance(items, list) or not items:
        return None
    vals: list[tuple[str, int]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        addr = item.get("address")
        if isinstance(addr, dict):
            addr = addr.get("hash") or addr.get("address") or ""
        val = item.get("value")
        if val is None:
            val = item.get("balance")
        if val is None:
            continue
        try:
            raw = int(val) if isinstance(val, (int, str)) and "." not in str(val) \
                else int(float(val))
        except (TypeError, ValueError):
            continue
        if raw > 0:
            vals.append((str(addr or "").lower(), raw))
    if not vals:
        return None
    supply = int(total_supply)
    if supply <= 0:
        try:
            supply = int(str(tok.get("total_supply") or "0"))
        except (TypeError, ValueError):
            supply = 0
    if supply <= 0:
        return None
    ranked = sorted(vals, key=lambda x: x[1], reverse=True)
    top10_pct = sum(v for _, v in ranked[:10]) / supply
    creator = tok.get("creator") or tok.get("creator_address") or ""
    if isinstance(creator, dict):
        creator = creator.get("hash") or ""
    creator = str(creator or "")
    creator_pct = 0.0
    if creator:
        bal = next((v for a, v in vals if a == creator.lower()), 0)
        creator_pct = bal / supply
    holders_count = _i(tok.get("holders_count")
                       or tok.get("holdersCount")
                       or hold.get("total"))
    if holders_count < len(items):
        holders_count = len(items)
    return {
        "holder_count": holders_count,
        "top10_pct": float(top10_pct),
        "top1_pct": float(ranked[0][1] / supply),
        "creator": creator,
        "creator_pct": float(creator_pct),
        "source": "blockscout",
    }


# ── On-chain Transfer-log holders ────────────────────────────────────────────

async def _resolve_creation_block(rpc, pool, token_info) -> Optional[int]:
    ti = token_info or {}
    extra = _pool_val(pool, "extra", {}) or {}
    cb = ti.get("creation_block")
    if cb is None:
        cb = extra.get("creation_block")
    if cb is not None:
        try:
            return max(0, int(cb))
        except (TypeError, ValueError):
            pass
    created_at = _f(_pool_val(pool, "created_at", 0.0)
                    or extra.get("pair_created_at") or 0.0)
    if created_at <= 0:
        return None
    if created_at > 1e11:
        created_at /= 1000.0
    try:
        latest = int(await rpc.block_number())
        low = max(0, latest - MAX_HOLDER_SCAN_BLOCKS)
        low_blk = await rpc.get_block(low)
        low_ts = _int_log((low_blk or {}).get("timestamp"))
        if low_ts <= 0 or low_ts > created_at:
            return None     # token older than the bounded scan window
        hi = latest
        hi_blk = await rpc.get_block(hi)
        if _int_log((hi_blk or {}).get("timestamp")) < created_at:
            return None
        while low < hi:
            mid = (low + hi) // 2
            blk = await rpc.get_block(mid)
            ts = _int_log((blk or {}).get("timestamp"))
            if ts < created_at:
                low = mid + 1
            else:
                hi = mid
        return low
    except Exception as e:
        logger.debug("[EvmScreen] creation block resolve failed: %s", e)
        return None


async def _holders_via_logs(cfg, pool, mint: str, rpc,
                            total_supply: int, token_info) -> Optional[dict]:
    try:
        latest = int(await rpc.block_number())
    except Exception:
        return None
    creation = await _resolve_creation_block(rpc, pool, token_info)
    if creation is None:
        return None
    if creation < max(0, latest - MAX_HOLDER_SCAN_BLOCKS):
        return None
    logs: list[dict] = []
    start = creation
    chunk_blocks = HOLDER_LOG_CHUNK_BLOCKS
    _cap = int(getattr(cfg, "max_log_range_blocks", 0) or 0)
    if _cap > 0:
        chunk_blocks = min(chunk_blocks, _cap)
    while start <= latest:
        end = min(start + chunk_blocks - 1, latest)
        try:
            chunk = await rpc.get_logs(mint, [TOPIC_TRANSFER], start, end)
        except Exception as e:
            logger.info("[EvmScreen] transfer logs failed: %s", e)
            return None
        logs.extend(x for x in (chunk or []) if isinstance(x, dict))
        if len(logs) > MAX_HOLDER_LOGS:
            return None
        start = end + 1
    if not logs and total_supply > 0:
        return None
    rec = reconstruct_holders_from_transfer_logs(logs, total_supply)
    creator = ""
    first_tx = rec.get("first_mint_tx") or ""
    if first_tx:
        try:
            tx = await rpc.get_transaction(first_tx)
            creator = str((tx or {}).get("from") or "")
        except Exception:
            creator = ""
    creator_pct = 0.0
    if creator and rec["total_supply"] > 0:
        bal = rec["balances"].get(creator.lower(), 0)
        creator_pct = bal / rec["total_supply"]
    return {
        "holder_count": int(rec["holder_count"]),
        "top10_pct": float(rec["top10_pct"]),
        "top1_pct": float(rec["top1_pct"]),
        "creator": creator,
        "creator_pct": float(creator_pct),
        "source": "onchain_logs",
    }


async def _screen_onchain(cfg, pool, mint: str, adapter_cfg, rpc, session,
                          token_info) -> tuple[bool, str, dict]:
    min_holders = int(_cfg_num(adapter_cfg, "min_holders", 0) or 0)
    if adapter_cfg is not None and getattr(
            adapter_cfg, "max_top10_holder_rate", "unset") is None:
        max_top10 = None
    else:
        max_top10 = float(_cfg_num(adapter_cfg, "max_top10_holder_rate", 0.35))
    max_dev = float(_cfg_num(adapter_cfg,
                             "organic_screen_max_dev_hold_pct", 0.12))
    try:
        code = await rpc.get_code(mint)
    except Exception:
        return False, "screen_unavailable", {}
    if not code or code.lower() in ("0x", "0x0"):
        return False, "not_contract", {"source": "rpc"}

    renounced_freeze = True
    owner = ""
    owner_nonzero = False
    try:
        res = await rpc.eth_call(mint, encode_call("owner()"))
        vals = decode_abi(["address"], res) if res and res != "0x" else ()
        if vals:
            owner = str(vals[0])
            owner_nonzero = owner.lower() != ZERO_ADDRESS
            renounced_freeze = not owner_nonzero
    except Exception:
        renounced_freeze = True     # no owner() surface

    try:
        dres = await rpc.eth_call(mint, encode_call("decimals()"))
        dvals = decode_abi(["uint8"], dres) if dres and dres != "0x" else ()
        decimals = int(dvals[0]) if dvals else None
        tres = await rpc.eth_call(mint, encode_call("totalSupply()"))
        tvals = decode_abi(["uint256"], tres) if tres and tres != "0x" else ()
        total_supply = int(tvals[0]) if tvals else 0
    except Exception:
        decimals, total_supply = None, 0
    if decimals is None or total_supply <= 0:
        return False, "screen_unavailable", {}

    features = {
        "holders": 0,
        "top10_pct": 0.0,
        "creator": "",
        "creator_pct": 0.0,
        "buy_tax": None,
        "sell_tax": None,
        "is_honeypot": False,
        "renounced_mint": False,
        "renounced_freeze": bool(renounced_freeze),
        "owner": owner,
        "decimals": decimals,
        "total_supply": total_supply,
        "source": "rpc",
    }
    if owner_nonzero:
        return False, "owner_not_renounced", features

    # Fresh V2 launches can pass holder distribution checks yet still have
    # unlocked LP that the deployer pulls minutes later (BSC 恶绵绵/666/湖心
    # all drained to ~1e-12 within 6 min).  Require the V2 pair's LP supply
    # to be burned to dead/zero (or held by a burn address) before feeding.
    dex_l = str(_pool_val(pool, "dex", "") or "").lower()
    try:
        min_lp_burn = float(getattr(cfg, "min_lp_burn_pct", 0.5) or 0.0)
    except (TypeError, ValueError):
        min_lp_burn = 0.5
    if min_lp_burn > 0.0 and "v2" in dex_l:
        pool_addr = str(_pool_val(pool, "pool", "") or
                        _pool_val(pool, "pool_address", "") or "")
        if pool_addr:
            try:
                lp_supply_raw = await rpc.eth_call(
                    pool_addr, encode_call("totalSupply()"))
                sup_vals = (decode_abi(["uint256"], lp_supply_raw)
                            if lp_supply_raw and lp_supply_raw != "0x" else ())
                lp_supply = int(sup_vals[0]) if sup_vals else 0
            except Exception:
                lp_supply = 0
            if lp_supply > 0:
                burned = 0
                for burn_addr in (
                        "0x000000000000000000000000000000000000dEaD",
                        ZERO_ADDRESS):
                    try:
                        raw = await rpc.eth_call(
                            pool_addr,
                            encode_call("balanceOf(address)", ("address",),
                                        (burn_addr,)))
                        vals = (decode_abi(["uint256"], raw)
                                if raw and raw != "0x" else ())
                        if vals:
                            burned += int(vals[0])
                    except Exception:
                        pass
                burn_frac = min(1.0, float(burned) / float(lp_supply))
                features["lp_burn_pct"] = burn_frac
                if burn_frac < min_lp_burn:
                    return False, "lp_unlocked", features

    info = None
    try:
        info = await _holders_from_blockscout(cfg, mint, total_supply, session)
    except Exception as e:
        logger.debug("[EvmScreen] blockscout unavailable: %s", e)
        info = None
    if info is None:
        info = await _holders_via_logs(cfg, pool, mint, rpc, total_supply,
                                       token_info)
    if info is None:
        return False, "screen_unavailable", {}
    features.update({
        "holders": int(info["holder_count"]),
        "top10_pct": float(info["top10_pct"]),
        "creator": str(info.get("creator") or ""),
        "creator_pct": float(info.get("creator_pct") or 0.0),
        "source": str(info.get("source") or "onchain_logs"),
    })
    if min_holders > 0 and features["holders"] < min_holders:
        return False, "min_holders", features
    if max_top10 is not None and features["top10_pct"] > max_top10 + 1e-12:
        return False, "max_top10_holder_rate", features
    if features["creator_pct"] > max_dev + 1e-12:
        return False, "dev_hold", features
    return True, "", features


async def screen_evm_token(cfg, pool, adapter_cfg=None, rpc=None, session=None,
                           token_info: Optional[dict] = None
                           ) -> tuple[bool, str, dict]:
    """Screen one EVM pool: GoPlus → Blockscout/on-chain fallback.

    Returns ``(passed, reason, features)``; unavailable data returns
    ``(False, "screen_unavailable", {})``.  Features carry ``holders``,
    ``top10_pct``, ``creator``, ``creator_pct``, ``buy_tax``, ``sell_tax``,
    ``is_honeypot``, ``renounced_mint``, ``renounced_freeze`` and ``source``.
    """
    mint = str(_pool_val(pool, "mint", "") or "")
    if not mint:
        return False, "screen_unavailable", {}

    goplus_on = bool(getattr(cfg, "goplus_chain_id", None))
    created = _f(_pool_val(pool, "created_at", 0.0) or 0.0)
    if created > 1e11:
        created /= 1000.0
    # GoPlus holder snapshots lag fast-moving fresh launches (Shoggoth showed
    # 673 holders vs on-chain truth 31 after a rug).  Prefer the exact
    # Transfer-log reconstruction for pools younger than 12 h and use GoPlus
    # for established pools; if the on-chain pass is unavailable, fall back
    # to GoPlus as a second opinion.
    young = bool(created > 0 and (time.time() - created) < 12 * 3600.0)
    if goplus_on and not young:
        try:
            verdict = await _evaluate_goplus(
                cfg, mint, adapter_cfg, session, pool=pool)
        except Exception as e:
            logger.debug("[EvmScreen] goplus unavailable: %s", e)
            verdict = None
        if verdict is not None:
            return verdict

    own_rpc = False
    if rpc is None:
        try:
            rpc = EvmRpc(getattr(cfg, "rpc_urls", ()))
            own_rpc = True
        except Exception:
            return False, "screen_unavailable", {}
    try:
        result = await _screen_onchain(cfg, pool, mint, adapter_cfg, rpc,
                                       session, token_info)
    except Exception as e:
        logger.warning("[EvmScreen] unexpected error: %s", e)
        result = (False, "screen_unavailable", {})
    finally:
        if own_rpc:
            try:
                await rpc.close()
            except Exception:
                pass
    if (goplus_on and young and result[1] == "screen_unavailable"):
        try:
            verdict = await _evaluate_goplus(
                cfg, mint, adapter_cfg, session, pool=pool)
        except Exception as e:
            logger.debug("[EvmScreen] goplus fallback unavailable: %s", e)
            verdict = None
        if verdict is not None:
            return verdict
    return result


__all__ = [
    "screen_evm_token", "reconstruct_holders_from_transfer_logs",
    "MAX_HOLDER_SCAN_BLOCKS", "HOLDER_LOG_CHUNK_BLOCKS", "TOPIC_TRANSFER",
]
