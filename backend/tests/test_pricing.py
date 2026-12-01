"""Deterministic pricing: the design document's worked example, both directions, every gate."""

from __future__ import annotations

from decimal import Decimal, FloatOperation, Inexact
from uuid import UUID

import pytest

from arbscan.contracts import (
    Direction,
    EvaluationStatus,
    Outcome,
    ReasonCode,
    Stage,
    StageOutcome,
    Venue,
    Verdict,
)
from arbscan.pricing import evaluate_direction, evaluate_pair, exact_arithmetic, leg_outcomes, walk_asks

from conftest import make_book, make_config, make_verdict

D = Decimal
A = Direction.KALSHI_YES_POLYMARKET_NO
B = Direction.KALSHI_NO_POLYMARKET_YES

KALSHI_YES_ID = UUID("00000000-0000-0000-0000-00000000000a")
POLYMARKET_NO_ID = UUID("00000000-0000-0000-0000-00000000000b")


def doc_example_books():
    """The books behind the design document's 100-contract example (section 03).

    Kalshi YES: 60 @ 0.44 then 0.47. Polymarket NO: 0.50. Both ladders are deeper than the
    example needs, so the walk has to stop part-way through a level.
    """
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.44", "60"), ("0.47", "80"), ("0.49", "150")], snapshot_id=KALSHI_YES_ID)
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "250"), ("0.52", "400")], min_size="5", snapshot_id=POLYMARKET_NO_ID)
    return kalshi_yes, polymarket_no


def stage_outcomes(result) -> dict[Stage, StageOutcome]:
    return {stage.stage: stage.outcome for stage in result.details.stages}


# ---- the design document's worked example ------------------------------------------------------


