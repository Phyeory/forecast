"""Static configuration for an EVM DEX market pipeline.

One :class:`EvmMarketConfig` describes a chain (Base, BSC, Robinhood Chain,
...) well enough for every shared EVM helper — discovery, enrichment, tape
probe/screen, live tape, history and execution — to run without per-market
code.  Market branches subclass :class:`markets.evm.adapter.EvmMarketAdapter`
and only provide this config (plus optional overrides).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..base import MarketSpec


@dataclass(frozen=True)
class EvmMarketConfig:
    """Identity, endpoints and quality thresholds of one EVM DEX market.

    Units follow :mod:`markets.base`: ``*_usd`` values are USD, volume/price
    values are in the canonical native quote (ETH/BNB, i.e. WETH/WBNB-
    equivalent units; stable-quoted pools are converted via quote_usd /
    native_usd), timestamps are unix seconds.
    """

    market_id: str                       # registry key, e.g. "base"
    label: str                           # UI label
    chain: str                           # DexScreener chainId, e.g. "base"
    chain_id: int                        # EVM chain id, e.g. 8453
    network: str                         # GeckoTerminal network id, e.g. "base"
    rpc_urls: tuple[str, ...]
    explorer: str                        # tx explorer base URL (no trailing slash)
    dex_ids: tuple[str, ...]             # Gecko/DexScreener dex allow-list
    launchpad_dexes: tuple[str, ...] = ()
    quote_symbols: tuple[str, ...] = ("WETH", "USDC")
    wrapped_native: str = ""             # WETH/WBNB/... address ("" if none)
    goplus_chain_id: Optional[int] = None
    blockscout_base: str = ""            # e.g. "https://host/api/v2"
    # gecko dex id -> {"kind": "v2"|"v3"|"universal"|"v4",
    #                  "router": "0x...", "fee": int?, "default_fee": int?,
    #                  "v4": bool?, "tick_spacing": int?, "hooks": "0x...",
    #                  "intermediate_fee": int?, "style": "aerodrome"?,
    #                  "stable": bool?, "fee_on_transfer": bool?}
    routers: dict = field(default_factory=dict, hash=False)
    pool_manager: str = ""               # Uniswap v4 PoolManager (log source)
    # Watch PoolManager Initialize logs + recent Swap logs to discover fresh
    # v4 pools at block speed (off by default; enables onchain-v4 candidates
    # merged into discover() and a resolve() fallback when Gecko/DS lag).
    onchain_v4_watch: bool = False
    # Rolling window (seconds) of Initialize/Swap logs the v4 watcher keeps
    # and boot-scans; also the age at which watched pools are pruned.
    onchain_v4_watch_window_s: float = 7200.0
    # Optional symbol->address (or address->symbol) quote-asset catalogue for
    # onchain v4 watch filtering.  wrapped_native and cfg.quote_symbols are
    # always recognised; this catches stables/USDG without symbol RPCs.
    quote_token_addresses: dict = field(default_factory=dict, hash=False)
    # Provider eth_getLogs block-range ceiling (0 = no per-request cap).
    # Some public endpoints 403/limit wide ranges (BSC publicnode ~<=5k).
    max_log_range_blocks: int = 0
    native_symbol: str = "ETH"
    # Optional condition-fetch overrides (empty = derive from native_symbol /
    # chain): CoinGecko coin id for the native asset and DeFiLlama chain slug.
    coingecko_id: str = ""
    llama_chain: str = ""
    # Optional regime seeds (e.g. tokens_per_second baseline); no outcome
    # anchors live here — neutral thresholds remain the AutoFeed config values.
    regime_reference: dict = field(default_factory=dict, hash=False)
    default_timeframe: str = "1s"
    # Pre-feed tape probe thresholds (mirrors market_quality.py semantics).
    min_probe_swaps: int = 12
    min_probe_unique_traders: int = 10
    # Reject a pool whose newest swap in the probe window is older than this
    # many seconds (stale tape: engine would sit flat and burn a live slot).
    max_probe_staleness_seconds: float = 300.0
    max_probe_top_wallet_share: float = 0.65
    dust_usd: float = 1.0
    max_dust_frac: float = 0.50
    min_median_trade_usd: float = 5.0
    # V2 pair LP-burn floor (fraction of LP totalSupply held by dead/zero).
    # Fresh V2 launches with unlocked LP get pulled to ~zero; 0 disables.
    min_lp_burn_pct: float = 0.5
    # Optional explicit canonical quote symbol.  Empty = derive: native symbol
    # when wrapped_native is configured (WETH-quoted pools trade in native
    # units), else the first entry of quote_symbols (e.g. "USDC").
    quote_symbol: str = ""
    # Per-market V2 engine overrides (venue execution cost model, entry/exit
    # geometry).  Merged below explicit params by live session creation and
    # backtest replay so live≡BT holds for EVM markets; empty = pumpfun
    # production defaults unchanged.
    engine_defaults: dict = field(default_factory=dict, hash=False)

    def __post_init__(self):
        # Frozen dataclass: normalise sequences to tuples once.
        object.__setattr__(self, "rpc_urls", tuple(self.rpc_urls or ()))
        object.__setattr__(self, "dex_ids", tuple(self.dex_ids or ()))
        object.__setattr__(self, "launchpad_dexes",
                           tuple(self.launchpad_dexes or ()))
        object.__setattr__(self, "quote_symbols",
                           tuple(self.quote_symbols or ()))
        object.__setattr__(self, "quote_token_addresses",
                           dict(self.quote_token_addresses or {}))
        object.__setattr__(self, "regime_reference",
                           dict(self.regime_reference or {}))

    def canonical_quote_symbol(self) -> str:
        """Canonical quote asset used by ``buy_size`` / volume units."""
        if self.quote_symbol:
            return self.quote_symbol
        if self.wrapped_native:
            return self.native_symbol
        if self.quote_symbols:
            return self.quote_symbols[0]
        return self.native_symbol

    def spec(self) -> MarketSpec:
        """Build the shared :class:`MarketSpec` descriptor for this market."""
        return MarketSpec(
            id=self.market_id,
            label=self.label,
            kind="memecoin",
            chain=self.chain,
            chain_id=self.chain_id,
            quote_symbol=self.canonical_quote_symbol(),
            native_symbol=self.native_symbol,
            explorer=self.explorer,
            default_timeframe=self.default_timeframe,
            supports_autofeed=True,
            supports_recorder=True,
            supports_live=True,
            ui_tab="execution",
            description=f"{self.label} EVM DEX pools on {self.chain}.",
        )


# Shared V2 engine overrides for EVM DEX venues (all EVM markets inherit;
# per-market EvmMarketConfig.engine_defaults may override individual keys).
# Tuned on fresh-launch EVM tapes: sparse 1s candles and thin depth need a
# shorter warmup, a minimum decision-horizon floor (calibration's VR path
# pins tau_max at 10 on these tapes and Kramers P_up never beats P_zero),
# no macro-EMA/decay entry blockers, and a longer armed-only exit delay.
# Pumpfun defaults are untouched: only adapter.engine_defaults() exposes
# these to live/backtest merges (explicit params still win via setdefault).
EVM_ENGINE_DEFAULTS = {
    "v2_ema_macro_entry_gate": 0.0,
    "v2_min_warmup_intakes": 40,
    "v2_sigma_t_min": 0.0,
    "iter05_decay_entry_block": 0.0,
    "v2_p_up_min": 0.3,
    "entry_confidence_high": 0.5,
    "s_0": 0.005,
    "fee_fraction": 0.0011,
    "v2_tau_override": 30.0,
    "v2_exit_delay_seconds": 45.0,
    "v2_exit_delay_armed_only": 1.0,
}

__all__ = ["EvmMarketConfig", "EVM_ENGINE_DEFAULTS"]
