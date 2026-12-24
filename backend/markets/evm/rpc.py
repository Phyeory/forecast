"""Async EVM JSON-RPC client with endpoint failover and ABI helpers.

Only the methods the shared EVM market toolkit needs are wrapped.  The client
is transport-injectable: pass ``transport(url, method, params) -> result`` to
unit-test call paths without any network or aiohttp session.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import Any, Callable, Optional

import aiohttp
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak

logger = logging.getLogger("markets.evm.rpc")

_TAGS = {"latest", "pending", "earliest", "safe", "finalized"}
_MAX_BLOCK_CACHE = 512


def function_selector(signature: str) -> bytes:
    """4-byte selector of a canonical function signature."""
    return keccak(text=str(signature))[:4]


def encode_call(signature: str, arg_types=(), args=()) -> str:
    """ABI-encode a function call: ``0x`` + selector + encoded arguments."""
    selector = function_selector(signature)
    body = abi_encode(list(arg_types), list(args)) if arg_types else b""
    return "0x" + (selector + body).hex()


def decode_abi(types, data) -> tuple:
    """Decode ABI data (hex string or bytes) into a tuple; empty → ``()``."""
    if isinstance(data, str):
        raw = data[2:] if data.startswith(("0x", "0X")) else data
        if not raw:
            return ()
        raw_bytes = bytes.fromhex(raw)
    else:
        raw_bytes = bytes(data or b"")
    if not raw_bytes:
        return ()
    return tuple(abi_decode(list(types), raw_bytes))


def encode_abi(types, args) -> str:
    """ABI-encode values and return a ``0x`` hex string."""
    return "0x" + abi_encode(list(types), list(args)).hex()


def _hex_block(block) -> str:
    """Normalise an int block number or string tag to JSON-RPC hex/tag."""
    if isinstance(block, str):
        s = block.strip()
        if s in _TAGS or s.startswith(("0x", "0X")):
            return s
        return hex(int(s))
    return hex(int(block))


def _parse_int(value: Any, default: int = 0) -> int:
    """Parse a JSON-RPC quantity (hex string or int) to int."""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        s = str(value).strip()
        if not s:
            return default
        return int(s, 16) if s.startswith(("0x", "0X")) else int(s, 16)
    except (TypeError, ValueError):
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return default


class EvmRpc:
    """Minimal async EVM JSON-RPC client (failover + simple retries)."""

    def __init__(self, rpc_urls, *, timeout_s: float = 12.0,
                 max_attempts: int = 2, retry_backoff_s: float = 0.25,
                 transport: Optional[Callable] = None):
        self.rpc_urls = tuple(str(u) for u in (rpc_urls or ()))
        self.timeout_s = float(timeout_s)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._transport = transport
        self._active_idx = 0
        self._session: Optional[aiohttp.ClientSession] = None
        self._request_id = 0
        self._block_cache: dict[str, Optional[dict]] = {}
        self._ts_cache: dict[int, int] = {}

    # ── transport plumbing ──────────────────────────────────────────────
    def _ordered_urls(self) -> list[str]:
        if not self.rpc_urls:
            raise RuntimeError("evm_rpc_no_urls")
        n = len(self.rpc_urls)
        start = self._active_idx % n
        return [self.rpc_urls[(start + i) % n] for i in range(n)]

    def _mark_ok(self, url: str) -> None:
        try:
            self._active_idx = self.rpc_urls.index(url)
        except ValueError:
            pass

    async def _post_raw(self, url: str, payload) -> Any:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_s))
        async with self._session.post(
                url, json=payload,
                headers={"Content-Type": "application/json"}) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}: {text[:200]}")
            return json.loads(text)

    async def _call_url(self, url: str, method: str, params: list) -> Any:
        if self._transport is not None:
            res = self._transport(url, method, params)
            if inspect.isawaitable(res):
                res = await res
            return res
        self._request_id += 1
        payload = {"jsonrpc": "2.0", "id": self._request_id,
                   "method": method, "params": list(params)}
        data = await self._post_raw(url, payload)
        if isinstance(data, dict) and data.get("error") is not None:
            raise RuntimeError(f"RPC {method}: {data['error']}")
        if not isinstance(data, dict):
            raise RuntimeError(f"RPC {method}: malformed response")
        return data.get("result")

    async def call(self, method: str, params: list) -> Any:
        """Single JSON-RPC call with endpoint failover and retry backoff."""
        last_err: Optional[BaseException] = None
        urls = self._ordered_urls()
        for attempt in range(self.max_attempts):
            for url in urls:
                try:
                    res = await self._call_url(url, method, params)
                    self._mark_ok(url)
                    return res
                except Exception as e:
                    last_err = e
                    logger.debug("[EvmRpc] %s on %s failed: %s", method, url, e)
            if attempt + 1 < self.max_attempts and self.retry_backoff_s > 0:
                await asyncio.sleep(self.retry_backoff_s * (2 ** attempt))
        raise RuntimeError(f"EVM RPC {method} failed on all endpoints: {last_err}")

    async def batch(self, calls) -> list:
        """Execute several ``(method, params)`` calls; results in input order."""
        pairs = list(calls or [])
        if not pairs:
            return []
        if self._transport is not None:
            return [await self.call(m, p) for m, p in pairs]
        last_err: Optional[BaseException] = None
        urls = self._ordered_urls()
        payload = [
            {"jsonrpc": "2.0", "id": i + 1, "method": m, "params": list(p)}
            for i, (m, p) in enumerate(pairs)
        ]
        for attempt in range(self.max_attempts):
            for url in urls:
                try:
                    resp = await self._post_raw(url, payload)
                    if not isinstance(resp, list):
                        raise RuntimeError("batch response is not a list")
                    by_id = {int(x.get("id", 0)): x for x in resp
                             if isinstance(x, dict)}
                    out = []
                    for i in range(len(pairs)):
                        item = by_id.get(i + 1)
                        if item is None:
                            raise RuntimeError("batch response missing id")
                        if item.get("error") is not None:
                            raise RuntimeError(f"batch item {i}: {item['error']}")
                        out.append(item.get("result"))
                    self._mark_ok(url)
                    return out
                except Exception as e:
                    last_err = e
            if attempt + 1 < self.max_attempts and self.retry_backoff_s > 0:
                await asyncio.sleep(self.retry_backoff_s * (2 ** attempt))
        raise RuntimeError(f"EVM RPC batch failed on all endpoints: {last_err}")

    # ── typed wrappers ──────────────────────────────────────────────────
    async def eth_call(self, to: str, data: str, block="latest") -> str:
        result = await self.call("eth_call", [{"to": to, "data": data}, _hex_block(block)])
        return result if isinstance(result, str) and result else "0x"

    async def get_code(self, address: str, block="latest") -> str:
        result = await self.call("eth_getCode", [address, _hex_block(block)])
        return result if isinstance(result, str) else "0x"

    async def get_logs(self, address, topics, from_block, to_block) -> list:
        flt: dict = {
            "fromBlock": _hex_block(from_block),
            "toBlock": _hex_block(to_block),
        }
        if address:
            flt["address"] = address
        if topics is not None:
            flt["topics"] = topics
        res = await self.call("eth_getLogs", [flt])
        return list(res or [])

    async def get_receipt(self, tx_hash: str) -> Optional[dict]:
        res = await self.call("eth_getTransactionReceipt", [tx_hash])
        return res if isinstance(res, dict) else None

    async def get_transaction(self, tx_hash: str) -> Optional[dict]:
        res = await self.call("eth_getTransactionByHash", [tx_hash])
        return res if isinstance(res, dict) else None

    async def get_tx_count(self, address: str, block="pending") -> int:
        res = await self.call("eth_getTransactionCount",
                              [address, _hex_block(block)])
        return _parse_int(res, 0)

    async def gas_price(self) -> int:
        return _parse_int(await self.call("eth_gasPrice", []), 0)

    async def max_priority_fee(self) -> int:
        return _parse_int(await self.call("eth_maxPriorityFeePerGas", []), 0)

    async def estimate_gas(self, tx: dict) -> int:
        payload = {k: v for k, v in tx.items() if v is not None}
        res = await self.call("eth_estimateGas", [payload])
        return _parse_int(res, 0)

    async def send_raw_tx(self, raw_hex: str) -> str:
        res = await self.call("eth_sendRawTransaction", [raw_hex])
        if isinstance(res, bytes):
            return "0x" + res.hex()
        return str(res or "")

    async def block_number(self) -> int:
        return _parse_int(await self.call("eth_blockNumber", []), 0)

    async def get_balance(self, address: str, block="latest") -> int:
        res = await self.call("eth_getBalance", [address, _hex_block(block)])
        return _parse_int(res, 0)

    async def get_block(self, block) -> Optional[dict]:
        key = _hex_block(block)
        if key in self._block_cache:
            return self._block_cache[key]
        res = await self.call("eth_getBlockByNumber", [key, False])
        blk = res if isinstance(res, dict) else None
        if len(self._block_cache) >= _MAX_BLOCK_CACHE:
            self._block_cache.pop(next(iter(self._block_cache)), None)
        self._block_cache[key] = blk
        return blk

    async def block_timestamp(self, block) -> int:
        """Unix timestamp of a block (number, hex string or tag), cached."""
        if isinstance(block, str) and block.strip() in _TAGS:
            blk = await self.get_block(block.strip())
            return _parse_int((blk or {}).get("timestamp"), 0)
        num = _parse_int(block, 0)
        if num in self._ts_cache:
            return self._ts_cache[num]
        blk = await self.get_block(num)
        ts = _parse_int((blk or {}).get("timestamp"), 0)
        if ts > 0:
            if len(self._ts_cache) >= _MAX_BLOCK_CACHE:
                self._ts_cache.pop(next(iter(self._ts_cache)), None)
            self._ts_cache[num] = ts
        return ts

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


__all__ = [
    "EvmRpc", "function_selector", "encode_call", "decode_abi", "encode_abi",
]
