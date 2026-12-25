"""Shared EVM DEX market adapter.

Market branches subclass :class:`EvmMarketAdapter` and supply only an
:class:`EvmMarketConfig`::

    class BaseAdapter(EvmMarketAdapter):
        config = BASE_CONFIG

``__init__`` uses ``config`` (argument or class attribute) and builds
``self.spec = config.spec()``.  A subclass may instead define its own
``spec`` class attribute (a :class:`MarketSpec`) or ``spec`` property to
override the generated descriptor.  The registry auto-discovers packages
under ``markets/<id>/adapter.py``; ``markets/evm`` itself is excluded.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import replace
from typing import Optional

from ..base import MarketAdapter, MarketPool, MarketSpec
from .config import EVM_ENGINE_DEFAULTS, EvmMarketConfig
from .dex import erc20_info
from .discovery import (
    STABLE_SYMBOLS, enrich_evm_pool, fetch_ds_pair,
    fetch_gecko_token_pools, native_usd_price, pair_quote_usd,
    probe_evm_pool, token_usd_price,
)
from .execution import EvmExecutionAdapter, EvmSigner
from .rpc import EvmRpc
from .regime import fetch_market_conditions
from .screen import screen_evm_token
from .tape import EvmTapeClient, pool_history_candles, pool_history_candles_onchain
from .v4_watch import (
    OnchainV4Watcher, candidate_from_watch, normalize_pool_id,
    token_info_from_watch, v4_dex_id,
)

logger = logging.getLogger("markets.evm.adapter")

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
ZERO_ADDRESS = "0x" + "00" * 20
_KNOWN_DECIMALS = {
    "WETH": 18, "WBNB": 18, "ETH": 18, "BNB": 18,
    "USDC": 6, "USDT": 6, "USDG": 6, "USDS": 18, "DAI": 18,
    "FDUSD": 18, "BUSD": 18,
}
# Tokenized equities / ETFs that trade on Base and Robinhood Chain DEXs
# (NVDAc, ANTc, 微软, SPCX, ...) — not memecoins, excluded from the feed.
_STOCK_SYMBOLS = frozenset({
    "NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "GOOG", "AMZN", "META",
    "NFLX", "SPY", "QQQ", "COIN", "SOXL", "SNDK", "PLTR", "CRCL",
    "MSTR", "HOOD", "IBIT", "VOO", "IWM", "DIA", "QQQM", "TQQQ", "FXI",
})
_STOCK_NAME_KEYS = (
    "NVIDIA", "APPLE", "MICROSOFT", "TESLA", "GOOGLE", "AMAZON",
    "NETFLIX", "META PLATFORMS", "INVESCO", "INVESQO", "ISHARES",
    "COINBASE", "ROBINHOOD", "MICROSTRATEGY", "PALANTIR", "S&P",
    "NASDAQ", "TOKENIZED", "TOKENISED", "ONDO", "ETF", "WRAPPED",
    "英伟达", "苹果", "微软", "特斯拉", "谷歌", "亚马逊", "脸书",
    "奈飞", "标普", "纳斯达克",
)


def _is_tokenized_stock(symbol: str, name: str) -> bool:
    sym = str(symbol or "").strip()
    up = sym.upper()
    nm = str(name or "").upper()
    if up in _STOCK_SYMBOLS:
        return True
    # Tokenized-equity share classes are quoted with a trailing c
    # (NVDAc, ANTc, METAc, SNDKc, ...).
    if re.fullmatch(r"[A-Z]{1,6}C", up):
        return True
    # Coinbase wrapped assets (cbXRP, cbBTC, cbETH, ...).
    if re.fullmatch(r"CB[A-Z0-9]{2,8}", up):
        return True
    # Ondo tokenized tickers append lowercase "on" (FXIon, QQQon, ...).
    if re.fullmatch(r"[A-Z]{2,6}on", sym):
        return True
    # Tokenized stock/ETF wrappers append a short suffix (QQQB, SPYX, ...).
    if any(up.startswith(t) and len(up) <= len(t) + 3 for t in _STOCK_SYMBOLS):
        return True
    return any(k in nm for k in _STOCK_NAME_KEYS)


def _fee_tier_from_pair(pair: dict, cfg: EvmMarketConfig, dex_id: str):
    for label in pair.get("labels") or []:
        s = str(label or "").strip().lower()
        if s.endswith("%"):
            try:
                return int(round(float(s[:-1]) / 100.0 * 1_000_000))
            except ValueError:
                continue
    spec = (cfg.routers or {}).get(dex_id) or {}
    fee = spec.get("fee", spec.get("default_fee"))
    return int(fee) if fee is not None else None


def _pool_richness(pool: MarketPool) -> tuple:
    """Ranking used when an on-chain candidate dedupes against a Gecko row."""
    ex = pool.extra or {}
    oc = ex.get("_onchain_metrics") if isinstance(
        ex.get("_onchain_metrics"), dict) else {}
    return (
        int(float(pool.market_cap_usd or 0.0) > 0),
        int(float(pool.liquidity_usd or 0.0) > 0),
        int(int(pool.swaps_1h or 0) > 0),
        int(float(pool.volume_1h or 0.0) > 0),
        int(int(pool.swaps_5m or 0) > 0),
        float(pool.volume_1h or 0.0),
        float(pool.liquidity_usd or 0.0),
        float(pool.volume_5m or 0.0),
        int(bool(oc)),
    )


class EvmMarketAdapter(MarketAdapter):
    """MarketAdapter implementation for Uniswap-family EVM DEX pools."""

    config: Optional[EvmMarketConfig] = None

    def __init__(self, config: Optional[EvmMarketConfig] = None):
        cfg = config if config is not None else getattr(type(self), "config", None)
        if cfg is None:
            raise ValueError("EvmMarketAdapter requires an EvmMarketConfig")
        self.config = cfg
        cls_spec = getattr(type(self), "spec", None)
        if isinstance(cls_spec, property):
            pass                      # subclass-defined property stays in charge
        elif isinstance(cls_spec, MarketSpec):
            self.spec = cls_spec
        else:
            self.spec = cfg.spec()
        self._rpc_inst: Optional[EvmRpc] = None
        self._discovery_client = None
        self._onchain_watcher: Optional[OnchainV4Watcher] = None
        # AutoFeed market-regime state (native price/momentum + chain DEX
        # volume + launch rate) and the rolling launch-rate baseline.
        self._market_conditions: Optional[dict] = None
        self._market_conditions_at: float = 0.0
        _ref = getattr(cfg, "regime_reference", None) or {}
        try:
            self._launch_rate_baseline: Optional[float] = (
                float(_ref.get("tokens_per_second"))
                if _ref.get("tokens_per_second") else None)
        except (TypeError, ValueError):
            self._launch_rate_baseline = None
        # Rolling launch-rate samples (median over 15 min, like the native
        # condition fetcher): a single noisy Gecko page must not swing heat.
        self._launch_samples: list[tuple[float, float]] = []

    # ── lazy clients ────────────────────────────────────────────────────
    def _rpc(self) -> EvmRpc:
        if self._rpc_inst is None:
            self._rpc_inst = EvmRpc(self.config.rpc_urls)
        return self._rpc_inst

    def discovery_client(self):
        if self._discovery_client is None:
            from pulse import GeckoPulseClient
            cfg = self.config
            self._discovery_client = GeckoPulseClient(
                network=cfg.network, dex_ids=cfg.dex_ids,
                market=cfg.market_id)
        return self._discovery_client

    async def discover(self) -> list[MarketPool]:
        """Quota-aware EVM discovery: new pools page 1 + one rotating board.

        GeckoTerminal's public quota is shared per IP and bursty; calling all
        three boards (new + trending + top) every tick burned it and got 429s
        (new pools are also all too thin to pass gates).  Each tick costs one
        call, rotating among page-1 new pools, 1h-trending and h24-top boards
        with a 365-day max pool age so month-old established movers qualify.
        When ``cfg.onchain_v4_watch`` is enabled, PoolManager Initialize/Swap
        logs are also polled and merged (deduped by mint) so fresh v4 launches
        are seen at block speed even when Gecko/DexScreener lag or are in
        backoff.
        """
        cfg = self.config
        onchain_enabled = bool(
            getattr(cfg, "onchain_v4_watch", False)
            and getattr(cfg, "pool_manager", ""))
        client = self.discovery_client()
        rows = []
        gecko_ok = bool(
            client is not None
            and time.monotonic() >= getattr(client, "_backoff_until", 0.0))
        if gecko_ok:
            self._discover_tick = getattr(self, "_discover_tick", 0) + 1
            phase = self._discover_tick % 4
            try:
                if phase == 1:
                    rows = await client.new_pools(pages=1, page=1)
                elif phase == 2:
                    rows = await client.trending_pools(
                        duration="1h", max_age_seconds=365 * 86400.0)
                elif phase == 3:
                    # Older slice of the newest-pools board: launchpad tokens
                    # move out of page 1 quickly; page 2 recovers them.
                    rows = await client.new_pools(pages=1, page=2)
                else:
                    rows = await client.top_pools(
                        sort="h24_volume_usd_desc",
                        max_age_seconds=365 * 86400.0)
            except Exception as e:
                logger.debug("[EvmAdapter] discovery call failed: %s", e)
        elif not onchain_enabled:
            return []
        non_meme = STABLE_SYMBOLS | {
            "WETH", "WBNB", "ETH", "BNB", "WBTC", "CBBTC", "WSOL", "SOL",
        }
        out: list[MarketPool] = []
        seen: set[str] = set()
        for row in rows or []:
            mint = str(getattr(row, "mint", "") or "")
            if not mint or mint in seen or not self.validate_address(mint):
                continue
            sym = str(getattr(row, "symbol", "") or "").upper()
            if sym in non_meme:
                continue
            if _is_tokenized_stock(
                    getattr(row, "symbol", ""), getattr(row, "name", "")):
                continue
            seen.add(mint)
            out.append(self.pool_from_pulse(row))
        # On-chain v4 candidates merge after Gecko rows: dedupe by mint and
        # keep whichever has the richer metrics (on-chain wins ties).
        onchain_pools: list[MarketPool] = []
        if onchain_enabled:
            try:
                watcher = self._onchain_watcher
                if watcher is None:
                    watcher = OnchainV4Watcher(cfg, self._rpc())
                    self._onchain_watcher = watcher
                onchain_pools = await watcher.poll()
            except Exception as e:
                logger.debug("[EvmAdapter] onchain v4 watch failed: %s", e)
                onchain_pools = []
        if onchain_pools:
            by_mint = {str(p.mint or "").lower(): i
                       for i, p in enumerate(out) if p.mint}
            for op in onchain_pools:
                mint = str(getattr(op, "mint", "") or "")
                if not mint or not self.validate_address(mint):
                    continue
                sym = str(getattr(op, "symbol", "") or "").upper()
                if sym in non_meme or _is_tokenized_stock(op.symbol, op.name):
                    continue
                key = mint.lower()
                if key in by_mint:
                    idx = by_mint[key]
                    if _pool_richness(op) > _pool_richness(out[idx]):
                        out[idx] = op
                else:
                    by_mint[key] = len(out)
                    out.append(op)
                    seen.add(mint)
        # Short-lived EVM candidate watch buffer: freshly discovered pools
        # often fail gates on the first enrichment (DexScreener v4 liquidity
        # still indexing / volume below 1h floor) and vanish from page 1
        # before the 900 s gate-revisit backoff expires.  Keep a 2 h watch
        # so the autofeed can re-enrich and re-gate maturing launches.
        watch = getattr(self, "_pool_watch", None)
        if watch is None:
            watch = {}
            self._pool_watch = watch
        now = time.time()
        for k, (_, ts) in list(watch.items()):
            if now - ts > 7200.0:
                watch.pop(k, None)
        for p in out:
            watch[str(p.mint).lower()] = (p, now)
        seen_lower = {str(s).lower() for s in seen}
        for k, (p, ts) in watch.items():
            if k in seen or k in seen_lower:
                continue
            seen.add(k)
            seen_lower.add(k)
            out.append(replace(
                p, extra={ek: ev for ek, ev in (p.extra or {}).items()
                          if ek != "_enriched"}))
        if len(watch) > 1500:
            for k in list(watch.keys())[:len(watch) - 1500]:
                watch.pop(k, None)
        return out

    def engine_defaults(self) -> dict:
        out = dict(EVM_ENGINE_DEFAULTS)
        out.update(dict(getattr(self.config, "engine_defaults", {}) or {}))
        return out

    # ── identity / validation ───────────────────────────────────────────
    def validate_address(self, value: str) -> bool:
        return bool(_ADDRESS_RE.match(str(value or "").strip()))

    # ── discovery / gates ───────────────────────────────────────────────
    async def enrich(self, pool: MarketPool) -> Optional[MarketPool]:
        try:
            return await enrich_evm_pool(self.config, pool)
        except Exception as e:
            logger.debug("[EvmAdapter] enrich failed: %s", e)
            return None

    async def probe(self, pool: MarketPool, cfg=None) -> dict:
        eff_cfg, eff_adapter = self._effective_probe_screen_configs(cfg)
        return await probe_evm_pool(
            eff_cfg, pool, adapter_cfg=eff_adapter, rpc=self._rpc(),
            gecko_client=getattr(self, "_discovery_client", None))

    async def screen(self, pool: MarketPool, cfg=None):
        eff_cfg, eff_adapter = self._effective_probe_screen_configs(cfg)
        return await screen_evm_token(
            eff_cfg, pool, adapter_cfg=eff_adapter, rpc=self._rpc())

    # ── adaptive market conditions / regime thresholds ──────────────────
    def _launch_rate_now(self) -> Optional[float]:
        """Current launches-per-second for this chain (best effort)."""
        tps: Optional[float] = None
        client = getattr(self, "_discovery_client", None)
        stats = getattr(client, "last_new_pool_stats", None) \
            if client is not None else None
        if isinstance(stats, dict):
            try:
                v = stats.get("tokens_per_second")
                if v is None:
                    v = stats.get("pumpfun_tokens_per_second")
                if v is not None and float(v) > 0:
                    tps = float(v)
            except (TypeError, ValueError):
                tps = None
        if tps is None:
            watcher = getattr(self, "_onchain_watcher", None)
            pools = getattr(watcher, "pools", None) if watcher is not None else None
            if pools:
                now = time.time()
                recent = 0
                for e in pools.values():
                    try:
                        created = float(e.get("created_at") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if created > 0 and now - 900.0 <= created <= now + 60.0:
                        recent += 1
                if recent > 0:
                    tps = recent / 900.0
        if tps is not None and tps > 0:
            now = time.time()
            self._launch_samples.append((now, float(tps)))
            self._launch_samples = [
                (ts, val) for ts, val in self._launch_samples
                if now - ts <= 900.0][-60:]
        vals = sorted(val for _, val in self._launch_samples)
        if vals:
            mid = len(vals) // 2
            return (vals[mid] if len(vals) % 2
                    else (vals[mid - 1] + vals[mid]) / 2.0)
        return tps

    def _update_launch_baseline(self, tps: Optional[float]) -> Optional[float]:
        if tps is None or tps <= 0:
            return self._launch_rate_baseline
        if self._launch_rate_baseline is None or self._launch_rate_baseline <= 0:
            self._launch_rate_baseline = float(tps)
        else:
            self._launch_rate_baseline = max(
                0.001, min(1000.0,
                           self._launch_rate_baseline * 0.98 + float(tps) * 0.02))
        return self._launch_rate_baseline

    async def market_conditions(self, refresh: bool = False) -> Optional[dict]:
        """Fetch/cache live conditions for this chain's adaptive regime."""
        now = time.time()
        cached = self._market_conditions
        if (not refresh and cached
                and now - float(cached.get("fetched_at") or 0.0) < 120.0):
            return dict(cached)
        tps = self._launch_rate_now()
        baseline = self._update_launch_baseline(tps)
        cond = await fetch_market_conditions(
            self.config, launch_rate=tps, launch_baseline=baseline, now=now)
        if not cond:
            return dict(cached) if cached else None
        cond = dict(cond)
        # A partial refresh (e.g. CoinGecko 429 while DeFiLlama succeeded) must
        # not erase a recent complete snapshot: keep prior raw fields the
        # failed source did not return, exactly like the native AutoFeed
        # condition fetch.  Derived regime keys are skipped (recomputed).
        prev = cached or {}
        if prev:
            try:
                prev_age = now - float(prev.get("fetched_at") or 0.0)
            except (TypeError, ValueError):
                prev_age = 1e12
            if prev_age <= 6 * 3600.0:
                derived = {
                    "heat", "activity_scale", "bundle_pressure", "regime",
                    "solana_vol_ratio", "pumpfun_vol_ratio",
                    "pumpswap_vol_ratio", "launch_rate_ratio",
                    "sol_price_scale", "momentum_adj",
                    "_regime_ratios_normalized",
                }
                for k, v in prev.items():
                    if k == "fetched_at" or k in derived or v is None:
                        continue
                    if cond.get(k) is None:
                        cond[k] = v
        if tps is not None and tps > 0:
            cond["tokens_per_second"] = float(tps)
            cond["tokens_created_per_second"] = float(tps)
            if baseline and baseline > 0:
                cond["tokens_per_second_baseline"] = float(baseline)
                cond["launch_rate_ratio"] = float(tps) / float(baseline)
        self._market_conditions = cond
        self._market_conditions_at = now
        return dict(cond)

    def _active_conditions(self) -> Optional[dict]:
        cond = getattr(self, "_market_conditions", None)
        if not cond:
            return None
        try:
            age = time.time() - float(cond.get("fetched_at") or 0.0)
        except (TypeError, ValueError):
            return None
        return cond if age <= 6 * 3600.0 else None

    @staticmethod
    def _resolve_5m(gates: dict) -> dict:
        out = dict(gates or {})
        if float(out.get("min_live_volume_5m_usd") or 0.0) <= 0:
            out["min_live_volume_5m_usd"] = float(out.get("min_volume_usd", 0.0)) / 12.0
        if int(out.get("min_live_swaps_5m") or 0) <= 0:
            out["min_live_swaps_5m"] = max(1, int(out.get("min_swaps", 0)) // 12)
        return out

    def effective_discovery_gates(self, cf=None) -> dict:
        """Regime-scaled discovery gates for this EVM market.

        When auto-tune is off or no fresh conditions exist, returns the
        user's static gates (5 m floors resolved exactly like AutoFeed).
        """
        import market_regime
        if cf is None:
            return {}
        cond = self._active_conditions()
        if (not getattr(cf, "auto_tune_enabled", False) or not cond):
            return self._resolve_5m(market_regime.user_discovery_gates(cf))
        gates = market_regime.compute_evm_discovery_gates(cond, cf)
        return self._resolve_5m(gates)

    def _effective_probe_screen_configs(self, adapter_cfg):
        """(effective EvmMarketConfig, effective AutoFeed config) for probe/screen."""
        if not adapter_cfg or not getattr(adapter_cfg, "auto_tune_enabled", False):
            return self.config, adapter_cfg
        cond = self._active_conditions()
        if not cond:
            return self.config, adapter_cfg
        import market_regime
        try:
            return market_regime.compute_evm_market_configs(
                cond, self.config, adapter_cfg)
        except Exception as e:
            logger.debug("[EvmAdapter] regime scaling failed: %s", e)
            return self.config, adapter_cfg

    def regime_snapshot(self, cf=None) -> dict:
        """Telemetry payload for the autofeed snapshot (per market)."""
        cond = self._active_conditions()
        import market_regime
        regime = market_regime.compute_regime(cond) if cond else {}
        eff_evm, eff_adapter = self._effective_probe_screen_configs(cf)
        probe = {k: getattr(eff_evm, k, None) for k in (
            "min_probe_swaps", "min_probe_unique_traders",
            "max_probe_top_wallet_share", "dust_usd", "max_dust_frac",
            "min_median_trade_usd", "max_probe_staleness_seconds",
            "min_lp_burn_pct")}
        screen = {}
        if eff_adapter is not None:
            for k in ("min_holders", "max_holders",
                      "max_top10_holder_rate",
                      "organic_screen_max_dev_hold_pct",
                      "max_buy_sell_tax_pct"):
                screen[k] = getattr(eff_adapter, k, None)
        return {
            "conditions": cond,
            "regime": regime,
            "effective_gates": self.effective_discovery_gates(cf),
            "effective_probe": probe,
            "effective_screen": screen,
        }

    # ── token resolution ────────────────────────────────────────────────
    async def _decimals_for(self, token: str, symbol: str = "") -> int:
        sym = str(symbol or "").strip().upper()
        if token and _ADDRESS_RE.match(token):
            try:
                info = await erc20_info(self._rpc(), token)
                return int(info["decimals"])
            except Exception:
                pass
        if sym in _KNOWN_DECIMALS:
            return _KNOWN_DECIMALS[sym]
        return 18

    async def _gecko_pools_for(self, token: str) -> list[dict]:
        try:
            return await fetch_gecko_token_pools(
                self.config, token,
                gecko_client=getattr(self, "_discovery_client", None))
        except Exception as e:
            logger.debug("[EvmAdapter] gecko pools lookup failed: %s", e)
            return []

    def _infer_dex_id(self, pair: dict, pair_address: str) -> str:
        """Fallback Gecko dex id inference when Gecko lookup is unavailable."""
        cfg = self.config
        cands = list(cfg.dex_ids or ())
        ds_dex = str(pair.get("dexId") or "").lower()
        routers = cfg.routers or {}
        if len(str(pair_address or "")) == 66:
            for d in cands:
                r = routers.get(d) or {}
                if "v4" in d.lower() or r.get("v4") \
                        or str(r.get("kind") or "").lower() == "v4":
                    return d
        if ds_dex:
            for d in cands:
                dl = d.lower()
                if ds_dex in dl:
                    if ds_dex == "uniswap" and "v4" in dl \
                            and len(str(pair_address or "")) != 66:
                        continue
                    return d
                if ds_dex in ("aerodrome", "aero") and "aero" in dl:
                    return d
                if ds_dex in ("pancakeswap", "pancake") and "pancake" in dl:
                    return d
            if ds_dex in ("uniswap", "pancakeswap"):
                for d in cands:
                    if "v3" in d.lower():
                        return d
        return cands[0] if cands else str(pair.get("dexId") or "")

    def _onchain_watch_enabled(self) -> bool:
        cfg = self.config
        return bool(getattr(cfg, "onchain_v4_watch", False)
                    and getattr(cfg, "pool_manager", ""))

    async def _resolve_onchain_v4(self, user_input: str,
                                  pool: str = "") -> Optional[dict]:
        """Resolve a fresh v4 pool from the on-chain watch cache/state."""
        watcher = self._onchain_watcher
        if watcher is None:
            if not self._onchain_watch_enabled():
                return None
            watcher = OnchainV4Watcher(self.config, self._rpc())
            self._onchain_watcher = watcher
        pool_s = str(pool or "").strip()
        ui = str(user_input or "").strip()
        pool_id = ""
        for cand in (pool_s, ui):
            if _BYTES32_RE.match(cand):
                pool_id = normalize_pool_id(cand)
                if pool_id:
                    break
        mint = ""
        for cand in (ui, pool_s):
            if _ADDRESS_RE.match(cand):
                mint = cand.lower()
                break
        entry = None
        try:
            if pool_id:
                entry = watcher.get_pool(pool_id)
                if entry is None and self._onchain_watch_enabled():
                    entry = await watcher.ensure_pool(pool_id=pool_id)
            if entry is None and mint:
                entry = watcher.find_by_mint(mint)
                if entry is None and self._onchain_watch_enabled():
                    entry = await watcher.ensure_pool(mint=mint)
        except Exception as e:
            logger.debug("[EvmAdapter] onchain v4 resolve failed: %s", e)
            return None
        if entry is None:
            return None
        stats = entry.get("metrics")
        if stats is None:
            try:
                await watcher.refresh_metrics(pool_ids=[entry["pool_id"]])
                stats = entry.get("metrics") or {}
            except Exception:
                stats = {}
        return token_info_from_watch(
            self.config, entry, stats, entry.get("dex") or v4_dex_id(self.config))

    def _base_is_token0_for_v4(self, mint: str, quote_raw: str,
                               quote_token: str, is_v4: bool) -> Optional[bool]:
        """Exact pool-key ordering for v4 (address(0) native sorts first)."""
        if not is_v4:
            return None
        base = str(mint or "").lower()
        raw = str(quote_raw or "").lower()
        if raw == ZERO_ADDRESS:
            order_quote = ZERO_ADDRESS
        else:
            order_quote = str(quote_token or "").lower()
        if not _ADDRESS_RE.match(base) or not _ADDRESS_RE.match(order_quote):
            return None
        return sorted([base, order_quote])[0] == base

    async def resolve(self, user_input: str, pool: str = "") -> Optional[dict]:
        cfg = self.config
        # A watched v4 bytes32 poolId is authoritative: DexScreener does not
        # index v4 pool ids and its token fallback can pick a different pool.
        if self._onchain_watch_enabled():
            req_pid = ""
            for cand in (pool, user_input):
                s = str(cand or "").strip()
                if _BYTES32_RE.match(s):
                    req_pid = normalize_pool_id(s)
                    if req_pid:
                        break
            if req_pid:
                try:
                    info = await self._resolve_onchain_v4(user_input, pool)
                except Exception as e:
                    logger.debug("[EvmAdapter] watched v4 resolve failed: %s", e)
                    info = None
                if info is not None:
                    return info
        pair = None
        seen: set[str] = set()
        for cand in (pool, user_input):
            addr = str(cand or "").strip()
            if not addr or addr in seen:
                continue
            seen.add(addr)
            try:
                pair = await fetch_ds_pair(cfg, addr)
            except Exception:
                pair = None
            if pair is not None:
                break
        if pair is None:
            if self._onchain_watch_enabled() or self._onchain_watcher is not None:
                try:
                    info = await self._resolve_onchain_v4(user_input, pool)
                except Exception as e:
                    logger.debug("[EvmAdapter] onchain fallback failed: %s", e)
                    info = None
                if info is not None:
                    return info
            return None
        pair_base = pair.get("baseToken") or {}
        pair_quote = pair.get("quoteToken") or {}
        pair_address = str(pair.get("pairAddress") or pool or "")

        # GeckoTerminal token→pools is authoritative for the exact Gecko dex
        # id, v4 pool id and fee tier (DexScreener cannot distinguish them).
        token_candidates: list[str] = []
        base_from_ds = str(pair_base.get("address") or "")
        if base_from_ds:
            token_candidates.append(base_from_ds)
        ui = str(user_input or "").strip()
        if self.validate_address(ui) and ui.lower() not in {
                t.lower() for t in token_candidates}:
            token_candidates.append(ui)
        gecko_pool = None
        for tok in token_candidates:
            gpools = await self._gecko_pools_for(tok)
            if not gpools:
                continue
            base_matches = [p for p in gpools
                            if str(p.get("base_token") or "").lower()
                            == tok.lower()]
            cand_pools = base_matches or gpools
            matched = next(
                (p for p in cand_pools
                 if str(p.get("pool") or "").lower()
                 == pair_address.lower()), None)
            gecko_pool = matched or cand_pools[0]
            break

        if gecko_pool is not None:
            mint = str(gecko_pool.get("base_token") or base_from_ds or ui)
            pool_address = str(gecko_pool.get("pool")
                               or gecko_pool.get("address") or pair_address)
            dex_id = str(gecko_pool.get("dex") or "")
            quote_raw = str(gecko_pool.get("quote_token")
                            or pair_quote.get("address") or "")
            fee_tier = gecko_pool.get("fee_tier")
            created = float(gecko_pool.get("created_at") or 0.0)
        else:
            mint = str(base_from_ds or ui)
            pool_address = pair_address
            dex_id = self._infer_dex_id(pair, pool_address)
            quote_raw = str(pair_quote.get("address") or "")
            fee_tier = _fee_tier_from_pair(pair, cfg, dex_id)
            created = 0.0
        if not mint:
            return None
        if not dex_id:
            dex_id = self._infer_dex_id(pair, pool_address)
        if fee_tier is None:
            fee_tier = _fee_tier_from_pair(pair, cfg, dex_id)
        created_ds = float(pair.get("pairCreatedAt") or 0.0)
        if created_ds > 1e11:
            created_ds /= 1000.0
        created = created or created_ds

        wrapped = str(cfg.wrapped_native or "")
        quote_sym = str(gecko_pool.get("quote_symbol") if gecko_pool else "")
        if not quote_sym:
            quote_sym = str(pair_quote.get("symbol") or "")
        quote_is_native = bool(
            quote_raw.lower() == ZERO_ADDRESS
            or (wrapped and quote_raw.lower() == wrapped.lower())
            or quote_sym.upper() in ("WETH", "WBNB", "ETH", "BNB"))
        quote_token = wrapped if (quote_raw.lower() == ZERO_ADDRESS and wrapped) \
            else quote_raw
        if not quote_sym:
            quote_sym = (cfg.native_symbol if quote_is_native
                         else (cfg.quote_symbols[0]
                               if cfg.quote_symbols else cfg.native_symbol))

        quote_usd = pair_quote_usd(pair)
        if quote_usd <= 0 and quote_sym.upper() in STABLE_SYMBOLS:
            quote_usd = 1.0
        if quote_usd <= 0 and quote_token:
            try:
                quote_usd = await token_usd_price(cfg, quote_token, quote_sym)
            except Exception:
                quote_usd = 0.0
        native_usd = 0.0
        if quote_is_native:
            native_usd = quote_usd
            if native_usd <= 0:
                try:
                    native_usd = await native_usd_price(cfg)
                except Exception:
                    native_usd = 0.0
            if quote_usd <= 0:
                quote_usd = native_usd
        else:
            try:
                native_usd = await native_usd_price(cfg)
            except Exception:
                native_usd = 0.0

        base_symbol = str(pair_base.get("symbol")
                          or (gecko_pool.get("symbol") if gecko_pool else "")
                          or "")
        base_decimals = await self._decimals_for(mint, base_symbol)
        quote_decimals = await self._decimals_for(quote_token, quote_sym)
        router_spec = (cfg.routers or {}).get(dex_id) or {}
        is_v4 = ("v4" in dex_id.lower()
                 or bool(router_spec.get("v4"))
                 or str(router_spec.get("kind") or "").lower() == "v4"
                 or len(pool_address) == 66)
        pool_id = pool_address if is_v4 else ""
        base_is_token0 = self._base_is_token0_for_v4(
            mint, quote_raw, quote_token, is_v4)
        price_usd = float(pair.get("priceUsd") or 0.0)
        native_price = (price_usd / native_usd) if (price_usd > 0 and native_usd > 0) else 0.0
        vol = pair.get("volume") or {}
        txns = pair.get("txns") or {}
        h1 = txns.get("h1") or {}
        m5 = txns.get("m5") or {}
        pc = pair.get("priceChange") or {}
        gp = gecko_pool or {}
        name = str(pair_base.get("name") or gp.get("name") or "")
        symbol = str(pair_base.get("symbol") or gp.get("symbol") or "")
        # Prefer DexScreener USD metrics; fall back to Gecko aggregates.
        mcap = float(pair.get("marketCap") or pair.get("fdv")
                     or gp.get("fdv_usd") or 0.0)
        fdv = float(pair.get("fdv") or pair.get("marketCap")
                    or gp.get("fdv_usd") or 0.0)
        liquidity_usd = float(((pair.get("liquidity") or {}).get("usd"))
                              or gp.get("liquidity_usd") or 0.0)

        mint_out = mint.lower() if self.validate_address(mint) else mint
        quote_out = (quote_token.lower()
                     if self.validate_address(quote_token) else quote_token)
        return {
            "mint": mint_out,
            "pair_address": pool_address,
            "pool": pool_address,
            "token_name": name,
            "token_symbol": symbol,
            "name": name,
            "symbol": symbol,
            "_live_source": "evm_rpc",
            "market": cfg.market_id,
            "chain": cfg.chain,
            "chain_id": cfg.chain_id,
            "network": cfg.network,
            "dex": dex_id,
            "base_token": mint_out,
            "quote_token": quote_out,
            "quote_symbol": quote_sym,
            "quote_is_native": quote_is_native,
            "decimals": base_decimals,
            "base_decimals": base_decimals,
            "quote_decimals": quote_decimals,
            "fee_tier": fee_tier,
            "pool_id": pool_id,
            "base_is_token0": base_is_token0,
            "quote_usd": float(quote_usd),
            "native_usd": float(native_usd),
            "price_usd": price_usd,
            "price": native_price,
            "market_cap_usd": mcap,
            "fdv_usd": fdv,
            "liquidity_usd": liquidity_usd,
            "volume_1h": float(vol.get("h1") or gp.get("volume_1h") or 0.0),
            "volume_5m": float(vol.get("m5") or gp.get("volume_5m") or 0.0),
            "swaps_1h": int(h1.get("buys") or 0) + int(h1.get("sells") or 0)
            or int(gp.get("swaps_1h") or 0),
            "swaps_5m": int(m5.get("buys") or 0) + int(m5.get("sells") or 0)
            or int(gp.get("swaps_5m") or 0),
            "price_change_1h": float(pc.get("h1")
                                     or gp.get("price_change_1h") or 0.0),
            "price_change_5m": float(pc.get("m5")
                                     or gp.get("price_change_5m") or 0.0),
            "created_at": created,
        }

    # ── tape / history / calibration ────────────────────────────────────
    def stream_client(self, token_info: dict, timeframe: str):
        return EvmTapeClient(
            self.config, token_info, rpc=self._rpc(),
            gecko_client=getattr(self, "_discovery_client", None))

    def fallback_stream_client(self, token_info: dict, timeframe: str):
        return None

    async def historical_candles(self, token_info: dict, timeframe: str,
                                 limit: int = 300) -> list[dict]:
        return []

    async def fetch_history(self, token_info: dict, before_unix: float,
                            lookback_seconds: float, *,
                            source: str = "chain") -> int:
        ti = dict(token_info or {})
        mint = str(ti.get("mint") or "")
        if self.validate_address(mint):
            mint = mint.lower()
            ti["mint"] = mint
        pool_address = str(ti.get("pair_address") or ti.get("pool") or "")
        if not mint or not pool_address:
            return 0
        self._last_history_info = {"source": "", "inserted": 0}
        client = self._discovery_client or self.discovery_client()
        native_usd = ti.get("native_usd")
        if not native_usd or float(native_usd) <= 0:
            try:
                native_usd = await native_usd_price(self.config)
            except Exception:
                native_usd = 0.0
        candles: list[dict] = []
        onchain: list[dict] = []
        # A pool younger than ~20 min cannot have 20 Gecko minute bars; use
        # its own on-chain swap history immediately (also avoids Gecko 429
        # retry delays during fresh-pool session creation).
        created = float(ti.get("created_at") or 0.0)
        young = bool(created > 0 and (time.time() - created) < 6 * 3600.0)
        async def _onchain():
            try:
                return await pool_history_candles_onchain(
                    self.config, ti, self._rpc(), before_unix,
                    lookback_seconds)
            except Exception as e:
                logger.debug("[EvmAdapter] onchain history failed: %s", e)
                return []
        if young:
            onchain = await _onchain()
            if len(onchain) >= 20:
                candles = onchain
        if len(candles) < 20:
            try:
                gecko = await pool_history_candles(
                    self.config, pool_address, client, lookback_seconds,
                    before_unix, native_usd=native_usd)
            except Exception as e:
                logger.warning("[EvmAdapter] history fetch failed: %s", e)
                gecko = []
            if not onchain and (young or len(gecko) < 20):
                onchain = await _onchain()
            if len(onchain) >= 20 and len(onchain) >= len(gecko):
                candles = onchain
            elif onchain and gecko:
                by_t = {int(c["time"]): c for c in gecko}
                for c in onchain:
                    by_t.setdefault(int(c["time"]), c)
                candles = [by_t[t] for t in sorted(by_t)]
            else:
                candles = gecko or onchain
        if not candles:
            return 0
        try:
            import mint_chain_history as mch
            db_path = os.environ.get("PUMPCHART_PRICE_DB") or mch._DB_PATH
            inserted = int(mch.persist_mint_history(
                mint, candles, db_path=db_path, source=source))
            self._last_history_info = {
                "source": "evm_onchain_logs" if candles is onchain and onchain
                else "evm_gecko_ohlcv",
                "inserted": inserted,
                "candles": len(candles),
            }
            return inserted
        except Exception as e:
            logger.warning("[EvmAdapter] persist history failed: %s", e)
            return 0

    async def calibrate(self, mint: str, started_at: float, params: dict,
                        token_info: Optional[dict] = None, *,
                        persist_result: bool = True) -> tuple[dict, dict]:
        params = dict(params or {})
        # EVM market history comes from Gecko OHLCV (fetch_history above), not
        # the Solana signature walk.  Disable the Solana chain fetch fallback
        # so a fresh EVM pool with <20 history bars fails closed to the
        # population/default layer (refused by the live mint-history policy)
        # instead of walking Solana RPCs with a 0x address.
        params["v2_chain_fetch_enable"] = False
        ti = dict(token_info or {})
        mint_norm = mint.lower() if self.validate_address(mint) else mint
        self._last_history_info = {"source": "", "inserted": 0}
        pair = str(ti.get("pair_address") or ti.get("pool") or "")
        if pair:
            ti.setdefault("mint", mint_norm)
            lookback = float(params.get("v2_calibration_history_seconds")
                             or 86400.0)
            try:
                await self.fetch_history(ti, started_at, lookback,
                                         source="chain")
            except Exception as e:
                logger.warning("[EvmAdapter] pre-session history failed: %s", e)
        out, audit = await super().calibrate(
            mint_norm, started_at, params, token_info,
            persist_result=persist_result)
        try:
            hist = getattr(self, "_last_history_info", None) or {}
            audit["history_source"] = hist.get("source", "")
            audit["history_candles"] = hist.get("candles", 0)
            audit["history_inserted"] = hist.get("inserted", 0)
        except Exception:
            pass
        return out, audit

    # ── execution ───────────────────────────────────────────────────────
    def create_signer(self, private_key: str):
        return EvmSigner(private_key)

    def execution_adapter(self, signer, token_info: dict, config=None):
        return EvmExecutionAdapter(
            self.config, signer, token_info or {}, rpc=self._rpc())

    # ── tape safety / basis ─────────────────────────────────────────────
    def correct_candles(self, candles: list[dict],
                        recording_meta: dict) -> list[dict]:
        return candles

    def tape_tripwire_enabled(self) -> bool:
        return False


__all__ = ["EvmMarketAdapter"]
