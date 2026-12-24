"""Signal-instant entry parity under exit-latency mode (iter73 guard)."""

from __future__ import annotations

import forward_tester as ftmod


class _FakeEngine:
    def __init__(self, **kw):
        self.n = 0
        self.v2_exit_delay_seconds = 20.0
        self.v2_exit_delay_armed_only = 1.0

    def notify_trade_opened(self, *a, **k):
        return None

    def notify_trade_closed(self, *a, **k):
        return None

    def update(self, time, o, h, l, c, volume, **kw):
        self.n += 1
        if self.n == 2:
            return {"signal": "buy", "regime": "trend"}
        if self.n == 4:
            return {"signal": "exit", "regime": "reversal",
                    "exit_reason": "reversal_exit"}
        return {"signal": "none", "regime": "idle"}


def test_exit_latency_keeps_zero_delay_entries_signal_instant(monkeypatch):
    monkeypatch.setattr(ftmod, "create_engine", lambda *a, **k: _FakeEngine())
    ft = ftmod.ForwardTester(buy_size_sol=0.01, slippage_pct=1.0,
                             priority_fee=0.0, bribe_fee=0.0,
                             starting_balance=1.0, exec_model="instant")
    ft._capture_entry_params = lambda c: {}
    ft._capture_exit_params = lambda c: {}
    # Enabling armed-only exit latency must not defer an entry whose
    # entry_latency_seconds is 0; live acts on the signal-state close.
    ft.enable_exit_latency(20.0, armed_only=True)
    for t, o, h, l, c in ((1, 100, 101, 99, 101),
                          (2, 102, 120, 101, 110)):
        ft.update(time=t, o=o, h=h, l=l, c=c, volume=1.0)
    tr = ft.current_trade
    assert tr is not None
    assert tr.entry_time == 2
    assert tr.entry_price == 110.0 * 1.01  # close ± slippage, not open
