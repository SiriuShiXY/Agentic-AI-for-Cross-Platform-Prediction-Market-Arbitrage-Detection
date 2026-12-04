"""Past arbitrages from price history: reading the venues, lining them up, pricing, episodes.

Polymarket's real quotes from the order-book archive are covered in test_replay; here they appear
as given inputs, next to the midpoint estimate used where the archive has no hour.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from arbscan import history
from arbscan.contracts import FeeSchedule
from arbscan.history import A, B, DATA_GAP, GONE, Estimator, Fill, FillMark, Mid, Point, QuoteBar
from arbscan.venues import kalshi, polymarket

D = Decimal
SAMPLES = Path(__file__).parent / "samples"
T0 = datetime(2026, 11, 30, 13, 0, 0, tzinfo=timezone.utc)

KALSHI = FeeSchedule(model="QUADRATIC", rate="0.07", fill_fee_places=6, fill_fee_rounding="UP", order_charge_step="0.0001", version="kalshi-test")
POLYMARKET = FeeSchedule(model="QUADRATIC", rate="0.01", fill_fee_places=5, fill_fee_rounding="HALF_UP", version="polymarket-test")


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def bar(end_minute: int, bid: str | None, ask: str | None, *, bid_low: str | None = None, ask_high: str | None = None) -> QuoteBar:
    """A Kalshi minute ending at T0 + end_minute, with the quote it closed on and (optionally) its extremes."""
    low, high = bid_low or bid, ask_high or ask
    return QuoteBar(
        end=at(end_minute), bid_low=None if low is None else D(low), bid_close=None if bid is None else D(bid),
        ask_high=None if high is None else D(high), ask_close=None if ask is None else D(ask),
    )  # fmt: skip


def mid(minute: int, price: str, seconds: int = 60) -> Mid:
    return Mid(at=at(minute), seconds=seconds, price=D(price))


def point(minute: int, mid_price: str, *, bid: str | None = "0.94", ask: str | None = "0.95", half: str | None = "0.0005", seconds: int = 60, fills: FillMark | None = None) -> Point:
    return Point(
        at=at(minute), seconds=seconds, kalshi_yes_bid=None if bid is None else D(bid), kalshi_yes_ask=None if ask is None else D(ask),
        polymarket_yes_mid=D(mid_price), polymarket_half_spread=None if half is None else D(half), fills=fills,
    )  # fmt: skip


def real_point(minute: int, bid: str | None, ask: str | None, *, bid_size: str | None = "500", ask_size: str | None = "500") -> Point:
    """An interval the order-book archive covers: Polymarket's real worst bid and ask, with the size at its best prices."""
    return Point(
        at=at(minute), seconds=60, kalshi_yes_bid=D("0.94"), kalshi_yes_ask=D("0.95"), polymarket_yes_mid=None, real=True,
        polymarket_yes_bid=None if bid is None else D(bid), polymarket_yes_ask=None if ask is None else D(ask),
        polymarket_yes_bid_size=None if bid_size is None else D(bid_size), polymarket_yes_ask_size=None if ask_size is None else D(ask_size),
    )  # fmt: skip


def estimator(qty: str = "100") -> Estimator:
    return Estimator(notional_qty=D(qty), kalshi_fees=KALSHI, polymarket_fees=POLYMARKET)


# ---- reading the venues (recorded responses) -----------------------------------------------------


def test_kalshi_candles_become_quote_bars():
    recorded = sample("kalshi_candlesticks.json")

    bars = kalshi.quote_bars(recorded["candlesticks"])

    # Six candles for fifteen minutes: Kalshi only reports a minute in which something changed.
    assert [bar.end for bar in bars] == [at(-5), at(-4), at(-3), at(-2), at(3), at(8)]
    assert {(bar.bid_low, bar.bid_close, bar.ask_high, bar.ask_close) for bar in bars} == {(D("0.9400"), D("0.9400"), D("0.9500"), D("0.9500"))}


def test_kalshi_candles_read_twice_are_one_bar_each():
    recorded = sample("kalshi_candlesticks.json")

    # Consecutive requests both return the minute they share.
    assert kalshi.quote_bars([*recorded["candlesticks"], *recorded["candlesticks"][-2:]]) == kalshi.quote_bars(recorded["candlesticks"])


