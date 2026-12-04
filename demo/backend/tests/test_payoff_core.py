"""
Unit tests for arbscan.payoff.core. Every expected number below was computed by hand.
Run from demo/backend/:  uv run pytest -q tests/test_payoff_core.py
"""
from decimal import Decimal as D

import pytest

from arbscan.payoff.core import (
    DataError, clean_asks, evaluate_direction, evaluate_pair, leg_from_snapshot,
    make_fee_fn, walk_book,
)

NO_FEE = {"type": "none"}


def snap(asks_yes, asks_no, fee=NO_FEE, **extra):
    s = {"platform": "x", "market_id": "m", "asks_yes": asks_yes, "asks_no": asks_no,
         "fee": fee}
    s.update(extra)
    return s


# ---------------------------------------------------------------- walk_book
def test_walk_book_two_levels():
    w = walk_book([(D("0.40"), D(100)), (D("0.42"), D(250))], 150)
    assert w.cost == D("61.00")            # 100*0.40 + 50*0.42
    assert w.filled == 150 and not w.exhausted
    assert w.avg_price == D("61") / D(150)
    assert len(w.fills) == 2


def test_walk_book_exhausted():
    w = walk_book([(D("0.40"), D(100)), (D("0.42"), D(250))], 400)
    assert w.filled == 350 and w.exhausted


def test_clean_asks_resorts_and_drops_zero_size():
    asks, warns = clean_asks([[0.42, 5], [0.40, 3], [0.41, 0]])
    assert asks == [(D("0.40"), D(3)), (D("0.42"), D(5))]
    assert len(warns) == 2


def test_clean_asks_rejects_bad_price():
    with pytest.raises(DataError):
        clean_asks([[1.2, 5]])


# ---------------------------------------------------------------- fees
def test_kalshi_style_fee_rounds_up_to_cent():
    fee = make_fee_fn({"type": "quadratic", "params": {"multiplier": 1}})
    # 0.07 * 60 * 0.4 * 0.6 = 1.008 -> 1.01
    assert fee([(D("0.40"), D(60))]) == D("1.01")


def test_quadratic_multiplier_zero_means_zero_fee():
    fee = make_fee_fn({"type": "quadratic", "params": {"multiplier": 0}})
    assert fee([(D("0.40"), D(60))]) == 0


def test_polymarket_fee_formula():
    fee = make_fee_fn({"type": "polymarket", "params": {"rate": 0.07, "exponent": 1}})
    # 0.07 * 60 * 0.55 * 0.45 = 1.0395
    assert fee([(D("0.55"), D(60))]) == D("1.0395")


def test_polymarket_fee_disabled():
    fee = make_fee_fn({"type": "polymarket", "params": {"enabled": False, "rate": 0.07}})
    assert fee([(D("0.55"), D(60))]) == 0


def test_missing_or_unknown_fee_is_an_error_not_zero():
    with pytest.raises(DataError):
        make_fee_fn(None)
    with pytest.raises(DataError):
        make_fee_fn({"type": "mystery_fees"})


# ---------------------------------------------------------------- one direction
def test_simple_arbitrage_depth_limited():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 60]]), "NO")
    r = evaluate_direction(a, b)
    assert r.status == "arbitrage"
    assert r.quantity == 60
    assert r.cost_a == D("24.00") and r.cost_b == D("33.00")
    assert r.gross_profit == D("3.00") and r.net_profit == D("3.00")
    assert r.net_return == D("3") / D("57")
    assert r.limiting_factor == "depth_b"
    assert r.stage0_edge_per_unit == D("0.05")


def test_arbitrage_with_kalshi_style_fee_on_leg_a():
    fee = {"type": "quadratic", "params": {"multiplier": 1}}
    a = leg_from_snapshot(snap([[0.40, 100]], [], fee=fee), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 60]]), "NO")
    r = evaluate_direction(a, b)
    assert r.quantity == 60
    assert r.fee_a == D("1.01") and r.fee_b == 0
    assert r.net_profit == D("1.99")                    # 3.00 - 1.01
    assert r.net_return == D("1.99") / D("58.01")       # outlay = 57 + 1.01


