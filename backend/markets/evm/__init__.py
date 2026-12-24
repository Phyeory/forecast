"""Shared EVM DEX market toolkit (config, RPC, tape, screen, execution).

Importable helpers for EVM market branches::

    from markets.evm import (
        EvmMarketConfig, EvmMarketAdapter, EvmRpc, EvmTapeClient,
        EvmSigner, EvmExecutionAdapter, screen_evm_token,
        fetch_ds_pair, enrich_evm_pool, probe_evm_pool,
    )
"""

from .adapter import EvmMarketAdapter
from .config import EvmMarketConfig
from .dex import (
    TOPIC_V2_SWAP, TOPIC_V3_SWAP, TOPIC_V3_SWAP_PANCAKE,
    TOPIC_V4_INITIALIZE, TOPIC_V4_SWAP, PoolMeta,
    decode_initialize_log, decode_swap_log, erc20_balance, erc20_info,
    erc20_name, format_units, parse_units, price_from_sqrt_price_x96,
    resolve_pool_meta,
)
from .discovery import (
    enrich_evm_pool, evaluate_evm_trades, fee_tier_from_gecko_pct,
    fetch_ds_pair, fetch_gecko_token_pools, native_usd_price,
    pair_quote_usd, probe_evm_pool, token_usd_price,
)
from .execution import (
    EvmExecutionAdapter, EvmSigner, encode_erc20_approve,
    encode_permit2_approve, encode_universal_execute,
    encode_universal_unwrap_weth, encode_universal_v3_exact_in,
    encode_universal_v4_swap_input, encode_universal_wrap_eth,
    encode_v2_swap, encode_v3_exact_input_single, encode_v3_path,
    encode_v4_settle_all, encode_v4_swap_exact_in_single,
    encode_v4_take_all, encode_weth_deposit, encode_weth_withdraw,
)
from .rpc import EvmRpc, decode_abi, encode_abi, encode_call, function_selector
from .screen import (
    reconstruct_holders_from_transfer_logs, screen_evm_token,
)
from .tape import EvmTapeClient, pool_history_candles
from .v4_watch import (
    OnchainV4Watcher, aggregate_watch_metrics, candidate_from_watch,
    token_info_from_watch, v4_dex_id,
)

__all__ = [
    "EvmMarketConfig", "EvmMarketAdapter", "EvmRpc", "PoolMeta",
    "resolve_pool_meta", "decode_swap_log", "decode_initialize_log",
    "erc20_info", "erc20_name", "erc20_balance",
    "format_units", "parse_units", "price_from_sqrt_price_x96",
    "TOPIC_V2_SWAP", "TOPIC_V3_SWAP", "TOPIC_V3_SWAP_PANCAKE",
    "TOPIC_V4_INITIALIZE", "TOPIC_V4_SWAP",
    "EvmTapeClient", "pool_history_candles",
    "OnchainV4Watcher", "aggregate_watch_metrics", "candidate_from_watch",
    "token_info_from_watch", "v4_dex_id",
    "fetch_ds_pair", "pair_quote_usd", "token_usd_price",
    "native_usd_price", "enrich_evm_pool", "probe_evm_pool",
    "evaluate_evm_trades", "fetch_gecko_token_pools",
    "fee_tier_from_gecko_pct",
    "screen_evm_token", "reconstruct_holders_from_transfer_logs",
    "EvmSigner", "EvmExecutionAdapter",
    "encode_erc20_approve", "encode_permit2_approve", "encode_weth_deposit",
    "encode_weth_withdraw", "encode_v2_swap", "encode_v3_exact_input_single",
    "encode_v3_path", "encode_universal_execute", "encode_universal_wrap_eth",
    "encode_universal_unwrap_weth", "encode_universal_v3_exact_in",
    "encode_v4_swap_exact_in_single", "encode_v4_settle_all",
    "encode_v4_take_all", "encode_universal_v4_swap_input",
    "function_selector", "encode_call", "encode_abi", "decode_abi",
]
