"""The executor on hand-built ticks: what it decides, what its simulated orders get, and how cash limits it."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from arbscan import ticks
from arbscan.contracts import Direction, FeeSchedule, Venue
from arbscan.executor import Book, Config, Executor, Leg, Pair
from arbscan.ticks import ASK, BID, Tick

T0 = datetime(2026, 5, 15, 12, 0, 0, tzinfo=timezone.utc)
KALSHI, POLYMARKET = 1, 2
NO_FEES = FeeSchedule(model="PER_CONTRACT", rate="0", version="test-free")
A, B = Direction.KALSHI_YES_POLYMARKET_NO, Direction.KALSHI_NO_POLYMARKET_YES


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


class Feed:
    """Builds ticks with a running sequence number per stream."""

    def __init__(self) -> None:
        self.rows: list[Tick] = []
        self.seq = {KALSHI: 0, POLYMARKET: 0}

    def add(self, stream: int, seconds: float, kind: str, side: str | None = None, price: str | None = None, size: str | None = None) -> Feed:
        self.seq[stream] += 1
        self.rows.append(Tick(stream, self.seq[stream], at(seconds), kind, side, Decimal(price) if price else None, Decimal(size) if size is not None else None))
        return self

    def book(self, stream: int, seconds: float, bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> Feed:
        self.add(stream, seconds, ticks.RESET)
        for price, size in bids:
            self.add(stream, seconds, ticks.LEVEL, BID, price, size)
        for price, size in asks:
            self.add(stream, seconds, ticks.LEVEL, ASK, price, size)
        return self.add(stream, seconds, ticks.USABLE)

    def level(self, stream: int, seconds: float, side: str, price: str, size: str) -> Feed:
        return self.add(stream, seconds, ticks.LEVEL, side, price, size)

    def later(self, seconds: float = 10) -> Feed:
        """A change far from the market, so that the recording goes on long enough for delayed orders to arrive."""
        return self.level(KALSHI, seconds, BID, "0.01", "1")

    def ordered(self) -> list[Tick]:
        return sorted(self.rows, key=lambda tick: (tick.ts, tick.stream_id, tick.seq))


def make_pair(*, kalshi_fees: FeeSchedule = NO_FEES, polymarket_fees: FeeSchedule = NO_FEES, settles_in_days: int = 30) -> Pair:
    return Pair(
        key="TEST",
        label="test pair",
        settles_at=T0 + timedelta(days=settles_in_days),
        kalshi=Leg(KALSHI, Venue.KALSHI, "K-TEST", kalshi_fees, Decimal("0.01")),
        polymarket=Leg(POLYMARKET, Venue.POLYMARKET, "P-TEST", polymarket_fees, Decimal("5")),
    )


def run(feed: Feed, config: Config, pair: Pair | None = None) -> Executor:
    executor = Executor([pair or make_pair()], config)
    executor.run(feed.ordered(), trade_from=T0)
    return executor


def crossed() -> Feed:
    """Kalshi offers YES at 0.40; Polymarket bids 0.45 for YES, which is NO offered at 0.55: a pair for 0.95."""
    feed = Feed()
    feed.book(KALSHI, 0, bids=[("0.38", "500")], asks=[("0.40", "100"), ("0.42", "300")])
    feed.book(POLYMARKET, 0, bids=[("0.45", "150"), ("0.41", "400")], asks=[("0.47", "200")])
    return feed


# --------------------------------------------------------------------------------------------
# The book
# --------------------------------------------------------------------------------------------


def test_a_book_is_rebuilt_from_a_restart_and_keeps_what_was_taken_until_the_level_goes():
    book = Book()
    for tick in crossed().ordered():
        if tick.stream_id == KALSHI:
            book.apply(tick)
    assert book.ok == {BID: True, ASK: True}
    assert book.best(ASK) == Decimal("0.40") and book.best(BID) == Decimal("0.38")
    assert book.ladder(ASK) == [(Decimal("0.40"), Decimal("100")), (Decimal("0.42"), Decimal("300"))]

    book.take(ASK, Decimal("0.40"), Decimal("60"))
    assert book.ladder(ASK)[0] == (Decimal("0.40"), Decimal("40"))
    # The venue restates the level: what was taken from it stays taken.
    book.apply(Tick(KALSHI, 90, at(1), ticks.LEVEL, ASK, Decimal("0.40"), Decimal("130")))
    assert book.ladder(ASK)[0] == (Decimal("0.40"), Decimal("70"))
    # A level smaller than what was taken from it has nothing left.
    book.apply(Tick(KALSHI, 91, at(2), ticks.LEVEL, ASK, Decimal("0.40"), Decimal("50")))
    assert book.ladder(ASK)[0][0] == Decimal("0.42")
    # Once the level is gone, a new one at the same price is new liquidity.
    book.apply(Tick(KALSHI, 92, at(3), ticks.LEVEL, ASK, Decimal("0.40"), Decimal("0")))
    book.apply(Tick(KALSHI, 93, at(4), ticks.LEVEL, ASK, Decimal("0.40"), Decimal("25")))
    assert book.ladder(ASK)[0] == (Decimal("0.40"), Decimal("25"))


def test_a_restart_keeps_what_was_taken_only_from_the_levels_it_restates():
    book = Book()
    for tick in crossed().ordered():
        if tick.stream_id == KALSHI:
            book.apply(tick)
    book.take(ASK, Decimal("0.40"), Decimal("60"))
    book.take(ASK, Decimal("0.42"), Decimal("100"))
    # The book starts again with 0.40 still there and 0.42 gone.
    book.apply(Tick(KALSHI, 90, at(5), ticks.RESET, None, None, None))
    book.apply(Tick(KALSHI, 91, at(5), ticks.LEVEL, ASK, Decimal("0.40"), Decimal("100")))
    book.apply(Tick(KALSHI, 92, at(5), ticks.LEVEL, ASK, Decimal("0.44"), Decimal("10")))
    assert book.ladder(ASK) == [(Decimal("0.40"), Decimal("40")), (Decimal("0.44"), Decimal("10"))]
    # Later a level appears at 0.42 again: the old one went with the restart, so this is new liquidity.
    book.apply(Tick(KALSHI, 93, at(6), ticks.LEVEL, ASK, Decimal("0.42"), Decimal("300")))
    assert book.ladder(ASK)[1] == (Decimal("0.42"), Decimal("300"))


def test_a_side_marked_unusable_is_not_traded():
    feed = crossed().add(POLYMARKET, 0, ticks.UNUSABLE, BID)
    executor = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    assert executor.totals.decisions == 0
    feed.add(POLYMARKET, 1, ticks.USABLE, BID)
    assert run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0)).totals.decisions == 1


# --------------------------------------------------------------------------------------------
# Deciding and filling
# --------------------------------------------------------------------------------------------


def test_without_delay_the_orders_get_exactly_what_the_decision_saw():
    executor = run(crossed(), Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    (trade,) = executor.finished
    # 100 at 0.40 + 0.55 = 0.95, then 50 at 0.42 + 0.55 = 0.97; the next level (0.42 + 0.59) costs more than 1.
    assert trade.direction is A and trade.want_qty == Decimal("150.00")
    assert (trade.kalshi.limit, trade.polymarket.limit) == (Decimal("0.42"), Decimal("0.55"))
    assert trade.kalshi.filled == trade.polymarket.filled == Decimal("150")
    assert trade.result["paired_qty"] == Decimal("150")
    assert trade.result["capital"] == Decimal("143.5")  # 100 x 0.40 + 50 x 0.42 + 150 x 0.55
    assert trade.result["locked_profit"] == trade.expected_net == Decimal("6.5")
    assert trade.result["residual_qty"] == 0
    assert executor.cash == Decimal("10000") - Decimal("143.5") and executor.reserved == 0
    assert executor.totals.both_filled_in_full == 1


def test_the_other_direction_buys_kalshi_no_and_polymarket_yes():
    feed = Feed()
    feed.book(KALSHI, 0, bids=[("0.60", "80")], asks=[("0.62", "100")])  # a YES bid at 0.60 is NO offered at 0.40
    feed.book(POLYMARKET, 0, bids=[("0.50", "100")], asks=[("0.55", "200")])
    (trade,) = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0)).finished
    assert trade.direction is B and trade.want_qty == Decimal("80.00")
    assert (trade.kalshi.limit, trade.polymarket.limit) == (Decimal("0.40"), Decimal("0.55"))
    assert trade.result["locked_profit"] == Decimal("4.0")  # 80 x (1 - 0.40 - 0.55)


def test_fees_decide_whether_a_cross_is_worth_buying():
    kalshi = FeeSchedule(model="QUADRATIC", rate="0.07", fill_fee_places=6, fill_fee_rounding="UP", order_charge_step="0.0001", version="k")
    polymarket = FeeSchedule(model="QUADRATIC", rate="0.01", fill_fee_places=5, fill_fee_rounding="HALF_UP", version="p")
    feed = Feed()
    feed.book(KALSHI, 0, bids=[], asks=[("0.50", "100")])
    feed.book(POLYMARKET, 0, bids=[("0.51", "100")], asks=[])  # NO at 0.49: one cent under the payout
    free = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    assert free.totals.decisions == 1
    charged = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0), make_pair(kalshi_fees=kalshi, polymarket_fees=polymarket))
    assert charged.totals.decisions == 0  # 0.07 x 0.5 x 0.5 alone is 1.75 cents a contract


def test_a_delayed_order_meets_the_book_as_it_is_when_it_arrives():
    feed = crossed().level(KALSHI, 0.1, ASK, "0.40", "0").later()  # the cheap Kalshi offer is gone before the order gets there
    executor = run(feed, Config(kalshi_delay_ms=250, polymarket_delay_ms=250))
    (trade,) = executor.finished
    assert trade.want_qty == Decimal("150.00")
    assert trade.kalshi.filled == Decimal("150") and trade.kalshi.cost == Decimal("63.00")  # all of it at 0.42 now, still within the limit
    assert trade.result["locked_profit"] == Decimal("4.5") and trade.expected_net == Decimal("6.5")


def test_a_leg_that_misses_is_sold_back_and_the_loss_is_the_price_of_the_delay():
    feed = crossed()
    feed.level(KALSHI, 0.1, ASK, "0.40", "0").level(KALSHI, 0.1, ASK, "0.42", "0").later()  # nothing left on Kalshi within the limit
    executor = run(feed, Config(kalshi_delay_ms=250, polymarket_delay_ms=250))
    (trade,) = executor.finished
    assert trade.kalshi.filled == 0 and trade.polymarket.filled == Decimal("150")
    assert trade.result["paired_qty"] == 0 and trade.result["residual_venue"] == "POLYMARKET"
    # 150 NO bought at 0.55 are sold to the YES asks: NO bids at 1 - 0.47 = 0.53.
    assert trade.result["residual_pnl"] == Decimal("-3.0") and trade.result["net_profit"] == Decimal("-3.0")
    assert executor.totals.one_leg_only == 1 and executor.cash == Decimal("10000") - Decimal("3.0")


def test_what_cannot_be_sold_back_is_written_off():
    feed = Feed()
    feed.book(KALSHI, 0, bids=[], asks=[("0.40", "100")])
    feed.book(POLYMARKET, 0, bids=[("0.45", "100")], asks=[])  # nobody bids for NO on Polymarket
    feed.level(KALSHI, 0.1, ASK, "0.40", "0").later()
    (trade,) = run(feed, Config(kalshi_delay_ms=250, polymarket_delay_ms=250)).finished
    assert trade.polymarket.filled == Decimal("100") and trade.result["residual_pnl"] == Decimal("-55.0")
    assert trade.result["sold_back"] == [{"unsold": "100"}]


def test_the_same_resting_liquidity_is_not_bought_twice():
    feed = crossed()
    feed.level(POLYMARKET, 1, BID, "0.41", "450")  # an unrelated change makes the executor look again
    executor = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    assert executor.totals.decisions == 1 and executor.totals.paired_qty == Decimal("150")
    # New liquidity at a price that was emptied is taken.
    feed.level(POLYMARKET, 2, BID, "0.45", "0").level(POLYMARKET, 3, BID, "0.45", "40")
    again = run(feed, Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    assert [trade.want_qty for trade in again.finished] == [Decimal("150.00"), Decimal("40.00")]


def test_orders_still_on_their_way_when_the_ticks_end_are_cancelled():
    executor = run(crossed(), Config(kalshi_delay_ms=5000, polymarket_delay_ms=5000))
    (trade,) = executor.finished
    assert trade.kalshi.filled == trade.polymarket.filled == 0
    assert executor.totals.nothing_filled == 1 and executor.cash == Decimal("10000")


# --------------------------------------------------------------------------------------------
# Cash
# --------------------------------------------------------------------------------------------


def test_a_decision_never_commits_more_cash_than_there_is():
    executor = run(crossed(), Config(bankroll=Decimal("50"), pair_capital_share=Decimal(1), kalshi_delay_ms=0, polymarket_delay_ms=0))
    (trade,) = executor.finished
    # The full 150 would cost 143.50; the size is cut in the proportion of the cash there is, and rounded down.
    assert trade.want_qty == Decimal("52.26")
    assert trade.result["capital"] <= Decimal("50") and executor.cash >= 0


def test_one_pair_ties_up_no_more_than_its_share():
    executor = run(crossed(), Config(bankroll=Decimal("200"), pair_capital_share=Decimal("0.25"), kalshi_delay_ms=0, polymarket_delay_ms=0))
    assert sum((trade.result["capital"] for trade in executor.finished), Decimal(0)) <= Decimal("50")
    assert executor.totals.decisions == 1


def test_a_yield_floor_keeps_only_the_contracts_that_clear_it():
    config = dict(kalshi_delay_ms=0, polymarket_delay_ms=0)
    everything = run(crossed(), Config(**config))
    assert everything.finished[0].want_qty == Decimal("150.00")
    # 30 days out, 50% a year needs about 4.1% on the cash: the 0.95 pairs clear it (5.3%), the 0.97 pairs (3.1%) do not.
    floored = run(crossed(), Config(min_annual_yield=Decimal("0.5"), **config))
    assert floored.finished[0].want_qty == Decimal("100.00")
    assert run(crossed(), Config(min_annual_yield=Decimal("1"), **config)).totals.decisions == 0


def test_the_summary_adds_up():
    executor = run(crossed(), Config(kalshi_delay_ms=0, polymarket_delay_ms=0))
    summary = executor.summary()
    assert summary["decisions"] == 1 and summary["both_filled_in_full"] == 1
    assert Decimal(summary["net_profit"]) == Decimal("6.5") and Decimal(summary["capital"]) == Decimal("143.5")
    assert Decimal(summary["cash_left"]) == Decimal("9856.5")
    assert summary["by_pair"]["TEST"]["trades"] == 1
    assert Decimal(summary["return_a_year"]) > Decimal("0.5")  # 4.5% in 30 days