def test_kalshi_empty_side_is_no_quote():
    [bar] = kalshi.quote_bars(sample("kalshi_candlesticks.json")["empty_bid_side"])

    # The venue reports 0.0000 for a side with no orders; that is not a price anyone can trade at.
    assert (bar.bid_low, bar.bid_close) == (None, None)
    assert (bar.ask_high, bar.ask_close) == (D("0.0100"), D("0.0100"))


def test_polymarket_price_points_become_midpoints():
    recorded = sample("polymarket_price_history.json")

    fine = polymarket.mids(recorded["one_minute"]["data"], 60)
    coarse = polymarket.mids(recorded["five_minute"]["data"], 300)

    # The series ends with the latest raw tick (resolution_seconds 0), which belongs to no interval.
    assert [m.at for m in fine] == [at(minute) for minute in range(10)]
    assert {m.price for m in fine} == {D("0.9605")} and {m.seconds for m in fine} == {60}
    assert [(m.at, m.seconds) for m in coarse] == [(at(-10), 300), (at(-5), 300), (at(0), 300), (at(5), 300)]
    assert polymarket.mids(recorded["terminal"], 60)[-1].seconds == 60 and len(polymarket.mids(recorded["terminal"], 60)) == 1


def test_polymarket_fills_are_expressed_on_the_yes_book():
    recorded = sample("polymarket_trades.json")
    tokens = recorded["tokens"]

    fills = polymarket.fills(recorded["data"], yes_token=tokens["YES"], no_token=tokens["NO"])

    assert len(fills) == len(recorded["data"]) and fills == sorted(fills, key=lambda fill: fill.at)
    by_kind = {(row["side"], row["outcome"]): fill for row, fill in zip(sorted(recorded["data"], key=lambda r: r["timestamp"]), fills, strict=True)}
    # A taker who bought YES paid the YES ask; one who sold YES hit the YES bid.
    assert (by_kind[("BUY", "Yes")].side, by_kind[("BUY", "Yes")].yes_price) == ("ASK", D("0.9609999962"))
    assert (by_kind[("SELL", "Yes")].side, by_kind[("SELL", "Yes")].yes_price) == ("BID", D("0.96"))
    # A taker who bought NO at 0.04 took a NO ask - the same resting order as a YES bid at 0.96.
    assert (by_kind[("BUY", "No")].side, by_kind[("BUY", "No")].yes_price) == ("BID", D("0.96"))


def test_polymarket_fill_conversion_covers_selling_no_and_skips_what_it_cannot_place():
    rows = [
        {"token_id": "NO", "side": "SELL", "price": 0.04, "size": 10, "timestamp": 1796043700},  # hits a NO bid = a YES ask at 0.96
        {"token_id": "OTHER", "side": "BUY", "price": 0.5, "size": 10, "timestamp": 1796043700},
        {"token_id": "YES", "side": "BUY", "price": 1.0, "size": 10, "timestamp": 1796043700},
        {"token_id": "YES", "side": "BUY", "price": 0.5, "size": 0, "timestamp": 1796043700},
    ]

    [fill] = polymarket.fills(rows, yes_token="YES", no_token="NO")

    assert (fill.side, fill.yes_price, fill.size) == ("ASK", D("0.96"), D("10"))


# ---- lining the venues up ------------------------------------------------------------------------


def test_fine_samples_win_and_coarse_ones_fill_the_rest():
    fine = [mid(10, "0.50"), mid(11, "0.51"), mid(14, "0.52")]
    coarse = [mid(0, "0.40", 300), mid(5, "0.41", 300), mid(10, "0.42", 300), mid(15, "0.43", 300)]

    merged = history.merge_grains(fine, coarse)

    # The 10:00-15:00 five-minute sample is dropped: one-minute samples exist inside it.
    assert [(m.at, m.seconds) for m in merged] == [(at(0), 300), (at(5), 300), (at(10), 60), (at(11), 60), (at(14), 60), (at(15), 300)]


