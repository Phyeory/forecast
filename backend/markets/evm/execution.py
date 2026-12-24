"""EVM execution backend for LiveTrader (signer, calldata builders, swaps).

LiveTrader delegates its swap lifecycle to :class:`EvmExecutionAdapter` when
one is attached; the engine decision path stays in shared code.  The adapter
mirrors the native invariants: single-attempt buy, retrying sell with an
escalating slippage ladder, single ``confirm_sell`` booking, explicit
in-flight guards and journal/broadcast events.

Router support (per-dex ``cfg.routers[dex]`` spec):
  * ``{"kind": "v2"}``        Uniswap-V2 style router (tasks mention
                              ``swapExactTokensForTokens``; fee-on-transfer
                              and Aerodrome ``Route[]`` extras supported).
  * ``{"kind": "v3"}``        SwapRouter02 ``exactInputSingle`` (7 fields).
  * ``{"kind": "universal"}`` Universal Router ``execute`` with
                              ``V3_SWAP_EXACT_IN`` (0x00) and optional
                              ``WRAP_ETH``/``UNWRAP_WETH`` handling; with
                              ``"v4": true`` it emits ``V4_SWAP`` (0x10)
                              ``SWAP_EXACT_IN_SINGLE + SETTLE_ALL + TAKE_ALL``
                              (requires ``tick_spacing`` in token_info/spec).
  * ``{"kind": "v4"}``        Alias for Universal Router V4_SWAP.

ERC-20 inputs to the Universal Router use the Permit2 approval pair
(``approve(Permit2)`` + ``Permit2.approve(router)``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from typing import Optional

from eth_account import Account
from eth_utils import keccak

from .dex import erc20_balance, format_units, parse_units
from .rpc import decode_abi, encode_abi, encode_call, EvmRpc

logger = logging.getLogger("markets.evm.execution")

MAX_UINT256 = (1 << 256) - 1
MAX_UINT48 = (1 << 48) - 1
PERMIT2 = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
ZERO_ADDRESS = "0x" + "00" * 20

TOPIC_TRANSFER = "0x" + keccak(
    text="Transfer(address,address,uint256)").hex()

# Universal Router command bytes
CMD_V3_SWAP_EXACT_IN = 0x00
CMD_WRAP_ETH = 0x0B
CMD_UNWRAP_WETH = 0x0C
CMD_V4_SWAP = 0x10

# V4 Router actions (packed action ids in the V4_SWAP command)
ACT_SWAP_EXACT_IN_SINGLE = 0x06
ACT_SETTLE_ALL = 0x0C
ACT_TAKE_ALL = 0x0F

_WALLET_LOCKS: dict[str, asyncio.Lock] = {}


def _wallet_lock(address: str) -> asyncio.Lock:
    key = str(address or "").lower()
    lock = _WALLET_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _WALLET_LOCKS[key] = lock
    return lock


def _hex_bytes(value) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    s = str(value or "").strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    return bytes.fromhex(s) if s else b""


# ── Pure calldata builders (unit-tested; no RPC state) ─────────────────────

def encode_erc20_approve(spender: str, amount: int = MAX_UINT256) -> str:
    """ERC-20 ``approve(spender, amount)`` calldata."""
    return encode_call("approve(address,uint256)",
                       ["address", "uint256"], [spender, int(amount)])


def encode_permit2_approve(token: str, spender: str, amount: int,
                           expiration: int) -> str:
    """Permit2 ``approve(token, spender, amount, expiration)`` calldata."""
    return encode_call(
        "approve(address,address,uint160,uint48)",
        ["address", "address", "uint160", "uint48"],
        [token, spender, int(amount), int(expiration)])


def encode_weth_deposit() -> str:
    """WETH ``deposit()`` calldata (payable; value = amount to wrap)."""
    return encode_call("deposit()")


def encode_weth_withdraw(amount: int) -> str:
    """WETH ``withdraw(uint256)`` calldata."""
    return encode_call("withdraw(uint256)", ["uint256"], [int(amount)])


def encode_v2_swap(
    amount_in: int,
    amount_out_min: int,
    path: list[str],
    to: str,
    deadline: int,
    *,
    kind: str = "tokens_for_tokens",
    fee_on_transfer: bool = False,
    aerodrome: bool = False,
    stable: bool = False,
) -> str:
    """Encode a Uniswap-V2 / Aerodrome swap call.

    ``kind``:
      * ``tokens_for_tokens`` — ``swapExactTokensForTokens``
      * ``eth_for_tokens``    — ``swapExactETHForTokens`` (value=amount_in)
      * ``tokens_for_eth``    — ``swapExactTokensForETH``
    ``fee_on_transfer`` selects the SupportingFeeOnTransferTokens variant;
    ``aerodrome`` encodes the ``Route[]`` tuple form (``stable`` per hop).
    """
    tokens = [str(p) for p in (path or [])]
    if len(tokens) < 2:
        raise ValueError("v2_swap_path_requires_two_tokens")
    if aerodrome:
        routes = [(tokens[i], tokens[i + 1], bool(stable))
                  for i in range(len(tokens) - 1)]
        if kind == "tokens_for_tokens":
            return encode_call(
                "swapExactTokensForTokens(uint256,uint256,(address,address,bool)[],address,uint256)",
                ["uint256", "uint256", "(address,address,bool)[]",
                 "address", "uint256"],
                [int(amount_in), int(amount_out_min), routes, to, int(deadline)])
        if kind == "eth_for_tokens":
            return encode_call(
                "swapExactETHForTokens(uint256,(address,address,bool)[],address,uint256)",
                ["uint256", "(address,address,bool)[]", "address", "uint256"],
                [int(amount_out_min), routes, to, int(deadline)])
        if kind == "tokens_for_eth":
            return encode_call(
                "swapExactTokensForETH(uint256,uint256,(address,address,bool)[],address,uint256)",
                ["uint256", "uint256", "(address,address,bool)[]",
                 "address", "uint256"],
                [int(amount_in), int(amount_out_min), routes, to, int(deadline)])
        raise ValueError(f"unknown_v2_swap_kind: {kind}")

    suffix = "SupportingFeeOnTransferTokens" if fee_on_transfer else ""
    if kind == "tokens_for_tokens":
        return encode_call(
            f"swapExactTokensForTokens{suffix}(uint256,uint256,address[],address,uint256)",
            ["uint256", "uint256", "address[]", "address", "uint256"],
            [int(amount_in), int(amount_out_min), tokens, to, int(deadline)])
    if kind == "eth_for_tokens":
        return encode_call(
            f"swapExactETHForTokens{suffix}(uint256,address[],address,uint256)",
            ["uint256", "address[]", "address", "uint256"],
            [int(amount_out_min), tokens, to, int(deadline)])
    if kind == "tokens_for_eth":
        return encode_call(
            f"swapExactTokensForETH{suffix}(uint256,uint256,address[],address,uint256)",
            ["uint256", "uint256", "address[]", "address", "uint256"],
            [int(amount_in), int(amount_out_min), tokens, to, int(deadline)])
    raise ValueError(f"unknown_v2_swap_kind: {kind}")


def encode_v3_exact_input_single(
    token_in: str,
    token_out: str,
    fee: int,
    recipient: str,
    amount_in: int,
    amount_out_min: int,
    sqrt_price_limit_x96: int = 0,
    deadline: Optional[int] = None,
) -> str:
    """Encode V3 ``exactInputSingle``.

    ``deadline is None`` → SwapRouter02's 7-field struct (no deadline);
    a deadline selects the legacy SwapRouter 8-field struct.
    """
    if deadline is None:
        return encode_call(
            "exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))",
            ["(address,address,uint24,address,uint256,uint256,uint160)"],
            [(token_in, token_out, int(fee), recipient, int(amount_in),
              int(amount_out_min), int(sqrt_price_limit_x96))])
    return encode_call(
        "exactInputSingle((address,address,uint24,address,uint256,uint256,uint256,uint160))",
        ["(address,address,uint24,address,uint256,uint256,uint256,uint160)"],
        [(token_in, token_out, int(fee), recipient, int(deadline),
          int(amount_in), int(amount_out_min), int(sqrt_price_limit_x96))])


def encode_v3_path(tokens: list[str], fees) -> bytes:
    """Pack a Uniswap-V3 swap path: tokenIn | fee(3) | tokenOut … ."""
    toks = list(tokens or [])
    if len(toks) < 2:
        raise ValueError("v3_path_requires_two_tokens")
    fee_list = list(fees) if isinstance(fees, (list, tuple)) else \
        [int(fees)] * (len(toks) - 1)
    if len(fee_list) != len(toks) - 1:
        raise ValueError("v3_path_fee_count_mismatch")
    out = _hex_bytes(toks[0])
    for fee, tok in zip(fee_list, toks[1:]):
        out += int(fee).to_bytes(3, "big") + _hex_bytes(tok)
    return out


def encode_universal_execute(commands, inputs, deadline: Optional[int] = None) -> str:
    """Universal Router ``execute(commands, inputs[, deadline])`` calldata."""
    cmd_bytes = commands if isinstance(commands, (bytes, bytearray)) else bytes(commands)
    input_bytes = [_hex_bytes(i) for i in (inputs or [])]
    if deadline is None:
        return encode_call("execute(bytes,bytes[])", ["bytes", "bytes[]"],
                           [bytes(cmd_bytes), input_bytes])
    return encode_call("execute(bytes,bytes[],uint256)",
                       ["bytes", "bytes[]", "uint256"],
                       [bytes(cmd_bytes), input_bytes, int(deadline)])


def encode_universal_wrap_eth(recipient: str, amount: int) -> bytes:
    """Universal Router ``WRAP_ETH`` input payload."""
    return _hex_bytes(encode_abi(["address", "uint256"],
                                 [recipient, int(amount)]))


def encode_universal_unwrap_weth(recipient: str, amount_min: int = 0) -> bytes:
    """Universal Router ``UNWRAP_WETH`` input payload."""
    return _hex_bytes(encode_abi(["address", "uint256"],
                                 [recipient, int(amount_min)]))


def encode_universal_v3_exact_in(recipient: str, amount_in: int,
                                 amount_out_min: int, path: list[str],
                                 fee, payer_is_user: bool = True) -> bytes:
    """Universal Router ``V3_SWAP_EXACT_IN`` input payload."""
    packed = encode_v3_path(path, fee)
    return _hex_bytes(encode_abi(
        ["address", "uint256", "uint256", "bytes", "bool"],
        [recipient, int(amount_in), int(amount_out_min), packed,
         bool(payer_is_user)]))


def encode_v4_swap_exact_in_single(
    token_in: str,
    token_out: str,
    fee: int,
    tick_spacing: int,
    amount_in: int,
    amount_out_min: int,
    *,
    hooks: str = ZERO_ADDRESS,
    zero_for_one: Optional[bool] = None,
) -> bytes:
    """V4 Router ``SWAP_EXACT_IN_SINGLE`` action payload."""
    ti, to = str(token_in).lower(), str(token_out).lower()
    currency0, currency1 = sorted([ti, to])
    zfo = (ti == currency0) if zero_for_one is None else bool(zero_for_one)
    hook = str(hooks or ZERO_ADDRESS)
    return _hex_bytes(encode_abi(
        ["(address,address,uint24,int24,address)",
         "bool", "uint128", "uint128", "bytes"],
        [(currency0, currency1, int(fee), int(tick_spacing), hook),
         zfo, int(amount_in), int(amount_out_min), b""]))


def encode_v4_settle_all(currency: str, amount: int) -> bytes:
    """V4 Router ``SETTLE_ALL`` action payload (currency, max amount)."""
    return _hex_bytes(encode_abi(["address", "uint256"],
                                 [currency, int(amount)]))


def encode_v4_take_all(currency: str, amount: int) -> bytes:
    """V4 Router ``TAKE_ALL`` action payload (currency, min amount)."""
    return _hex_bytes(encode_abi(["address", "uint256"],
                                 [currency, int(amount)]))


def encode_universal_v4_swap_input(
    token_in: str,
    token_out: str,
    fee: int,
    tick_spacing: int,
    amount_in: int,
    amount_out_min: int,
    *,
    hooks: str = ZERO_ADDRESS,
) -> bytes:
    """Encode the V4_SWAP command input: actions + action params."""
    actions = bytes([ACT_SWAP_EXACT_IN_SINGLE, ACT_SETTLE_ALL, ACT_TAKE_ALL])
    params = [
        encode_v4_swap_exact_in_single(
            token_in, token_out, fee, tick_spacing, amount_in,
            amount_out_min, hooks=hooks),
        encode_v4_settle_all(token_in, amount_in),
        encode_v4_take_all(token_out, amount_out_min),
    ]
    return _hex_bytes(encode_abi(["bytes", "bytes[]"], [actions, params]))


# ── Signer ───────────────────────────────────────────────────────────────────

class EvmSigner:
    """Minimal EVM signer wrapping ``eth_account.Account``."""

    def __init__(self, private_key: str):
        raw = str(private_key or "").strip()
        if raw.startswith(("0x", "0X")):
            raw = raw[2:]
        if len(raw) != 64:
            raise ValueError("invalid_evm_private_key: expected 32-byte hex")
        try:
            self._account = Account.from_key("0x" + raw)
        except Exception as e:
            raise ValueError(f"invalid_evm_private_key: {e}") from e

    @property
    def address(self) -> str:
        return self._account.address

    def pubkey(self) -> str:
        return self._account.address

    @property
    def account(self) -> Account:
        return self._account


# ── Execution adapter ────────────────────────────────────────────────────────

class EvmExecutionAdapter:
    """LiveTrader execution backend for EVM DEX pools."""

    def __init__(self, cfg, signer, token_info: dict, rpc=None):
        self.cfg = cfg
        self.signer = signer
        self.token_info = dict(token_info or {})
        self.rpc = rpc if rpc is not None else EvmRpc(cfg.rpc_urls)
        self.dex_id = str(self.token_info.get("dex") or "")
        self.base_token = str(
            self.token_info.get("mint") or self.token_info.get("base_token")
            or "")
        self.quote_token = str(self.token_info.get("quote_token") or "")
        bdec = self.token_info.get("base_decimals",
                                   self.token_info.get("decimals"))
        self.base_decimals = int(bdec) if bdec is not None else 18
        qdec = self.token_info.get("quote_decimals")
        self.quote_decimals = int(qdec) if qdec is not None else 18
        self.quote_symbol = str(
            self.token_info.get("quote_symbol")
            or getattr(cfg, "canonical_quote_symbol", lambda: "")() or "")
        self.quote_usd = float(self.token_info.get("quote_usd") or 0.0)
        self.native_usd = float(self.token_info.get("native_usd") or 0.0)
        wrapped = str(getattr(cfg, "wrapped_native", "") or "").lower()
        q_addr = self.quote_token.lower()
        q_sym = self.quote_symbol.upper()
        self.quote_is_wrapped_native = bool(
            (wrapped and q_addr == wrapped)
            or (not q_addr and q_sym in ("WETH", "WBNB"))
            or q_sym in ("ETH", "BNB")
        )
        # True when the *pool's* quote currency is the native asset (v4 uses
        # address(0) in the pool key).  The shared V4 encoder does not yet
        # implement native-currency value/SETTLE/TAKE handling, so live
        # execution on native-quote v4 pools fails fast instead of sending a
        # pool-key-mismatched transaction.
        self.quote_is_native_currency = bool(self.token_info.get("quote_is_native"))
        if self.quote_is_wrapped_native:
            self.quote_usd = self.quote_usd or self.native_usd
            self.native_usd = self.native_usd or self.quote_usd
        elif self.quote_usd <= 0 and q_sym in (
                "USDC", "USDT", "USDG", "DAI", "USDS", "FDUSD", "BUSD"):
            self.quote_usd = 1.0
        self.receipt_timeout_s = 60.0
        self.receipt_poll_s = 1.0
        self.deadline_seconds = 120
        self.max_sell_attempts = 0        # 0 = retry until success (native policy)
        self._sell_records: dict[str, dict] = {}
        self._permit2_approved: dict[tuple[str, str], bool] = {}

    # ── quote/native conversion (canonical native units) ────────────────
    def _ratio_now(self) -> float:
        """Quote→native ratio: 1 quote unit = ratio native units."""
        if self.quote_is_wrapped_native:
            return 1.0
        if self.quote_usd > 0 and self.native_usd > 0:
            return self.quote_usd / self.native_usd
        return 0.0

    async def _ensure_rates(self) -> Optional[float]:
        if self.quote_is_wrapped_native:
            return 1.0
        from .discovery import STABLE_SYMBOLS, native_usd_price, token_usd_price
        q_addr = self._quote_token_addr()
        q_sym = self.quote_symbol.upper()
        if self.quote_usd <= 0:
            if q_sym in STABLE_SYMBOLS:
                self.quote_usd = 1.0
            elif q_addr:
                try:
                    self.quote_usd = float(
                        await token_usd_price(self.cfg, q_addr, q_sym))
                except Exception:
                    self.quote_usd = 0.0
        if self.native_usd <= 0:
            try:
                self.native_usd = float(await native_usd_price(self.cfg))
            except Exception:
                self.native_usd = 0.0
        ratio = self._ratio_now()
        return ratio if ratio > 0 else None

    # ── small helpers ───────────────────────────────────────────────────
    def _wallet(self) -> str:
        return self.signer.pubkey()

    def _journal(self, trader, kind: str, **data) -> None:
        fn = getattr(trader, "_journal_event", None)
        if callable(fn):
            try:
                fn(kind, **data)
            except Exception:
                logger.debug("[EVM] journal %s failed", kind, exc_info=True)

    async def _broadcast(self, trader, event: str, detail: str,
                         reason: str = "", **kwargs) -> None:
        fn = getattr(trader, "_broadcast_status", None)
        if callable(fn):
            try:
                await fn(event, detail, reason, **kwargs)
            except Exception:
                logger.debug("[EVM] broadcast %s failed", event, exc_info=True)

    def _validate_tokens(self) -> None:
        if not self.base_token:
            raise RuntimeError("evm_token_info_incomplete: missing base token")
        if not self.quote_token and not getattr(self.cfg, "wrapped_native", ""):
            raise RuntimeError("evm_token_info_incomplete: missing quote token")

    def _quote_token_addr(self) -> str:
        return self.quote_token or str(getattr(self.cfg, "wrapped_native", "") or "")

    def _router_spec(self) -> dict:
        routers = getattr(self.cfg, "routers", None) or {}
        spec = routers.get(self.dex_id)
        if not spec:
            for k, v in routers.items():
                if str(k).lower() == self.dex_id.lower():
                    spec = v
                    break
        if not spec:
            raise RuntimeError(f"evm_router_not_configured: {self.dex_id!r}")
        spec = dict(spec)
        if not spec.get("router"):
            raise RuntimeError(f"evm_router_address_missing: {self.dex_id!r}")
        return spec

    def _route_kind(self, spec: dict) -> str:
        kind = str(spec.get("kind") or "v2").lower()
        if kind == "universal":
            if spec.get("v4") or "v4" in self.dex_id.lower():
                return "v4"
            return "universal_v3"
        if kind in ("v2", "v3", "v4"):
            return kind
        raise RuntimeError(f"evm_router_kind_unsupported: {kind!r}")

    def _swap_fee(self, spec: dict) -> Optional[int]:
        fee = self.token_info.get("fee_tier")
        if fee is None:
            fee = spec.get("fee", spec.get("default_fee"))
        return None if fee is None else int(fee)

    def _intermediate_fee(self, spec: dict) -> Optional[int]:
        """Fee tier for the WETH/quote intermediate hop (cross-quote buys)."""
        fee = spec.get("intermediate_fee", spec.get("weth_quote_fee"))
        if fee is None:
            fee = spec.get("fee", spec.get("default_fee"))
        return None if fee is None else int(fee)

    def _v4_params(self, spec: dict) -> tuple[int, int, str]:
        fee = self._swap_fee(spec)
        ts = self.token_info.get("tick_spacing", spec.get("tick_spacing"))
        if fee is None or ts is None:
            raise RuntimeError("evm_v4_execution_unsupported: tick_spacing/fee missing")
        hooks = str(self.token_info.get("hooks") or spec.get("hooks")
                    or ZERO_ADDRESS)
        return int(fee), int(ts), hooks

    def _slippage_bps(self, trader, side: str) -> float:
        if side == "buy":
            val = getattr(trader, "buy_slippage_bps", None)
            if val is None:
                val = getattr(trader, "slippage_bps", 500)
        else:
            val = getattr(trader, "slippage_bps", 500)
        try:
            return max(0.0, float(val))
        except (TypeError, ValueError):
            return 500.0

    def _tape_price(self, trader) -> float:
        for cand in (getattr(trader, "_last_price", 0.0),
                     self.token_info.get("price", 0.0)):
            try:
                p = float(cand or 0.0)
            except (TypeError, ValueError):
                p = 0.0
            if p > 0:
                return p
        return 0.0

    def _min_out_raw(self, trader, amount_in_raw: int, side: str) -> int:
        """Minimum acceptable output in the output token's raw units.

        ``trader._last_price`` / ``token_info['price']`` are canonical native
        per base (same units the tape emits); the pool's quote-token amounts
        are converted through the quote→native ratio first.
        """
        price = self._tape_price(trader)
        if price <= 0:
            return 0
        ratio = self._ratio_now()
        if ratio <= 0:
            raise RuntimeError("evm_rate_unavailable")
        slip = self._slippage_bps(trader, side)
        keep = max(0.0, 1.0 - slip / 10000.0)
        if side == "buy":
            quote_units = float(format_units(amount_in_raw, self.quote_decimals))
            native_value = quote_units * ratio
            min_base = (native_value / price) * keep
            return max(0, parse_units(Decimal(str(min_base)),
                                      self.base_decimals))
        base_units = float(format_units(amount_in_raw, self.base_decimals))
        native_value = base_units * price
        quote_value = native_value / ratio
        min_quote = quote_value * keep
        return max(0, parse_units(Decimal(str(min_quote)),
                                  self.quote_decimals))

    async def _native_wei(self) -> int:
        try:
            return int(await self.rpc.get_balance(self._wallet()))
        except Exception:
            return 0

    async def _erc20_allowance(self, token: str, owner: str,
                               spender: str) -> int:
        try:
            data = encode_call("allowance(address,address)",
                               ["address", "address"], [owner, spender])
            res = await self.rpc.eth_call(token, data)
            vals = decode_abi(["uint256"], res)
            return int(vals[0]) if vals else 0
        except Exception:
            return 0

    async def _send_tx(self, to: str, data: str, value: int = 0) -> str:
        rpc = self.rpc
        wallet = self._wallet()
        value = int(value or 0)
        gas_est = await rpc.estimate_gas({
            "from": wallet, "to": to, "data": data, "value": hex(value)})
        gas = max(21000, int(int(gas_est) * 1.25) + 5000)
        async with _wallet_lock(wallet):
            nonce = await rpc.get_tx_count(wallet, "pending")
            base_fee = 0
            try:
                blk = await rpc.get_block("latest")
                raw_bf = (blk or {}).get("baseFeePerGas")
                if raw_bf:
                    base_fee = int(str(raw_bf), 16) if isinstance(raw_bf, str) \
                        else int(raw_bf)
            except Exception:
                base_fee = 0
            if base_fee > 0:
                try:
                    prio = int(await rpc.max_priority_fee())
                except Exception:
                    prio = 0
                max_fee = base_fee * 2 + max(0, prio)
                tx = {
                    "type": "0x2",
                    "chainId": hex(int(self.cfg.chain_id)),
                    "nonce": hex(int(nonce)),
                    "maxFeePerGas": hex(max_fee),
                    "maxPriorityFeePerGas": hex(max(0, prio)),
                    "gas": hex(gas),
                    "to": to,
                    "value": hex(value),
                    "data": data,
                }
            else:
                gp = int(await rpc.gas_price())
                tx = {
                    "chainId": hex(int(self.cfg.chain_id)),
                    "nonce": hex(int(nonce)),
                    "gasPrice": hex(gp),
                    "gas": hex(gas),
                    "to": to,
                    "value": hex(value),
                    "data": data,
                }
            signed = self.signer.account.sign_transaction(tx)
            raw = getattr(signed, "raw_transaction", None) \
                or getattr(signed, "rawTransaction", None)
            raw_hex = raw.hex() if isinstance(raw, (bytes, bytearray)) \
                else str(raw)
            if not raw_hex.startswith(("0x", "0X")):
                raw_hex = "0x" + raw_hex
            tx_hash = await rpc.send_raw_tx(raw_hex)
            tx_hash = str(tx_hash or "").lower()
        if not tx_hash:
            raise RuntimeError("evm_send_failed")
        return tx_hash

    async def _wait_receipt(self, tx_hash: str,
                            timeout_s: Optional[float] = None) -> dict:
        timeout = self.receipt_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.time() + max(0.0, timeout)
        while True:
            receipt = None
            try:
                receipt = await self.rpc.get_receipt(tx_hash)
            except Exception:
                receipt = None
            if isinstance(receipt, dict):
                status = receipt.get("status", "0x1")
                if isinstance(status, str):
                    ok = (int(status, 16) != 0) if status else True
                else:
                    ok = bool(int(status))
                if not ok:
                    raise RuntimeError(f"evm_tx_reverted:{tx_hash}")
                return receipt
            if time.time() >= deadline:
                raise RuntimeError(f"evm_tx_timeout:{tx_hash}")
            await asyncio.sleep(max(0.01, float(self.receipt_poll_s)))

    async def _send_and_wait(self, to: str, data: str, value: int = 0,
                             timeout_s: Optional[float] = None):
        tx_hash = await self._send_tx(to, data, value=value)
        receipt = await self._wait_receipt(tx_hash, timeout_s=timeout_s)
        return tx_hash, receipt

    async def _approve_erc20(self, token: str, spender: str,
                             needed: int) -> Optional[str]:
        owner = self._wallet()
        if await self._erc20_allowance(token, owner, spender) >= int(needed):
            return None
        tx_hash, _ = await self._send_and_wait(
            token, encode_erc20_approve(spender, MAX_UINT256))
        logger.info("[EVM APPROVE] %s -> %s tx=%s", token[:10], spender[:10], tx_hash)
        return tx_hash

    async def _ensure_router_allowance(self, token: str, spec: dict,
                                       needed: int) -> None:
        router = str(spec["router"])
        kind = self._route_kind(spec)
        if kind in ("universal_v3", "v4") or \
                str(spec.get("kind") or "").lower() == "universal":
            await self._approve_erc20(token, PERMIT2, needed)
            key = (token.lower(), router.lower())
            if not self._permit2_approved.get(key):
                await self._send_and_wait(
                    PERMIT2,
                    encode_permit2_approve(token, router, MAX_UINT256,
                                           MAX_UINT48))
                self._permit2_approved[key] = True
        else:
            await self._approve_erc20(token, router, needed)

    # ── plans ───────────────────────────────────────────────────────────
    def _plan_universal_v3(self, spec: dict, token_in: str, token_out: str,
                           amount_in_raw: int, min_out_raw: int,
                           recipient: str, deadline: int, *,
                           wrap_native_from_value: bool = False,
                           unwrap_weth_to: str = "",
                           fee_override: Optional[int] = None) -> dict:
        router = str(spec["router"])
        fee = fee_override if fee_override is not None else self._swap_fee(spec)
        if fee is None:
            raise RuntimeError("evm_fee_tier_missing")
        if wrap_native_from_value:
            cmds = bytes([CMD_WRAP_ETH, CMD_V3_SWAP_EXACT_IN])
            inputs = [
                encode_universal_wrap_eth(router, amount_in_raw),
                encode_universal_v3_exact_in(
                    recipient, amount_in_raw, min_out_raw,
                    [token_in, token_out], fee, payer_is_user=False),
            ]
            return {"to": router, "value": int(amount_in_raw),
                    "data": encode_universal_execute(cmds, inputs, deadline),
                    "kind": "universal_v3"}
        if unwrap_weth_to:
            cmds = bytes([CMD_V3_SWAP_EXACT_IN, CMD_UNWRAP_WETH])
            inputs = [
                encode_universal_v3_exact_in(
                    router, amount_in_raw, min_out_raw,
                    [token_in, token_out], fee, payer_is_user=True),
                encode_universal_unwrap_weth(unwrap_weth_to, min_out_raw),
            ]
            return {"to": router, "value": 0,
                    "data": encode_universal_execute(cmds, inputs, deadline),
                    "kind": "universal_v3"}
        cmds = bytes([CMD_V3_SWAP_EXACT_IN])
        inputs = [encode_universal_v3_exact_in(
            recipient, amount_in_raw, min_out_raw, [token_in, token_out],
            fee, payer_is_user=True)]
        return {"to": router, "value": 0,
                "data": encode_universal_execute(cmds, inputs, deadline),
                "kind": "universal_v3"}

    def _plan_v4(self, spec: dict, token_in: str, token_out: str,
                 amount_in_raw: int, min_out_raw: int,
                 deadline: int) -> dict:
        if self.quote_is_native_currency:
            raise RuntimeError("evm_v4_native_quote_execution_unsupported")
        fee, tick_spacing, hooks = self._v4_params(spec)
        router = str(spec["router"])
        v4_input = encode_universal_v4_swap_input(
            token_in, token_out, fee, tick_spacing, amount_in_raw,
            min_out_raw, hooks=hooks)
        return {"to": router, "value": 0,
                "data": encode_universal_execute(
                    bytes([CMD_V4_SWAP]), [v4_input], deadline),
                "kind": "v4"}

    def _build_swap_plan(self, kind: str, spec: dict, token_in: str,
                         token_out: str, amount_in_raw: int,
                         min_out_raw: int, recipient: str,
                         deadline: int, *,
                         fee_override: Optional[int] = None) -> dict:
        router = str(spec["router"])
        if kind == "v2":
            style = str(spec.get("style") or spec.get("protocol") or "").lower()
            data = encode_v2_swap(
                amount_in_raw, min_out_raw, [token_in, token_out],
                recipient, deadline,
                kind="tokens_for_tokens",
                fee_on_transfer=bool(spec.get("fee_on_transfer")),
                aerodrome=(style == "aerodrome" or "stable" in spec),
                stable=bool(spec.get("stable", False)))
            return {"to": router, "data": data, "value": 0, "kind": "v2"}
        if kind == "v3":
            fee = fee_override if fee_override is not None \
                else self._swap_fee(spec)
            if fee is None:
                raise RuntimeError("evm_fee_tier_missing")
            data = encode_v3_exact_input_single(
                token_in, token_out, fee, recipient, amount_in_raw,
                min_out_raw, deadline=None)
            return {"to": router, "data": data, "value": 0, "kind": "v3"}
        if kind == "universal_v3":
            return self._plan_universal_v3(
                spec, token_in, token_out, amount_in_raw, min_out_raw,
                recipient, deadline, fee_override=fee_override)
        if kind == "v4":
            return self._plan_v4(spec, token_in, token_out, amount_in_raw,
                                 min_out_raw, deadline)
        raise RuntimeError(f"evm_router_kind_unsupported: {kind!r}")

    def _received_from_receipt(self, receipt: dict, token: str,
                               wallet: str) -> int:
        total = 0
        token_l = token.lower()
        wallet_l = wallet.lower()
        for log in (receipt or {}).get("logs") or []:
            try:
                if str(log.get("address") or "").lower() != token_l:
                    continue
                topics = list(log.get("topics") or [])
                if len(topics) < 3 or str(topics[0]).lower() != TOPIC_TRANSFER:
                    continue
                to = "0x" + str(topics[2]).lower().replace("0x", "")[-40:]
                if to != wallet_l:
                    continue
                raw = str(log.get("data") or "0x")
                vals = decode_abi(["uint256"], raw)
                if vals:
                    total += int(vals[0])
            except Exception:
                continue
        return total

    @staticmethod
    def _gas_cost_wei(receipt: dict) -> int:
        try:
            gas_used = int(str((receipt or {}).get("gasUsed", "0x0")), 16)
            eff = (receipt or {}).get("effectiveGasPrice", "0x0")
            price = int(str(eff), 16) if isinstance(eff, str) else int(eff or 0)
            return max(0, gas_used * price)
        except (TypeError, ValueError):
            return 0

    # ── balance primitives ──────────────────────────────────────────────
    async def quote_balance(self, trader) -> Optional[float]:
        """Native gas-asset balance in native units (float), None on RPC fail."""
        try:
            wei = int(await self.rpc.get_balance(self._wallet()))
            return float(format_units(wei, 18))
        except Exception as e:
            logger.warning("[EVM] native balance read failed: %s", e)
            return None

    async def _quote_balance_units(self, trader) -> Optional[float]:
        """Canonical quote-asset balance in native units.

        For WETH/WBNB quotes: native + WETH (already canonical).  For stable
        or other ERC-20 quotes: quote-token balance × quote→native ratio.
        """
        try:
            if self.quote_is_wrapped_native:
                native = await self.quote_balance(trader)
                if native is None:
                    return None
                weth = self._quote_token_addr()
                raw = await erc20_balance(self.rpc, weth, self._wallet()) \
                    if weth else 0
                return float(native) + float(format_units(raw,
                                                          self.quote_decimals))
            ratio = self._ratio_now()
            if ratio <= 0:
                return None
            raw = await erc20_balance(self.rpc, self._quote_token_addr(),
                                      self._wallet())
            return float(format_units(raw, self.quote_decimals)) * ratio
        except Exception as e:
            logger.debug("[EVM] quote balance read failed: %s", e)
            return None

    async def _quote_units_balance(self, token: str) -> int:
        return int(await erc20_balance(self.rpc, token, self._wallet()))

    async def token_balance(self, trader, commitment: str = "processed") -> int:
        """Raw ERC-20 base-token balance; sets trader._token_decimals."""
        try:
            trader._token_decimals = self.base_decimals
            trader._token_decimals_verified = True
        except Exception:
            pass
        if not self.base_token:
            return 0
        try:
            return int(await erc20_balance(self.rpc, self.base_token,
                                           self._wallet()))
        except Exception as e:
            logger.debug("[EVM] token balance read failed: %s", e)
            return 0

    async def signature_status(self, trader, sig: str) -> Optional[dict]:
        """Receipt → Solana-like status dict, or None when not found yet."""
        try:
            receipt = await self.rpc.get_receipt(sig)
        except Exception:
            return None
        if not isinstance(receipt, dict):
            return None
        status = receipt.get("status", "0x1")
        try:
            ok = (int(status, 16) != 0) if isinstance(status, str) else bool(int(status))
        except (TypeError, ValueError):
            ok = False
        slot = 0
        try:
            slot = int(str(receipt.get("blockNumber", "0x0")), 16)
        except (TypeError, ValueError):
            slot = 0
        return {
            "err": None if ok else "reverted",
            "confirmationStatus": "finalized",
            "slot": slot,
        }

    async def tx_proceeds(self, trader, sig: str) -> Optional[tuple]:
        rec = self._sell_records.get(str(sig or "").lower())
        if rec is None:
            rec = self._sell_records.get(str(sig or ""))
        if rec is None:
            return None
        return float(rec.get("proceeds", 0.0)), float(rec.get("fee", 0.0))

    async def resolve_landed_sell_sig(self, trader, sell_start_ts: float,
                                      min_proceeds_sol: float = 0.0) -> Optional[tuple]:
        candidates: list[str] = []
        last = str(getattr(trader, "_last_sell_sig", "") or "")
        if last:
            candidates.append(last)
        for sig, rec in sorted(self._sell_records.items(),
                               key=lambda kv: kv[1].get("ts", 0.0),
                               reverse=True):
            if float(rec.get("ts", 0.0)) + 5.0 >= float(sell_start_ts) \
                    and sig not in candidates:
                candidates.append(sig)
        for sig in candidates:
            try:
                receipt = await self.rpc.get_receipt(sig)
            except Exception:
                receipt = None
            if not isinstance(receipt, dict):
                continue
            status = receipt.get("status", "0x1")
            try:
                ok = (int(status, 16) != 0) if isinstance(status, str) else bool(int(status))
            except (TypeError, ValueError):
                ok = False
            if not ok:
                continue
            rec = self._sell_records.get(sig) or self._sell_records.get(sig.lower())
            if rec is None:
                continue
            proceeds = float(rec.get("proceeds", 0.0))
            if proceeds + 1e-12 >= float(min_proceeds_sol):
                return sig, proceeds, float(rec.get("fee", 0.0))
        return None

    async def measure_sell_proceeds(self, trader,
                                    min_plausible_sol: float = 0.0) -> Optional[float]:
        pre = float(getattr(trader, "_pre_sell_sol_balance", 0.0) or 0.0)
        if pre <= 0:
            return None
        post = await self._quote_balance_units(trader)
        if post is None:
            return None
        delta = float(post) - pre
        if delta <= float(min_plausible_sol):
            return None
        return delta

    # ── buy ──────────────────────────────────────────────────────────────
    async def _swap_native_to_quote(self, trader, spec: dict, kind: str,
                                    quote_addr: str, native_spend_wei: int,
                                    deadline: int) -> tuple[int, str]:
        """Stable/cross-quoted buy leg 1: spend native → receive quote token."""
        ratio = self._ratio_now()
        if ratio <= 0:
            raise RuntimeError("evm_rate_unavailable")
        wallet = self._wallet()
        native_units = float(format_units(native_spend_wei, 18))
        expected_quote_raw = int(parse_units(
            Decimal(str(native_units / ratio)), self.quote_decimals))
        slip = self._slippage_bps(trader, "buy")
        min_quote_out = max(0, int(expected_quote_raw
                                   * max(0.0, 1.0 - slip / 10000.0)))
        weth = str(getattr(self.cfg, "wrapped_native", "") or "")
        if not weth:
            raise RuntimeError("evm_wrapped_native_missing")
        quote_before = await self._quote_units_balance(quote_addr)
        if kind in ("universal_v3", "v4"):
            # Stable/ERC-20 quote on a v4 pool: swap native→quote through
            # the Universal Router's V3_SWAP_EXACT_IN command (the same UR
            # that hosts V4_SWAP), then v4 swap quote→base.  The intermediate
            # fee tier (e.g. WETH/USDC 0.05% on Base) comes from the router
            # spec's intermediate_fee.
            fee = self._intermediate_fee(spec)
            if fee is None:
                raise RuntimeError("evm_fee_tier_missing")
            plan = self._plan_universal_v3(
                spec, weth, quote_addr, native_spend_wei, min_quote_out,
                wallet, deadline, wrap_native_from_value=True,
                fee_override=fee)
            tx1 = await self._send_tx(plan["to"], plan["data"],
                                      value=int(plan.get("value", 0) or 0))
            receipt1 = await self._wait_receipt(tx1)
        else:
            native_wei = await self._native_wei()
            try:
                gp = int(await self.rpc.gas_price())
            except Exception:
                gp = 0
            if native_wei < native_spend_wei + gp * 800_000:
                raise RuntimeError("evm_insufficient_native_balance")
            await self._send_and_wait(weth, encode_weth_deposit(),
                                      value=native_spend_wei)
            await self._ensure_router_allowance(weth, spec, native_spend_wei)
            fee = self._intermediate_fee(spec) if kind == "v3" else None
            plan = self._build_swap_plan(
                kind, spec, weth, quote_addr, native_spend_wei,
                min_quote_out, wallet, deadline, fee_override=fee)
            tx1 = await self._send_tx(plan["to"], plan["data"],
                                      value=int(plan.get("value", 0) or 0))
            receipt1 = await self._wait_receipt(tx1)
        quote_after = await self._quote_units_balance(quote_addr)
        received = max(0, int(quote_after) - int(quote_before))
        if received <= 0:
            received = self._received_from_receipt(receipt1, quote_addr,
                                                   wallet)
        if received <= 0:
            raise RuntimeError("evm_native_to_quote_swap_failed")
        return received, tx1

    async def execute_buy(self, trader, reason: str = "signal") -> Optional[str]:
        if getattr(trader, "_swap_in_flight", False):
            logger.warning("[EVM BUY] Swap already in flight — skipping")
            return None
        trader._swap_in_flight = True
        buy_start = time.time()
        try:
            self._validate_tokens()
            spec = self._router_spec()
            kind = self._route_kind(spec)
            if kind == "v4":
                self._v4_params(spec)  # raises unsupported if params missing
            ratio = await self._ensure_rates()
            if ratio is None:
                raise RuntimeError("evm_rate_unavailable")
            wallet = self._wallet()
            buy_units = Decimal(str(getattr(trader, "buy_size_sol", 0) or 0))
            if buy_units <= 0:
                raise RuntimeError("evm_buy_size_zero")
            # buy_size is canonical NATIVE units; quote units = native / ratio
            native_budget_units = float(buy_units)
            quote_budget_units = native_budget_units / ratio
            amount_in_quote_raw = int(parse_units(
                Decimal(str(quote_budget_units)), self.quote_decimals))
            if amount_in_quote_raw <= 0:
                raise RuntimeError("evm_buy_amount_zero")
            native_before = await self.quote_balance(trader)
            if native_before is None:
                raise RuntimeError("evm_balance_unavailable")
            try:
                trader._pre_buy_sol_balance = float(native_before)
            except Exception:
                pass
            self._journal(
                trader, "buy_attempt", reason=reason,
                size_sol=float(buy_units),
                amount_in_quote=float(format_units(amount_in_quote_raw,
                                                   self.quote_decimals)),
                quote_symbol=self.quote_symbol)
            base_before = await erc20_balance(self.rpc, self.base_token,
                                              wallet)
            deadline = int(time.time()) + int(self.deadline_seconds)
            quote_addr = self._quote_token_addr()
            value_wei = 0
            cost_canonical_units = native_budget_units
            if not self.quote_is_wrapped_native:
                # Stable/other quote: two swaps — native→quote, then quote→base.
                if not quote_addr:
                    raise RuntimeError("evm_quote_token_missing")
                native_spend_wei = int(parse_units(buy_units, 18))
                if native_spend_wei <= 0:
                    raise RuntimeError("evm_buy_amount_zero")
                quote_received_raw, _tx1 = await self._swap_native_to_quote(
                    trader, spec, kind, quote_addr, native_spend_wei,
                    deadline)
                amount_in_raw = int(quote_received_raw)
                amount_in_units = float(format_units(amount_in_raw,
                                                     self.quote_decimals))
                cost_canonical_units = float(format_units(native_spend_wei,
                                                          18))
                await self._ensure_router_allowance(quote_addr, spec,
                                                    amount_in_raw)
                plan = self._build_swap_plan(
                    kind, spec, quote_addr, self.base_token, amount_in_raw,
                    self._min_out_raw(trader, amount_in_raw, "buy"),
                    wallet, deadline)
            else:
                amount_in_raw = amount_in_quote_raw
                amount_in_units = float(format_units(amount_in_raw,
                                                     self.quote_decimals))
                if kind == "universal_v3":
                    # ETH wrapped inside the Universal Router execute (value).
                    if not quote_addr:
                        raise RuntimeError("evm_wrapped_native_missing")
                    native_wei = await self._native_wei()
                    try:
                        gp = int(await self.rpc.gas_price())
                    except Exception:
                        gp = 0
                    if native_wei < amount_in_raw + gp * 800_000 \
                            or float(native_before) <= amount_in_units:
                        raise RuntimeError("evm_insufficient_native_balance")
                    plan = self._plan_universal_v3(
                        spec, quote_addr, self.base_token, amount_in_raw,
                        self._min_out_raw(trader, amount_in_raw, "buy"),
                        wallet, deadline, wrap_native_from_value=True)
                    value_wei = int(plan["value"])
                else:
                    if not quote_addr:
                        raise RuntimeError("evm_wrapped_native_missing")
                    weth_raw = await erc20_balance(self.rpc, quote_addr,
                                                   wallet)
                    if weth_raw < amount_in_raw:
                        wrap_raw = amount_in_raw - weth_raw
                        native_wei = await self._native_wei()
                        try:
                            gp = int(await self.rpc.gas_price())
                        except Exception:
                            gp = 0
                        if native_wei < wrap_raw + gp * 600_000:
                            raise RuntimeError(
                                "evm_insufficient_native_balance")
                        await self._send_and_wait(
                            quote_addr, encode_weth_deposit(),
                            value=wrap_raw)
                        weth_raw = await erc20_balance(self.rpc, quote_addr,
                                                       wallet)
                    if weth_raw < amount_in_raw:
                        raise RuntimeError("evm_weth_balance_unavailable")
                    await self._ensure_router_allowance(quote_addr, spec,
                                                        amount_in_raw)
                    plan = self._build_swap_plan(
                        kind, spec, quote_addr, self.base_token,
                        amount_in_raw,
                        self._min_out_raw(trader, amount_in_raw, "buy"),
                        wallet, deadline)
            try:
                trader._buy_tx_in_flight = True
                ct0 = getattr(trader, "current_trade", None)
                if ct0 is not None:
                    ct0.status = "pending"
            except Exception:
                pass
            tx_hash, receipt = await self._send_and_wait(
                plan["to"], plan["data"], value=value_wei)
            base_after = await erc20_balance(self.rpc, self.base_token, wallet)
            delivered = max(0, int(base_after) - int(base_before))
            if delivered <= 0:
                delivered = self._received_from_receipt(
                    receipt, self.base_token, wallet)
            if delivered <= 0:
                delivered = await self.token_balance(trader)
            if delivered <= 0:
                raise RuntimeError("evm_buy_no_tokens_received")

            tokens = float(format_units(delivered, self.base_decimals))
            trader._token_decimals = self.base_decimals
            trader._token_decimals_verified = True
            trader._token_balance = int(delivered)
            trader._cached_token_balance = int(delivered)
            trader._token_balance_verified = True
            trader._buy_tx_in_flight = False
            trader._last_exit_signal_ts = 0.0
            trader._session_first_buy = False
            ct = getattr(trader, "current_trade", None)
            if ct is not None:
                ct.tx_hash_buy = tx_hash
                ct.size_tokens = tokens
                ct.cost_sol = cost_canonical_units
                ct.status = "open"
            try:
                post_bal = await self.quote_balance(trader)
                if post_bal is not None and post_bal > 0:
                    trader._post_buy_sol_balance = float(post_bal)
                    stats = getattr(trader, "stats", None)
                    if stats is not None:
                        stats.wallet_balance = float(post_bal)
            except Exception:
                pass
            elapsed = round(time.time() - buy_start, 3)
            self._journal(trader, "buy_confirmed", trade=ct, reason=reason,
                          tx_hash=tx_hash, solscan=self.explorer_url(tx_hash),
                          tokens=tokens, on_chain_balance=int(delivered),
                          amount_in_quote=amount_in_units,
                          cost_sol=cost_canonical_units,
                          elapsed_s=elapsed)
            await self._broadcast(trader, "buy_confirmed", tx_hash, reason,
                                  tokens=tokens)
            logger.info("[EVM BUY OK] tx=%s tokens=%.6f elapsed=%.2fs",
                        tx_hash, tokens, elapsed)
            return tx_hash
        except Exception as e:
            detail = str(e)
            logger.error("[EVM BUY FAILED] %s", detail)
            self._journal(trader, "buy_error", reason=reason, error=detail)
            fail = getattr(trader, "_fail_buy_flat", None)
            if callable(fail):
                try:
                    await fail(f"EVM: {detail}", reason)
                except Exception:
                    logger.warning("[EVM BUY] _fail_buy_flat raised",
                                   exc_info=True)
            else:
                await self._broadcast(trader, "buy_failed", detail, reason)
            return None
        finally:
            try:
                trader._swap_in_flight = False
                trader._buy_tx_in_flight = False
            except Exception:
                pass

    # ── sell ─────────────────────────────────────────────────────────────
    async def execute_sell(self, trader, reason: str = "signal") -> Optional[str]:
        if getattr(trader, "_swap_in_flight", False):
            logger.warning("[EVM SELL] Swap already in flight — skipping")
            return None
        trader._swap_in_flight = True
        sell_start = time.time()
        original_slip = getattr(trader, "slippage_bps", 500)
        try:
            try:
                trader._last_exit_signal_ts = sell_start
            except Exception:
                pass
            self._validate_tokens()
            spec = self._router_spec()
            kind = self._route_kind(spec)
            if kind == "v4":
                self._v4_params(spec)
            wallet = self._wallet()
            try:
                trader._token_decimals = self.base_decimals
                trader._token_decimals_verified = True
            except Exception:
                pass
            pre_quote = await self._quote_balance_units(trader)
            try:
                trader._pre_sell_sol_balance = float(pre_quote or 0.0)
                trader._last_sell_sig = ""
            except Exception:
                pass
            self._journal(trader, "sell_attempt", reason=reason,
                          cached_token_balance=int(
                              getattr(trader, "_token_balance", 0) or 0))
            attempt = 0
            max_attempts = int(getattr(self, "max_sell_attempts", 0) or 0)
            while True:
                if getattr(trader, "current_trade", None) is None:
                    logger.info("[EVM SELL] position already closed — done")
                    return None
                if getattr(trader, "_alive", True) is False:
                    logger.info("[EVM SELL] trader no longer alive — stopping")
                    return None
                attempt += 1
                try:
                    token_bal_raw = await self.token_balance(
                        trader, commitment="confirmed")
                    if token_bal_raw <= 0:
                        token_bal_raw = await self.token_balance(trader)
                    if token_bal_raw <= 0:
                        raise RuntimeError("evm_zero_token_balance")
                    if attempt >= 2:
                        new_slip = min(
                            int(float(original_slip) * (1.5 ** (attempt - 1))),
                            9000)
                        try:
                            trader.slippage_bps = new_slip
                        except Exception:
                            pass
                    unit_ratio = self._ratio_now()
                    if unit_ratio <= 0:
                        unit_ratio = await self._ensure_rates() or 0.0
                    if unit_ratio <= 0:
                        raise RuntimeError("evm_rate_unavailable")
                    sold_units = float(format_units(token_bal_raw,
                                                    self.base_decimals))
                    min_out_raw = self._min_out_raw(trader, token_bal_raw,
                                                    "sell")
                    deadline = int(time.time()) + int(self.deadline_seconds)
                    quote_addr = self._quote_token_addr()
                    if not quote_addr:
                        raise RuntimeError("evm_quote_token_missing")
                    weth_before = 0
                    quote_before_raw = 0
                    native_before_wei = 0
                    unwrap_native = (kind == "universal_v3"
                                     and self.quote_is_wrapped_native)
                    if self.quote_is_wrapped_native:
                        native_before_wei = await self._native_wei()
                    if not unwrap_native:
                        if self.quote_is_wrapped_native:
                            weth_before = await erc20_balance(
                                self.rpc, quote_addr, wallet)
                        else:
                            quote_before_raw = await erc20_balance(
                                self.rpc, quote_addr, wallet)
                    await self._ensure_router_allowance(self.base_token, spec,
                                                        token_bal_raw)
                    if unwrap_native:
                        plan = self._plan_universal_v3(
                            spec, self.base_token, quote_addr, token_bal_raw,
                            min_out_raw, wallet, deadline,
                            unwrap_weth_to=wallet)
                    else:
                        plan = self._build_swap_plan(
                            kind, spec, self.base_token, quote_addr,
                            token_bal_raw, min_out_raw, wallet, deadline)
                    tx_hash = await self._send_tx(
                        plan["to"], plan["data"],
                        value=int(plan.get("value", 0) or 0))
                    try:
                        trader._last_sell_sig = tx_hash
                    except Exception:
                        pass
                    receipt = await self._wait_receipt(tx_hash)

                    if unwrap_native:
                        native_after = await self._native_wei()
                        if native_before_wei > 0 and native_after >= 0:
                            proceeds_wei = max(
                                0, native_after - native_before_wei
                                + self._gas_cost_wei(receipt))
                            proceeds_units = float(
                                format_units(proceeds_wei, 18))
                            proceeds_source = "native_delta"
                        else:
                            proceeds_units = 0.0
                            proceeds_source = "unavailable"
                    elif self.quote_is_wrapped_native:
                        weth_after = await erc20_balance(self.rpc, quote_addr,
                                                         wallet)
                        delta_raw = max(0, int(weth_after) - int(weth_before))
                        if delta_raw > 0:
                            try:
                                await self._send_and_wait(
                                    quote_addr, encode_weth_withdraw(delta_raw),
                                    value=0)
                            except Exception as e:
                                logger.warning(
                                    "[EVM SELL] WETH unwrap failed: %s", e)
                        proceeds_units = float(format_units(
                            delta_raw, self.quote_decimals))
                        proceeds_source = "weth_delta"
                    else:
                        quote_after_raw = await erc20_balance(
                            self.rpc, quote_addr, wallet)
                        delta_raw = max(0, int(quote_after_raw)
                                        - int(quote_before_raw))
                        proceeds_units = float(format_units(
                            delta_raw, self.quote_decimals))
                        proceeds_source = "quote_delta"
                    if proceeds_units <= 0:
                        rcv = self._received_from_receipt(
                            receipt, quote_addr, wallet)
                        if rcv > 0:
                            proceeds_units = float(format_units(
                                rcv, self.quote_decimals))
                            proceeds_source = "receipt_logs"
                    if proceeds_units <= 0:
                        proceeds_units = float(format_units(
                            min_out_raw, self.quote_decimals))
                        proceeds_source = "min_out_estimate"
                    # Canonical native proceeds (stable-quote proceeds are
                    # converted by quote_usd/native_usd; native quote = 1.0).
                    proceeds_canonical = proceeds_units * unit_ratio
                    proceeds_quote = proceeds_units

                    fee_native = self._gas_cost_wei(receipt) / 1e18
                    self._sell_records[tx_hash] = {
                        "proceeds": proceeds_canonical,
                        "proceeds_quote": proceeds_quote,
                        "quote_symbol": self.quote_symbol,
                        "fee": fee_native,
                        "source": proceeds_source,
                        "tokens_sold": sold_units,
                        "ts": time.time(),
                    }
                    ct = getattr(trader, "current_trade", None)
                    size_tokens = sold_units if sold_units > 0 else float(
                        getattr(ct, "size_tokens", 0) or 0)
                    actual_price = (proceeds_canonical / size_tokens
                                    if size_tokens > 0 else
                                    self._tape_price(trader))
                    try:
                        trader._token_balance = 0
                        trader._cached_token_balance = 0
                        trader._token_balance_verified = True
                        trader._last_exit_signal_ts = 0.0
                    except Exception:
                        pass
                    closed_trade = None
                    if ct is not None:
                        closed_trade = trader.confirm_sell(
                            tx_hash, proceeds_canonical, actual_price)
                    await self._broadcast(
                        trader, "sell_confirmed", tx_hash, reason,
                        sol_received=proceeds_canonical,
                        closed_trade=closed_trade)
                    elapsed = round(time.time() - sell_start, 3)
                    self._journal(
                        trader, "sell_confirmed", trade=closed_trade,
                        reason=reason, tx_hash=tx_hash,
                        solscan=self.explorer_url(tx_hash),
                        sol_received=proceeds_canonical,
                        proceeds_quote=proceeds_quote,
                        quote_symbol=self.quote_symbol,
                        proceeds_source=proceeds_source,
                        sell_fee_sol=fee_native, attempt_group=attempt,
                        elapsed_s=elapsed,
                        pnl_sol=(closed_trade.pnl_sol
                                 if closed_trade else None),
                        pnl_pct=(closed_trade.pnl_pct
                                 if closed_trade else None))
                    logger.info(
                        "[EVM SELL OK] tx=%s received=%.8f %s "
                        "(quote=%.6f, %s) attempt=%d elapsed=%.2fs",
                        tx_hash, proceeds_canonical, self.quote_symbol,
                        proceeds_quote, proceeds_source, attempt, elapsed)
                    return tx_hash
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("[EVM SELL] attempt %d failed: %s",
                                   attempt, e)
                    self._journal(trader, "sell_retry", reason=reason,
                                  attempt_group=attempt, error=str(e))
                    if max_attempts > 0 and attempt >= max_attempts:
                        return None
                    await asyncio.sleep(min(2.0, 0.25 * attempt))
        except Exception as e:
            logger.error("[EVM SELL ERROR] %s", e)
            self._journal(trader, "sell_error", reason=reason, error=str(e))
            await self._broadcast(trader, "sell_failed", f"EVM: {e}", reason)
            return None
        finally:
            try:
                trader.slippage_bps = original_slip
                trader._swap_in_flight = False
            except Exception:
                pass

    # ── misc hooks ───────────────────────────────────────────────────────
    def explorer_url(self, sig: str) -> str:
        base = str(getattr(self.cfg, "explorer", "") or "").rstrip("/")
        return f"{base}/tx/{sig}" if base else str(sig or "")

    async def cleanup(self, trader=None) -> None:
        """No-op: EVM transactions are awaited inline; no background tasks."""
        return None


__all__ = [
    "EvmSigner", "EvmExecutionAdapter", "PERMIT2", "MAX_UINT256",
    "encode_erc20_approve", "encode_permit2_approve", "encode_weth_deposit",
    "encode_weth_withdraw", "encode_v2_swap", "encode_v3_exact_input_single",
    "encode_v3_path", "encode_universal_execute", "encode_universal_wrap_eth",
    "encode_universal_unwrap_weth", "encode_universal_v3_exact_in",
    "encode_v4_swap_exact_in_single", "encode_v4_settle_all",
    "encode_v4_take_all", "encode_universal_v4_swap_input",
]