def test_design_doc_100_contract_example(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.status is EvaluationStatus.PASS
    assert result.reason_codes == ()
    assert result.gross_spread == D("0.06")  # 1 - 0.44 - 0.50
    assert result.position_qty == D("100")
    assert result.kalshi_cost == D("45.20")  # 60 @ 0.44 + 40 @ 0.47
    assert result.polymarket_cost == D("50.00")  # 100 @ 0.50
    assert result.total_fees == D("2.60")
    assert result.net_profit == D("2.20")  # 100 - 45.20 - 50.00 - 2.60


def test_result_keeps_direction_book_ids_and_working(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.direction is A
    assert result.kalshi_book_snapshot_id == KALSHI_YES_ID
    assert result.polymarket_book_snapshot_id == POLYMARKET_NO_ID

    kalshi_leg = result.details.kalshi_leg
    assert (kalshi_leg.venue, kalshi_leg.outcome, kalshi_leg.book_snapshot_id) == (Venue.KALSHI, Outcome.YES, KALSHI_YES_ID)
    assert [(f.level, f.price, f.available, f.qty, f.cost, f.fee) for f in kalshi_leg.fills] == [
        (1, D("0.44"), D("60"), D("60"), D("26.40"), D("0.78")),
        (2, D("0.47"), D("80"), D("40"), D("18.80"), D("0.52")),
    ]
    assert (kalshi_leg.qty, kalshi_leg.cost, kalshi_leg.fee) == (D("100"), D("45.20"), D("1.30"))

    polymarket_leg = result.details.polymarket_leg
    assert (polymarket_leg.venue, polymarket_leg.outcome, polymarket_leg.book_snapshot_id) == (Venue.POLYMARKET, Outcome.NO, POLYMARKET_NO_ID)
    assert [(f.level, f.price, f.available, f.qty, f.cost, f.fee) for f in polymarket_leg.fills] == [
        (1, D("0.50"), D("250"), D("100"), D("50.00"), D("1.30")),
    ]

    details = result.details
    assert details.max_feasible_qty == D("290")  # min(60 + 80 + 150, 250 + 400)
    assert details.gross_payout == D("100")
    assert details.total_cost == D("95.20")
    assert (details.total_fees, details.net_profit) == (result.total_fees, result.net_profit)
    assert stage_outcomes(result) == {
        Stage.BOOKS: StageOutcome.PASSED,
        Stage.GROSS_SPREAD: StageOutcome.PASSED,
        Stage.MATCH_VERDICT: StageOutcome.PASSED,
        Stage.DEPTH_AND_FEES: StageOutcome.PASSED,
    }


def test_same_inputs_same_result(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()
    kwargs = dict(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert evaluate_direction(**kwargs).model_dump_json() == evaluate_direction(**kwargs).model_dump_json()


# ---- both directions ---------------------------------------------------------------------------


def test_direction_legs():
    assert leg_outcomes(A) == (Outcome.YES, Outcome.NO)
    assert leg_outcomes(B) == (Outcome.NO, Outcome.YES)


def test_pair_is_priced_in_both_directions(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()
    kalshi_no = make_book(Venue.KALSHI, Outcome.NO, asks=[("0.58", "120")])
    polymarket_yes = make_book(Venue.POLYMARKET, Outcome.YES, asks=[("0.52", "300")], min_size="5")
    books = {
        (Venue.KALSHI, Outcome.YES): kalshi_yes,
        (Venue.KALSHI, Outcome.NO): kalshi_no,
        (Venue.POLYMARKET, Outcome.YES): polymarket_yes,
        (Venue.POLYMARKET, Outcome.NO): polymarket_no,
    }

    a, b = evaluate_pair(books=books, verdict=equivalent, config=make_config())

    assert (a.direction, a.status, a.net_profit) == (A, EvaluationStatus.PASS, D("2.20"))
    assert (b.direction, b.status) == (B, EvaluationStatus.NO_POSITIVE_GROSS_SPREAD)
    assert b.gross_spread == D("-0.10")  # 1 - 0.58 - 0.52
    assert b.reason_codes == (ReasonCode.GROSS_SPREAD_NOT_POSITIVE,)
    assert (b.kalshi_book_snapshot_id, b.polymarket_book_snapshot_id) == (kalshi_no.snapshot_id, polymarket_yes.snapshot_id)
    # Stopped at the pre-screen: nothing was sized or costed, and the verdict was never read.
    assert (b.position_qty, b.kalshi_cost, b.polymarket_cost, b.total_fees, b.net_profit) == (None,) * 5
    assert b.details.kalshi_leg.fills == ()
    assert not b.verdict_consulted
    assert a.verdict_consulted


def test_wrong_book_for_direction_is_a_programming_error(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()
    with pytest.raises(ValueError, match="expected the KALSHI NO book"):
        evaluate_direction(direction=B, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())


# ---- gates -------------------------------------------------------------------------------------


def test_missing_book_is_insufficient_data(equivalent):
    kalshi_yes, _ = doc_example_books()

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=None, verdict=equivalent, config=make_config())

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reason_codes == (ReasonCode.MISSING_BOOK_POLYMARKET,)
    assert result.kalshi_book_snapshot_id == KALSHI_YES_ID
    assert result.polymarket_book_snapshot_id is None
    assert result.gross_spread is None
    assert stage_outcomes(result)[Stage.BOOKS] is StageOutcome.FAILED
    assert stage_outcomes(result)[Stage.GROSS_SPREAD] is StageOutcome.NOT_REACHED


def test_book_without_asks_is_insufficient_data(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[], bids=[("0.42", "10")])
    _, polymarket_no = doc_example_books()

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reason_codes == (ReasonCode.NO_ASKS_KALSHI,)


def test_zero_gross_spread_is_not_positive(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.50", "100")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "100")])

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.status is EvaluationStatus.NO_POSITIVE_GROSS_SPREAD
    assert result.gross_spread == D("0")


@pytest.mark.parametrize(
    ("verdict", "status", "reason"),
    [
        (None, EvaluationStatus.NEEDS_REVIEW, ReasonCode.NO_VERDICT_FOR_RULE_VERSIONS),
        (make_verdict(Verdict.NEEDS_REVIEW), EvaluationStatus.NEEDS_REVIEW, ReasonCode.VERDICT_NEEDS_REVIEW),
        (make_verdict(Verdict.NON_EQUIVALENT), EvaluationStatus.NOT_EQUIVALENT, ReasonCode.VERDICT_NON_EQUIVALENT),
    ],
)
def test_only_an_equivalent_verdict_reaches_sizing(verdict, status, reason):
    kalshi_yes, polymarket_no = doc_example_books()

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=verdict, config=make_config())

    assert result.status is status
    assert result.reason_codes == (reason,)
    assert result.gross_spread == D("0.06")  # the pre-screen still ran
    assert result.net_profit is None
    assert stage_outcomes(result)[Stage.MATCH_VERDICT] is StageOutcome.FAILED
    assert stage_outcomes(result)[Stage.DEPTH_AND_FEES] is StageOutcome.NOT_REACHED


def test_unknown_fee_schedule_is_insufficient_data(equivalent):
    kalshi_yes, polymarket_no = doc_example_books()
    config = make_config(venues=(Venue.KALSHI,))  # Polymarket fees unknown

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=config)

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reason_codes == (ReasonCode.FEE_SCHEDULE_UNKNOWN_POLYMARKET,)
    assert result.net_profit is None


def test_fees_can_erase_a_positive_gross_spread(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.48", "100")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "100")])

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.gross_spread == D("0.02")
    assert result.net_profit == D("-0.60")  # 100 - 48 - 50 - 2.60
    assert result.status is EvaluationStatus.NO_NET_PROFIT_AFTER_FEES
    assert result.reason_codes == (ReasonCode.NET_PROFIT_NOT_POSITIVE,)
    assert stage_outcomes(result)[Stage.DEPTH_AND_FEES] is StageOutcome.FAILED


def test_depth_can_erase_a_positive_gross_spread(equivalent):
    # Top of book looks profitable, but only 10 units rest there; the rest of the target fills at 0.60.
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.40", "10"), ("0.60", "200")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "200")])

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config(fee_rate="0"))

    assert result.gross_spread == D("0.10")
    assert result.kalshi_cost == D("58.00")  # 10 @ 0.40 + 90 @ 0.60
    assert result.net_profit == D("-8.00")
    assert result.status is EvaluationStatus.NO_NET_PROFIT_AFTER_FEES


def test_position_is_capped_by_the_thinner_side(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.44", "60"), ("0.47", "80")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "30")])

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.details.max_feasible_qty == D("30")
    assert result.position_qty == D("30")
    assert result.target_qty == D("100")
    assert result.kalshi_cost == D("13.20")  # 30 @ 0.44
    assert result.polymarket_cost == D("15.00")
    assert result.total_fees == D("0.78")
    assert result.net_profit == D("1.02")
    assert result.status is EvaluationStatus.PASS
    assert result.reason_codes == (ReasonCode.DEPTH_BELOW_TARGET,)


def test_fillable_size_below_minimum_order_is_insufficient_depth(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.44", "3")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "250")], min_size="5")

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config())

    assert result.status is EvaluationStatus.INSUFFICIENT_DEPTH
    assert result.reason_codes == (ReasonCode.BELOW_MIN_ORDER_SIZE,)
    assert result.details.max_feasible_qty == D("3")
    assert result.position_qty is None
    assert result.net_profit is None


# ---- arithmetic --------------------------------------------------------------------------------


def test_walk_stops_inside_a_level(equivalent):
    kalshi_yes, _ = doc_example_books()

    fills = walk_asks(kalshi_yes.asks, D("100"), make_config().fee_schedules[Venue.KALSHI])

    assert [(fill.price, fill.qty) for fill in fills] == [(D("0.44"), D("60")), (D("0.47"), D("40"))]


def test_walk_refuses_more_than_the_book_holds():
    kalshi_yes, _ = doc_example_books()
    with pytest.raises(ValueError, match="cannot fill"):
        walk_asks(kalshi_yes.asks, D("291"), make_config().fee_schedules[Venue.KALSHI])


def test_fractional_sizes_stay_exact(equivalent):
    kalshi_yes = make_book(Venue.KALSHI, Outcome.YES, asks=[("0.4401", "33.333333")])
    polymarket_no = make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.4999", "33.333333")])

    result = evaluate_direction(direction=A, kalshi_book=kalshi_yes, polymarket_book=polymarket_no, verdict=equivalent, config=make_config(target_qty="33.333333", fee_rate="0.0131"))

    assert result.kalshi_cost == D("14.6699998533")  # 33.333333 * 0.4401, no rounding
    assert result.polymarket_cost == D("16.6633331667")
    assert result.total_fees == D("0.8733333246")
    assert result.net_profit == D("33.333333") - D("14.6699998533") - D("16.6633331667") - D("0.8733333246")


def test_exact_arithmetic_raises_instead_of_rounding():
    with exact_arithmetic():
        with pytest.raises(Inexact):
            D(1) / D(3)
        with pytest.raises(FloatOperation):
            D(0.1)