def test_no_arbitrage_when_prices_sum_above_one():
    a = leg_from_snapshot(snap([[0.55, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.50, 100]]), "NO")
    r = evaluate_direction(a, b)
    assert r.status == "no_arbitrage" and r.quantity == 0
    assert r.stage0_edge_per_unit == D("-0.05")


def test_fee_wipes_out_a_positive_price_edge():
    fee = {"type": "quadratic", "params": {"multiplier": 1}}
    a = leg_from_snapshot(snap([[0.49, 100]], [], fee=fee), "YES")
    b = leg_from_snapshot(snap([], [[0.50, 100]], fee=fee), "NO")
    r = evaluate_direction(a, b)
    assert r.stage0_edge_per_unit == D("0.01")          # looks profitable at the top
    assert r.status == "no_arbitrage"                   # but fees (~0.0175 each) kill it


def test_stops_when_marginal_edge_turns_negative():
    a = leg_from_snapshot(snap([[0.40, 50], [0.44, 50], [0.46, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 200]]), "NO")
    r = evaluate_direction(a, b)
    # edges: 0.05 (50 units), 0.01 (50 units), -0.01 (not taken)
    assert r.quantity == 100
    assert r.net_profit == D("3.00")                    # 50*0.05 + 50*0.01
    assert r.limiting_factor == "edge_exhausted"
    assert r.avg_price_a == D("0.42")


def test_capital_limit():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 100]]), "NO")
    r = evaluate_direction(a, b, max_capital=D("47.5"))
    assert r.quantity == 50                             # 0.95 * 50 = 47.5
    assert r.net_profit == D("2.50")
    assert r.limiting_factor == "capital"


def test_max_qty_limit():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 100]]), "NO")
    r = evaluate_direction(a, b, max_qty=30)
    assert r.quantity == 30 and r.limiting_factor == "max_qty"


def test_below_minimum_order_size():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 3]], min_order_size=5), "NO")
    r = evaluate_direction(a, b)
    assert r.status == "below_min_order_size" and r.quantity == 0


def test_empty_book_side():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES")
    b = leg_from_snapshot(snap([], []), "NO")
    r = evaluate_direction(a, b)
    assert r.status == "empty_book"


def test_depth_haircut_scales_sizes():
    a = leg_from_snapshot(snap([[0.40, 100]], []), "YES", depth_haircut=0.5)
    b = leg_from_snapshot(snap([], [[0.55, 60]]), "NO", depth_haircut=0.5)
    r = evaluate_direction(a, b)
    assert r.quantity == 30


def test_truncated_book_warning_when_all_depth_used():
    a = leg_from_snapshot(snap([[0.40, 100]], [], book_truncated=True), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 100]]), "NO")
    r = evaluate_direction(a, b)
    assert any("book_truncated_a" in w for w in r.warnings)


def test_annualized_return_and_lockup():
    a = leg_from_snapshot(snap([[0.40, 100]], [], end_time_utc="2026-12-31T00:00:00Z"), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 100]], end_time_utc="2026-12-31T00:00:00Z"), "NO")
    r = evaluate_direction(a, b, as_of="2026-12-01T00:00:00Z")
    assert r.lockup_days == 30
    assert r.annualized_return == (D("5") / D("95")) * D(365) / D(30)


def test_stale_book_flag_only():
    a = leg_from_snapshot(snap([[0.40, 100]], [], fetched_at_utc="2026-12-01T00:00:00Z"), "YES")
    b = leg_from_snapshot(snap([], [[0.55, 100]], fetched_at_utc="2026-12-01T00:00:50Z"), "NO")
    r = evaluate_direction(a, b, as_of="2026-12-01T00:01:00Z", max_book_age_seconds=30)
    assert r.status == "arbitrage"                      # flagged, not rejected
    assert any("stale_book_a" in w for w in r.warnings)
    assert not any("stale_book_b" in w for w in r.warnings)


