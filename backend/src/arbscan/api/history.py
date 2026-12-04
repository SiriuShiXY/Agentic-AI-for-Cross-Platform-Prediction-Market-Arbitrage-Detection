"""Endpoints over the past arbitrages (``arbscan.history``, filled by ``arbscan.backfill``).

These are not results of the scanner. Kalshi's leg is its real best quote; Polymarket's is its real
quote where the order-book archive covers the interval and its midpoint plus a measured half
spread elsewhere; Kalshi's size is assumed. They are served apart from the live episodes and
never mixed into their totals.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from arbscan import history
from arbscan.archive import CREDIT
from arbscan.api.deps import Db
from arbscan.api.live import _csv, _pairs_of_origin
from arbscan.api.schemas import (
    HistoryCalibration,
    HistoryCoverageOut,
    HistoryEpisodeOut,
    HistoryOut,
    HistoryPairSummary,
    HistorySeriesPoint,
    HistoryTotals,
    PairHistoryOut,
)
from arbscan.backfill import estimator_for, stored_points
from arbscan.contracts import DataOrigin, ReviewStatus
from arbscan.db.models import CandidatePairRow, HistoryCoverageRow, HistoryEpisodeRow
from arbscan.db.queries import verdict_for_rule_versions
from arbscan.review import review_status

router = APIRouter()

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _episode_out(row: HistoryEpisodeRow, pair: CandidatePairRow, status: ReviewStatus) -> HistoryEpisodeOut:
    return HistoryEpisodeOut(
        id=row.id,
        pair_id=row.pair_id,
        pair_note=pair.note,
        kalshi_label=pair.kalshi_market.outcome_label,
        polymarket_label=pair.polymarket_market.outcome_label,
        event_title=pair.kalshi_market.event_title,
        review_status=status,
        direction=row.direction,
        started_at=row.started_at,
        seen_until=row.seen_until,
        ended_at=row.ended_at,
        end_reason=row.end_reason,
        is_open=row.ended_at is None,
        duration_seconds=int(((row.ended_at or row.seen_until) - row.started_at).total_seconds()),
        intervals=row.intervals,
        resolution_seconds=row.resolution_seconds,
        notional_qty=row.notional_qty,
        first_net_profit=row.first_net_profit,
        peak_net_profit=row.peak_net_profit,
        peak_at=row.peak_at,
        peak_kalshi_ask=row.peak_kalshi_ask,
        peak_polymarket_ask=row.peak_polymarket_ask,
        peak_qty=row.peak_qty,
        quotes=history.REAL if row.real_intervals == row.intervals else (history.MIXED if row.real_intervals else history.ESTIMATED),
        real_intervals=row.real_intervals,
        confirmed=row.fill_intervals > 0,
        fill_intervals=row.fill_intervals,
        fill_size=row.fill_size,
    )


def _totals(episodes: list[HistoryEpisodeOut]) -> HistoryTotals:
    durations = [episode.duration_seconds for episode in episodes]
    return HistoryTotals(
        count=len(episodes),
        open=sum(episode.is_open for episode in episodes),
        total_duration_seconds=sum(durations),
        median_duration_seconds=int(statistics.median(durations)) if durations else None,
        longest_duration_seconds=max(durations) if durations else None,
        profit_at_first=sum((episode.first_net_profit for episode in episodes), Decimal(0)),
        profit_at_peak=sum((episode.peak_net_profit for episode in episodes), Decimal(0)),
        best_peak=max((episode.peak_net_profit for episode in episodes), default=None),
    )


def _coverage_out(row: HistoryCoverageRow) -> HistoryCoverageOut:
    return HistoryCoverageOut(
        covered_from=row.covered_from,
        covered_to=row.covered_to,
        fine_from=row.fine_from,
        points=row.points,
        real_points=row.real_points,
        real_from=row.real_from,
        real_to=row.real_to,
        fill_intervals=row.fill_intervals,
        notional_qty=row.notional_qty,
        spread_fallback=row.spread_fallback,
        spread_basis=row.spread_basis,
        version=row.version,
        computed_at=row.computed_at,
        error=row.error,
    )


def _episodes_in_window(session: Session, window_start: datetime, pairs: dict[UUID, tuple[CandidatePairRow, ReviewStatus]]) -> list[HistoryEpisodeOut]:
    """Episodes that were still there at some point in the window, newest first, without those of rejected pairs."""
    rows = session.scalars(select(HistoryEpisodeRow).where(HistoryEpisodeRow.seen_until >= window_start).order_by(HistoryEpisodeRow.started_at.desc()))
    return [_episode_out(row, *pairs[row.pair_id]) for row in rows if row.pair_id in pairs]


_COUNTS = (
    "kalshi_compared",
    "kalshi_same",
    "kalshi_estimate_higher",
    "polymarket_compared",
    "polymarket_real_compared",
    "polymarket_real_same",
    "polymarket_real_higher",
    "polymarket_real_lower",
    "polymarket_real_within_half_cent",
    "polymarket_same",
    "polymarket_within_half_cent",
    "polymarket_estimate_higher",
    "polymarket_estimate_lower",
    "spread_compared",
    "spread_same_sign",
)


def _calibration(rows: list[HistoryCoverageRow]) -> HistoryCalibration | None:
    """The stored comparison with the scanner's own order books, added up over ``rows``."""
    stored = [row.calibration for row in rows if row.calibration]
    if not stored:
        return None
    totals = {name: sum(int(entry.get(name, 0)) for entry in stored) for name in _COUNTS}
    difference = sum((Decimal(entry["polymarket_difference_sum"]) for entry in stored), Decimal(0))
    return HistoryCalibration(
        since=min(entry["since"] for entry in stored),
        polymarket_mean_difference=(difference / totals["polymarket_compared"]).quantize(Decimal("0.00001")) if totals["polymarket_compared"] else None,
        **totals,
    )