def test_a_quote_stands_until_the_next_bar():
    bars = [bar(-5, "0.40", "0.42"), bar(3, "0.41", "0.43")]

    points = history.align(bars, [mid(0, "0.50"), mid(1, "0.50"), mid(2, "0.50"), mid(3, "0.50")])

    assert [(p.kalshi_yes_bid, p.kalshi_yes_ask) for p in points[:2]] == [(D("0.40"), D("0.42"))] * 2
    # The minute 2-3 holds the bar that ended at 3: both the standing quote and the new one count, worst kept.
    assert (points[2].kalshi_yes_bid, points[2].kalshi_yes_ask) == (D("0.40"), D("0.43"))
    assert (points[3].kalshi_yes_bid, points[3].kalshi_yes_ask) == (D("0.41"), D("0.43"))


def test_the_worst_kalshi_quote_of_the_interval_is_kept():
    bars = [bar(0, "0.40", "0.42"), bar(2, "0.40", "0.42", bid_low="0.38", ask_high="0.45"), bar(4, "0.41", "0.42")]

    [five_minutes] = history.align(bars, [mid(0, "0.50", 300)])

    # Wherever inside the five minutes Polymarket took its sample, Kalshi was never worse than this.
    assert (five_minutes.kalshi_yes_bid, five_minutes.kalshi_yes_ask) == (D("0.38"), D("0.45"))


def test_an_empty_kalshi_side_during_the_interval_leaves_no_quote():
    bars = [bar(0, "0.40", "0.42"), bar(1, None, "0.42")]

    [first] = history.align(bars, [mid(0, "0.50")])

    assert first.kalshi_yes_bid is None and first.kalshi_yes_ask == D("0.42")


def test_intervals_before_the_first_kalshi_bar_are_dropped():
    points = history.align([bar(2, "0.40", "0.42")], [mid(0, "0.50"), mid(1, "0.50"), mid(2, "0.50")])

    assert [p.at for p in points] == [at(2)]


def test_fills_are_summarised_per_interval():
    mids = [mid(0, "0.50"), mid(1, "0.50")]
    fills = [
        Fill(at=at(0.2), side="ASK", yes_price=D("0.52"), size=D("10")),
        Fill(at=at(0.5), side="ASK", yes_price=D("0.51"), size=D("7")),
        Fill(at=at(0.6), side="ASK", yes_price=D("0.51"), size=D("5")),
        Fill(at=at(0.9), side="BID", yes_price=D("0.49"), size=D("3")),
        Fill(at=at(5), side="BID", yes_price=D("0.10"), size=D("1")),  # outside both intervals
    ]

    marks = history.fill_marks(mids, fills)

    assert set(marks) == {at(0)}
    mark = marks[at(0)]
    assert (mark.yes_ask, mark.yes_ask_size) == (D("0.51"), D("12"))  # the lowest ask a taker paid, and the size traded there
    assert (mark.yes_bid, mark.yes_bid_size) == (D("0.49"), D("3"))
    assert mark.distance == D("0.01")  # distances 0.02, 0.01, 0.01, 0.01 from the midpoint


# ---- the half spread, measured from fills --------------------------------------------------------


def with_distance(minute: int, distance: str | None) -> Point:
    return point(minute, "0.50", half=None, fills=None if distance is None else FillMark(distance=D(distance)))


def test_half_spread_follows_the_fills_nearest_in_time():
    # Fills 0.005 from the midpoint for the first thirty intervals, 0.0005 for the next thirty: the tick changed.
    points = [with_distance(minute, "0.005" if minute < 30 else "0.0005") for minute in range(60)]

    measured = history.with_half_spreads(points, fallback=None)

    assert measured[0].polymarket_half_spread == D("0.005")
    assert measured[-1].polymarket_half_spread == D("0.0005")
    # The switch happens where the nearer fills change, not at some fixed lag behind it.
    assert [p.polymarket_half_spread for p in measured[28:32]] == [D("0.005"), D("0.005"), D("0.0005"), D("0.0005")]


def test_intervals_without_fills_take_the_spread_of_those_around_them():
    points = [with_distance(minute, "0.003" if minute % 10 == 0 else None) for minute in range(100)]

    measured = history.with_half_spreads(points, fallback=None)

    assert {p.polymarket_half_spread for p in measured} == {D("0.003")}


