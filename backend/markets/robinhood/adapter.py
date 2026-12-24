"""Robinhood Chain market adapter — config + thin Robinhood-specific fixes.

The shared ``EvmMarketAdapter`` does discovery / enrichment / probe / tape /
history / execution generically.  Robinhood Chain needs a few branch-local
adaptations (kept here so the shared toolkit stays untouched):

* GeckoTerminal list endpoints omit fee fields (the fee only appears in the
  pool name or the single-pool endpoint) and DexScreener labels are bare
  ``v3``/``v4``.  ``resolve()`` therefore reads ``fee()`` on-chain for v3
  pools and recovers v4 ``(fee, tick_spacing, hooks)`` from the PoolManager
  ``Initialize`` log (needed by ``EvmExecutionAdapter``).
* The Uniswap v3 pools route through the Universal Router, whose router spec
  ``kind`` is ``universal``; the shared ``resolve_pool_meta`` maps that hint
  to ``v2`` (wrong Swap topic).  ``_RobinhoodTapeClient`` corrects the meta
  kind to ``v3`` before decoding logs.
* The Transfer-log holder screen normally starts at the pool-creation block,
  which misses the token's mint (and creator) when the token was deployed
  before liquidity was added.  For pools whose creation is inside the
  bounded 200k-block window, ``screen()`` starts at the window start so the
  full transfer history (including the initial mint) is reconstructed.
  Established pools outside that window go through the shared screen path,
  where GoPlus chain 4663 provides the holder/security verdict.
* GeckoTerminal's public quota is bursty; the shared client's 2 s floor is
  raised to 3 s for Robinhood.
"""

from __future__ import annotations

import logging
import re

from eth_abi import encode as abi_encode
from eth_utils import keccak

from ..base import MarketPool
from ..evm.adapter import EvmMarketAdapter, ZERO_ADDRESS
from ..evm.dex import decode_swap_log, resolve_pool_meta
from ..evm.rpc import EvmRpc, decode_abi, encode_call
from ..evm.screen import (
    MAX_HOLDER_SCAN_BLOCKS, TOPIC_TRANSFER, screen_evm_token,
)
from ..evm.tape import EvmTapeClient
from .config import ROBINHOOD_CONFIG, ROBINHOOD_GECKO_MIN_INTERVAL_S

logger = logging.getLogger("markets.robinhood.adapter")

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

TOPIC_V4_INITIALIZE = "0x" + keccak(
    text="Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)"
).hex()

# Standard Uniswap v4 fee/tick-spacing pairs used as a fallback when the
# Initialize log cannot be located (e.g. creation timestamp missing).
_V4_STANDARD_TIERS = (
    (100, 1), (500, 10), (2500, 50), (3000, 60), (10000, 200),
)


def _to_int(value, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, int):
        return value
    try:
        s = str(value).strip()
        return int(s, 16) if s.startswith(("0x", "0X")) else int(s)
    except (TypeError, ValueError):
        return default


def _block_timestamp(blk) -> int:
    if isinstance(blk, dict):
        return _to_int(blk.get("timestamp"), 0)
    return 0


class _RobinhoodTapeClient(EvmTapeClient):
    """Tape client that fixes the shared ``universal`` router kind bug.

    ``resolve_pool_meta`` sees ``cfg.routers["uniswap-v3-robinhood"]["kind"]
    == "universal"`` and classifies the pool as ``v2``, so the log filter
    subscribes to the V2 Swap topic and the stream is silent.  The pool is a
    normal Uniswap v3 pool; patch the decoded meta to ``v3``.
    """

    async def _ensure_meta(self):
        meta = await super()._ensure_meta()
        dex = str(getattr(meta, "dex", "") or "").lower()
        if meta.kind == "v2" and ("v3" in dex or "universal" in
                                  str((getattr(self.cfg, "routers", {}) or {})
                                      .get(meta.dex, {}).get("kind", "")).lower()):
            meta.kind = "v3"
        if meta.kind == "v3" and meta.fee_tier is None and meta.pool:
            try:
                (fee_raw,) = decode_abi(
                    ["uint24"],
                    await self._ensure_rpc().eth_call(
                        meta.pool, encode_call("fee()")))
                meta.fee_tier = int(fee_raw)
            except Exception:
                pass
        return meta


