"""Market adapter layer — one pipeline per venue, one shared execution stack.

The native pipeline (main branch) was written for Pump.fun → PumpSwap on
Solana.  Every new market (Base / Robinhood Chain / BSC memecoins, CEX perps,
…) lives in its own sub-package under ``backend/markets/<id>/`` with an
``adapter.py`` exporting ``ADAPTER`` (a :class:`MarketAdapter`).  The package
is auto-discovered by :mod:`markets.registry`; no core file needs editing to
add a market.

An adapter supplies ONLY venue-specific mechanics:

  * discovery / enrichment (which pools exist, how they map to a Candidate),
  * tape probe + holder/safety screen,
  * token resolution + live trade stream + pre-session history,
  * order execution primitives (the engine decision path in LiveTrader is
    shared and remains byte-identical to the backtester).

Everything else — gates, ranking, feed forwarding, session lifecycle,
recording, 4-state engine expansion, calibration cache, execution scheduling
— stays in the existing stack.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any, Optional


@dataclass(frozen=True)
class MarketSpec:
    """Static identity/capability descriptor of one market pipeline."""

    id: str                         # stable key: "pumpfun", "base", "robinhood", "bsc", ...
    label: str                      # UI label
    kind: str = "memecoin"          # "memecoin" (Execution tab) | "attention" (own tab)
    chain: str = "solana"           # chain/venue family key
    chain_id: Optional[int] = None  # EVM chain id / exchange chain id
    quote_symbol: str = "SOL"       # canonical quote asset used by buy_size/volume units
    native_symbol: str = "SOL"      # gas/native asset
    explorer: str = ""              # tx explorer base URL (no trailing slash)
    default_timeframe: str = "1s"
    supports_autofeed: bool = True
    supports_recorder: bool = True
    supports_live: bool = True      # False until a venue's execution stack is wired
    ui_tab: str = "execution"       # existing Execution tab for memecoin-like markets
    description: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MarketPool:
    """Normalised pool/candidate snapshot emitted by discovery + enrichment.

    Every field is unit-explicit: USD for *_usd values, quote-asset units for
    volume/price fields, unix seconds for timestamps.  The generic autofeed
    gate layer maps this onto :class:`autofeed.Candidate`.
    """

    market: str
    mint: str
    pool: str = ""
    quote_mint: str = ""
    quote_symbol: str = ""
    dex: str = ""
    network: str = ""
    created_at: float = 0.0
    name: str = ""
    symbol: str = ""
    source: str = ""
    first_seen: float = field(default_factory=time.time)
    market_cap_usd: float = 0.0
    fdv_usd: float = 0.0
    liquidity_usd: float = 0.0
    volume_1h: float = 0.0
    volume_5m: float = 0.0
    swaps_1h: int = 0
    swaps_5m: int = 0
    unique_traders_1h: int = 0
    price_change_1h: float = 0.0
    price_change_5m: float = 0.0
    # Venue-specific extras (holders, creator, taxes, buy/sell 5m, ...).
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class MarketAdapter:
    """Base adapter.  Subclasses override only what their venue needs.

    All hooks are optional with safe defaults so a minimal adapter (e.g. a
    read-only discovery prototype) can be tested without an execution stack.
    """

    spec: MarketSpec

    # ── identity / validation ────────────────────────────────────────────
    def engine_defaults(self) -> dict:
        """Optional per-market V2 engine parameter defaults.

        Merged before explicit/dashboard params in live session creation AND
        backtest replay so a venue-specific cost/exit profile stays live≡BT.
        Pumpfun returns {} (historical defaults unchanged).
        """
        return {}

    def validate_address(self, value: str) -> bool:
        return bool(str(value or "").strip())

    def candidate_key(self, mint: str) -> str:
        """Collision-free dedupe key: pumpfun keeps its historical bare mint."""
        m = str(mint or "")
        return m if self.spec.id == "pumpfun" else f"{self.spec.id}:{m}"

    # ── discovery / feed ─────────────────────────────────────────────────
    def discovery_client(self):
        """Return an async discovery client (``new_pools/trending_pools/top_pools``)."""
        return None

    async def discover(self) -> list[MarketPool]:
        """One discovery pass; default polls the Gecko discovery client."""
        client = getattr(self, "_discovery_client", None)
        if client is None:
            client = self.discovery_client()
            if client is not None:
                self._discovery_client = client  # keep rate-limit pacing across ticks
        if client is None:
            return []
        out: list[MarketPool] = []
        seen: set[str] = set()
        for method, kwargs in (
            ("new_pools", {}),
            ("trending_pools", {"duration": "1h"}),
            ("top_pools", {}),
        ):
            fn = getattr(client, method, None)
            if fn is None:
                continue
            try:
                rows = await fn(**kwargs)
            except Exception:
                rows = []
            for row in rows or []:
                mint = str(getattr(row, "mint", "") or "")
                if not mint or mint in seen:
                    continue
                if not self.validate_address(mint):
                    continue
                seen.add(mint)
                out.append(self.pool_from_pulse(row))
        return out

    def pool_from_pulse(self, pulse_pool) -> MarketPool:
        """Convert the shared ``pulse.PulsePool`` shape into a MarketPool."""
        p = pulse_pool
        extra = dict(getattr(p, "extra", {}) or {})
        return MarketPool(
            market=self.spec.id,
            mint=str(getattr(p, "mint", "") or ""),
            pool=str(getattr(p, "pool", "") or ""),
            quote_mint=str(getattr(p, "quote_mint", "") or ""),
            quote_symbol=str(getattr(p, "quote_symbol", "") or self.spec.quote_symbol),
            dex=str(getattr(p, "dex", "") or ""),
            network=str(getattr(p, "network", "") or self.spec.chain),
            created_at=float(getattr(p, "created_at", 0.0) or 0.0),
            name=str(getattr(p, "name", "") or ""),
            symbol=str(getattr(p, "symbol", "") or ""),
            source=str(getattr(p, "source", "") or ""),
            first_seen=float(getattr(p, "first_seen", 0.0) or time.time()),
            market_cap_usd=float(getattr(p, "fdv_usd", 0.0) or 0.0),
            fdv_usd=float(getattr(p, "fdv_usd", 0.0) or 0.0),
            liquidity_usd=float(getattr(p, "liquidity_usd", 0.0) or 0.0),
            volume_1h=float(getattr(p, "volume_1h", 0.0) or 0.0),
            volume_5m=float(getattr(p, "volume_5m", 0.0) or 0.0),
            swaps_1h=int(getattr(p, "swaps_1h", 0) or 0),
            swaps_5m=int(getattr(p, "swaps_5m", 0) or 0),
            unique_traders_1h=int(getattr(p, "unique_traders_1h", 0) or 0),
            price_change_1h=float(getattr(p, "price_change_1h", 0.0) or 0.0),
            price_change_5m=float(getattr(p, "price_change_5m", 0.0) or 0.0),
            extra=extra,
        )

    async def enrich(self, pool: MarketPool) -> Optional[MarketPool]:
        """Refresh/fill a pool from venue metadata (DexScreener/RugCheck/GoPlus/...)."""
        return pool

    async def probe(self, pool: MarketPool, cfg=None) -> dict:
        """Tape quality probe.  Return {'ok': bool, 'reason': str, 'features': dict}."""
        return {"ok": True, "reason": "", "features": {}}

    async def screen(self, pool: MarketPool, cfg=None) -> tuple[bool, str, dict]:
        """Holder / security screen.  Return (passed, reason, features)."""
        return True, "", {}

    async def market_conditions(self) -> Optional[dict]:
        """Optional venue-activity snapshot for auto-tune (None = no scaling)."""
        return None

    # ── token resolution / tape / history ────────────────────────────────
    async def resolve(self, user_input: str, pool: str = "") -> Optional[dict]:
        """Resolve a user input (mint/address/pool) → canonical token_info dict.

        Must include at least: ``mint``, ``pair_address``, ``token_name``,
        ``token_symbol``, ``_live_source`` (adapter-defined), plus any venue
        metadata the stream/execution adapters need.
        """
        return None

    def stream_client(self, token_info: dict, timeframe: str):
        """Return a live stream client with ``.stream()`` and ``.stop()``."""
        raise NotImplementedError

    def fallback_stream_client(self, token_info: dict, timeframe: str):
        return None

    async def historical_candles(self, token_info: dict, timeframe: str,
                                 limit: int = 300) -> list[dict]:
        return []

    async def fetch_history(self, token_info: dict, before_unix: float,
                            lookback_seconds: float, *, source: str = "chain") -> int:
        """Persist pre-session candles for tick-0 calibration.  Returns row count."""
        return 0

    async def calibrate(self, mint: str, started_at: float, params: dict,
                        token_info: Optional[dict] = None, *,
                        persist_result: bool = True) -> tuple[dict, dict]:
        """Tick-0 calibration for a live session.

        Default (native) path = the existing Pump.fun/Solana causal ladder.
        Market adapters may override to persist their own pre-session history
        first, then delegate here so the SAME calibration estimator and cache
        snapshot format are used (live ≡ backtest by construction).
        """
        from calibration_startup import initialize_calibration
        return await initialize_calibration(
            str(mint), started_at, params or {}, persist_result=persist_result)

    # ── execution ────────────────────────────────────────────────────────
    def create_signer(self, private_key: str):
        """Build a signer object exposing ``.pubkey() -> str``."""
        raise NotImplementedError

    def execution_adapter(self, signer, token_info: dict, config: Optional[dict] = None):
        """Return a LiveTrader execution backend (``execute_buy/execute_sell``...).

        ``None`` means the native Pump.fun/Solana execution path is used.
        """
        return None

    # ── tape safety / basis ──────────────────────────────────────────────
    def correct_candles(self, candles: list[dict], recording_meta: dict) -> list[dict]:
        """Apply venue-specific price-basis correction on replay."""
        return candles

    def tape_tripwire_enabled(self) -> bool:
        return self.spec.id == "pumpfun"

    async def analyze_tape(self, candles: list[dict]):
        """Return (features, reasons, kill) for the post-feed tripwire."""
        return {}, [], []

    # ── capability helpers ───────────────────────────────────────────────
    def supports(self, feature: str) -> bool:
        if feature == "autofeed":
            return bool(self.spec.supports_autofeed)
        if feature == "recorder":
            return bool(self.spec.supports_recorder)
        if feature == "live":
            return bool(self.spec.supports_live)
        return False


__all__ = ["MarketSpec", "MarketPool", "MarketAdapter"]