def test_half_spread_is_rounded_up_to_the_price_grid_and_never_below_half_a_tick():
    noisy = history.with_half_spreads([with_distance(minute, "0.00212") for minute in range(10)], fallback=None)
    tiny = history.with_half_spreads([with_distance(minute, "-0.001") for minute in range(10)], fallback=None)

    assert {p.polymarket_half_spread for p in noisy} == {D("0.0025")}
    assert {p.polymarket_half_spread for p in tiny} == {D("0.0005")}


def test_a_market_that_hardly_traded_uses_the_fallback_spread():
    points = [with_distance(minute, "0.02" if minute < 3 else None) for minute in range(20)]

    assert {p.polymarket_half_spread for p in history.with_half_spreads(points, fallback=D("0.0105"))} == {D("0.0105")}
    assert {p.polymarket_half_spread for p in history.with_half_spreads(points, fallback=None)} == {None}


# ---- pricing one interval ------------------------------------------------------------------------


def test_estimate_of_the_recorded_moment():
    # 2026-11-30 13:00 UTC: Kalshi YES 0.94 / 0.95, Polymarket YES 0.960 / 0.961 (midpoint 0.9605, half spread 0.0005).
    estimate = estimator().estimate(point(0, "0.9605"), A)

    assert (estimate.kalshi_ask, estimate.polymarket_ask) == (D("0.95"), D("0.0400"))
    assert estimate.gross_spread == D("0.0100")
    # Fees for 100 contracts: Kalshi 0.07 x 100 x 0.95 x 0.05 = 0.3325, Polymarket 0.01 x 100 x 0.04 x 0.96 = 0.0384.
    assert estimate.fees == D("0.3325") + D("0.03840")
    assert estimate.net_profit == D("100") - D("95") - D("4") - D("0.3325") - D("0.0384") == D("0.6291")


def test_the_other_direction_buys_kalshi_no_and_polymarket_yes():
    estimate = estimator().estimate(point(0, "0.9605"), B)

    assert (estimate.kalshi_ask, estimate.polymarket_ask) == (D("0.06"), D("0.9610"))  # 1 - Kalshi's YES bid; midpoint + half spread
    assert estimate.gross_spread == D("-0.0210") and estimate.net_profit < 0


@pytest.mark.parametrize(
    ("changes", "direction"),
    [
        ({"ask": None}, A),  # nothing offered on Kalshi
        ({"bid": None}, B),
        ({"half": None}, A),  # Polymarket's spread unknown
        ({"half": "0.05"}, B),  # the estimated ask would be 1.0105: nothing to buy below the payout
    ],
)
def test_no_estimate_without_something_to_buy_on_both_venues(changes, direction):
    assert estimator().estimate(point(0, "0.9605", **changes), direction) is None


def test_fees_follow_the_notional():
    small, large = estimator("10").estimate(point(0, "0.9605"), A), estimator("1000").estimate(point(0, "0.9605"), A)

    assert large.net_profit == D("6.291")
    # Not a tenth of the 100-contract figure: Kalshi rounds the order (9.5 + 0.03325) up to its 0.0001 grid.
    assert small.fees == D("0.0333") + D("0.00384")
    assert small.net_profit == D("0.06286")


# ---- pricing an interval the archive covers: real quotes -----------------------------------------


def test_real_quotes_are_priced_as_they_are():
    estimate = estimator().estimate(real_point(0, "0.96", "0.961"), A)  # buying NO costs 1 - the real YES bid

    assert (estimate.kalshi_ask, estimate.polymarket_ask, estimate.real) == (D("0.95"), D("0.04"), True)
    assert (estimate.qty, estimate.net_profit) == (D("100"), D("0.6291"))
    other = estimator().estimate(real_point(0, "0.96", "0.961"), B)  # buying YES costs the real YES ask
    assert (other.kalshi_ask, other.polymarket_ask, other.gross_spread) == (D("0.06"), D("0.961"), D("-0.021"))