def _history(session: Session, days: int, limit: int | None) -> HistoryOut:
    now = _now()
    window_start = now - timedelta(days=days)
    pairs = {
        pair.id: (pair, review_status(verdict_for_rule_versions(session, pair, now)))
        for pair in _pairs_of_origin(session, DataOrigin.LIVE)
    }
    pairs = {pair_id: entry for pair_id, entry in pairs.items() if entry[1] is not ReviewStatus.REJECTED}
    coverage = {row.pair_id: row for row in session.scalars(select(HistoryCoverageRow)) if row.pair_id in pairs}
    episodes = _episodes_in_window(session, window_start, pairs)
    confirmed = [episode for episode in episodes if episode.confirmed]
    real = [episode for episode in episodes if episode.quotes == history.REAL]

    summaries = []
    for pair_id, (pair, status) in pairs.items():
        own = [episode for episode in episodes if episode.pair_id == pair_id]
        row = coverage.get(pair_id)
        summaries.append(
            HistoryPairSummary(
                pair_id=pair_id,
                pair_note=pair.note,
                event_title=pair.kalshi_market.event_title,
                kalshi_label=pair.kalshi_market.outcome_label,
                polymarket_label=pair.polymarket_market.outcome_label,
                close_at=pair.kalshi_market.close_at,
                review_status=status,
                all=_totals(own),
                real=_totals([episode for episode in own if episode.quotes == history.REAL]),
                confirmed=_totals([episode for episode in own if episode.confirmed]),
                covered_from=row.covered_from if row else None,
                covered_to=row.covered_to if row else None,
                error=row.error if row else None,
            )
        )
    # Pairs with the most to show first: by time on real quotes, then by any time, then by meeting date.
    summaries.sort(key=lambda s: (-s.real.total_duration_seconds, -s.all.total_duration_seconds, s.close_at, s.kalshi_label or ""))

    covered = [row for row in coverage.values() if row.covered_from is not None]
    ranked = sorted(episodes, key=lambda episode: (episode.peak_net_profit, episode.started_at), reverse=True)
    return HistoryOut(
        days=days,
        window_start=window_start,
        window_end=now,
        notional_qty=next((row.notional_qty for row in coverage.values()), None),
        pairs_covered=len(covered),
        pairs_with_errors=sum(1 for row in coverage.values() if row.error),
        covered_from=min((row.covered_from for row in covered), default=None),
        covered_to=max((row.covered_to for row in covered if row.covered_to is not None), default=None),
        fine_from=min((row.fine_from for row in covered if row.fine_from is not None), default=None),
        real_from=min((row.real_from for row in covered if row.real_from is not None), default=None),
        real_to=max((row.real_to for row in covered if row.real_to is not None), default=None),
        points=sum(row.points for row in covered),
        real_points=sum(row.real_points for row in covered),
        archive_credit=CREDIT,
        computed_at=max((row.computed_at for row in coverage.values()), default=None),
        all=_totals(episodes),
        real=_totals(real),
        confirmed=_totals(confirmed),
        on_tracked_pairs=sum(1 for episode in episodes if episode.review_status is ReviewStatus.APPROVED),
        calibration=_calibration(list(coverage.values())),
        pairs=summaries,
        episodes=ranked if limit is None else ranked[:limit],
    )


