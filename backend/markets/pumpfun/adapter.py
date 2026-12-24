"""Native Solana Pump.fun / PumpSwap adapter (delegates to the existing stack).

Kept as a thin adapter so the registry lists the original market alongside
every extension, while the native autofeed / stream / execution paths remain
byte-identical to the pre-adapter build.
"""

from __future__ import annotations

import re

from ..base import MarketAdapter, MarketPool, MarketSpec

_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_SUB_MINUTE_TFS = {"1s", "5s", "15s"}


class PumpfunAdapter(MarketAdapter):
    spec = MarketSpec(
        id="pumpfun",
        label="Pump.fun / PumpSwap (Solana)",
        kind="memecoin",
        chain="solana",
        quote_symbol="SOL",
        native_symbol="SOL",
        explorer="https://solscan.io/tx",
        default_timeframe="1s",
        supports_autofeed=True,
        supports_recorder=True,
        supports_live=True,
        ui_tab="execution",
        description="Native Solana Pump.fun bonding curves + PumpSwap graduated pools.",
    )

    def validate_address(self, value: str) -> bool:
        return bool(_BASE58_RE.match(str(value or "").strip()))

    async def resolve(self, user_input: str, pool: str = ""):
        from pumpfun_client import resolve_input
        mint, info = await resolve_input(user_input)
        if not info:
            return None
        info = dict(info)
        info.setdefault("mint", mint)
        info.setdefault("market", "pumpfun")
        info.setdefault("chain", "solana")
        info.setdefault("quote_symbol", "SOL")
        return info

    def stream_client(self, token_info: dict, timeframe: str):
        from pumpfun_client import (
            DexScreenerPollClient, PumpFunWSClient, PumpSwapRPCClient,
        )
        live_source = token_info.get("_live_source", "pumpportal")
        mint = str(token_info.get("mint") or token_info.get("address") or "")
        pair = token_info.get("pair_address") or mint
        if live_source == "solana_rpc" and token_info.get("pair_address"):
            return PumpSwapRPCClient(pair)
        if live_source == "dexscreener":
            poll_seconds = 0.25 if timeframe in _SUB_MINUTE_TFS else 0.5
            return DexScreenerPollClient(pair, poll_seconds=poll_seconds)
        return PumpFunWSClient(mint)

    def fallback_stream_client(self, token_info: dict, timeframe: str):
        from pumpfun_client import PumpFunWSClient
        mint = str(token_info.get("mint") or token_info.get("address") or "")
        return PumpFunWSClient(mint)

    async def historical_candles(self, token_info: dict, timeframe: str,
                                 limit: int = 300) -> list[dict]:
        from pumpfun_client import get_historical_candles
        mint = str(token_info.get("mint") or token_info.get("address") or "")
        rows = await get_historical_candles(mint, timeframe)
        return rows or []

    def create_signer(self, private_key: str):
        from live_trader import keypair_from_private_key
        return keypair_from_private_key(private_key)

    def execution_adapter(self, signer, token_info: dict, config=None):
        # Native LiveTrader / Jupiter path handles Solana execution directly.
        return None


ADAPTER = PumpfunAdapter()