def test_the_midpoint_plays_no_part_once_real_quotes_exist():
    # A wide real book: bid 0.90, ask 0.99. Its midpoint, 0.945, would suggest NO at about 0.06; it really costs 0.10.
    wide = Point(
        at=at(0), seconds=60, kalshi_yes_bid=D("0.94"), kalshi_yes_ask=D("0.95"), polymarket_yes_mid=D("0.945"), polymarket_half_spread=D("0.005"),
        real=True, polymarket_yes_bid=D("0.90"), polymarket_yes_ask=D("0.99"), polymarket_yes_bid_size=D("500"), polymarket_yes_ask_size=D("500"),
    )  # fmt: skip

    estimate = estimator().estimate(wide, A)

    assert estimate.polymarket_ask == D("0.10") and estimate.gross_spread == D("-0.05") and estimate.net_profit < 0


def test_size_is_what_really_stood_at_polymarkets_best_price():
    estimate = estimator().estimate(real_point(0, "0.96", "0.961", bid_size="37.509"), A)

    assert estimate.qty == D("37.50")  # whole hundredths of a contract, never more than was there
    # 37.5 x (1 - 0.95 - 0.04) = 0.375, less Kalshi 0.1247 (0.124688 rounded up with the order) and Polymarket 0.0144.
    assert (estimate.fees, estimate.net_profit) == (D("0.1247") + D("0.01440"), D("0.2359"))
    assert estimator().estimate(real_point(0, "0.96", "0.961", bid_size="25000"), A).qty == D("100")  # never more than the notional


def test_an_unknown_size_is_priced_at_the_notional():
    assert estimator().estimate(real_point(0, "0.96", "0.961", bid_size=None), A).qty == D("100")


def test_less_than_a_minimum_order_is_nothing_to_trade():
    thin = real_point(0, "0.96", "0.961", bid_size="3")  # Polymarket takes no order under 5 shares

    estimate = estimator().estimate(thin, A)

    assert estimate.edge > 0 and (estimate.qty, estimate.net_profit) == (D("0"), D("0"))
    assert history.episodes([thin, real_point(1, "0.96", "0.961", bid_size="3")], A, estimator()) == []


def test_a_one_sided_real_book_prices_only_the_side_it_has():
    no_bids = real_point(0, None, "0.961")

    assert estimator().estimate(no_bids, A) is None  # nobody bids for YES, so nobody offers NO
    assert estimator().estimate(no_bids, B) is not None


def test_real_intervals_replace_estimated_ones_where_both_exist():
    real = [real_point(5, "0.96", "0.961"), real_point(6, "0.96", "0.961")]
    estimated = [point(0, ARB, seconds=300), point(5, ARB, seconds=300), point(7, ARB), point(10, ARB)]

    merged = history.merge_points(real, estimated)

    # The five-minute estimate of 5-10 overlaps real minutes and goes; the stretches without real quotes stay.
    assert [(p.at, p.seconds, p.real) for p in merged] == [(at(0), 300, False), (at(5), 60, True), (at(6), 60, True), (at(7), 60, False), (at(10), 60, False)]


def test_an_episode_says_what_polymarkets_side_rests_on():
    arb = lambda minute: real_point(minute, "0.96", "0.961")  # noqa: E731
    end = point(3, NONE)

    [all_real] = history.episodes([arb(0), arb(1), arb(2), end], A, estimator())
    [mixed] = history.episodes([arb(0), arb(1), point(2, ARB), end], A, estimator())
    [estimated] = history.episodes([point(0, ARB), point(1, ARB), point(2, ARB), end], A, estimator())

    assert (all_real.real_intervals, all_real.quotes) == (3, history.REAL)
    assert (mixed.real_intervals, mixed.quotes) == (2, history.MIXED)
    assert (estimated.real_intervals, estimated.quotes) == (0, history.ESTIMATED)


def test_the_peak_carries_the_size_it_was_priced_for():
    points = [real_point(0, "0.96", "0.961", bid_size="40"), real_point(1, "0.97", "0.971", bid_size="12"), point(2, NONE)]

    [episode] = history.episodes(points, A, estimator())

    # The second minute has the better price but only 12 contracts of it (0.19661); the first earns more in all:
    # 40 x 0.01 = 0.40, less Kalshi 0.133 and Polymarket 0.01536.
    assert (episode.first_net_profit, episode.peak_net_profit, episode.peak_qty, episode.peak_at) == (D("0.25164"), D("0.25164"), D("40"), at(0))


