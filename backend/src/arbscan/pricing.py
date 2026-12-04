"""Deterministic cross-venue pricing.

Pure functions: order-book snapshots, a match verdict and a config go in, an ``EvaluationResult``
comes out. No I/O, no clock, no randomness - the same inputs always give the same result, which is
what makes a stored run replayable. The only time involved is ``as_of``, passed in by the caller.

All arithmetic is ``Decimal`` and runs inside ``exact_arithmetic()``, a context that raises instead
of rounding. The single deliberate rounding is the venues' own fee rounding, done inside
``FeeSchedule``.

The model, per the design document: both contracts pay 1 per unit in currencies treated as 1:1, so
buying one unit of each leg of a direction pays ``payout_per_pair`` whatever the outcome.

    gross spread   = payout_per_pair - best ask (Kalshi leg) - best ask (Polymarket leg)
    net profit(q)  = q * payout_per_pair - level-by-level cost of both legs - fees of both legs

An evaluation runs the gates in ``Stage`` order and stops at the first one that fails.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Context, Decimal, FloatOperation, Inexact, localcontext

from arbscan.contracts import (
    Direction,
    EvaluationConfig,
    EvaluationDetails,
    EvaluationResult,
    EvaluationStatus,
    FeeSchedule,
    LegDetail,
    LevelFill,
    MatchVerdict,
    OrderBookSnapshot,
    Outcome,
    PriceLevel,
    ReasonCode,
    Stage,
    StageOutcome,
    StageResult,
    Venue,
    Verdict,
)

PRICING_VERSION = "m2"
"""Bumped whenever a change here could alter a result; stored with every evaluated run."""

DIRECTIONS: tuple[Direction, ...] = (
    Direction.KALSHI_YES_POLYMARKET_NO,
    Direction.KALSHI_NO_POLYMARKET_YES,
)

# Outcome bought on each venue: (Kalshi leg, Polymarket leg).
_LEG_OUTCOMES: dict[Direction, tuple[Outcome, Outcome]] = {
    Direction.KALSHI_YES_POLYMARKET_NO: (Outcome.YES, Outcome.NO),
    Direction.KALSHI_NO_POLYMARKET_YES: (Outcome.NO, Outcome.YES),
}


def leg_outcomes(direction: Direction) -> tuple[Outcome, Outcome]:
    """The outcome bought on Kalshi and the outcome bought on Polymarket for a direction."""
    return _LEG_OUTCOMES[direction]


@contextmanager
def exact_arithmetic() -> Iterator[None]:
    """Decimal context in which a rounded result or a stray float raises instead of passing."""
    context = Context(prec=60)
    context.traps[Inexact] = True
    context.traps[FloatOperation] = True
    with localcontext(context):
        yield


def walk_asks(asks: Sequence[PriceLevel], qty: Decimal, fee_schedule: FeeSchedule) -> tuple[LevelFill, ...]:
    """Buy ``qty`` from best-first ``asks``, cheapest level first, and price each fill.

    The caller guarantees that the levels hold at least ``qty``.
    """
    fills: list[LevelFill] = []
    remaining = qty
    for number, level in enumerate(asks, start=1):
        if remaining <= 0:
            break
        take = min(level.size, remaining)
        fills.append(
            LevelFill(
                level=number,
                price=level.price,
                available=level.size,
                qty=take,
                cost=take * level.price,
                fee=fee_schedule.fee_for_fill(price=level.price, qty=take),
            )
        )
        remaining -= take
    if remaining > 0:
        raise ValueError(f"asks hold {qty - remaining}, cannot fill {qty}")
    return tuple(fills)


def profit_max_qty(
    kalshi_asks: Sequence[PriceLevel],
    polymarket_asks: Sequence[PriceLevel],
    kalshi_fees: FeeSchedule,
    polymarket_fees: FeeSchedule,
    *,
    payout_per_pair: Decimal,
    cap: Decimal,
) -> Decimal:
    """The largest size at which every unit bought still pays for itself.

    Walks both ladders together, cheapest levels first, and keeps taking as long as one more pair
    costs less than it pays out (price on both legs plus both unrounded fees), up to ``cap``.
    Returns 0 when even the first unit is not worth buying.
    """
    total = Decimal(0)
    k_index = p_index = 0
    k_left = kalshi_asks[0].size if kalshi_asks else Decimal(0)
    p_left = polymarket_asks[0].size if polymarket_asks else Decimal(0)
    while total < cap and k_index < len(kalshi_asks) and p_index < len(polymarket_asks):
        k_price, p_price = kalshi_asks[k_index].price, polymarket_asks[p_index].price
        unit_cost = k_price + p_price + kalshi_fees.unit_fee(k_price) + polymarket_fees.unit_fee(p_price)
        if unit_cost >= payout_per_pair:
            break
        step = min(k_left, p_left, cap - total)
        total += step
        k_left -= step
        p_left -= step
        if k_left == 0:
            k_index += 1
            k_left = kalshi_asks[k_index].size if k_index < len(kalshi_asks) else Decimal(0)
        if p_left == 0:
            p_index += 1
            p_left = polymarket_asks[p_index].size if p_index < len(polymarket_asks) else Decimal(0)
    return total


def evaluate_direction(
    *,
    direction: Direction,
    kalshi_book: OrderBookSnapshot | None,
    polymarket_book: OrderBookSnapshot | None,
    verdict: MatchVerdict | None,
    config: EvaluationConfig,
    as_of: datetime | None = None,
) -> EvaluationResult:
    """Price one direction of one pair.

    ``kalshi_book`` and ``polymarket_book`` are the snapshots of the outcomes this direction buys
    (see ``leg_outcomes``), or ``None`` when a snapshot is missing. ``verdict`` is the match
    verdict for the pair's current rule versions, or ``None`` when there is none. ``as_of`` is the
    moment the round is judged at; the book-age limit in ``config`` is measured against it.
    """
    kalshi_outcome, polymarket_outcome = _LEG_OUTCOMES[direction]
    _require_book_for(kalshi_book, Venue.KALSHI, kalshi_outcome)
    _require_book_for(polymarket_book, Venue.POLYMARKET, polymarket_outcome)

    with exact_arithmetic():
        return _evaluate(direction, kalshi_outcome, polymarket_outcome, kalshi_book, polymarket_book, verdict, config, as_of)


def evaluate_pair(
    *,
    books: Mapping[tuple[Venue, Outcome], OrderBookSnapshot],
    verdict: MatchVerdict | None,
    config: EvaluationConfig,
    as_of: datetime | None = None,
) -> list[EvaluationResult]:
    """Price both directions of a pair from whichever of its four books are available."""
    results = []
    for direction in DIRECTIONS:
        kalshi_outcome, polymarket_outcome = _LEG_OUTCOMES[direction]
        results.append(
            evaluate_direction(
                direction=direction,
                kalshi_book=books.get((Venue.KALSHI, kalshi_outcome)),
                polymarket_book=books.get((Venue.POLYMARKET, polymarket_outcome)),
                verdict=verdict,
                config=config,
                as_of=as_of,
            )
        )
    return results


# --------------------------------------------------------------------------------------------


def _require_book_for(book: OrderBookSnapshot | None, venue: Venue, outcome: Outcome) -> None:
    if book is not None and (book.venue is not venue or book.outcome is not outcome):
        raise ValueError(f"expected the {venue} {outcome} book, got {book.venue} {book.outcome}")


def _leg(venue: Venue, outcome: Outcome, book: OrderBookSnapshot | None) -> dict:
    best_ask = book.best_ask if book is not None else None
    return {
        "venue": venue,
        "outcome": outcome,
        "book_snapshot_id": book.snapshot_id if book is not None else None,
        "best_ask": best_ask.price if best_ask is not None else None,
        "ask_depth": book.ask_depth if book is not None else None,
        "min_size": book.min_size if book is not None else None,
    }


def _price_leg(leg: dict, asks: Sequence[PriceLevel], qty: Decimal, fee_schedule: FeeSchedule) -> tuple[Decimal, Decimal]:
    """Fill ``qty`` on one leg, record the working on ``leg`` and return (cost, fee)."""
    fills = walk_asks(asks, qty, fee_schedule)
    cost = sum((fill.cost for fill in fills), Decimal(0))
    fill_fees = sum((fill.fee for fill in fills), Decimal(0))
    rounding = fee_schedule.order_adjustment(cost=cost, fees=fill_fees)
    fee = fill_fees + rounding
    leg.update(fills=fills, qty=qty, cost=cost, fee_rounding=rounding, fee=fee)
    return cost, fee


def _stale_reasons(
    kalshi_book: OrderBookSnapshot, polymarket_book: OrderBookSnapshot, config: EvaluationConfig, as_of: datetime | None
) -> list[ReasonCode]:
    reasons: list[ReasonCode] = []
    if as_of is not None and config.max_book_age_seconds is not None:
        if (as_of - kalshi_book.captured_at).total_seconds() > config.max_book_age_seconds:
            reasons.append(ReasonCode.STALE_BOOK_KALSHI)
        if (as_of - polymarket_book.captured_at).total_seconds() > config.max_book_age_seconds:
            reasons.append(ReasonCode.STALE_BOOK_POLYMARKET)
    if config.max_venue_skew_seconds is not None:
        if abs((kalshi_book.captured_at - polymarket_book.captured_at).total_seconds()) > config.max_venue_skew_seconds:
            reasons.append(ReasonCode.VENUE_TIME_SKEW)
    return reasons


def _evaluate(
    direction: Direction,
    kalshi_outcome: Outcome,
    polymarket_outcome: Outcome,
    kalshi_book: OrderBookSnapshot | None,
    polymarket_book: OrderBookSnapshot | None,
    verdict: MatchVerdict | None,
    config: EvaluationConfig,
    as_of: datetime | None,
) -> EvaluationResult:
    kalshi_fees = config.fee_schedules.get(Venue.KALSHI)
    polymarket_fees = config.fee_schedules.get(Venue.POLYMARKET)
    kalshi_leg = _leg(Venue.KALSHI, kalshi_outcome, kalshi_book)
    polymarket_leg = _leg(Venue.POLYMARKET, polymarket_outcome, polymarket_book)

    stages: list[StageResult] = []
    amounts: dict = {}  # top-level amounts, filled in as stages compute them
    sizing: dict = {}  # position sizing for the details block

    def finish(status: EvaluationStatus, reasons: Sequence[ReasonCode]) -> EvaluationResult:
        ran = {result.stage for result in stages}
        stages.extend(StageResult(stage=gate, outcome=StageOutcome.NOT_REACHED) for gate in Stage if gate not in ran)
        details = EvaluationDetails(
            payout_per_pair=config.payout_per_pair,
            sizing=config.sizing,
            target_qty=config.target_qty,
            kalshi_leg=LegDetail(**kalshi_leg),
            polymarket_leg=LegDetail(**polymarket_leg),
            stages=tuple(stages),
            **sizing,
        )
        return EvaluationResult(
            direction=direction,
            method=config.method,
            status=status,
            reason_codes=tuple(reasons),
            kalshi_book_snapshot_id=kalshi_leg["book_snapshot_id"],
            polymarket_book_snapshot_id=polymarket_leg["book_snapshot_id"],
            target_qty=config.target_qty,
            details=details,
            **amounts,
        )

    def stage(which: Stage, outcome: StageOutcome, note: str | None = None) -> None:
        stages.append(StageResult(stage=which, outcome=outcome, note=note))

    # 1. BOOKS - both legs need a fresh snapshot with something to buy.
    reasons: list[ReasonCode] = []
    if kalshi_book is None:
        reasons.append(ReasonCode.MISSING_BOOK_KALSHI)
    elif not kalshi_book.asks:
        reasons.append(ReasonCode.NO_ASKS_KALSHI)
    if polymarket_book is None:
        reasons.append(ReasonCode.MISSING_BOOK_POLYMARKET)
    elif not polymarket_book.asks:
        reasons.append(ReasonCode.NO_ASKS_POLYMARKET)
    if reasons or kalshi_book is None or polymarket_book is None:
        stage(Stage.BOOKS, StageOutcome.FAILED)
        return finish(EvaluationStatus.INSUFFICIENT_DATA, reasons)
    reasons = _stale_reasons(kalshi_book, polymarket_book, config, as_of)
    if reasons:
        stage(Stage.BOOKS, StageOutcome.FAILED, "book too old, or the two books too far apart in time")
        return finish(EvaluationStatus.INSUFFICIENT_DATA, reasons)
    stage(Stage.BOOKS, StageOutcome.PASSED)

    # 2. GROSS_SPREAD - top of book, before fees and depth.
    kalshi_best = kalshi_book.asks[0].price
    polymarket_best = polymarket_book.asks[0].price
    gross_spread = config.payout_per_pair - kalshi_best - polymarket_best
    amounts["gross_spread"] = gross_spread
    spread_note = f"{config.payout_per_pair} - {kalshi_best} - {polymarket_best} = {gross_spread}"
    if gross_spread <= 0:
        stage(Stage.GROSS_SPREAD, StageOutcome.FAILED, spread_note)
        return finish(EvaluationStatus.NO_POSITIVE_GROSS_SPREAD, [ReasonCode.GROSS_SPREAD_NOT_POSITIVE])
    stage(Stage.GROSS_SPREAD, StageOutcome.PASSED, spread_note)

    # 3. MATCH_VERDICT - only an EQUIVALENT verdict for the current rule versions lets a pair through.
    if verdict is None:
        stage(Stage.MATCH_VERDICT, StageOutcome.FAILED, "no verdict for the current rule versions")
        return finish(EvaluationStatus.NEEDS_REVIEW, [ReasonCode.NO_VERDICT_FOR_RULE_VERSIONS])
    verdict_note = f"{verdict.verdict} ({verdict.source})"
    if verdict.verdict is Verdict.NON_EQUIVALENT:
        stage(Stage.MATCH_VERDICT, StageOutcome.FAILED, verdict_note)
        return finish(EvaluationStatus.NOT_EQUIVALENT, [ReasonCode.VERDICT_NON_EQUIVALENT])
    if verdict.verdict is not Verdict.EQUIVALENT:
        stage(Stage.MATCH_VERDICT, StageOutcome.FAILED, verdict_note)
        return finish(EvaluationStatus.NEEDS_REVIEW, [ReasonCode.VERDICT_NEEDS_REVIEW])
    stage(Stage.MATCH_VERDICT, StageOutcome.PASSED, verdict_note)

    # 4. DEPTH_AND_FEES - size the position, walk both ask ladders and charge taker fees.
    kalshi_leg["fee_schedule"], polymarket_leg["fee_schedule"] = kalshi_fees, polymarket_fees
    if kalshi_fees is None:
        reasons.append(ReasonCode.FEE_SCHEDULE_UNKNOWN_KALSHI)
    if polymarket_fees is None:
        reasons.append(ReasonCode.FEE_SCHEDULE_UNKNOWN_POLYMARKET)
    if kalshi_fees is None or polymarket_fees is None:
        stage(Stage.DEPTH_AND_FEES, StageOutcome.FAILED, "fee schedule unknown")
        return finish(EvaluationStatus.INSUFFICIENT_DATA, reasons)

    max_feasible_qty = min(kalshi_book.ask_depth, polymarket_book.ask_depth)
    sizing["max_feasible_qty"] = max_feasible_qty
    min_order = max(kalshi_book.min_size, polymarket_book.min_size)

    if config.sizing == "PROFIT_MAX":
        cap = min(config.target_qty, max_feasible_qty)
        position_qty = profit_max_qty(
            kalshi_book.asks, polymarket_book.asks, kalshi_fees, polymarket_fees, payout_per_pair=config.payout_per_pair, cap=cap
        )
        if position_qty == 0:
            # Nothing is worth buying. Price the smallest order anyway, so the result shows by how much it loses.
            position_qty = min(min_order, max_feasible_qty)
        elif position_qty < min_order:
            stage(Stage.DEPTH_AND_FEES, StageOutcome.FAILED, f"profitable size {position_qty} is below the minimum order {min_order}")
            return finish(EvaluationStatus.INSUFFICIENT_DEPTH, [ReasonCode.BELOW_MIN_ORDER_SIZE])
    else:
        position_qty = min(config.target_qty, max_feasible_qty)

    if position_qty < min_order:
        stage(Stage.DEPTH_AND_FEES, StageOutcome.FAILED, f"fillable size {position_qty} is below the minimum order {min_order}")
        return finish(EvaluationStatus.INSUFFICIENT_DEPTH, [ReasonCode.BELOW_MIN_ORDER_SIZE])

    kalshi_cost, kalshi_fee = _price_leg(kalshi_leg, kalshi_book.asks, position_qty, kalshi_fees)
    polymarket_cost, polymarket_fee = _price_leg(polymarket_leg, polymarket_book.asks, position_qty, polymarket_fees)
    gross_payout = position_qty * config.payout_per_pair
    total_cost = kalshi_cost + polymarket_cost
    total_fees = kalshi_fee + polymarket_fee
    net_profit = gross_payout - total_cost - total_fees

    sizing.update(
        position_qty=position_qty,
        gross_payout=gross_payout,
        total_cost=total_cost,
        total_fees=total_fees,
        net_profit=net_profit,
    )
    amounts.update(
        position_qty=position_qty,
        kalshi_cost=kalshi_cost,
        polymarket_cost=polymarket_cost,
        kalshi_fee=kalshi_fee,
        polymarket_fee=polymarket_fee,
        total_fees=total_fees,
        net_profit=net_profit,
    )

    if config.sizing == "TARGET" and position_qty < config.target_qty:
        reasons.append(ReasonCode.DEPTH_BELOW_TARGET)
    profit_note = f"{gross_payout} - {total_cost} - {total_fees} = {net_profit}"
    if net_profit <= 0:
        reasons.append(ReasonCode.NET_PROFIT_NOT_POSITIVE)
        stage(Stage.DEPTH_AND_FEES, StageOutcome.FAILED, profit_note)
        return finish(EvaluationStatus.NO_NET_PROFIT_AFTER_FEES, reasons)
    stage(Stage.DEPTH_AND_FEES, StageOutcome.PASSED, profit_note)
    return finish(EvaluationStatus.PASS, reasons)
