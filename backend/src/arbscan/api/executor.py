"""Endpoints over the simulated executor: its stored runs, one run in detail, and the tick store it reads.

Read-only. A run is started from the command line (``python -m arbscan executor ...``), never from
here, and nothing here or there sends anything to a venue: the executor only simulates.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from arbscan.api.deps import Db
from arbscan.api.live import _csv
from arbscan.api.schemas import (
    ExecutorBandOut,
    ExecutorCurvePoint,
    ExecutorOut,
    ExecutorPairOut,
    ExecutorRunDetail,
    ExecutorRunOut,
    ExecutorTradeOut,
    TickStreamOut,
)
from arbscan.db.models import ExecutorRunRow, ExecutorTradeRow, TickStreamRow

router = APIRouter()

ZERO = Decimal(0)
SIX = Decimal("0.000001")
YEAR_SECONDS = 365 * 86400
Trade = ExecutorTradeRow

# Years from a decision to the day its pair pays, never less than an hour: what turns a return into a return a year.
_YEARS = func.greatest(func.extract("epoch", Trade.settles_at - Trade.decided_at), 3600) / YEAR_SECONDS

# Bands of the return a year that a decision's held pairs lock in.
BANDS = (
    ("none", "Nothing held: one venue filled, or neither"),
    ("under_5", "Under 5% a year"),
    ("5_to_10", "5% to 10% a year"),
    ("10_to_25", "10% to 25% a year"),
    ("25_to_100", "25% to 100% a year"),
    ("over_100", "100% a year or more"),
)


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _ratio(part: Decimal | None, whole: Decimal | None) -> Decimal | None:
    return (part / whole).quantize(SIX) if part is not None and whole else None


def _run_out(run: ExecutorRunRow) -> ExecutorRunOut:
    config, summary = run.config or {}, run.summary or {}
    return ExecutorRunOut(
        id=run.id,
        name=run.name,
        mode=run.mode,
        status=run.status,
        span_start=run.span_start,
        span_end=run.span_end,
        started_at=run.started_at,
        finished_at=run.finished_at,
        error=run.error,
        source=config.get("source"),
        version=config.get("version"),
        pairs=len(config.get("pairs") or []),
        bankroll=Decimal(config["bankroll"]),
        max_trade_qty=Decimal(config["max_trade_qty"]),
        pair_capital_share=Decimal(config["pair_capital_share"]),
        kalshi_delay_ms=config["kalshi_delay_ms"],
        polymarket_delay_ms=config["polymarket_delay_ms"],
        min_net=Decimal(config["min_net"]),
        min_annual_yield=Decimal(config["min_annual_yield"]),
        polymarket_fee=config["polymarket_fee"],
        decisions=summary.get("decisions"),
        both_filled_in_full=summary.get("both_filled_in_full"),
        partly_filled=summary.get("partly_filled"),
        one_leg_only=summary.get("one_leg_only"),
        nothing_filled=summary.get("nothing_filled"),
        moments_priced=summary.get("moments_priced"),
        skipped_no_cash=summary.get("skipped_no_cash"),
        skipped_pair_limit=summary.get("skipped_pair_limit"),
        skipped_low_yield=summary.get("skipped_low_yield"),
        paired_qty=_decimal(summary.get("paired_qty")),
        capital=_decimal(summary.get("capital")),
        locked_profit=_decimal(summary.get("locked_profit")),
        residual_qty=_decimal(summary.get("residual_qty")),
        residual_pnl=_decimal(summary.get("residual_pnl")),
        net_profit=_decimal(summary.get("net_profit")),
        expected_net=_decimal(summary.get("expected_net_at_decisions")),
        return_on_capital=_decimal(summary.get("return_on_capital")),
        return_a_year=_decimal(summary.get("return_a_year")),
        cash_left=_decimal(summary.get("cash_left")),
    )


def _trade_out(trade: ExecutorTradeRow) -> ExecutorTradeOut:
    return ExecutorTradeOut(
        id=trade.id,
        seq=trade.seq,
        pair_key=trade.pair_key,
        pair_label=trade.pair_label,
        direction=trade.direction,
        decided_at=trade.decided_at,
        want_qty=trade.want_qty,
        expected_net=trade.expected_net,
        kalshi_best=trade.kalshi_best,
        polymarket_best=trade.polymarket_best,
        kalshi_limit=trade.kalshi_limit,
        polymarket_limit=trade.polymarket_limit,
        kalshi_filled=trade.kalshi_filled,
        polymarket_filled=trade.polymarket_filled,
        paired_qty=trade.paired_qty,
        capital=trade.capital,
        locked_profit=trade.locked_profit,
        residual_qty=trade.residual_qty,
        residual_venue=trade.residual_venue,
        residual_pnl=trade.residual_pnl,
        net_profit=trade.net_profit,
    )


def _pairs(session: Session, run: ExecutorRunRow) -> list[ExecutorPairOut]:
    """Every pair the run watched: those it traded from its trades, the others with nothing."""
    rows = session.execute(
        select(
            Trade.pair_key,
            func.max(Trade.pair_label),
            func.max(Trade.settles_at),
            func.count(),
            func.sum(Trade.paired_qty),
            func.sum(Trade.capital),
            func.sum(Trade.locked_profit),
            func.sum(Trade.residual_pnl),
            func.sum(Trade.net_profit),
            func.sum(Trade.capital * _YEARS),
        )
        .where(Trade.run_id == run.id)
        .group_by(Trade.pair_key)
    ).all()
    out = {
        key: ExecutorPairOut(
            pair_key=key,
            label=label,
            settles_at=settles_at,
            trades=trades,
            paired_qty=paired,
            capital=capital,
            locked_profit=locked,
            residual_pnl=residual,
            net_profit=net,
            return_on_capital=_ratio(net, capital),
            return_a_year=_ratio(net, weight),
        )
        for key, label, settles_at, trades, paired, capital, locked, residual, net, weight in rows
    }
    for pair in (run.config or {}).get("pairs") or []:
        if pair["key"] not in out:
            out[pair["key"]] = ExecutorPairOut(
                pair_key=pair["key"],
                label=pair.get("label") or pair["key"],
                settles_at=datetime.fromisoformat(pair["settles_at"]) if pair.get("settles_at") else None,
                trades=0,
                paired_qty=ZERO,
                capital=ZERO,
                locked_profit=ZERO,
                residual_pnl=ZERO,
                net_profit=ZERO,
                return_on_capital=None,
                return_a_year=None,
            )
    return sorted(out.values(), key=lambda pair: (-pair.net_profit, -pair.trades, pair.pair_key))


def _bands(session: Session, run: ExecutorRunRow) -> list[ExecutorBandOut]:
    rate = Trade.locked_profit / func.nullif(Trade.capital, 0) / _YEARS
    band = case((Trade.capital == 0, 0), (rate < Decimal("0.05"), 1), (rate < Decimal("0.10"), 2), (rate < Decimal("0.25"), 3), (rate < 1, 4), else_=5)
    found = {
        index: (trades, capital, locked, residual, net)
        for index, trades, capital, locked, residual, net in session.execute(
            select(band, func.count(), func.sum(Trade.capital), func.sum(Trade.locked_profit), func.sum(Trade.residual_pnl), func.sum(Trade.net_profit))
            .where(Trade.run_id == run.id)
            .group_by(band)
        )
    }
    out = []
    for index, (key, label) in enumerate(BANDS):
        trades, capital, locked, residual, net = found.get(index, (0, ZERO, ZERO, ZERO, ZERO))
        out.append(ExecutorBandOut(key=key, label=label, trades=trades, capital=capital, locked_profit=locked, residual_pnl=residual, net_profit=net))
    return out


def _curve(session: Session, run: ExecutorRunRow, steps: int | None) -> list[ExecutorCurvePoint]:
    """Running totals over the run's span in equal steps, by the moment of each decision.

    Without ``steps`` a step is an hour when the span is a whole number of hours that fits a plot, and a 200th of the span otherwise.
    """
    start, end = run.span_start, run.span_end
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        return []
    if steps is None:
        hours = seconds / 3600
        steps = int(hours) if hours == int(hours) and 10 <= hours <= 600 else 200
    step = func.width_bucket(func.extract("epoch", Trade.decided_at), start.timestamp(), end.timestamp(), steps)
    found = {
        index: (trades, expected, net, locked, capital)
        for index, trades, expected, net, locked, capital in session.execute(
            select(step, func.count(), func.sum(Trade.expected_net), func.sum(Trade.net_profit), func.sum(Trade.locked_profit), func.sum(Trade.capital))
            .where(Trade.run_id == run.id)
            .group_by(step)
        )
    }
    out, expected, net, locked, capital = [], ZERO, ZERO, ZERO, ZERO
    for index in range(1, steps + 1):
        trades, step_expected, step_net, step_locked, step_capital = found.get(index, (0, ZERO, ZERO, ZERO, ZERO))
        expected, net, locked, capital = expected + step_expected, net + step_net, locked + step_locked, capital + step_capital
        out.append(
            ExecutorCurvePoint(
                at=start + timedelta(seconds=seconds * index / steps), trades=trades, expected_net=expected, net_profit=net, locked_profit=locked, capital=capital
            )
        )
    return out


def _detail(session: Session, run: ExecutorRunRow, steps: int | None, trades: int) -> ExecutorRunDetail:
    of_run = select(Trade).where(Trade.run_id == run.id)
    best = session.scalars(of_run.where(Trade.net_profit > 0).order_by(Trade.net_profit.desc(), Trade.seq).limit(trades)).all() if trades else []
    worst = session.scalars(of_run.where(Trade.net_profit < 0).order_by(Trade.net_profit, Trade.seq).limit(trades)).all() if trades else []
    return ExecutorRunDetail(
        run=_run_out(run),
        pairs=_pairs(session, run),
        bands=_bands(session, run),
        curve=_curve(session, run, steps),
        best=[_trade_out(trade) for trade in best],
        worst=[_trade_out(trade) for trade in worst],
    )


def _stream_out(stream: TickStreamRow) -> TickStreamOut:
    return TickStreamOut(
        id=stream.id,
        venue=stream.venue,
        instrument=stream.instrument,
        label=stream.label,
        pair_key=stream.pair_key,
        settles_at=stream.settles_at,
        source=stream.source,
        first_ts=stream.first_ts,
        last_ts=stream.last_ts,
        updates=stream.updates or 0,
        quotes=stream.quotes or 0,
        quality=stream.quality or {},
    )


@router.get("/api/executor", response_model=ExecutorOut)
def get_executor(
    session: Db,
    run_id: UUID | None = None,
    runs: int = Query(default=40, ge=1, le=200),
    steps: int | None = Query(default=None, ge=10, le=600),
    trades: int = Query(default=12, ge=0, le=200),
) -> ExecutorOut:
    """Every stored run of the executor, newest first; the run asked for (or the newest) in detail; and the tick store."""
    stored = session.scalars(select(ExecutorRunRow).order_by(ExecutorRunRow.started_at.desc(), ExecutorRunRow.id).limit(runs)).all()
    if run_id is not None:
        run = session.get(ExecutorRunRow, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
    else:
        run = stored[0] if stored else None
    streams = session.scalars(select(TickStreamRow).order_by(TickStreamRow.settles_at, TickStreamRow.pair_key, TickStreamRow.venue, TickStreamRow.source)).all()
    return ExecutorOut(
        runs=[_run_out(item) for item in stored],
        detail=_detail(session, run, steps, trades) if run is not None else None,
        streams=[_stream_out(stream) for stream in streams],
    )


TRADE_COLUMNS = (
    "seq",
    "pair_key",
    "pair_label",
    "direction",
    "decided_at",
    "kalshi_arrived_at",
    "polymarket_arrived_at",
    "want_qty",
    "expected_net",
    "kalshi_best",
    "polymarket_best",
    "kalshi_limit",
    "polymarket_limit",
    "kalshi_filled",
    "kalshi_cost",
    "kalshi_fees",
    "polymarket_filled",
    "polymarket_cost",
    "polymarket_fees",
    "paired_qty",
    "capital",
    "locked_profit",
    "residual_qty",
    "residual_venue",
    "residual_pnl",
    "net_profit",
    "settles_at",
)


@router.get("/api/executor/runs/{run_id}/trades.csv")
def trades_csv(run_id: UUID, session: Db) -> Response:
    """Every decision of one run with what its orders got, in the order they were made."""
    run = session.get(ExecutorRunRow, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    rows = session.execute(select(*(getattr(Trade, column) for column in TRADE_COLUMNS)).where(Trade.run_id == run_id).order_by(Trade.seq)).all()
    return _csv(
        f"executor-trades-{str(run_id)[:8]}.csv",
        list(TRADE_COLUMNS),
        [[value.isoformat() if isinstance(value, datetime) else "" if value is None else value for value in row] for row in rows],
    )
