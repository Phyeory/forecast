"""EVM DEX pool metadata, swap-log decoding and ERC-20 helpers.

Pure decoding functions are unit-testable with synthetic logs; the RPC
helpers accept any object exposing the :class:`markets.evm.rpc.EvmRpc`
surface (or a fake in tests).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from eth_utils import keccak

from .rpc import decode_abi, encode_call

logger = logging.getLogger("markets.evm.dex")

# Canonical Uniswap-family Swap event topics.
TOPIC_V2_SWAP = "0x" + keccak(
    text="Swap(address,uint256,uint256,uint256,uint256,address)").hex()
TOPIC_V3_SWAP = "0x" + keccak(
    text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
# PancakeSwap V3 adds two protocol-fee fields to the Swap event, producing a
# distinct topic; the first five data words are identical to Uniswap V3.
TOPIC_V3_SWAP_PANCAKE = "0x" + keccak(
    text="Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex()
TOPIC_V4_SWAP = "0x" + keccak(
    text="Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
TOPIC_V4_INITIALIZE = "0x" + keccak(
    text="Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)").hex()

_ZERO_ADDRESS = "0x" + "00" * 20


@dataclass
class PoolMeta:
    """Resolved pool identity and token ordering/decimals for log decoding."""

    pool: str
    dex: str
    kind: str                      # "v2" | "v3" | "v4"
    pool_id: str                   # v4 bytes32 pool id (else "")
    token0: str
    token1: str
    token0_decimals: int
    token1_decimals: int
    base_token: str
    quote_token: str
    base_decimals: int
    quote_decimals: int
    base_is_token0: bool
    fee_tier: Optional[int] = None
    quote_symbol: str = ""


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


def _topic_addr(topic) -> str:
    s = str(topic or "").lower()
    if s.startswith("0x"):
        s = s[2:]
    return "0x" + s[-40:] if len(s) >= 40 else _ZERO_ADDRESS


def _data_bytes(data) -> bytes:
    s = str(data or "").strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    if not s:
        return b""
    try:
        return bytes.fromhex(s)
    except ValueError:
        return b""


def _is_bytes32(value) -> bool:
    s = str(value or "").strip().lower()
    return s.startswith("0x") and len(s) == 66


async def _fetch_decimals(rpc, token: str, given: Optional[int] = None) -> int:
    if given is not None:
        return int(given)
    info = await erc20_info(rpc, token)
    return int(info["decimals"])


async def _rpc_decode(rpc, to: str, signature: str, types, arg_types=(), args=()):
    data = encode_call(signature, arg_types, args)
    res = await rpc.eth_call(to, data)
    return decode_abi(types, res)


async def resolve_pool_meta(
    rpc,
    cfg,
    pool: str,
    dex_id: str,
    base_token: str,
    quote_token: str,
    base_decimals: Optional[int] = None,
    quote_decimals: Optional[int] = None,
    base_symbol: str = "",
    quote_symbol: str = "",
    fee_tier: Optional[int] = None,
    base_is_token0: Optional[bool] = None,
) -> PoolMeta:
    """Resolve token ordering, decimals and fee tier for a DEX pool.

    v2/v3 pools are read from the contract (``token0()/token1()``, v3
    ``fee()``, cached ERC-20 decimals).  v4 pools are identified by a
    ``v4`` dex id or a bytes32 pool id with a configured PoolManager; their
    token ordering is the canonical Uniswap sorted order.
    """
    dex = str(dex_id or "")
    router = (getattr(cfg, "routers", None) or {}).get(dex) or {}
    hint = str(router.get("kind") or "").lower()
    if not hint:
        low = dex.lower()
        hint = "v4" if "v4" in low else ("v3" if "v3" in low else "v2")
    pool_s = str(pool or "").strip()
    base_in = str(base_token or "").strip()
    quote_in = str(quote_token or "").strip()
    fee_arg = fee_tier
    if fee_arg is None:
        fee_arg = router.get("fee", router.get("default_fee"))

    if hint == "v4" or (getattr(cfg, "pool_manager", "") and _is_bytes32(pool_s)):
        base = _addr(base_in)
        quote_orig = _addr(quote_in)
        wrapped = _addr(getattr(cfg, "wrapped_native", ""))
        # Uniswap v4 represents native ETH/BNB as the zero currency; treat it
        # as the wrapped-native asset for pricing/decimals while preserving
        # the zero address for pool token-order determination.
        quote = wrapped if (quote_orig == _ZERO_ADDRESS and wrapped) else quote_orig
        order_quote = quote_orig if quote_orig == _ZERO_ADDRESS else quote
        if not base or not quote:
            raise ValueError("pool_tokens_required")
        if base_is_token0 is None:
            order = sorted([base, order_quote], key=lambda a: a.lower())
            base_is_token0 = base == order[0]
        else:
            base_is_token0 = bool(base_is_token0)
        bdec = await _fetch_decimals(rpc, base, base_decimals)
        qdec = await _fetch_decimals(rpc, quote, quote_decimals)
        pool_id = pool_s if _is_bytes32(pool_s) else str(pool or "")
        return PoolMeta(
            pool=_addr(getattr(cfg, "pool_manager", "") or pool_s),
            dex=dex,
            kind="v4",
            pool_id=pool_id,
            token0=base if base_is_token0 else quote,
            token1=quote if base_is_token0 else base,
            token0_decimals=bdec if base_is_token0 else qdec,
            token1_decimals=qdec if base_is_token0 else bdec,
            base_token=base,
            quote_token=quote,
            base_decimals=bdec,
            quote_decimals=qdec,
            base_is_token0=base_is_token0,
            fee_tier=int(fee_arg) if fee_arg is not None else None,
            quote_symbol=str(quote_symbol or ""),
        )

    low_dex = dex.lower()
    is_v3 = (hint == "v3" or hint == "universal"
             or any(k in low_dex for k in ("v3", "slipstream", "ramses", "clmm")))
    kind = "v3" if is_v3 else "v2"
    try:
        (t0,) = await _rpc_decode(rpc, pool_s, "token0()", ["address"])
        (t1,) = await _rpc_decode(rpc, pool_s, "token1()", ["address"])
    except Exception as e:
        raise RuntimeError(f"pool_token_resolution_failed: {e}") from e
    token0, token1 = _addr(t0), _addr(t1)
    if token0 == _ZERO_ADDRESS or token1 == _ZERO_ADDRESS:
        raise RuntimeError("pool_token_resolution_failed: zero token")

    base = _addr(base_in)
    quote = _addr(quote_in)
    wrapped = _addr(getattr(cfg, "wrapped_native", ""))
    if quote == _ZERO_ADDRESS and wrapped:
        quote = wrapped
    if not base and quote in (token0, token1):
        base = token1 if quote == token0 else token0
    if not quote and base in (token0, token1):
        quote = token1 if base == token0 else token0
    if base not in (token0, token1) or quote not in (token0, token1) \
            or base == quote:
        raise ValueError("base_quote_not_in_pool")
    base_is_token0 = base == token0

    bdec = await _fetch_decimals(rpc, base, base_decimals)
    qdec = await _fetch_decimals(rpc, quote, quote_decimals)

    fee = fee_arg
    if kind == "v3" and fee is None:
        try:
            (fee_raw,) = await _rpc_decode(rpc, pool_s, "fee()", ["uint24"])
            fee = int(fee_raw)
        except Exception:
            fee = router.get("default_fee")

    return PoolMeta(
        pool=_addr(pool_s),
        dex=dex,
        kind=kind,
        pool_id="",
        token0=token0,
        token1=token1,
        token0_decimals=bdec if base_is_token0 else qdec,
        token1_decimals=qdec if base_is_token0 else bdec,
        base_token=base,
        quote_token=quote,
        base_decimals=bdec,
        quote_decimals=qdec,
        base_is_token0=base_is_token0,
        fee_tier=int(fee) if fee is not None else None,
        quote_symbol=str(quote_symbol or ""),
    )


def swap_log_filter(cfg, meta: PoolMeta) -> tuple[str, list]:
    """Return the eth_getLogs (address, topics) filter for a pool's swaps.

    V4 emits from the singleton PoolManager with the pool id in topic1;
    V3/V2 emit from the pool contract.  PancakeSwap V3 uses a distinct Swap
    topic, so V3 filters OR both topics on topic0.
    """
    if meta.kind == "v4":
        address = str(getattr(cfg, "pool_manager", "") or meta.pool)
        topics: list = [TOPIC_V4_SWAP]
        pid = str(meta.pool_id or "")
        if pid:
            pid = pid.lower()
            if not pid.startswith("0x"):
                pid = "0x" + pid
            if len(pid) != 66:
                pid = "0x" + pid[2:].rjust(64, "0")
            topics.append(pid)
        return address, topics
    if meta.kind == "v3":
        return meta.pool, [[TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE]]
    return meta.pool, [TOPIC_V2_SWAP]


def price_from_sqrt_price_x96(meta: PoolMeta, sqrt_price_x96) -> float:
    """Quote-per-base price implied by a V3/V4 sqrtPriceX96 value."""
    try:
        s = float(int(sqrt_price_x96))
    except (TypeError, ValueError):
        return 0.0
    if s <= 0:
        return 0.0
    ratio = (s / float(2 ** 96)) ** 2          # raw token1 per raw token0
    human = ratio * (10.0 ** (meta.token0_decimals - meta.token1_decimals))
    if human <= 0:
        return 0.0
    return human if meta.base_is_token0 else (1.0 / human)


def decode_swap_log(meta: PoolMeta, log: dict) -> Optional[dict]:
    """Decode a V2/V3/V4 Swap log into a normalised executed-swap dict.

    Returns ``{price, base_amount, quote_amount, tx_type, trader, tx_hash,
    block_number, log_index, pool}`` or ``None`` when the log cannot be
    decoded as a swap.  Amounts are human units (decimals scaled); ``price``
    is quote per base for the executed swap.
    """
    if not isinstance(log, dict):
        return None
    topics = list(log.get("topics") or [])
    if len(topics) < 2:
        return None
    topic0 = str(topics[0] or "").lower()
    data = _data_bytes(log.get("data"))

    tx_type = ""
    base_raw = 0
    quote_raw = 0
    sqrt_price_x96 = 0
    liquidity = 0
    trader = ""

    if topic0 == TOPIC_V2_SWAP:
        if len(data) < 128:
            return None
        try:
            a0_in, a1_in, a0_out, a1_out = decode_abi(
                ["uint256", "uint256", "uint256", "uint256"], data)
        except Exception:
            return None
        if meta.base_is_token0:
            base_in, base_out = a0_in, a0_out
            quote_in, quote_out = a1_in, a1_out
        else:
            base_in, base_out = a1_in, a1_out
            quote_in, quote_out = a0_in, a0_out
        if quote_in > 0 and base_out > 0 and (quote_in - quote_out) > 0 \
                and (base_out - base_in) > 0:
            tx_type, base_raw, quote_raw = "buy", base_out, quote_in
        elif base_in > 0 and quote_out > 0 and (base_in - base_out) > 0 \
                and (quote_out - quote_in) > 0:
            tx_type, base_raw, quote_raw = "sell", base_in, quote_out
        else:
            return None
        trader = _topic_addr(topics[1]) if len(topics) > 1 else ""

    elif topic0 in (TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE):
        if len(data) < 160:
            return None
        try:
            a0, a1, sqrt_price_x96, _liq, _tick = decode_abi(
                ["int256", "int256", "uint160", "uint128", "int24"], data[:160])
            liquidity = int(_liq)
        except Exception:
            return None
        base_signed, quote_signed = ((a0, a1) if meta.base_is_token0
                                     else (a1, a0))
        if base_signed < 0:
            tx_type = "buy"
        elif base_signed > 0:
            tx_type = "sell"
        else:
            return None
        base_raw = abs(int(base_signed))
        quote_raw = abs(int(quote_signed))
        trader = _topic_addr(topics[1]) if len(topics) > 1 else ""

    elif topic0 == TOPIC_V4_SWAP:
        if len(data) < 160:
            return None
        try:
            a0, a1, sqrt_price_x96, _liq, _tick, _fee = decode_abi(
                ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
                data)
            liquidity = int(_liq)
        except Exception:
            return None
        base_signed, quote_signed = ((a0, a1) if meta.base_is_token0
                                     else (a1, a0))
        if base_signed < 0:
            tx_type = "buy"
        elif base_signed > 0:
            tx_type = "sell"
        else:
            return None
        base_raw = abs(int(base_signed))
        quote_raw = abs(int(quote_signed))
        # V4 topics: [topic0, id, sender]
        trader = _topic_addr(topics[2] if len(topics) > 2 else
                             (topics[1] if len(topics) > 1 else None))
    else:
        return None

    base_amount = float(format_units(base_raw, meta.base_decimals))
    quote_amount = float(format_units(quote_raw, meta.quote_decimals))
    if base_amount <= 0:
        return None
    sqrt_price = (price_from_sqrt_price_x96(meta, sqrt_price_x96)
                  if sqrt_price_x96 else 0.0)
    if quote_amount > 0:
        price = quote_amount / base_amount
        # V3/V4 dust swaps round amounts to a few wei, so the amount ratio can
        # print a 1000x-off price without moving sqrtPriceX96/tick at all
        # (e.g. O's 0.19 USDC/2e-6 USDC dust prints at 8,931).  Trust the
        # event's sqrt price when the amount ratio disagrees wildly.
        if sqrt_price > 0 and (price > sqrt_price * 8.0
                               or price < sqrt_price / 8.0):
            price = sqrt_price
    else:
        price = sqrt_price
        if price <= 0:
            return None

    return {
        "price": float(price),
        "base_amount": base_amount,
        "quote_amount": quote_amount,
        "tx_type": tx_type,
        "trader": trader,
        "tx_hash": str(log.get("transactionHash")
                       or log.get("tx_hash") or ""),
        "block_number": _int(log.get("blockNumber", log.get("block_number"))),
        "log_index": _int(log.get("logIndex", log.get("log_index"))),
        "pool": meta.pool,
        "sqrt_price_x96": int(sqrt_price_x96 or 0),
        "liquidity": int(liquidity or 0),
    }


def decode_initialize_log(log: dict) -> Optional[dict]:
    """Decode a Uniswap v4 PoolManager ``Initialize`` log.

    Topics are ``[topic0, id, currency0, currency1]``; data are the five
    non-indexed pool-key/state words ``fee, tickSpacing, hooks,
    sqrtPriceX96, tick``.  Returns raw lower-case addresses (``address(0)``
    native currency preserved) plus block/log identity, or ``None``.
    """
    if not isinstance(log, dict):
        return None
    topics = list(log.get("topics") or [])
    if len(topics) < 4:
        return None
    if str(topics[0] or "").lower() != TOPIC_V4_INITIALIZE:
        return None
    data = _data_bytes(log.get("data"))
    if len(data) < 160:
        return None
    try:
        fee, tick_spacing, hooks, sqrt_price_x96, tick = decode_abi(
            ["uint24", "int24", "address", "uint160", "int24"], data[:160])
    except Exception:
        return None
    pool_id_raw = str(topics[1] or "").lower()
    if pool_id_raw.startswith("0x"):
        pool_id_raw = pool_id_raw[2:]
    if len(pool_id_raw) != 64:
        return None
    return {
        "pool_id": "0x" + pool_id_raw,
        "currency0": _topic_addr(topics[2]),
        "currency1": _topic_addr(topics[3]),
        "fee": int(fee),
        "tick_spacing": int(tick_spacing),
        "hooks": _addr(hooks),
        "sqrt_price_x96": int(sqrt_price_x96),
        "tick": int(tick),
        "block_number": _int(log.get("blockNumber", log.get("block_number"))),
        "log_index": _int(log.get("logIndex", log.get("log_index"))),
        "tx_hash": str(log.get("transactionHash") or log.get("tx_hash") or ""),
    }


# ── ERC-20 helpers ───────────────────────────────────────────────────────────

def _erc20_cache(rpc) -> dict:
    cache = getattr(rpc, "_erc20_info_cache", None)
    if cache is None:
        cache = {}
        try:
            setattr(rpc, "_erc20_info_cache", cache)
        except Exception:
            pass
    return cache


def decode_string(raw) -> str:
    """Decode an ABI-encoded ERC-20 string (``string`` or ``bytes32``)."""
    data = raw if isinstance(raw, (bytes, bytearray)) else _data_bytes(raw)
    if not data:
        return ""
    try:
        (s,) = decode_abi(["string"], data)
        return str(s)
    except Exception:
        pass
    try:
        (b,) = decode_abi(["bytes32"], data[:32] if len(data) >= 32 else data)
        return bytes(b).split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
    except Exception:
        return ""


_decode_string = decode_string


def _erc20_name_cache(rpc) -> dict:
    cache = getattr(rpc, "_erc20_name_cache", None)
    if cache is None:
        cache = {}
        try:
            setattr(rpc, "_erc20_name_cache", cache)
        except Exception:
            pass
    return cache


async def erc20_name(rpc, token: str) -> str:
    """Cached ERC-20 ``name()`` (``""`` when the token has no name surface)."""
    token_s = str(token or "").strip()
    key = _addr(token_s)
    cache = _erc20_name_cache(rpc)
    if key in cache:
        return str(cache[key])
    try:
        name = decode_string(await rpc.eth_call(token_s, encode_call("name()")))
    except Exception:
        name = ""
    cache[key] = name
    return name


async def erc20_info(rpc, token: str) -> dict:
    """Cached ERC-20 metadata: ``{decimals, symbol, total_supply}``."""
    token_s = str(token or "").strip()
    key = _addr(token_s)
    cache = _erc20_cache(rpc)
    if key in cache:
        return dict(cache[key])

    decimals = None
    res = await rpc.eth_call(token_s, encode_call("decimals()"))
    vals = decode_abi(["uint8"], res)
    if vals:
        decimals = int(vals[0])
    if decimals is None:
        raise RuntimeError(f"erc20_decimals_unavailable: {token_s}")

    symbol = ""
    try:
        symbol = _decode_string(
            await rpc.eth_call(token_s, encode_call("symbol()")))
    except Exception:
        symbol = ""

    total_supply = 0
    try:
        (ts,) = await _rpc_decode(rpc, token_s, "totalSupply()", ["uint256"])
        total_supply = int(ts)
    except Exception:
        total_supply = 0

    info = {"decimals": decimals, "symbol": symbol,
            "total_supply": total_supply}
    cache[key] = dict(info)
    return info


async def erc20_balance(rpc, token: str, owner: str) -> int:
    """Raw ERC-20 ``balanceOf(owner)`` integer."""
    data = encode_call("balanceOf(address)", ["address"], [owner])
    res = await rpc.eth_call(token, data)
    if not res or res == "0x":
        return 0
    vals = decode_abi(["uint256"], res)
    return int(vals[0]) if vals else 0


def format_units(raw, decimals: int) -> Decimal:
    """Raw integer token units → human Decimal using exact decimal scaling."""
    return Decimal(int(raw)) / (Decimal(10) ** int(decimals))


def parse_units(value, decimals: int) -> int:
    """Human amount → raw integer units, truncating toward zero (never over)."""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return int(d * (Decimal(10) ** int(decimals)))


__all__ = [
    "PoolMeta", "TOPIC_V2_SWAP", "TOPIC_V3_SWAP",
    "TOPIC_V3_SWAP_PANCAKE", "TOPIC_V4_SWAP", "TOPIC_V4_INITIALIZE",
    "swap_log_filter", "resolve_pool_meta", "decode_swap_log",
    "decode_initialize_log", "price_from_sqrt_price_x96",
    "erc20_info", "erc20_name", "erc20_balance", "decode_string",
    "format_units", "parse_units",
]
