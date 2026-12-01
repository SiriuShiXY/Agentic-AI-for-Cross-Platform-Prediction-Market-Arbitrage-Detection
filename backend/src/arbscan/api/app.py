"""Read-only API. Every endpoint returns what is stored; nothing is computed or fetched here.

    GET /api/runs                                         scan runs, newest first
    GET /api/runs/{run_id}/evaluations                    Scanner rows of one run
    GET /api/runs/{run_id}/evaluations/{evaluation_id}    Pair Detail
    GET /healthz                                          liveness, including the database
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, selectinload

from arbscan import __version__
from arbscan.api.schemas import (
    BookBrief,
    EvaluationDetail,
    EvaluationSummary,
    MarketBrief,
    MarketDetail,
    RunOut,
    StoredEvaluation,
    VerdictBrief,
    VerdictDetail,
)
from arbscan.db.convert import book_contract, evaluation_contract, market_contract, verdict_contract
from arbscan.db.models import BookSnapshotRow, CandidatePairRow, EvaluationRow, MarketRow, ScanRunRow
from arbscan.db.queries import rule_version_as_of
from arbscan.db.session import session_scope

app = FastAPI(
    title="arb-scanner API",
    version=__version__,
    description="Read-only access to stored Kalshi x Polymarket scan runs and evaluations.",
)


def get_session() -> Iterator[Session]:
    with session_scope() as session:
        yield session


Db = Annotated[Session, Depends(get_session)]


@app.get("/healthz")
def healthz(session: Db) -> dict[str, str]:
    session.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/api/runs", response_model=list[RunOut])
def list_runs(session: Db) -> list[RunOut]:
    counts = dict(session.execute(select(EvaluationRow.run_id, func.count()).group_by(EvaluationRow.run_id)).all())
    runs = session.scalars(select(ScanRunRow).order_by(ScanRunRow.as_of.desc(), ScanRunRow.created_at.desc(), ScanRunRow.id))
    return [_run_out(run, counts.get(run.id, 0)) for run in runs]


@app.get("/api/runs/{run_id}/evaluations", response_model=list[EvaluationSummary])
def list_evaluations(run_id: UUID, session: Db) -> list[EvaluationSummary]:
    _require_run(session, run_id)
    rows = session.scalars(
        select(EvaluationRow)
        .where(EvaluationRow.run_id == run_id)
        .options(
            selectinload(EvaluationRow.pair).selectinload(CandidatePairRow.kalshi_market),
            selectinload(EvaluationRow.pair).selectinload(CandidatePairRow.polymarket_market),
            selectinload(EvaluationRow.kalshi_book),
            selectinload(EvaluationRow.polymarket_book),
            selectinload(EvaluationRow.verdict),
        )
        # Best net profit first; evaluations that never got to a net profit follow.
        .order_by(EvaluationRow.net_profit.desc().nulls_last(), EvaluationRow.pair_id, EvaluationRow.direction.desc())
    )
    return [_summary(row) for row in rows]


@app.get("/api/runs/{run_id}/evaluations/{evaluation_id}", response_model=EvaluationDetail)
def get_evaluation(run_id: UUID, evaluation_id: UUID, session: Db) -> EvaluationDetail:
    run = _require_run(session, run_id)
    row = session.get(EvaluationRow, evaluation_id)
    if row is None or row.run_id != run_id:
        raise HTTPException(status_code=404, detail="evaluation not found in this run")

    evaluation_count = session.scalar(select(func.count()).select_from(EvaluationRow).where(EvaluationRow.run_id == run_id))
    return EvaluationDetail(
        run=_run_out(run, evaluation_count or 0),
        evaluation=StoredEvaluation(
            id=row.id,
            run_id=row.run_id,
            pair_id=row.pair_id,
            verdict_id=row.verdict_id,
            created_at=row.created_at,
            result=evaluation_contract(row),
        ),
        kalshi_market=_market_detail(session, row.pair.kalshi_market, run),
        polymarket_market=_market_detail(session, row.pair.polymarket_market, run),
        kalshi_book=book_contract(row.kalshi_book) if row.kalshi_book is not None else None,
        polymarket_book=book_contract(row.polymarket_book) if row.polymarket_book is not None else None,
        verdict=VerdictDetail(id=row.verdict.id, verdict=verdict_contract(row.verdict)) if row.verdict is not None else None,
    )


# --------------------------------------------------------------------------------------------


def _require_run(session: Session, run_id: UUID) -> ScanRunRow:
    run = session.get(ScanRunRow, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run


def _run_out(run: ScanRunRow, evaluation_count: int) -> RunOut:
    return RunOut(
        id=run.id,
        mode=run.mode,
        status=run.status,
        as_of=run.as_of,
        data_origin=run.data_origin,
        input_revision=run.input_revision,
        config=run.config,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        evaluation_count=evaluation_count,
    )


def _market_brief(market: MarketRow) -> MarketBrief:
    return MarketBrief(id=market.id, venue=market.venue, external_id=market.external_id, title=market.title, data_origin=market.data_origin)


def _book_brief(book: BookSnapshotRow | None) -> BookBrief | None:
    if book is None:
        return None
    return BookBrief(id=book.id, outcome=book.outcome, captured_at=book.captured_at, source_ts=book.source_ts, data_origin=book.data_origin)


def _summary(row: EvaluationRow) -> EvaluationSummary:
    return EvaluationSummary(
        id=row.id,
        run_id=row.run_id,
        pair_id=row.pair_id,
        direction=row.direction,
        method=row.method,
        status=row.status,
        reason_codes=row.reason_codes,
        gross_spread=row.gross_spread,
        target_qty=row.target_qty,
        position_qty=row.position_qty,
        kalshi_cost=row.kalshi_cost,
        polymarket_cost=row.polymarket_cost,
        total_fees=row.total_fees,
        net_profit=row.net_profit,
        kalshi_market=_market_brief(row.pair.kalshi_market),
        polymarket_market=_market_brief(row.pair.polymarket_market),
        kalshi_book=_book_brief(row.kalshi_book),
        polymarket_book=_book_brief(row.polymarket_book),
        verdict=VerdictBrief(id=row.verdict.id, verdict=row.verdict.verdict, source=row.verdict.source) if row.verdict is not None else None,
        created_at=row.created_at,
    )


def _market_detail(session: Session, market: MarketRow, run: ScanRunRow) -> MarketDetail:
    rules = rule_version_as_of(session, market.id, run.as_of)
    if rules is None:
        raise HTTPException(status_code=500, detail=f"market {market.external_id} has no rule version at the run's as_of")
    return MarketDetail(id=market.id, rule_version_id=rules.id, market=market_contract(market, rules))