class RobinhoodMarketAdapter(EvmMarketAdapter):
    """Robinhood Chain memecoin pipeline (Uniswap v3/v4 + Pancake v3)."""

    config = ROBINHOOD_CONFIG

    def __init__(self, config=None):
        super().__init__(config)
        self._v4_params_cache: dict[str, tuple[int, int, str]] = {}

    # ── clients / validation ───────────────────────────────────────────
    def discovery_client(self):
        if self._discovery_client is None:
            from pulse import GeckoPulseClient
            cfg = self.config
            self._discovery_client = GeckoPulseClient(
                min_interval_s=ROBINHOOD_GECKO_MIN_INTERVAL_S,
                network=cfg.network, dex_ids=cfg.dex_ids,
                market=cfg.market_id)
        return self._discovery_client

    def validate_address(self, value: str) -> bool:
        s = str(value or "").strip()
        return bool(_ADDRESS_RE.match(s) or _BYTES32_RE.match(s))

    # ── token resolution ───────────────────────────────────────────────
    async def resolve(self, user_input: str, pool: str = ""):
        info = await super().resolve(user_input, pool)
        if not info:
            return None
        dex = str(info.get("dex") or "")
        pair = str(info.get("pair_address") or info.get("pool") or "")
        try:
            if self._is_v4(dex, pair):
                await self._fill_v4_params(info)
            elif "v3" in dex.lower() or len(pair) == 42:
                await self._fill_v3_fee(info)
        except Exception as e:
            logger.debug("[Robinhood] pool param resolve failed: %s", e)
        return info

    def _is_v4(self, dex: str, pool: str) -> bool:
        spec = (self.config.routers or {}).get(dex) or {}
        return bool(
            "v4" in str(dex).lower()
            or str(spec.get("kind") or "").lower() == "v4"
            or spec.get("v4")
            or _BYTES32_RE.match(str(pool or "").strip())
        )

    async def _fill_v3_fee(self, info: dict) -> None:
        pool = str(info.get("pair_address") or info.get("pool") or "")
        if not _ADDRESS_RE.match(pool):
            return
        try:
            (fee_raw,) = decode_abi(
                ["uint24"],
                await self._rpc().eth_call(pool, encode_call("fee()")))
            fee = int(fee_raw)
            if 0 < fee <= 1_000_000:
                info["fee_tier"] = fee
        except Exception as e:
            logger.debug("[Robinhood] v3 fee() read failed for %s: %s",
                         pool, e)

    @staticmethod
    async def _find_block_for_ts(rpc, latest: int, created_at: float):
        """First block whose timestamp >= created_at (binary search)."""
        if latest <= 0:
            return None
        lo, hi = 0, int(latest)
        hi_ts = _block_timestamp(await rpc.get_block(hi))
        if hi_ts <= 0 or hi_ts < created_at:
            return None
        while lo < hi:
            mid = (lo + hi) // 2
            ts = _block_timestamp(await rpc.get_block(mid))
            if ts <= 0:
                # Missing block metadata: give up rather than loop blindly.
                return None
            if ts < created_at:
                lo = mid + 1
            else:
                hi = mid
        return lo

    async def _v4_initialize_log(self, pool_id: str, created_at: float,
                                 rpc) -> dict | None:
        try:
            latest = int(await rpc.block_number())
        except Exception:
            return None
        if created_at <= 0:
            return None
        if created_at > 1e11:
            created_at /= 1000.0
        cb = await self._find_block_for_ts(rpc, latest, created_at)
        if cb is None:
            return None
        manager = str(self.config.pool_manager or "")
        if not manager:
            return None
        # Initialize is emitted in the block that creates the pool; widen a
        # little because multiple Robinhood blocks share a second.
        lo = max(0, cb - 500)
        hi = min(latest, cb + 500)
        try:
            logs = await rpc.get_logs(
                manager, [TOPIC_V4_INITIALIZE, pool_id], lo, hi)
        except Exception as e:
            logger.debug("[Robinhood] Initialize log fetch failed: %s", e)
            return None
        for lg in logs or []:
            if not isinstance(lg, dict):
                continue
            topics = [str(t).lower() for t in (lg.get("topics") or [])]
            if len(topics) >= 2 and topics[1] == pool_id.lower():
                return lg
        return None

    def _brute_force_v4_params(self, info: dict, pool_id: str):
        base = str(info.get("mint") or info.get("base_token") or "").lower()
        if not _ADDRESS_RE.match(base):
            return None
        quote = str(info.get("quote_token") or "").lower()
        wrapped = str(self.config.wrapped_native or "").lower()
        quotes = []
        for q in (quote, ZERO_ADDRESS, wrapped):
            if q and q not in quotes:
                quotes.append(q)
        for q in quotes:
            c0, c1 = sorted([base, q])
            for fee, ts in _V4_STANDARD_TIERS:
                raw = abi_encode(
                    ["address", "address", "uint24", "int24", "address"],
                    [c0, c1, int(fee), int(ts), ZERO_ADDRESS])
                if ("0x" + keccak(raw).hex()).lower() == pool_id.lower():
                    return int(fee), int(ts), ZERO_ADDRESS
        return None

    async def _fill_v4_params(self, info: dict) -> None:
        pool_id = str(info.get("pool_id") or info.get("pair_address") or "")
        pool_id = pool_id.strip().lower()
        if not _BYTES32_RE.match(pool_id):
            return
        cached = self._v4_params_cache.get(pool_id)
        if cached is not None:
            fee, ts, hooks = cached
            info["fee_tier"] = fee
            info["tick_spacing"] = ts
            info["hooks"] = hooks
            return
        created = float(info.get("created_at") or 0.0)
        params = None
        try:
            log = await self._v4_initialize_log(pool_id, created,
                                                self._rpc())
            if log is not None:
                vals = decode_abi(
                    ["uint24", "int24", "address", "uint160", "int24"],
                    log.get("data"))
                fee, ts, hooks = int(vals[0]), int(vals[1]), str(vals[2])
                if 0 <= fee <= 1_000_000 and ts > 0:
                    params = (fee, ts, hooks.lower())
        except Exception as e:
            logger.debug("[Robinhood] Initialize decode failed: %s", e)
        if params is None:
            params = self._brute_force_v4_params(info, pool_id)
        if params is None:
            return
        fee, ts, hooks = params
        self._v4_params_cache[pool_id] = params
        info["fee_tier"] = fee
        info["tick_spacing"] = ts
        info["hooks"] = hooks

    # ── screen ─────────────────────────────────────────────────────────
    async def screen(self, pool: MarketPool, cfg=None):
        """On-chain holder screen, including pre-pool-creation mint logs.

        For pools created inside the bounded scan window, start the Transfer
        log scan at the window start so the token's initial mint (and thus
        the creator's remaining balance) is reconstructed.  Tokens older than
        the window stay fail-closed (``screen_unavailable``).
        """
        created = float(getattr(pool, "created_at", 0.0) or 0.0)
        if created <= 0:
            return await super().screen(pool, cfg)
        if created > 1e11:
            created /= 1000.0
        rpc = self._rpc()
        try:
            latest = int(await rpc.block_number())
            # Leave a small block margin inside the bounded window: the
            # shared scanner advances latest after this probe and rejects a
            # creation_block older than max(0, latest - MAX_HOLDER_SCAN_BLOCKS).
            low = max(0, latest - MAX_HOLDER_SCAN_BLOCKS + 2_000)
            low_blk = await rpc.get_block(low)
            low_ts = _block_timestamp(low_blk)
        except Exception as e:
            logger.debug("[Robinhood] screen block lookup failed: %s", e)
            low_ts = 0
        if low_ts > 0 and low_ts <= created:
            # Pool/launch is within the bounded Transfer-log window: start
            # the exact reconstruction at the window start so the initial
            # mint (and creator balance) is included.  Use the same adaptive
            # probe/screen configs as the shared path (regime-scaled).
            eff_cfg, eff_adapter = self._effective_probe_screen_configs(cfg)
            return await screen_evm_token(
                eff_cfg, pool, adapter_cfg=eff_adapter, rpc=rpc,
                token_info={"creation_block": int(low)})
        # Established pool: shared path (GoPlus 4663, exact on-chain logs for
        # younger pools, fail-closed if neither source is available).
        return await super().screen(pool, cfg)

    # ── tape ───────────────────────────────────────────────────────────
    def stream_client(self, token_info: dict, timeframe: str):
        return _RobinhoodTapeClient(
            self.config, token_info, rpc=self._rpc(),
            gecko_client=getattr(self, "_discovery_client", None),
            # RH public RPC caps requests low; 5 concurrent 1 s pollers
            # tripped 429s.  2 s polling still catches up every log via the
            # block cursor and preserves exact block timestamps.
            poll_seconds=2.0)


ADAPTER = RobinhoodMarketAdapter()