def test_a_real_fill_is_priced_at_what_the_taker_paid():
    marks = FillMark(distance=D("0.0005"), yes_ask=D("0.961"), yes_ask_size=D("4"), yes_bid=D("0.96"), yes_bid_size=D("11938.48"))
    place = point(0, "0.9605", fills=marks)

    estimate, size = estimator().at_fill(place, A)  # buying NO at 1 - 0.96, the price takers really paid

    assert (estimate.polymarket_ask, estimate.net_profit, size) == (D("0.04"), D("0.6291"), D("11938.48"))
    assert estimator().at_fill(place, B)[0].net_profit < 0
    assert estimator().at_fill(point(0, "0.9605"), A) is None  # nothing traded in the interval


# ---- episodes ------------------------------------------------------------------------------------

ARB, NONE = "0.9605", "0.9400"  # Polymarket midpoints at which direction A does / does not pay against Kalshi's 0.95


def test_consecutive_positive_intervals_are_one_episode():
    points = [point(0, NONE), point(1, ARB), point(2, "0.9705"), point(3, ARB), point(4, NONE)]

    [episode] = history.episodes(points, A, estimator())

    assert (episode.started_at, episode.seen_until, episode.ended_at, episode.end_reason) == (at(1), at(4), at(4), GONE)
    assert (episode.intervals, episode.resolution_seconds, episode.duration) == (3, 60, timedelta(minutes=3))
    # At a midpoint of 0.9705 NO costs 0.03: 100 - 95 - 3 - 0.3325 - 0.0291.
    assert (episode.first_net_profit, episode.peak_net_profit, episode.peak_at) == (D("0.6291"), D("1.6384"), at(2))
    assert (episode.peak_kalshi_ask, episode.peak_polymarket_ask) == (D("0.95"), D("0.0300"))
    assert not episode.is_open and not episode.confirmed


def test_nothing_positive_no_episode():
    assert history.episodes([point(0, NONE), point(1, NONE)], A, estimator()) == []
    assert history.episodes([point(0, ARB), point(1, ARB)], B, estimator()) == []  # the other direction of the same prices


def test_an_episode_still_holding_at_the_end_stays_open():
    [episode] = history.episodes([point(0, NONE), point(1, ARB), point(2, ARB)], A, estimator())

    assert episode.is_open and episode.ended_at is None and episode.end_reason is None
    assert episode.duration == timedelta(minutes=2)


def test_a_missing_quote_ends_the_episode():
    first, second = history.episodes([point(0, ARB), point(1, ARB, ask=None), point(2, ARB)], A, estimator())

    # With nothing offered on Kalshi there is nothing to buy, whatever the prices say.
    assert (first.ended_at, first.end_reason) == (at(1), GONE)
    assert (second.started_at, second.is_open) == (at(2), True)


def test_a_short_hole_in_the_data_is_bridged():
    # Polymarket's one-minute series skips quiet minutes: nine minutes without a sample here.
    [episode] = history.episodes([point(0, ARB), point(1, ARB), point(10, ARB), point(11, NONE)], A, estimator())

    assert (episode.started_at, episode.ended_at, episode.intervals) == (at(0), at(11), 3)


def test_a_long_hole_ends_the_episode_at_its_last_sighting():
    first, second = history.episodes([point(0, ARB), point(1, ARB), point(30, ARB), point(31, NONE)], A, estimator())

    # Nothing is known about the 28 minutes in between, so they are not counted as an arbitrage.
    assert (first.ended_at, first.end_reason, first.duration) == (at(2), DATA_GAP, timedelta(minutes=2))
    assert (second.started_at, second.ended_at, second.end_reason) == (at(30), at(31), GONE)


def test_the_coarsest_interval_sets_the_resolution():
    [episode] = history.episodes([point(0, ARB, seconds=300), point(5, ARB), point(6, NONE)], A, estimator())

    assert (episode.resolution_seconds, episode.duration) == (300, timedelta(minutes=6))


