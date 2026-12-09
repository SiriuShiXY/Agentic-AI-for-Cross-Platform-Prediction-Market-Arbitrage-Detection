"""The API over stored results. Nothing here prices anything: the worker does that, and these
endpoints read what it stored. The one write is a person's review of a pair, and the one endpoint
that reads a venue is the Live page's relay of Kalshi's current books (``arbscan.api.ticker``).

    GET  /api/runs, /api/runs/{run_id}                     scan runs, newest first; one run
    GET  /api/runs/{run_id}/evaluations                    Scanner rows of one run
    GET  /api/runs/{run_id}/evaluations/{evaluation_id}    Pair Detail
    GET  /api/runs/{run_id}/funnel                         stage survival of one run
    GET  /api/overview                                     arbitrage episodes of the last N days
    GET  /api/pairs, /api/pairs/{pair_id}                  candidate pairs, review state, latest quotes
    POST /api/pairs/{pair_id}/review                       approve / reject / reset a pair
    GET  /api/candidates                                   which pending pairs the Watchlist lists, and what feeds that list (WATCHLIST_CANDIDATES)
    GET  /api/funnel, /api/funnel.csv, /api/episodes.csv   stage survival and exports
    GET  /api/agents/verifier                              the Verifier's latest report, recent runs, the Seeker's queue
    GET  /api/agents/seeker/tasks                          contracts handed to the Seeker
    GET  /api/desk, POST /api/desk/ask, GET /api/desk/jobs/{id}   the "Ask the Seeker" box: one fixed question to the Langflow agent
    GET  /api/live/pairs, /api/live/kalshi-books           the Live page: its pairs, and Kalshi's books this second
    GET  /api/live/view                                    which pairs the Live page shows: all, or only approved ones (LIVE_PAIRS)
    GET  /api/executor                                     the simulated executor's runs, one in detail, and the tick store
    GET  /api/executor/runs/{run_id}/trades.csv            every decision of one run
    GET  /healthz                                          liveness, including the database
"""

from __future__ import annotations

from uuid import UUID

from fastapi import FastAPI, HTTPException, Query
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
from arbscan.db.models import BookSnapshotRow, CandidatePairRow, EvaluationRow, MarketRow, RunSnapshotRow, ScanRunRow
from arbscan.api.agents import router as agents_router
from arbscan.api.seeker import router as seeker_router
from arbscan.api.desk import router as desk_router
from arbscan.api.deps import Db
from arbscan.api.executor import router as executor_router
from arbscan.api.history import router as history_router
from arbscan.api.live import router as live_router
from arbscan.api.ticker import router as ticker_router
from arbscan.api.rules_seeker import router as rules_seeker_router
from arbscan.db.queries import rule_version_as_of

app = FastAPI(
    title="arb-scanner API",
    version=__version__,
    description="Stored Kalshi x Polymarket scan runs, evaluations, arbitrage episodes and pair reviews.",
)
app.include_router(live_router)
app.include_router(history_router)
app.include_router(agents_router)
app.include_router(seeker_router)
app.include_router(desk_router)
app.include_router(ticker_router)
app.include_router(executor_router)
app.include_router(rules_seeker_router)


@app.get("/healthz")
def healthz(session: Db) -> dict[str, str]:
    session.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/api/runs", response_model=list[RunOut])
def list_runs(session: Db, limit: int = Query(default=50, ge=1, le=500), mode: str | None = None) -> list[RunOut]:
    """The newest runs. A live worker adds one every round, so the list is capped."""
    query = select(ScanRunRow).order_by(ScanRunRow.as_of.desc(), ScanRunRow.created_at.desc(), ScanRunRow.id).limit(limit)
    if mode is not None:
        query = query.where(ScanRunRow.mode == mode.upper())
    runs = session.scalars(query).all()
    counts = dict(
        session.execute(
            select(EvaluationRow.run_id, func.count()).where(EvaluationRow.run_id.in_([run.id for run in runs])).group_by(EvaluationRow.run_id)
        ).all()
    )
    return [_run_out(run, counts.get(run.id, 0)) for run in runs]


@app.get("/api/runs/{run_id}", response_model=RunOut)
def get_run(run_id: UUID, session: Db) -> RunOut:
    run = _require_run(session, run_id)
    count = session.scalar(select(func.count()).select_from(EvaluationRow).where(EvaluationRow.run_id == run_id))
    return _run_out(run, count or 0)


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
        kalshi_book=_book_as_seen(session, run_id, row.kalshi_book),
        polymarket_book=_book_as_seen(session, run_id, row.polymarket_book),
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
        error=run.error,
        evaluation_count=evaluation_count,
    )


def _book_as_seen(session: Session, run_id: UUID, book: BookSnapshotRow | None):
    """A book as the run read it: an unchanged book is stored once, so its reading time is the run's own."""
    if book is None:
        return None
    link = session.get(RunSnapshotRow, (run_id, book.id))
    return book_contract(book, observed_at=link.observed_at if link is not None else None)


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
