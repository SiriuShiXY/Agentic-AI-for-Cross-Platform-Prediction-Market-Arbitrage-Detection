"""One evaluation round: stored snapshots -> deterministic pricing -> stored evaluations.

Everything an evaluation depends on is read back from the database - the snapshots the run saw,
the rule versions in force at the run's ``as_of``, the verdict on record for exactly those
versions, each market's fee schedule and the config saved with the run. Evaluating the same run
again therefore writes the same rows again: evaluation ids are derived from (run, pair,
direction, method) and the write is an upsert on that key, so a retry can never produce
duplicates. Live rounds and replays of frozen samples go through this same function.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arbscan import ids
from arbscan.contracts import DataOrigin, EvaluationConfig, EvaluationResult, EvaluationStatus, FeeSchedule, Outcome, RunStatus, Venue
from arbscan.db.convert import book_contract, verdict_contract
from arbscan.db.models import (
    ArbEpisodeRow,
    CandidatePairRow,
    EvaluationRow,
    MarketRow,
    MatchVerdictRow,
    RunSnapshotRow,
    ScanRunRow,
)
from arbscan.db.queries import verdict_for_rule_versions
from arbscan.episodes import Episode, Observation, advance, fold
from arbscan.pricing import PRICING_VERSION, evaluate_pair

_KEY = ("run_id", "pair_id", "direction", "method")
DEFAULT_EPISODE_GAP = timedelta(minutes=5)


@dataclass
class RunReport:
    run_id: UUID
    mode: str
    data_origin: str
    pairs: int = 0
    results: list[EvaluationResult] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(result.status is EvaluationStatus.PASS for result in self.results)


def evaluate_runs(session: Session, run_id: UUID | None = None) -> list[RunReport]:
    """Evaluate one run by id, or every PENDING run when no id is given."""
    if run_id is not None:
        run = session.get(ScanRunRow, run_id)
        if run is None:
            raise LookupError(f"no scan run {run_id}")
        runs = [run]
    else:
        runs = list(
            session.scalars(
                select(ScanRunRow).where(ScanRunRow.status == RunStatus.PENDING.value).order_by(ScanRunRow.as_of, ScanRunRow.id)
            )
        )
    return [evaluate_run(session, run) for run in runs]


def _fee_schedule(market: MarketRow) -> FeeSchedule | None:
    return FeeSchedule.model_validate(market.fee_schedule) if market.fee_schedule is not None else None


def evaluate_run(session: Session, run: ScanRunRow) -> RunReport:
    config = EvaluationConfig.model_validate(run.config["evaluation"])
    report = RunReport(run_id=run.id, mode=run.mode, data_origin=run.data_origin)

    run.status = RunStatus.RUNNING.value
    run.started_at = run.started_at or datetime.now(timezone.utc)
    session.flush()

    # The run's input list: the snapshot of each market outcome it read, and when it read it.
    seen = session.scalars(select(RunSnapshotRow).where(RunSnapshotRow.run_id == run.id).order_by(RunSnapshotRow.observed_at)).all()
    latest = {(link.snapshot.market_id, link.snapshot.outcome): link for link in seen}
    market_ids = {link.snapshot.market_id for link in seen}

    # A pair is evaluated when either side has a book this round; a side without one is recorded
    # as insufficient data instead of being dropped silently.
    pairs = session.scalars(
        select(CandidatePairRow)
        .where(or_(CandidatePairRow.kalshi_market_id.in_(market_ids), CandidatePairRow.polymarket_market_id.in_(market_ids)))
        .order_by(CandidatePairRow.id)
    ).all()

    for pair in pairs:
        verdict_row = verdict_for_rule_versions(session, pair, run.as_of)
        verdict = verdict_contract(verdict_row) if verdict_row is not None else None
        books = {}
        for venue, market_id in ((Venue.KALSHI, pair.kalshi_market_id), (Venue.POLYMARKET, pair.polymarket_market_id)):
            for outcome in Outcome:
                link = latest.get((market_id, outcome.value))
                if link is not None:
                    books[(venue, outcome)] = book_contract(link.snapshot, observed_at=link.observed_at)

        # Fees named in the run's config win; otherwise each market's own schedule applies.
        market_fees = {Venue.KALSHI: _fee_schedule(pair.kalshi_market), Venue.POLYMARKET: _fee_schedule(pair.polymarket_market)}
        fees = {venue: config.fee_schedules.get(venue) or schedule for venue, schedule in market_fees.items()}
        pair_config = config.model_copy(update={"fee_schedules": {venue: schedule for venue, schedule in fees.items() if schedule is not None}})

        for result in evaluate_pair(books=books, verdict=verdict, config=pair_config, as_of=run.as_of):
            evaluation_id = _upsert(session, run, pair, result, verdict_row)
            if run.data_origin == DataOrigin.LIVE.value:
                _track_episode(session, run, pair, result, evaluation_id)
            report.results.append(result)
        report.pairs += 1

    run.config = {**run.config, "pricing_version": PRICING_VERSION}
    run.status = RunStatus.COMPLETED.value
    run.finished_at = datetime.now(timezone.utc)
    session.flush()
    return report


def _upsert(session: Session, run: ScanRunRow, pair: CandidatePairRow, result: EvaluationResult, verdict_row: MatchVerdictRow | None) -> UUID:
    evaluation_id = ids.evaluation_id(run.id, pair.id, result.direction.value, result.method)
    values = dict(
        id=evaluation_id,
        run_id=run.id,
        pair_id=pair.id,
        direction=result.direction.value,
        method=result.method,
        status=result.status.value,
        reason_codes=[code.value for code in result.reason_codes],
        # Only an evaluation that actually read the verdict points at it.
        verdict_id=verdict_row.id if verdict_row is not None and result.verdict_consulted else None,
        kalshi_book_snapshot_id=result.kalshi_book_snapshot_id,
        polymarket_book_snapshot_id=result.polymarket_book_snapshot_id,
        gross_spread=result.gross_spread,
        target_qty=result.target_qty,
        position_qty=result.position_qty,
        kalshi_cost=result.kalshi_cost,
        polymarket_cost=result.polymarket_cost,
        kalshi_fee=result.kalshi_fee,
        polymarket_fee=result.polymarket_fee,
        total_fees=result.total_fees,
        net_profit=result.net_profit,
        details=result.details.model_dump(mode="json", exclude_none=True),  # most rounds stop early: do not store the blanks
    )
    statement = insert(EvaluationRow).values(**values)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=list(_KEY),
            set_={name: statement.excluded[name] for name in values if name != "id" and name not in _KEY},
        )
    )
    return evaluation_id


# --------------------------------------------------------------------------------------------
# Episodes
# --------------------------------------------------------------------------------------------


def _episode_gap(run: ScanRunRow) -> timedelta:
    """Longer than this without a round and nothing is known about the time in between."""
    interval = run.config.get("scan_interval_seconds")
    return timedelta(seconds=3 * int(interval)) if interval else DEFAULT_EPISODE_GAP


def _observation(at: datetime, evaluation_id: UUID, status: str, net_profit, position_qty) -> Observation:
    return Observation(
        at=at,
        evaluation_id=evaluation_id,
        status=status,
        passed=status == EvaluationStatus.PASS.value,
        net_profit=net_profit,
        position_qty=position_qty,
    )


def _episode(row: ArbEpisodeRow) -> Episode:
    return Episode(
        started_at=row.started_at,
        last_seen_at=row.last_seen_at,
        rounds=row.rounds,
        first_evaluation_id=row.first_evaluation_id,
        first_net_profit=row.first_net_profit,
        first_position_qty=row.first_position_qty,
        peak_evaluation_id=row.peak_evaluation_id,
        peak_net_profit=row.peak_net_profit,
        peak_position_qty=row.peak_position_qty,
        peak_at=row.peak_at,
        last_evaluation_id=row.last_evaluation_id,
        last_net_profit=row.last_net_profit,
        ended_at=row.ended_at,
        end_reason=row.end_reason,
    )


def _apply(row: ArbEpisodeRow, episode: Episode) -> None:
    row.started_at = episode.started_at
    row.last_seen_at = episode.last_seen_at
    row.rounds = episode.rounds
    row.first_evaluation_id = episode.first_evaluation_id
    row.first_net_profit = episode.first_net_profit
    row.first_position_qty = episode.first_position_qty
    row.peak_evaluation_id = episode.peak_evaluation_id
    row.peak_net_profit = episode.peak_net_profit
    row.peak_position_qty = episode.peak_position_qty
    row.peak_at = episode.peak_at
    row.last_evaluation_id = episode.last_evaluation_id
    row.last_net_profit = episode.last_net_profit
    row.ended_at = episode.ended_at
    row.end_reason = episode.end_reason


def _track_episode(session: Session, run: ScanRunRow, pair: CandidatePairRow, result: EvaluationResult, evaluation_id: UUID) -> None:
    """Carry this round's result into the pair direction's open episode."""
    latest = session.scalars(
        select(ArbEpisodeRow)
        .where(ArbEpisodeRow.pair_id == pair.id, ArbEpisodeRow.direction == result.direction.value, ArbEpisodeRow.method == result.method)
        .order_by(ArbEpisodeRow.started_at.desc())
        .limit(1)
    ).first()
    # Episodes only move forward. A round at or before the last one folded in is a re-evaluation;
    # counting it again would distort the history (rebuild_episodes recomputes it from scratch).
    if latest is not None and run.as_of <= (latest.ended_at or latest.last_seen_at):
        return
    open_row = latest if latest is not None and latest.ended_at is None else None

    observation = _observation(run.as_of, evaluation_id, result.status.value, result.net_profit, result.position_qty)
    closed, current = advance(_episode(open_row) if open_row is not None else None, observation, max_gap=_episode_gap(run))

    if closed is not None and open_row is not None:
        _apply(open_row, closed)
        session.flush()  # release the "one open episode" slot before a new one is inserted
        open_row = None
    if current is not None:
        if open_row is None:
            open_row = ArbEpisodeRow(id=uuid4(), pair_id=pair.id, direction=result.direction.value, method=result.method, data_origin=run.data_origin)
            _apply(open_row, current)
            session.add(open_row)
        else:
            _apply(open_row, current)
        session.flush()


def rebuild_episodes(session: Session, *, max_gap: timedelta | None = None) -> int:
    """Recompute every live episode from the stored evaluations. Returns how many there are."""
    session.execute(delete(ArbEpisodeRow).where(ArbEpisodeRow.data_origin == DataOrigin.LIVE.value))
    rows = session.execute(
        select(
            EvaluationRow.pair_id,
            EvaluationRow.direction,
            EvaluationRow.method,
            EvaluationRow.id,
            EvaluationRow.status,
            EvaluationRow.net_profit,
            EvaluationRow.position_qty,
            ScanRunRow.as_of,
            ScanRunRow.config,
        )
        .join(ScanRunRow, ScanRunRow.id == EvaluationRow.run_id)
        .where(ScanRunRow.data_origin == DataOrigin.LIVE.value, ScanRunRow.status == RunStatus.COMPLETED.value)
        .order_by(ScanRunRow.as_of)
    ).all()

    histories: dict[tuple[UUID, str, str], list[Observation]] = {}
    gap = max_gap
    for pair_id, direction, method, evaluation_id, status, net_profit, position_qty, as_of, config in rows:
        if gap is None:
            interval = (config or {}).get("scan_interval_seconds")
            gap = timedelta(seconds=3 * int(interval)) if interval else DEFAULT_EPISODE_GAP
        histories.setdefault((pair_id, direction, method), []).append(_observation(as_of, evaluation_id, status, net_profit, position_qty))

    total = 0
    for (pair_id, direction, method), observations in histories.items():
        for episode in fold(observations, max_gap=gap or DEFAULT_EPISODE_GAP):
            row = ArbEpisodeRow(id=uuid4(), pair_id=pair_id, direction=direction, method=method, data_origin=DataOrigin.LIVE.value)
            _apply(row, episode)
            session.add(row)
            total += 1
    session.flush()
    return total