def test_an_episode_is_confirmed_by_a_fill_at_an_arbitrage_price():
    at_arbitrage = FillMark(distance=D("0.0005"), yes_bid=D("0.96"), yes_bid_size=D("500"))  # NO really traded at 0.04
    elsewhere = FillMark(distance=D("0.0005"), yes_bid=D("0.93"), yes_bid_size=D("900"))  # NO at 0.07: no arbitrage at that price
    points = [point(0, ARB), point(1, ARB, fills=at_arbitrage), point(2, ARB, fills=elsewhere), point(3, ARB, fills=at_arbitrage), point(4, NONE)]

    [episode] = history.episodes(points, A, estimator())

    assert episode.confirmed
    assert (episode.fill_intervals, episode.fill_size) == (2, D("1000"))


def test_series_counts_too_little_depth_as_nothing():
    thin = real_point(0, "0.96", "0.961", bid_size="3")

    [slot] = history.series([thin], estimator(), start=at(0), end=at(30), bins=6)

    assert slot.net_profit[A] == D("0")  # the price was there, a minimum order was not


def test_order_of_input_does_not_matter():
    points = [point(0, NONE), point(1, ARB), point(2, ARB), point(3, NONE), point(4, ARB)]

    assert history.episodes(list(reversed(points)), A, estimator()) == history.episodes(points, A, estimator())


# ---- the series behind the chart -----------------------------------------------------------------


def test_series_keeps_the_best_estimate_of_each_bin():
    points = [point(0, NONE), point(1, ARB), point(2, NONE), point(5, NONE), point(6, NONE), point(20, ARB, ask=None)]

    bins = history.series(points, estimator(), start=at(0), end=at(30), bins=6)

    # Five-minute bins. A short-lived arbitrage still shows; bins without data are left out.
    assert [(slot.at, slot.seconds) for slot in bins] == [(at(0), 300), (at(5), 300), (at(20), 300)]
    # The value is the edge per contract times the notional: 100 x (0.01 - 0.003325 - 0.000384), before the venues' rounding.
    assert bins[0].net_profit[A] == D("0.6291")
    assert bins[1].net_profit[A] == estimator().estimate(point(5, NONE), A).edge * 100 == D("-1.43933975")
    assert bins[2].net_profit[A] is None and bins[2].net_profit[B] is not None  # Kalshi had no ask, but it had a bid


# ---- end to end, on the recorded ten minutes -----------------------------------------------------


def test_recorded_window_shows_the_arbitrage_that_really_traded():
    """2026-11-30 13:00-13:10 UTC, December 'hike 25 bps': Kalshi offered YES at 0.95 while NO traded at 0.04 on Polymarket."""
    prices, trades = sample("polymarket_price_history.json"), sample("polymarket_trades.json")
    bars = kalshi.quote_bars(sample("kalshi_candlesticks.json")["candlesticks"])
    mids = history.merge_grains(polymarket.mids(prices["one_minute"]["data"], 60), polymarket.mids(prices["five_minute"]["data"], 300))
    fills = polymarket.fills(trades["data"], yes_token=trades["tokens"]["YES"], no_token=trades["tokens"]["NO"])

    points = history.with_half_spreads(history.align(bars, mids, history.fill_marks(mids, fills)), fallback=None)
    [episode] = history.episodes(points, A, estimator())

    # One-minute samples from 13:00; the five-minute sample of 12:55 covers the stretch before them.
    assert [(p.at, p.seconds) for p in points][:3] == [(at(-5), 300), (at(0), 60), (at(1), 60)]
    assert {(p.kalshi_yes_bid, p.kalshi_yes_ask, p.polymarket_yes_mid, p.polymarket_half_spread) for p in points} == {
        (D("0.9400"), D("0.9500"), D("0.9605"), D("0.0005"))
    }
    assert (episode.started_at, episode.is_open, episode.intervals) == (at(-5), True, 11)
    assert episode.peak_net_profit == D("0.6291")
    # In five of those minutes a taker really sold YES at 0.96 or bought NO at 0.04: 11,942.64 shares in all.
    assert episode.confirmed and (episode.fill_intervals, episode.fill_size) == (5, D("11942.64"))
    assert history.episodes(points, B, estimator()) == []
