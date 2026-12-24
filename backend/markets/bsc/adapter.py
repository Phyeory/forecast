"""BNB Smart Chain market adapter — PancakeSwap v2/v3 + Uniswap v4 + launchpad migrators."""

from __future__ import annotations

import logging
from typing import Optional

from eth_utils import keccak

from ..base import MarketPool
from ..evm.adapter import EvmMarketAdapter
from ..evm.rpc import decode_abi
from .config import BSC_CONFIG

logger = logging.getLogger("markets.bsc.adapter")

# Launchpad contracts whose post-migration V2 pools can be discovered without
# GeckoTerminal quota (ROI audit 2026-12-24: Flap is the largest non-Pump
# launchpad; Four.meme is the main BSC competitor).
FLAP_PORTAL = "0xe2cE6ab80874Fa9Fa2aAE65D277Dd6B8e65C9De0"
FOURMEME_TOKEN_MANAGER2 = "0x5c952063c7fc8610FFDB798152D69F0B9550762b"
TOPIC_FLAP_LAUNCHED_TO_DEX = "0x" + keccak(
    text="LaunchedToDEX(address,address,uint256,uint256)").hex()
TOPIC_FOURMEME_LIQ_ADDED = "0x" + keccak(
    text="LiquidityAdded(address,uint256,address,uint256)").hex()
SCAN_BLOCKS = 3000


class BscMarketAdapter(EvmMarketAdapter):
    """BSC memecoin pipeline (PancakeSwap v2/v3 + Uniswap v4 + launchpad migrators)."""

    config = BSC_CONFIG

    async def _launchpad_pools(self) -> list[MarketPool]:
        """Discover freshly migrated Flap / Four.meme pools from on-chain logs."""
        rpc = self._rpc()
        try:
            latest = int(await rpc.block_number())
        except Exception:
            return []
        start = max(0, latest - SCAN_BLOCKS)
        out: list[MarketPool] = []
        # Flap: LaunchedToDEX(token, pool, amount, eth) — non-indexed args.
        try:
            logs = await rpc.get_logs(
                FLAP_PORTAL, [TOPIC_FLAP_LAUNCHED_TO_DEX], start, latest)
            for lg in logs or []:
                try:
                    token, pool, _amt, _eth = decode_abi(
                        ["address", "address", "uint256", "uint256"],
                        str(lg.get("data") or "0x"))
                except Exception:
                    continue
                tok = str(token or "").lower()
                pl = str(pool or "").lower()
                if not self.validate_address(tok) or not self.validate_address(pl):
                    continue
                out.append(MarketPool(
                    market=self.spec.id, mint=tok, pool=pl,
                    quote_mint=str(self.config.wrapped_native or ""),
                    quote_symbol="WBNB", dex="pancakeswap_v2",
                    network=self.config.chain, created_at=0.0,
                    name="", symbol="", source="flap_migrated",
                    extra={"launchpad": "flap"}))
        except Exception as e:
            logger.debug("[BscAdapter] flap migration scan failed: %s", e)
        # Four.meme: LiquidityAdded(base, offers, quote, funds) — pool not in
        # event; enrich() resolves the deepest pair for the token from DS.
        try:
            logs = await rpc.get_logs(
                FOURMEME_TOKEN_MANAGER2, [TOPIC_FOURMEME_LIQ_ADDED],
                start, latest)
            for lg in logs or []:
                try:
                    base, _offers, quote, _funds = decode_abi(
                        ["address", "uint256", "address", "uint256"],
                        str(lg.get("data") or "0x"))
                except Exception:
                    continue
                tok = str(base or "").lower()
                if not self.validate_address(tok):
                    continue
                out.append(MarketPool(
                    market=self.spec.id, mint=tok, pool="",
                    quote_mint=str(quote or "").lower(),
                    quote_symbol="WBNB" if str(quote or "").lower()
                    == str(self.config.wrapped_native or "").lower() else "",
                    dex="pancakeswap_v2", network=self.config.chain,
                    created_at=0.0, name="", symbol="",
                    source="fourmeme_migrated",
                    extra={"launchpad": "fourmeme"}))
        except Exception as e:
            logger.debug("[BscAdapter] fourmeme migration scan failed: %s", e)
        return out

    async def discover(self) -> list[MarketPool]:
        pools = await super().discover()
        extra = await self._launchpad_pools()
        if extra:
            seen = {str(p.mint).lower() for p in pools}
            for p in extra:
                if p.mint.lower() not in seen:
                    seen.add(p.mint.lower())
                    pools.append(p)
        return pools


ADAPTER = BscMarketAdapter()
