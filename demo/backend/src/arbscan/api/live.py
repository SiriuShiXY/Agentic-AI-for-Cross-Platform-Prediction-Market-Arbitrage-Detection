"""Endpoints over live collection: the watchlist and its review, arbitrage episodes, and the funnel."""

from __future__ import annotations

import csv
import io
import statistics
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from arbscan.agents import candidates
from arbscan.api.deps import Db
from arbscan.api.schemas import (
    CandidateRun,
    CandidatesOut,
    DirectionQuote,
    EpisodeOut,
    FunnelOut,
    FunnelStage,
    MarketDetail,
    OverviewOut,
    PairDetail,
    PairMarket,
    PairOut,
    ReviewRecord,
    ReviewRequest,
    StopReason,
)
from arbscan.contracts import DataOrigin, EvaluationStatus, MarketStatus, ReviewStatus, RunMode, RunStatus, Stage
from arbscan.db.convert import market_contract
from arbscan.db.models import ArbEpisodeRow, CandidatePairRow, EvaluationRow, MarketRow, MatchVerdictRow, ScanRunRow
from arbscan.db.queries import history_counts, rule_version_as_of, verdict_for_rule_versions
from arbscan.review import ReviewError, review_pair, review_status

router = APIRouter()

_REVIEW_ORDER = {ReviewStatus.APPROVED: 0, ReviewStatus.PENDING: 1, ReviewStatus.REJECTED: 2}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------------------------
# Pairs
# --------------------------------------------------------------------------------------------


def _latest_live_run(session: Session) -> ScanRunRow | None:
    return session.scalars(
        select(ScanRunRow)
        .where(ScanRunRow.mode == RunMode.LIVE.value, ScanRunRow.status == RunStatus.COMPLETED.value)
        .order_by(ScanRunRow.as_of.desc())
        .limit(1)
    ).first()


def _pair_market(market: MarketRow) -> PairMarket:
    return PairMarket(
        id=market.id,
        venue=market.venue,
        external_id=market.external_id,
        title=market.title,
        event_title=market.event_title,
        outcome_label=market.outcome_label,
        status=market.status,
        close_at=market.close_at,
        data_origin=market.data_origin,
    )


def _quotes(session: Session, run: ScanRunRow | None) -> dict[UUID, list[DirectionQuote]]:
    """Each pair's two directions as priced in the latest live round."""
    if run is None:
        return {}
    quotes: dict[UUID, list[DirectionQuote]] = {}
    rows = session.scalars(select(EvaluationRow).where(EvaluationRow.run_id == run.id).order_by(EvaluationRow.direction.desc()))
    for row in rows:
        quotes.setdefault(row.pair_id, []).append(
            DirectionQuote(
                evaluation_id=row.id,
                run_id=row.run_id,
                as_of=run.as_of,
                direction=row.direction,
                status=row.status,
                reason_codes=row.reason_codes,
                kalshi_best_ask=row.details["kalshi_leg"].get("best_ask"),
                polymarket_best_ask=row.details["polymarket_leg"].get("best_ask"),
                gross_spread=row.gross_spread,
                position_qty=row.position_qty,
                total_fees=row.total_fees,
                net_profit=row.net_profit,
            )
        )
    return quotes


_HISTORY_HINT = timedelta(days=7)  # the window of the watchlist's "past arbitrages" hint


def _pair_out(
    pair: CandidatePairRow, verdict: MatchVerdictRow | None, quotes: list[DirectionQuote], open_episodes: int, past: tuple[int, int] = (0, 0)
) -> PairOut:
    return PairOut(
        id=pair.id,
        source=pair.source,
        note=pair.note,
        suggestion=pair.suggestion,
        review_status=review_status(verdict),
        reviewed_by=verdict.decided_by if verdict is not None else None,
        reviewed_at=verdict.decided_at if verdict is not None else None,
        review_note=verdict.notes if verdict is not None else None,
        kalshi_market=_pair_market(pair.kalshi_market),
        polymarket_market=_pair_market(pair.polymarket_market),
        quotes=quotes,
        open_episodes=open_episodes,
        history_episodes=past[0],
        history_confirmed=past[1],
        created_at=pair.created_at,
    )


def _open_episode_counts(session: Session) -> dict[UUID, int]:
    return dict(session.execute(select(ArbEpisodeRow.pair_id, func.count()).where(ArbEpisodeRow.ended_at.is_(None)).group_by(ArbEpisodeRow.pair_id)).all())


def _pairs_of_origin(session: Session, origin: DataOrigin) -> list[CandidatePairRow]:
    pairs = session.scalars(select(CandidatePairRow)).all()
    return [pair for pair in pairs if pair.kalshi_market.data_origin == origin.value and pair.polymarket_market.data_origin == origin.value]


