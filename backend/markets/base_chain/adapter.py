"""Base market adapter — config-only subclass of the shared EVM adapter.

Two Base-specific metadata fixes live here (the shared EVM toolkit is left
untouched):

* **GeckoTerminal pool fee tiers.**  ``/networks/base/tokens/{addr}/pools``
  does not return ``pool_fee_percentage``/``fee_percentage``; the fee is only
  encoded in the pool name suffix (``"... / USDC 0.05%"``).  The shared
  parser therefore yields ``fee_tier=None``.  :meth:`_gecko_pools_for` fills
  it from the name, and :meth:`resolve` falls back to an on-chain ``fee()``
  read for v3 pools when the fee came only from a router default.
* **Uniswap v4 pool key fee / tick spacing.**  v4 execution needs both
  ``fee`` and ``tick_spacing`` (``EvmExecutionAdapter._v4_params``), but the
  pool key is not returned by Gecko/DexScreener.  The pool id is
  ``keccak(abi.encode(currency0, currency1, fee, tickSpacing, hooks))``; we
  match it against the standard fee/tick-spacing table (plus the dynamic-fee
  flag ``0x800000``) and publish ``fee_tier``/``tick_spacing`` in token_info.
  Verified on Base ``O/USDC`` v4: pool id matches fee=0, tickSpacing=1.
"""

from __future__ import annotations

from typing import Optional

from eth_abi import encode as abi_encode
from eth_utils import keccak

from ..evm.adapter import EvmMarketAdapter
from ..evm.discovery import fee_tier_from_gecko_pct
from ..evm.rpc import decode_abi, encode_call
from .config import BASE_CONFIG

ZERO_ADDRESS = "0x" + "00" * 20
DYNAMIC_FEE_FLAG = 0x800000  # Uniswap v4 LPFeeLibrary.DYNAMIC_FEE_FLAG

# Standard v4 fee tiers + the dynamic-fee flag, with common tick spacings.
_V4_FEE_CANDIDATES = (
    500, 3000, 10000, 100, 2500, 0, DYNAMIC_FEE_FLAG,
)
_V4_TICK_SPACING_CANDIDATES = (
    10, 60, 200, 1, 2, 5, 20, 50, 100, 500, 1000, 2000,
)

# OpenZeppelin/Gecko pool names append the fee tier to the quote side:
# "O / USDC 0.05%" -> 500, "GEN / USDC 0.01%" -> 100, "DRB / WETH 1%" -> 10000.
def fee_tier_from_pool_name(name: str) -> Optional[int]:
    """Extract the Uniswap-style fee tier from a Gecko pool name suffix."""
    s = str(name or "").strip()
    if "/" not in s:
        return None
    tail = s.split("/", 1)[1].strip()
    parts = tail.split()
    if not parts or not parts[-1].endswith("%"):
        return None
    return fee_tier_from_gecko_pct(parts[-1][:-1])


def v4_pool_key_params(
    pool_id: str,
    base_token: str,
    quote_token: str,
    *,
    quote_is_native: bool = False,
    wrapped_native: str = "",
    hooks: str = ZERO_ADDRESS,
) -> Optional[dict]:
    """Recover ``{fee, tick_spacing, hooks}`` from a v4 pool id.

    Tries both the wrapped and zero-address (native ETH) currency for
    native-quoted pools, matching ``keccak(abi.encode(c0, c1, fee, ts,
    hooks))`` against the pool id.  Returns ``None`` when the pool key uses a
    custom fee/tick spacing or a hook not covered by the candidate table.
    """
    pid = str(pool_id or "").strip().lower()
    base = str(base_token or "").strip().lower()
    if len(pid) != 66 or not pid.startswith("0x") or not base:
        return None
    quotes: list[str] = []
    for cand in (quote_token,
                 wrapped_native if quote_is_native else "",
                 ZERO_ADDRESS if quote_is_native else ""):
        q = str(cand or "").strip().lower()
        if q and q not in quotes:
            quotes.append(q)
    hook_candidates = []
    for h in (hooks, ZERO_ADDRESS):
        hh = str(h or ZERO_ADDRESS).strip().lower()
        if hh not in hook_candidates:
            hook_candidates.append(hh)
    for q in quotes:
        c0, c1 = sorted([base, q])
        for hook in hook_candidates:
            for fee in _V4_FEE_CANDIDATES:
                for ts in _V4_TICK_SPACING_CANDIDATES:
                    raw = abi_encode(
                        ["address", "address", "uint24", "int24", "address"],
                        [c0, c1, fee, ts, hook])
                    if "0x" + keccak(raw).hex() == pid:
                        return {"fee": int(fee), "tick_spacing": int(ts),
                                "hooks": hook}
    return None


class BaseMarketAdapter(EvmMarketAdapter):
    """Base memecoin pipeline: Uniswap v3/v4 + Pancake v3 + Aerodrome tape."""

    config = BASE_CONFIG

    async def _gecko_pools_for(self, token: str) -> list[dict]:
        pools = await super()._gecko_pools_for(token)
        for p in pools:
            if p.get("fee_tier") is None:
                ft = fee_tier_from_pool_name(p.get("name"))
                if ft is not None:
                    p["fee_tier"] = ft
        return pools

    async def _onchain_pool_fee(self, pool: str) -> Optional[int]:
        """Read a Uniswap-v3/Slipstream pool's ``fee()`` (uint24) from chain."""
        try:
            res = await self._rpc().eth_call(
                str(pool), encode_call("fee()"))
            if not res or res == "0x":
                return None
            vals = decode_abi(["uint24"], res)
            return int(vals[0]) if vals else None
        except Exception:
            return None

    async def resolve(self, user_input: str, pool: str = "") -> Optional[dict]:
        info = await super().resolve(user_input, pool=pool)
        if not info:
            return None
        cfg = self.config
        dex = str(info.get("dex") or "")
        pool_addr = str(info.get("pair_address") or info.get("pool") or "")
        pool_id = str(info.get("pool_id") or "")
        if pool_id or len(pool_addr) == 66:
            params = v4_pool_key_params(
                pool_id or pool_addr,
                str(info.get("mint") or ""),
                str(info.get("quote_token") or ""),
                quote_is_native=bool(info.get("quote_is_native")),
                wrapped_native=cfg.wrapped_native)
            if params:
                info["fee_tier"] = int(params["fee"])
                info["tick_spacing"] = int(params["tick_spacing"])
                if params.get("hooks"):
                    info["hooks"] = str(params["hooks"])
            return info

        spec = (cfg.routers or {}).get(dex) or {}
        kind = str(spec.get("kind") or "").lower()
        is_v3ish = (kind == "v3" or "v3" in dex.lower()
                    or "slipstream" in dex.lower())
        if is_v3ish and len(pool_addr) == 42:
            default_fee = spec.get("default_fee", spec.get("fee"))
            cur = info.get("fee_tier")
            need_chain = cur is None or (
                default_fee is not None and int(cur) == int(default_fee))
            if need_chain:
                chain_fee = await self._onchain_pool_fee(pool_addr)
                if chain_fee is not None:
                    info["fee_tier"] = chain_fee
        return info


ADAPTER = BaseMarketAdapter()