@router.get("/api/history", response_model=HistoryOut)
def get_history(session: Db, days: int = Query(default=7, ge=1, le=365), limit: int = Query(default=25, ge=0, le=5000)) -> HistoryOut:
    """Estimated arbitrages of the last ``days`` days, from the venues' price history. ``episodes`` holds the ``limit`` largest."""
    return _history(session, days, limit)


@router.get("/api/history.csv")
def history_csv(session: Db, days: int = Query(default=7, ge=1, le=365)) -> Response:
    """Every estimated arbitrage of the window as CSV, of every pair; the pair page links to it."""
    episodes = sorted(_history(session, days, None).episodes, key=lambda episode: episode.started_at, reverse=True)
    header = [
        "pair", "kalshi_label", "polymarket_label", "review_status", "direction", "started_at", "seen_until", "ended_at", "end_reason", "open",
        "duration_seconds", "intervals", "resolution_seconds", "notional_qty", "net_profit_at_first", "net_profit_at_peak", "contracts_at_peak", "peak_at",
        "kalshi_ask_at_peak", "polymarket_ask_at_peak", "polymarket_quotes", "intervals_on_real_quotes", "fill_at_arbitrage_price",
        "intervals_with_arbitrage_priced_fill", "shares_in_those_fills",
    ]  # fmt: skip
    rows = [
        [
            e.pair_note, e.kalshi_label, e.polymarket_label, e.review_status.value, e.direction.value, e.started_at.isoformat(), e.seen_until.isoformat(),
            e.ended_at.isoformat() if e.ended_at else "", e.end_reason or "", e.is_open, e.duration_seconds, e.intervals, e.resolution_seconds,
            e.notional_qty, e.first_net_profit, e.peak_net_profit, e.peak_qty, e.peak_at.isoformat(), e.peak_kalshi_ask, e.peak_polymarket_ask,
            e.quotes, e.real_intervals, e.confirmed, e.fill_intervals, e.fill_size,
        ]  # fmt: skip
        for e in episodes
    ]
    return _csv(f"history-{days}d.csv", header, rows)


@router.get("/api/pairs/{pair_id}/history", response_model=PairHistoryOut)
def pair_history(pair_id: UUID, session: Db, days: int = Query(default=7, ge=1, le=365), bins: int = Query(default=240, ge=10, le=1000)) -> PairHistoryOut:
    """One pair's past: the estimated net profit of both directions over time, and its estimated arbitrages."""
    pair = session.get(CandidatePairRow, pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="pair not found")
    now = _now()
    window_start = now - timedelta(days=days)
    coverage = session.get(HistoryCoverageRow, pair_id)
    status = review_status(verdict_for_rule_versions(session, pair, now))
    episodes = [
        _episode_out(row, pair, status)
        for row in session.scalars(
            select(HistoryEpisodeRow)
            .where(HistoryEpisodeRow.pair_id == pair_id, HistoryEpisodeRow.seen_until >= window_start)
            .order_by(HistoryEpisodeRow.started_at.desc())
        )
    ]

    series: list[HistorySeriesPoint] = []
    points = stored_points(session, pair_id, since=window_start) if coverage is not None else []
    half_spreads = sorted({point.polymarket_half_spread for point in points if not point.real and point.polymarket_half_spread is not None})
    if points and coverage is not None:
        try:
            estimator = estimator_for(pair, coverage.notional_qty)
        except ValueError:
            estimator = None  # a fee schedule is unknown: nothing can be priced
        if estimator is not None:
            series = [
                HistorySeriesPoint(at=slot.at, seconds=slot.seconds, net_yes_no=slot.net_profit[history.A], net_no_yes=slot.net_profit[history.B])
                for slot in history.series(points, estimator, start=window_start, end=now, bins=bins)
            ]
    return PairHistoryOut(
        pair_id=pair_id,
        days=days,
        window_start=window_start,
        window_end=now,
        coverage=_coverage_out(coverage) if coverage is not None else None,
        calibration=_calibration([coverage]) if coverage is not None else None,
        half_spread_min=half_spreads[0] if half_spreads else None,
        half_spread_max=half_spreads[-1] if half_spreads else None,
        intervals=len(points),
        intervals_real=sum(1 for point in points if point.real),
        intervals_with_fills=sum(1 for point in points if point.fills is not None),
        archive_credit=CREDIT,
        all=_totals(episodes),
        real=_totals([episode for episode in episodes if episode.quotes == history.REAL]),
        confirmed=_totals([episode for episode in episodes if episode.confirmed]),
        series=series,
        episodes=episodes,
    )

