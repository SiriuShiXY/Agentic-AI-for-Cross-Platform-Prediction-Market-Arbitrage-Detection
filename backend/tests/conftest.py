"""Builders shared by the tests. Everything here is synthetic."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from arbscan.contracts import (
    DataOrigin,
    EvaluationConfig,
    FeeSchedule,
    MatchVerdict,
    OrderBookSnapshot,
    Outcome,
    Venue,
    Verdict,
    VerdictSource,
)

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)


def make_book(
    venue: Venue,
    outcome: Outcome,
    *,
    asks: list[tuple[str, str]],
    bids: list[tuple[str, str]] | None = None,
    min_size: str = "1",
    snapshot_id: UUID | None = None,
) -> OrderBookSnapshot:
    """A snapshot from ``(price, size)`` string pairs."""
    return OrderBookSnapshot(
        snapshot_id=snapshot_id or uuid4(),
        venue=venue,
        market_external_id=f"TEST-{venue}",
        outcome=outcome,
        captured_at=T0,
        bids=[{"price": price, "size": size} for price, size in (bids or [])],
        asks=[{"price": price, "size": size} for price, size in asks],
        tick_size="0.01",
        min_size=min_size,
        quote_currency="USD" if venue is Venue.KALSHI else "USDC",
        data_origin=DataOrigin.SYNTHETIC,
    )


def make_verdict(verdict: Verdict = Verdict.EQUIVALENT) -> MatchVerdict:
    return MatchVerdict(
        kalshi_external_id="TEST-KALSHI",
        polymarket_external_id="TEST-POLYMARKET",
        kalshi_rule_hash="k" * 64,
        polymarket_rule_hash="p" * 64,
        verdict=verdict,
        source=VerdictSource.MANUAL,
        decided_by="test",
        policy_version="test-policy",
        decided_at=T0,
    )


def make_config(*, target_qty: str = "100", fee_rate: str | None = "0.013", venues: tuple[Venue, ...] = (Venue.KALSHI, Venue.POLYMARKET)) -> EvaluationConfig:
    schedules = {}
    if fee_rate is not None:
        schedules = {venue: FeeSchedule(model="PER_CONTRACT", rate=fee_rate, version="test") for venue in venues}
    return EvaluationConfig(target_qty=target_qty, fee_schedules=schedules)


@pytest.fixture
def equivalent() -> MatchVerdict:
    return make_verdict(Verdict.EQUIVALENT)
