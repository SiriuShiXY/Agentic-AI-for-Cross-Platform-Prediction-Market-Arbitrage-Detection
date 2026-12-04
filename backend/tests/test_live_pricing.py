"""What live rounds add to pricing: venue fee curves, profit-maximising size, and stale books."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from arbscan.contracts import Direction, EvaluationConfig, EvaluationStatus, FeeSchedule, Outcome, ReasonCode, Stage, StageOutcome, Venue
from arbscan.fixtures import load_fixture
from arbscan.pricing import evaluate_direction, profit_max_qty

from conftest import T0, make_book, make_verdict
from test_fixture import FIXTURE_PATH

D = Decimal
A = Direction.KALSHI_YES_POLYMARKET_NO

KALSHI = FeeSchedule(model="QUADRATIC", rate="0.07", fill_fee_places=6, fill_fee_rounding="UP", order_charge_step="0.0001", version="kalshi-test")
KALSHI_VIA_FCM = KALSHI.model_copy(update={"order_charge_step": D("0.01")})
POLYMARKET = FeeSchedule(model="QUADRATIC", rate="0.01", fill_fee_places=5, fill_fee_rounding="HALF_UP", version="polymarket-test")
FLAT = FeeSchedule(model="PER_CONTRACT", rate="0.013", version="flat-test")


def config(**overrides) -> EvaluationConfig:
    values = dict(sizing="PROFIT_MAX", target_qty="1000", fee_schedules={Venue.KALSHI: KALSHI, Venue.POLYMARKET: POLYMARKET})
    return EvaluationConfig(**{**values, **overrides})


def evaluate(kalshi_asks, polymarket_asks, *, min_size="5", as_of=None, **overrides):
    return evaluate_direction(
        direction=A,
        kalshi_book=make_book(Venue.KALSHI, Outcome.YES, asks=kalshi_asks, min_size="0.01"),
        polymarket_book=make_book(Venue.POLYMARKET, Outcome.NO, asks=polymarket_asks, min_size=min_size),
        verdict=make_verdict(),
        config=config(**overrides),
        as_of=as_of,
    )


# ---- fee curves, checked against the venues' own published examples ------------------------------


def test_kalshi_fee_matches_the_venues_worked_example():
    # docs.kalshi.com "Fee Rounding": a buy with $0.055 of revenue has a model fee of $0.00363825,
    # a trade fee of $0.003639, and - for a member on a $0.01 balance grid - a rounding fee of $0.001361.
    fee = KALSHI_VIA_FCM.fee_for_fill(price=D("0.055"), qty=D("1"))

    assert KALSHI_VIA_FCM.unit_fee(D("0.055")) == D("0.00363825")
    assert fee == D("0.003639")
    assert KALSHI_VIA_FCM.order_adjustment(cost=D("0.055"), fees=fee) == D("0.001361")
    assert D("0.055") + fee + KALSHI_VIA_FCM.order_adjustment(cost=D("0.055"), fees=fee) == D("0.06")


@pytest.mark.parametrize(("price", "fee"), [("0.01", "0.0099"), ("0.30", "0.21"), ("0.50", "0.25"), ("0.70", "0.21"), ("0.99", "0.0099")])
def test_polymarket_fee_matches_the_venues_table(price, fee):
    # docs.polymarket.com "Fees": 100 shares at rate 0.01 (the table prints these to two decimals).
    assert POLYMARKET.fee_for_fill(price=D(price), qty=D("100")) == D(fee)


def test_polymarket_fee_rounds_to_five_decimals():
    assert POLYMARKET.fee_for_fill(price=D("0.977"), qty=D("224.07")) == D("0.05035")  # 0.0503508...
    assert POLYMARKET.fee_for_fill(price=D("0.001"), qty=D("0.01")) == D("0")  # too small to charge


def test_flat_schedule_has_no_rounding():
    assert FLAT.fee_for_fill(price=D("0.44"), qty=D("60")) == D("0.780")
    assert FLAT.order_adjustment(cost=D("26.40"), fees=D("0.780")) == D("0")


def test_charge_step_must_be_a_power_of_ten():
    with pytest.raises(ValueError, match="power of ten"):
        FeeSchedule(model="QUADRATIC", rate="0.07", order_charge_step="0.0005", version="x")


def test_leg_fee_is_every_fills_fee_plus_the_order_rounding():
    result = evaluate([("0.02", "224.07"), ("0.03", "500")], [("0.977", "5000")])

    leg = result.details.kalshi_leg
    assert leg.cost == D("4.4814")
    assert [fill.fee for fill in leg.fills] == [D("0.307425")]  # 0.07 x 224.07 x 0.02 x 0.98, rounded up to 6 dp
    assert leg.fee_rounding == D("0.000075")  # brings 4.4814 + 0.307425 up to 4.7889
    assert leg.fee == D("0.3075") == result.kalshi_fee
    assert result.polymarket_fee == D("0.05035")
    assert result.net_profit == D("224.07") - D("4.4814") - D("218.91639") - D("0.3075") - D("0.05035")
    assert result.net_profit == D("0.31436")
    assert result.status is EvaluationStatus.PASS


# ---- profit-maximising size ----------------------------------------------------------------------


def test_size_stops_where_the_next_unit_stops_paying():
    # 0.02 + 0.977 leaves room after fees; the next Kalshi level, 0.03 + 0.977, does not.
    result = evaluate([("0.02", "224.07"), ("0.03", "500")], [("0.977", "5000")])

    assert result.position_qty == D("224.07")
    assert result.details.sizing == "PROFIT_MAX"
    assert result.reason_codes == ()  # buying less than the cap is not a shortfall


def test_size_walks_both_ladders_together():
    qty = profit_max_qty(
        make_book(Venue.KALSHI, Outcome.YES, asks=[("0.40", "30"), ("0.45", "100"), ("0.60", "500")]).asks,
        make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "50"), ("0.52", "40"), ("0.53", "500")]).asks,
        FLAT,
        FLAT,
        payout_per_pair=D("1"),
        cap=D("1000"),
    )

    # 30 @ 0.40+0.50, 20 @ 0.45+0.50, 40 @ 0.45+0.52 pay; 0.45+0.53 = 0.98 plus 0.026 of fees does not.
    assert qty == D("90")


def test_size_is_capped():
    result = evaluate([("0.40", "5000")], [("0.50", "5000")], target_qty="250")

    assert result.position_qty == D("250")
    assert result.status is EvaluationStatus.PASS


def test_nothing_worth_buying_is_priced_at_the_minimum_order():
    # Gross spread 0.004 per pair, but fees take about 0.019 of it.
    result = evaluate([("0.498", "500")], [("0.498", "500")])

    assert result.gross_spread == D("0.004")
    assert result.status is EvaluationStatus.NO_NET_PROFIT_AFTER_FEES
    assert result.position_qty == D("5")  # the smallest order, to show by how much it loses
    assert result.net_profit < 0
    assert result.reason_codes == (ReasonCode.NET_PROFIT_NOT_POSITIVE,)


def test_profitable_size_below_the_minimum_order_is_not_executable():
    result = evaluate([("0.40", "3"), ("0.70", "500")], [("0.50", "500")])

    assert result.status is EvaluationStatus.INSUFFICIENT_DEPTH
    assert result.reason_codes == (ReasonCode.BELOW_MIN_ORDER_SIZE,)
    assert result.position_qty is None


def test_sample_keeps_its_result_when_sized_for_profit_with_the_same_cap():
    fixture = load_fixture(FIXTURE_PATH).fixture
    books = fixture.books()

    def run(**changes):
        return evaluate_direction(
            direction=A,
            kalshi_book=books[(Venue.KALSHI, Outcome.YES)],
            polymarket_book=books[(Venue.POLYMARKET, Outcome.NO)],
            verdict=fixture.verdict,
            config=fixture.evaluation_config.model_copy(update=changes),
        )

    capped = run(sizing="PROFIT_MAX")  # cap 100, as in the design document's example
    uncapped = run(sizing="PROFIT_MAX", target_qty=D("1000"))

    assert (capped.position_qty, capped.net_profit) == (D("100"), D("2.20"))
    # Without the cap the second Kalshi level (0.47) is worth taking in full, the third (0.49) is not.
    assert (uncapped.position_qty, uncapped.net_profit) == (D("140"), D("2.36"))


# ---- fresh books ---------------------------------------------------------------------------------


def test_book_older_than_the_limit_is_stale():
    result = evaluate([("0.40", "500")], [("0.50", "500")], as_of=T0 + timedelta(seconds=45), max_book_age_seconds=30)

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reason_codes == (ReasonCode.STALE_BOOK_KALSHI, ReasonCode.STALE_BOOK_POLYMARKET)
    assert result.gross_spread is None
    assert {s.stage: s.outcome for s in result.details.stages}[Stage.BOOKS] is StageOutcome.FAILED


def test_books_read_too_far_apart_are_not_priced_together():
    result = evaluate_direction(
        direction=A,
        kalshi_book=make_book(Venue.KALSHI, Outcome.YES, asks=[("0.40", "500")]),
        polymarket_book=make_book(Venue.POLYMARKET, Outcome.NO, asks=[("0.50", "500")]).model_copy(update={"captured_at": T0 + timedelta(seconds=20)}),
        verdict=make_verdict(),
        config=config(max_venue_skew_seconds=15),
        as_of=T0 + timedelta(seconds=21),
    )

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reason_codes == (ReasonCode.VENUE_TIME_SKEW,)


def test_fresh_books_pass_the_age_checks():
    result = evaluate([("0.40", "500")], [("0.50", "500")], as_of=T0 + timedelta(seconds=5), max_book_age_seconds=30, max_venue_skew_seconds=15)

    assert result.status is EvaluationStatus.PASS


def test_early_stop_stores_no_fee_schedule():
    result = evaluate([("0.60", "500")], [("0.50", "500")])  # no gross spread: fees never come into it

    assert result.status is EvaluationStatus.NO_POSITIVE_GROSS_SPREAD
    assert result.details.kalshi_leg.fee_schedule is None
