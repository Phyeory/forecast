"""AutoFeed tape-probe rotation and cache tests (2026-12-06)."""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import autofeed
import market_quality
from autofeed import AutoFeed, AutofeedConfig, Candidate
from market_quality import QualityVerdict


def _feed(**over) -> AutoFeed:
    cfg = AutofeedConfig()
    cfg.organic_screen_enabled = False
    cfg.tape_quality_enabled = True
    cfg.tape_quality_max_probes_per_tick = 2
    cfg.tape_quality_retry_seconds = 90.0
    cfg.tape_quality_pass_cache_seconds = 300.0
    cfg.cooldown_after_feed_minutes = 0.0
    cfg.dedupe_recent_hours = 0.0
    for k, v in over.items():
        setattr(cfg, k, v)
    feed = AutoFeed(cfg)

    async def identity(cands):
        return cands

    feed._filter_tradable_pools = identity
    return feed


def _cand(mint: str, volume: float) -> Candidate:
    return Candidate(mint=mint, symbol=mint, volume=volume,
                     open_timestamp=1.0)


def _run(mp, feed: AutoFeed, probes: list[str], replies: dict[str, QualityVerdict],
         fed: list[str], forward_ok: bool = True):
    async def fake_probe(mint):
        probes.append(mint)
        return replies.get(mint, QualityVerdict(mint=mint, verdict="pass"))

    async def fake_forward(cand):
        fed.append(cand.mint)
        return forward_ok

    mp.setattr(market_quality, "probe_market_quality", fake_probe)
    feed._forward_fn = fake_forward
    return asyncio.run(feed._process_rows([]))


def test_unavailable_probe_moves_behind_the_ready_queue(monkeypatch):
    """A flaky top candidate must not consume both probe slots every tick."""
    feed = _feed()
    a, b, c = _cand("A" * 32, 300.0), _cand("B" * 32, 200.0), _cand("C" * 32, 100.0)
    feed._pending_screen = {x.mint: x for x in (a, b, c)}
    probes: list[str] = []
    fed: list[str] = []
    replies = {a.mint: QualityVerdict(mint=a.mint, verdict="unavailable",
                                      reasons=["probe_unavailable"])}

    with monkeypatch.context() as mp:
        mp.setattr(autofeed.feed_store, "record_event", lambda *a, **k: None)
        _run(mp, feed, probes, replies, fed)
        _run(mp, feed, probes, replies, fed)

    assert fed == [b.mint, c.mint]
    assert probes == [a.mint, b.mint, c.mint]


def test_passed_probe_is_cached_until_the_candidate_leaves_the_queue(monkeypatch):
    """A passed candidate blocked by backpressure must not be re-probed."""
    feed = _feed()
    a = _cand("A" * 32, 100.0)
    feed._pending_screen = {a.mint: a}
    probes: list[str] = []
    fed: list[str] = []

    with monkeypatch.context() as mp:
        mp.setattr(autofeed.feed_store, "record_event", lambda *a, **k: None)
        _run(mp, feed, probes, {}, fed, forward_ok=False)
        _run(mp, feed, probes, {}, fed, forward_ok=False)

    assert probes == [a.mint]
    assert fed == [a.mint, a.mint]
    assert feed._tape_ok_until[a.mint] > 0