@router.get("/api/pairs", response_model=list[PairOut])
def list_pairs(session: Db, origin: DataOrigin = DataOrigin.LIVE) -> list[PairOut]:
    """Candidate pairs with their review state and latest quotes: tracked first, then pending, then rejected."""
    now = _now()
    quotes = _quotes(session, _latest_live_run(session))
    open_counts = _open_episode_counts(session)
    past = history_counts(session, now - _HISTORY_HINT)
    pairs = [
        _pair_out(pair, verdict_for_rule_versions(session, pair, now), quotes.get(pair.id, []), open_counts.get(pair.id, 0), past.get(pair.id, (0, 0)))
        for pair in _pairs_of_origin(session, origin)
    ]
    # Within each review state: pairs with a passing direction first, then by meeting date.
    return sorted(
        pairs,
        key=lambda p: (
            _REVIEW_ORDER[p.review_status],
            not any(quote.status is EvaluationStatus.PASS for quote in p.quotes),
            p.kalshi_market.close_at,
            p.kalshi_market.external_id,
        ),
    )


@router.get("/api/candidates", response_model=CandidatesOut)
def list_candidates(session: Db) -> CandidatesOut:
    """Which pending pairs the Watchlist lists as candidates, and what feeds that list (WATCHLIST_CANDIDATES)."""
    now = _now()
    feed = candidates.feed(session, now)
    pairs = _pairs_of_origin(session, DataOrigin.LIVE)
    pending = [pair for pair in pairs if review_status(verdict_for_rule_versions(session, pair, now)) is ReviewStatus.PENDING]
    shown = [
        pair
        for pair in pending
        if feed.shows(pair.source, pair.kalshi_market.external_id, pair.polymarket_market.external_id, candidates.put_forward_at(pair.source, pair.suggestion, pair.created_at))
    ]
    stored = {(pair.kalshi_market.external_id, pair.polymarket_market.external_id) for pair in pairs}
    listed = {pair.id for pair in shown}
    # A pair of a closed market is not counted: neither the Seeker's run over the open markets nor a later scan round concerns it.
    waiting = [pair for pair in pending if pair.id not in listed and all(market.status == MarketStatus.OPEN.value for market in (pair.kalshi_market, pair.polymarket_market))]
    run = feed.run
    return CandidatesOut(
        mode=feed.mode,
        state=feed.state,
        pair_ids=[pair.id for pair in shown],
        held_back=len(waiting),
        cleared_at=feed.cleared_at,
        run=None
        if run is None
        else CandidateRun(
            id=run.id,
            started_at=run.started_at,
            finished_at=run.finished_at,
            model=run.llm_model,
            contracts=feed.contracts,
            read=feed.read,
            failed=feed.failed,
            problem=feed.problem,
            found=len(feed.same),
            unpaired=len(feed.same - stored),
        ),
    )


def _require_pair(session: Session, pair_id: UUID) -> CandidatePairRow:
    pair = session.get(CandidatePairRow, pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="pair not found")
    return pair


def _market_detail(session: Session, market: MarketRow, as_of: datetime) -> MarketDetail:
    rules = rule_version_as_of(session, market.id, as_of)
    if rules is None:
        raise HTTPException(status_code=500, detail=f"market {market.external_id} has no rule version")
    return MarketDetail(id=market.id, rule_version_id=rules.id, market=market_contract(market, rules))


def _pair_detail(session: Session, pair: CandidatePairRow) -> PairDetail:
    now = _now()
    kalshi = _market_detail(session, pair.kalshi_market, now)
    polymarket = _market_detail(session, pair.polymarket_market, now)
    verdicts = session.scalars(select(MatchVerdictRow).where(MatchVerdictRow.pair_id == pair.id).order_by(MatchVerdictRow.decided_at.desc())).all()
    quotes = _quotes(session, _latest_live_run(session)).get(pair.id, [])
    return PairDetail(
        pair=_pair_out(
            pair,
            verdict_for_rule_versions(session, pair, now),
            quotes,
            _open_episode_counts(session).get(pair.id, 0),
            history_counts(session, now - _HISTORY_HINT).get(pair.id, (0, 0)),
        ),
        kalshi_market=kalshi,
        polymarket_market=polymarket,
        history=[
            ReviewRecord(
                id=verdict.id,
                status=review_status(verdict),
                verdict=verdict.verdict,
                source=verdict.source,
                decided_by=verdict.decided_by,
                decided_at=verdict.decided_at,
                notes=verdict.notes,
                applies_to_current_rules=(
                    verdict.kalshi_rule_version_id == kalshi.rule_version_id and verdict.polymarket_rule_version_id == polymarket.rule_version_id
                ),
            )
            for verdict in verdicts
        ],
    )


@router.get("/api/pairs/{pair_id}", response_model=PairDetail)
def get_pair(pair_id: UUID, session: Db) -> PairDetail:
    return _pair_detail(session, _require_pair(session, pair_id))


