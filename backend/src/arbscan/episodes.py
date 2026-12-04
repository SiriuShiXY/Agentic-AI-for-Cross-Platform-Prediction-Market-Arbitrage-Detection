"""Arbitrage episodes: how long an opportunity lived and what it was worth.

An evaluation says whether one direction of one pair passed every gate in one round. An episode
is a run of consecutive passing rounds: it opens at the first pass, lives while the rounds keep
passing, and closes at the first round that finds it gone.

    started_at    as_of of the first passing round
    last_seen_at  as_of of the latest passing round
    ended_at      as_of of the round that found it gone (None while it is still open)

So an opportunity is known to have existed from ``started_at`` to ``last_seen_at`` and to be gone
by ``ended_at``; its true end lies between the two. Durations are therefore only as fine as the
scan interval. When no round ran for longer than ``max_gap`` nothing is known about the time in
between, so the episode is closed at its last sighting with reason ``SCAN_GAP``.

Pure functions, so the worker (one round at a time) and a rebuild from stored evaluations (all
rounds at once) go through the same transition and cannot disagree.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

SCAN_GAP = "SCAN_GAP"


@dataclass(frozen=True)
class Observation:
    """What one round found for one pair direction."""

    at: datetime  # the round's as_of
    evaluation_id: UUID
    status: str
    passed: bool
    net_profit: Decimal | None = None
    position_qty: Decimal | None = None


@dataclass(frozen=True)
class Episode:
    started_at: datetime
    last_seen_at: datetime
    rounds: int
    first_evaluation_id: UUID
    first_net_profit: Decimal
    first_position_qty: Decimal
    peak_evaluation_id: UUID
    peak_net_profit: Decimal
    peak_position_qty: Decimal
    peak_at: datetime
    last_evaluation_id: UUID
    last_net_profit: Decimal
    ended_at: datetime | None = None
    end_reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.ended_at is None

    @property
    def duration(self) -> timedelta:
        """From the first passing round to the round that found it gone (or the last sighting)."""
        return (self.ended_at or self.last_seen_at) - self.started_at


def _open(observation: Observation) -> Episode:
    if observation.net_profit is None or observation.position_qty is None:
        raise ValueError("a passing evaluation always has a net profit and a position")
    return Episode(
        started_at=observation.at,
        last_seen_at=observation.at,
        rounds=1,
        first_evaluation_id=observation.evaluation_id,
        first_net_profit=observation.net_profit,
        first_position_qty=observation.position_qty,
        peak_evaluation_id=observation.evaluation_id,
        peak_net_profit=observation.net_profit,
        peak_position_qty=observation.position_qty,
        peak_at=observation.at,
        last_evaluation_id=observation.evaluation_id,
        last_net_profit=observation.net_profit,
    )


def advance(current: Episode | None, observation: Observation, *, max_gap: timedelta) -> tuple[Episode | None, Episode | None]:
    """Apply one round to the open episode of a pair direction.

    Returns ``(closed, current)``: the episode this round closed, if any, and the episode that is
    open after it, if any. Both can be set at once - a scan gap closes the old episode and the
    passing round right after it opens a new one.
    """
    closed: Episode | None = None
    if current is not None and observation.at - current.last_seen_at > max_gap:
        closed = replace(current, ended_at=current.last_seen_at, end_reason=SCAN_GAP)
        current = None

    if not observation.passed:
        if current is not None:
            closed = replace(current, ended_at=observation.at, end_reason=observation.status)
        return closed, None

    if current is None:
        return closed, _open(observation)

    if observation.net_profit is None or observation.position_qty is None:
        raise ValueError("a passing evaluation always has a net profit and a position")
    current = replace(
        current,
        last_seen_at=observation.at,
        rounds=current.rounds + 1,
        last_evaluation_id=observation.evaluation_id,
        last_net_profit=observation.net_profit,
    )
    if observation.net_profit > current.peak_net_profit:
        current = replace(
            current,
            peak_evaluation_id=observation.evaluation_id,
            peak_net_profit=observation.net_profit,
            peak_position_qty=observation.position_qty,
            peak_at=observation.at,
        )
    return closed, current


def fold(observations: Iterable[Observation], *, max_gap: timedelta) -> list[Episode]:
    """Every episode in a pair direction's history, oldest first. The last one may still be open."""
    episodes: list[Episode] = []
    current: Episode | None = None
    for observation in sorted(observations, key=lambda o: o.at):
        closed, current = advance(current, observation, max_gap=max_gap)
        if closed is not None:
            episodes.append(closed)
    if current is not None:
        episodes.append(current)
    return episodes
