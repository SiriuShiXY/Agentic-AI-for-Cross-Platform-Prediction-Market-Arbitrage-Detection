"""One evaluation round: stored snapshots -> deterministic pricing -> stored evaluations.

Everything an evaluation depends on is read back from the database - the round's snapshots, the
rule versions in force at the run's ``as_of``, the verdict on record for exactly those versions,
and the config saved with the run. Evaluating the same run again therefore writes the same rows
again: evaluation ids are derived from (run, pair, direction, method) and the write is an upsert
on that key, so a retry can never produce duplicates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arbscan import ids
from arbscan.contracts import EvaluationConfig, EvaluationResult, Outcome, RunStatus, Venue
from arbscan.db.convert import book_contract, verdict_contract
from arbscan.db.models import BookSnapshotRow, CandidatePairRow, EvaluationRow, MatchVerdictRow, ScanRunRow
from arbscan.db.queries import verdict_for_rule_versions
from arbscan.pricing import PRICING_VERSION, evaluate_pair

_KEY = ("run_id", "pair_id", "direction", "method")


@dataclass
class RunReport:
    run_id: UUID
    mode: str
    data_origin: str
    pairs: int = 0
    results: list[EvaluationResult] = field(default_factory=list)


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


def evaluate_run(session: Session, run: ScanRunRow) -> RunReport:
    config = EvaluationConfig.model_validate(run.config["evaluation"])
    report = RunReport(run_id=run.id, mode=run.mode, data_origin=run.data_origin)

    run.status = RunStatus.RUNNING.value
    run.started_at = datetime.now(timezone.utc)
    session.flush()

    # The round's books: the latest snapshot of each market outcome captured in this run.
    snapshots = session.scalars(
        select(BookSnapshotRow).where(BookSnapshotRow.run_id == run.id).order_by(BookSnapshotRow.captured_at, BookSnapshotRow.id)
    ).all()
    latest = {(snapshot.market_id, snapshot.outcome): snapshot for snapshot in snapshots}
    market_ids = {snapshot.market_id for snapshot in snapshots}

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
                snapshot = latest.get((market_id, outcome.value))
                if snapshot is not None:
                    books[(venue, outcome)] = book_contract(snapshot)

        for result in evaluate_pair(books=books, verdict=verdict, config=config):
            _upsert(session, run, pair, result, verdict_row)
            report.results.append(result)
        report.pairs += 1

    run.config = {**run.config, "pricing_version": PRICING_VERSION}
    run.status = RunStatus.COMPLETED.value
    run.finished_at = datetime.now(timezone.utc)
    session.flush()
    return report


def _upsert(session: Session, run: ScanRunRow, pair: CandidatePairRow, result: EvaluationResult, verdict_row: MatchVerdictRow | None) -> None:
    values = dict(
        id=ids.evaluation_id(run.id, pair.id, result.direction.value, result.method),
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
        details=result.details.model_dump(mode="json"),
    )
    statement = insert(EvaluationRow).values(**values)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=list(_KEY),
            set_={name: statement.excluded[name] for name in values if name != "id" and name not in _KEY},
        )
    )