@router.post("/api/pairs/{pair_id}/review", response_model=PairDetail)
def post_review(pair_id: UUID, request: ReviewRequest, session: Db) -> PairDetail:
    """Record a person's decision on a pair. The only endpoint that writes."""
    pair = _require_pair(session, pair_id)
    try:
        review_pair(session, pair.id, request.decision, reviewer=request.reviewer, note=request.note)
    except ReviewError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _pair_detail(session, pair)


# --------------------------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------------------------


def _episodes_in_window(session: Session, window_start: datetime) -> list[EpisodeOut]:
    rows = session.scalars(
        select(ArbEpisodeRow)
        .where(ArbEpisodeRow.data_origin == DataOrigin.LIVE.value, or_(ArbEpisodeRow.ended_at.is_(None), ArbEpisodeRow.ended_at >= window_start))
        .order_by(ArbEpisodeRow.started_at.desc())
    ).all()
    evaluation_ids = {row.first_evaluation_id for row in rows} | {row.peak_evaluation_id for row in rows}
    run_of = dict(session.execute(select(EvaluationRow.id, EvaluationRow.run_id).where(EvaluationRow.id.in_(evaluation_ids))).all()) if rows else {}
    return [
        EpisodeOut(
            id=row.id,
            pair_id=row.pair_id,
            pair_note=row.pair.note,
            kalshi_label=row.pair.kalshi_market.outcome_label,
            polymarket_label=row.pair.polymarket_market.outcome_label,
            event_title=row.pair.kalshi_market.event_title,
            direction=row.direction,
            started_at=row.started_at,
            last_seen_at=row.last_seen_at,
            ended_at=row.ended_at,
            end_reason=row.end_reason,
            is_open=row.ended_at is None,
            duration_seconds=int(((row.ended_at or row.last_seen_at) - row.started_at).total_seconds()),
            rounds=row.rounds,
            first_net_profit=row.first_net_profit,
            first_position_qty=row.first_position_qty,
            first_run_id=run_of[row.first_evaluation_id],
            first_evaluation_id=row.first_evaluation_id,
            peak_net_profit=row.peak_net_profit,
            peak_position_qty=row.peak_position_qty,
            peak_at=row.peak_at,
            peak_run_id=run_of[row.peak_evaluation_id],
            peak_evaluation_id=row.peak_evaluation_id,
        )
        for row in rows
    ]


def _overview(session: Session, days: int) -> OverviewOut:
    now = _now()
    window_start = now - timedelta(days=days)
    live = ScanRunRow.mode == RunMode.LIVE.value
    collecting_since, last_scan_at = session.execute(select(func.min(ScanRunRow.as_of), func.max(ScanRunRow.as_of)).where(live)).one()
    rounds, with_errors = session.execute(
        select(func.count(), func.count(ScanRunRow.error)).where(live, ScanRunRow.as_of >= window_start)
    ).one()
    latest = _latest_live_run(session)
    interval = latest.config.get("scan_interval_seconds") if latest is not None else None
    cap = latest.config.get("evaluation", {}).get("target_qty") if latest is not None else None

    statuses = [review_status(verdict_for_rule_versions(session, pair, now)) for pair in _pairs_of_origin(session, DataOrigin.LIVE)]
    episodes = _episodes_in_window(session, window_start)
    durations = [episode.duration_seconds for episode in episodes]
    return OverviewOut(
        days=days,
        window_start=window_start,
        window_end=now,
        collecting_since=collecting_since,
        last_scan_at=last_scan_at,
        scan_interval_seconds=interval,
        position_cap=cap,
        rounds=rounds,
        rounds_with_errors=with_errors,
        pairs_tracked=statuses.count(ReviewStatus.APPROVED),
        pairs_pending=statuses.count(ReviewStatus.PENDING),
        pairs_rejected=statuses.count(ReviewStatus.REJECTED),
        episodes_count=len(episodes),
        episodes_open=sum(episode.is_open for episode in episodes),
        total_duration_seconds=sum(durations),
        median_duration_seconds=int(statistics.median(durations)) if durations else None,
        longest_duration_seconds=max(durations) if durations else None,
        profit_at_detection=sum((episode.first_net_profit for episode in episodes), Decimal(0)),
        profit_at_peak=sum((episode.peak_net_profit for episode in episodes), Decimal(0)),
        episodes=episodes,
    )


@router.get("/api/overview", response_model=OverviewOut)
def overview(session: Db, days: int = Query(default=7, ge=1, le=365)) -> OverviewOut:
    """Arbitrage episodes of the tracked pairs over the last ``days`` days (live data only)."""
    return _overview(session, days)


# --------------------------------------------------------------------------------------------
# Funnel
# --------------------------------------------------------------------------------------------