def test_objective_net_return_prefers_better_margin_over_size():
    # level 1: edge 0.10 on 10 units; level 2: edge 0.01 on 1000 units
    a = leg_from_snapshot(snap([[0.40, 10], [0.49, 1000]], []), "YES")
    b = leg_from_snapshot(snap([], [[0.50, 2000]]), "NO")
    by_profit = evaluate_direction(a, b, objective="net_profit")
    by_return = evaluate_direction(a, b, objective="net_return")
    assert by_profit.quantity == 1010
    assert by_return.quantity == 10
    assert by_return.net_return > by_profit.net_return


# ---------------------------------------------------------------- pairs
def test_pair_picks_the_better_direction_same_alignment():
    A = snap([[0.40, 100]], [[0.62, 100]])   # A: YES 0.40, NO 0.62
    B = snap([[0.45, 100]], [[0.55, 60]])    # B: YES 0.45, NO 0.55
    r = evaluate_pair(A, B, "same", pair_id="P1")
    assert r.is_arbitrage and r.best.direction == "YES@A+NO@B"
    assert r.best.quantity == 60
    assert len(r.directions) == 2
    assert r.to_dict()["best_direction"] == "YES@A+NO@B"


def test_pair_inverted_alignment_buys_the_same_side_on_both():
    A = snap([[0.30, 100]], [[0.75, 100]])
    B = snap([[0.60, 100]], [[0.45, 100]])
    r = evaluate_pair(A, B, "inverted")
    assert r.best.direction == "YES@A+YES@B"
    assert r.best.stage0_edge_per_unit == D("0.10")
    assert r.best.net_profit == D("10.00")


def test_pair_with_missing_fee_returns_insufficient_data():
    A = {"platform": "x", "market_id": "m", "asks_yes": [[0.4, 10]], "asks_no": [[0.6, 10]]}
    r = evaluate_pair(A, A, "same")
    assert r.status == "insufficient_data" and "fee" in r.reason


def test_pair_no_arbitrage():
    A = snap([[0.55, 100]], [[0.55, 100]])
    r = evaluate_pair(A, A, "same")
    assert r.status == "no_arbitrage" and r.best is None


def test_adapter_accepts_kalshi_flat_names():
    kalshi = {
        "venue": "kalshi", "market_id": "K1", "close_time_utc": "2027-01-01T00:00:00Z",
        "fetched_at_utc": "2026-12-01T00:00:00+00:00",
        "asks_yes": [[0.40, 100]], "asks_no": [[0.63, 100]],
        "fee_type": "quadratic", "fee_multiplier": 1,
    }
    other = snap([[0.50, 100]], [[0.55, 100]], platform="polymarket")
    leg = leg_from_snapshot(kalshi, "YES")
    assert leg.platform == "kalshi" and leg.end_time is not None
    r = evaluate_pair(kalshi, other, "same", as_of="2026-12-01T00:00:00Z")
    assert r.status in ("arbitrage", "no_arbitrage")


def test_deterministic_same_input_same_output():
    A = snap([[0.40, 100], [0.43, 80]], [[0.62, 100]])
    B = snap([[0.45, 100]], [[0.55, 60], [0.56, 90]])
    assert evaluate_pair(A, B).to_dict() == evaluate_pair(A, B).to_dict()


def test_invariants_hold_across_a_grid():
    for pa in ("0.30", "0.40", "0.48"):
        for pb in ("0.45", "0.52", "0.60"):
            A = snap([[pa, 40], ["0.50", 60]], [])
            B = snap([], [[pb, 70], ["0.62", 50]])
            r = evaluate_pair(A, B, "same")
            for d in r.directions:
                if d.status == "arbitrage":
                    assert d.net_profit <= d.gross_profit
                    assert d.quantity <= min(D(100), D(120))
                    assert d.net_profit > 0