def stopped_at(status: str, reason_codes: list[str]) -> Stage | None:
    """The gate an evaluation with this outcome failed; None for one that passed them all."""
    if status == EvaluationStatus.PASS.value:
        return None
    if status == EvaluationStatus.NO_POSITIVE_GROSS_SPREAD.value:
        return Stage.GROSS_SPREAD
    if status in (EvaluationStatus.NEEDS_REVIEW.value, EvaluationStatus.NOT_EQUIVALENT.value):
        return Stage.MATCH_VERDICT
    if status == EvaluationStatus.INSUFFICIENT_DATA.value and not any(code.startswith("FEE_SCHEDULE_UNKNOWN") for code in reason_codes):
        return Stage.BOOKS  # a missing, empty or stale book
    return Stage.DEPTH_AND_FEES  # unknown fees, too little depth, or no profit left


def _funnel(session: Session, scope: str, *conditions) -> FunnelOut:
    """Stage survival over the evaluations of the runs matching ``conditions``.

    One grouped query: every evaluation stops at the first gate it fails, so its final status and
    reason say which gate that was, and the gates before it were passed.
    """
    groups = session.execute(
        select(EvaluationRow.status, EvaluationRow.reason_codes, func.count())
        .join(ScanRunRow, ScanRunRow.id == EvaluationRow.run_id)
        .where(*conditions)
        .group_by(EvaluationRow.status, EvaluationRow.reason_codes)
        .order_by(func.count().desc())
    ).all()
    total = sum(count for _, _, count in groups)
    failed = {stage: 0 for stage in Stage}
    for status, codes, count in groups:
        stage = stopped_at(status, codes)
        if stage is not None:
            failed[stage] += count

    stages, reached = [], total
    for stage in Stage:
        stages.append(FunnelStage(stage=stage.value, reached=reached, passed=reached - failed[stage]))
        reached -= failed[stage]
    return FunnelOut(
        scope=scope,
        total=total,
        stages=stages,
        stop_reasons=[StopReason(status=status, reason_codes=codes, count=count) for status, codes, count in groups],
    )


def _window_funnel(session: Session, days: int, origin: DataOrigin) -> FunnelOut:
    window_start = _now() - timedelta(days=days)
    return _funnel(session, f"{origin.value.lower()} runs, last {days} day(s)", ScanRunRow.data_origin == origin.value, ScanRunRow.as_of >= window_start)


@router.get("/api/funnel", response_model=FunnelOut)
def funnel(session: Db, days: int = Query(default=7, ge=1, le=365), origin: DataOrigin = DataOrigin.LIVE) -> FunnelOut:
    return _window_funnel(session, days, origin)


@router.get("/api/runs/{run_id}/funnel", response_model=FunnelOut)
def run_funnel(run_id: UUID, session: Db) -> FunnelOut:
    if session.get(ScanRunRow, run_id) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return _funnel(session, f"run {run_id}", ScanRunRow.id == run_id)


def _csv(filename: str, header: list[str], rows: list[list[object]]) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(content=buffer.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/api/funnel.csv")
def funnel_csv(session: Db, days: int = Query(default=7, ge=1, le=365), origin: DataOrigin = DataOrigin.LIVE) -> Response:
    """The funnel as CSV."""
    result = _window_funnel(session, days, origin)
    rows: list[list[object]] = [["stage", stage.stage, stage.reached, stage.passed] for stage in result.stages]
    rows += [["stop_reason", f"{reason.status.value}: {' + '.join(reason.reason_codes) or '-'}", reason.count, ""] for reason in result.stop_reasons]
    return _csv(f"funnel-{origin.value.lower()}-{days}d.csv", ["kind", "name", "reached_or_count", "passed"], [["total", result.unit, result.total, ""], *rows])


@router.get("/api/episodes.csv")
def episodes_csv(session: Db, days: int = Query(default=7, ge=1, le=365)) -> Response:
    """The window's arbitrage episodes as CSV."""
    episodes = _overview(session, days).episodes
    header = [
        "pair", "kalshi_label", "polymarket_label", "direction", "started_at", "last_seen_at", "ended_at", "end_reason", "open",
        "duration_seconds", "rounds", "net_profit_at_detection", "position_at_detection", "net_profit_at_peak", "position_at_peak", "peak_at",
    ]  # fmt: skip
    rows = [
        [
            e.pair_note, e.kalshi_label, e.polymarket_label, e.direction.value, e.started_at.isoformat(), e.last_seen_at.isoformat(),
            e.ended_at.isoformat() if e.ended_at else "", e.end_reason or "", e.is_open, e.duration_seconds, e.rounds,
            e.first_net_profit, e.first_position_qty, e.peak_net_profit, e.peak_position_qty, e.peak_at.isoformat(),
        ]  # fmt: skip
        for e in episodes
    ]
    return _csv(f"episodes-{days}d.csv", header, rows)
