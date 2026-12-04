"""The executor: read ticks in time order, and when a pair costs less than it pays, buy it - on paper.

It reads the tick store (``arbscan.ticks``), keeps each venue's YES book, and after every change
asks the scanner's own pricing (``arbscan.pricing``) whether the two legs of a pair can be bought
for less than the 1 they pay together, fees included. When they can, it decides a size and sends
two orders, one to each venue.

**Nothing is sent anywhere.** An order here is a record. What it gets is what the recorded book
held when the order would have arrived, which is the decision time plus a delay per venue. The
rules of that simulation, all of them choices:

* Each order is immediate-or-cancel with a limit: the worst price the decision was willing to
  pay. It takes what rests at or below the limit when it arrives and the rest is cancelled.
* What the executor took from a level stays taken until the venue removes the level: a book that
  is replayed does not know about these fills, so they are subtracted from it.
* Contracts filled on both venues are held to settlement and pay 1 each: that part of the profit
  is locked. What was filled on one venue only is sold back at once at that venue's best price,
  and what that costs is the price of the delay.
* Cash is finite. A decision never commits more than the cash left, a pair never ties up more
  than its share of it, and money in held pairs does not come back before settlement.

A venue's YES book is its whole book: a NO offer at q is a YES bid at 1 - q. So buying NO takes
the YES bids, and selling NO takes the YES asks.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Context, Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from arbscan import ticks
from arbscan.contracts import Direction, FeeSchedule, PriceLevel, RunStatus, Venue
from arbscan.db.models import ExecutorRunRow, ExecutorTradeRow, TickStreamRow
from arbscan.pricing import exact_arithmetic, profit_max_qty, walk_asks
from arbscan.ticks import ASK, BID, Tick

EXECUTOR_VERSION = "executor-1"
ONE = Decimal(1)
ZERO = Decimal(0)
QTY_STEP = Decimal("0.01")  # Kalshi counts contracts to two decimals
CENT6 = Decimal("0.000001")
LADDER_DEPTH = 25  # price levels per side handed to the pricing functions
_ROUNDING = Context(prec=60)
A, B = Direction.KALSHI_YES_POLYMARKET_NO, Direction.KALSHI_NO_POLYMARKET_YES


def _floor(qty: Decimal) -> Decimal:
    return qty.quantize(QTY_STEP, rounding=ROUND_FLOOR, context=_ROUNDING)


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT6, context=_ROUNDING)


# --------------------------------------------------------------------------------------------
# Configuration and the things traded
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """Everything that shapes a run besides the ticks. Stored with the run."""

    bankroll: Decimal = Decimal(10_000)  # cash at the start; nothing is borrowed
    max_trade_qty: Decimal = Decimal(1_000)  # contracts one decision may buy
    pair_capital_share: Decimal = Decimal("0.25")  # the most of the bankroll one pair may tie up
    kalshi_delay_ms: int = 250  # from the decision to the order reaching the venue
    polymarket_delay_ms: int = 250
    min_net: Decimal = Decimal("0.01")  # a decision must expect at least this much, in dollars
    min_annual_yield: Decimal = ZERO  # ... and at least this return a year on the cash it ties up, e.g. 0.20
    polymarket_fee: str = "stored"  # "stored": the schedule stored with the stream; "none": no Polymarket fee

    def as_json(self) -> dict[str, Any]:
        return {key: (str(value) if isinstance(value, Decimal) else value) for key, value in self.__dict__.items()}


@dataclass(frozen=True)
class Leg:
    stream_id: int
    venue: Venue
    instrument: str
    fees: FeeSchedule
    min_order: Decimal


@dataclass(frozen=True)
class Pair:
    key: str
    label: str
    settles_at: datetime | None
    kalshi: Leg
    polymarket: Leg


def pairs_from(session: Session, source: str, config: Config) -> list[Pair]:
    """Every pair that has a Kalshi and a Polymarket stream from this source."""
    by_key: dict[str, dict[str, TickStreamRow]] = {}
    for stream in ticks.streams_of(session, source):
        if stream.pair_key:
            by_key.setdefault(stream.pair_key, {})[stream.venue] = stream
    pairs = []
    for key, sides in by_key.items():
        kalshi, polymarket = sides.get(Venue.KALSHI.value), sides.get(Venue.POLYMARKET.value)
        if kalshi is None or polymarket is None or not kalshi.fee_schedule or not polymarket.fee_schedule:
            continue
        polymarket_fees = FeeSchedule.model_validate(polymarket.fee_schedule)
        if config.polymarket_fee == "none":
            polymarket_fees = FeeSchedule(model="PER_CONTRACT", rate="0", version="polymarket-no-fees", note="Assumed: no Polymarket fee.")
        pairs.append(
            Pair(
                key=key,
                label=kalshi.label or key,
                settles_at=kalshi.settles_at,
                kalshi=Leg(kalshi.id, Venue.KALSHI, kalshi.instrument, FeeSchedule.model_validate(kalshi.fee_schedule), kalshi.min_order or QTY_STEP),
                polymarket=Leg(polymarket.id, Venue.POLYMARKET, polymarket.instrument, polymarket_fees, polymarket.min_order or QTY_STEP),
            )
        )
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(pairs, key=lambda pair: (pair.settles_at or far, pair.key))


# --------------------------------------------------------------------------------------------
# A book as the executor sees it
# --------------------------------------------------------------------------------------------


class Book:
    """One venue's YES book, with what the executor's own fills took out of it."""

    __slots__ = ("levels", "ok", "taken", "_best", "_carried", "_carried_at")

    def __init__(self) -> None:
        self.levels: dict[str, dict[Decimal, Decimal]] = {BID: {}, ASK: {}}
        self.ok = {BID: False, ASK: False}  # whether each side can be trusted right now
        self.taken: dict[str, dict[Decimal, Decimal]] = {BID: {}, ASK: {}}
        self._best: dict[str, Decimal | None] = {}
        # What was taken before the last restart, for the levels the rebuild at that instant restates.
        self._carried: dict[str, dict[Decimal, Decimal]] = {BID: {}, ASK: {}}
        self._carried_at: datetime | None = None

    def apply(self, tick: Tick) -> tuple[str, ...]:
        """Apply one update; returns the sides whose prices, sizes or usability changed."""
        if tick.kind == ticks.LEVEL:
            side, levels = tick.side, self.levels[tick.side]
            if not tick.size:
                levels.pop(tick.price, None)
                self.taken[side].pop(tick.price, None)  # the level is gone, and what was taken from it with it
            else:
                levels[tick.price] = tick.size
                taken = self.taken[side].get(tick.price)
                if taken is None and tick.ts == self._carried_at:
                    taken = self._carried[side].pop(tick.price, None)  # the level outlived the restart
                if taken is not None:
                    self.taken[side][tick.price] = min(taken, tick.size)
            self._best.pop(side, None)
            return (side,)
        if tick.kind == ticks.RESET:
            # The book starts again. A level the rebuild restates keeps what was taken from it; a
            # level it does not restate is gone, and what was taken from it with it.
            self._carried, self._carried_at = self.taken, tick.ts
            self.levels, self.taken = {BID: {}, ASK: {}}, {BID: {}, ASK: {}}
            self._best.clear()
            return (BID, ASK)
        sides = (tick.side,) if tick.side else (BID, ASK)
        for side in sides:
            self.ok[side] = tick.kind == ticks.USABLE
        return sides

    def best(self, side: str) -> Decimal | None:
        """The best price resting on a side, whatever was taken from it."""
        if side not in self._best:
            levels = self.levels[side]
            self._best[side] = (max(levels) if side == BID else min(levels)) if levels else None
        return self._best[side]

    def ladder(self, side: str, depth: int = LADDER_DEPTH) -> list[tuple[Decimal, Decimal]]:
        """``(price, size left)`` best first, without what the executor already took."""
        levels, taken = self.levels[side], self.taken[side]
        out = []
        for price in sorted(levels, reverse=side == BID):
            left = levels[price] - taken.get(price, ZERO)
            if left > 0:
                out.append((price, left))
                if len(out) == depth:
                    break
        return out

    def take(self, side: str, price: Decimal, qty: Decimal) -> None:
        self.taken[side][price] = self.taken[side].get(price, ZERO) + qty


# What a direction buys: (Kalshi side taken, Polymarket side taken). Buying YES takes asks; buying NO takes bids.
SIDES = {A: (ASK, BID), B: (BID, ASK)}


def _to_pay(ladder: list[tuple[Decimal, Decimal]], side: str) -> list[PriceLevel]:
    """A side of the YES book as the asks of what is bought there: YES asks as they are, YES bids as NO asks at 1 - price."""
    if side == ASK:
        return [PriceLevel.model_construct(price=price, size=size) for price, size in ladder if 0 < price < 1]
    return [PriceLevel.model_construct(price=ONE - price, size=size) for price, size in ladder if 0 < price < 1]


# --------------------------------------------------------------------------------------------
# Orders and trades
# --------------------------------------------------------------------------------------------


@dataclass
class Order:
    """One simulated immediate-or-cancel order: buy up to ``qty`` at no more than ``limit``."""

    venue: Venue
    side: str  # the side of the YES book it takes
    qty: Decimal
    limit: Decimal  # the most it pays per contract of what it buys (YES or NO)
    arrives_at: datetime
    filled: Decimal = ZERO
    cost: Decimal = ZERO
    fees: Decimal = ZERO
    fills: list[dict[str, str]] = field(default_factory=list)
    done: bool = False


@dataclass
class Trade:
    seq: int
    pair: Pair
    direction: Direction
    decided_at: datetime
    want_qty: Decimal
    expected_net: Decimal
    kalshi_best: Decimal
    polymarket_best: Decimal
    reserved: Decimal  # cash set aside for the two orders until they are done
    kalshi: Order
    polymarket: Order
    result: dict[str, Any] | None = None


@dataclass
class Totals:
    """What a run adds up to. Kept as it goes; stored as the run's summary."""

    decisions: int = 0
    evaluations: int = 0
    both_filled_in_full: int = 0
    partly_filled: int = 0
    one_leg_only: int = 0
    nothing_filled: int = 0
    paired_qty: Decimal = ZERO
    capital: Decimal = ZERO  # cash tied up in held pairs
    locked_profit: Decimal = ZERO
    residual_qty: Decimal = ZERO
    residual_pnl: Decimal = ZERO
    expected_net: Decimal = ZERO
    yield_weight: Decimal = ZERO  # capital x years to settlement, to state the return a year
    skipped_for_cash: int = 0
    skipped_for_pair_limit: int = 0
    skipped_for_yield: int = 0


class Executor:
    """Runs over ticks. ``on_trade`` is called with every finished trade (to store it)."""

    def __init__(self, pairs: list[Pair], config: Config) -> None:
        self.pairs = pairs
        self.config = config
        self.books: dict[int, Book] = {}
        self._by_side: dict[tuple[int, str], list[tuple[Pair, Direction]]] = {}  # a side of a stream -> the directions that buy from it
        for pair in pairs:
            for leg in (pair.kalshi, pair.polymarket):
                self.books.setdefault(leg.stream_id, Book())
            for direction, (kalshi_side, polymarket_side) in SIDES.items():
                self._by_side.setdefault((pair.kalshi.stream_id, kalshi_side), []).append((pair, direction))
                self._by_side.setdefault((pair.polymarket.stream_id, polymarket_side), []).append((pair, direction))
        self.cash = config.bankroll
        self.reserved = ZERO
        self.pair_capital: dict[str, Decimal] = {}
        self.in_flight: dict[tuple[str, Direction], Trade] = {}
        self._arrivals: list[tuple[datetime, int, Trade, Order]] = []
        self._again: list[tuple[Pair, Direction, datetime]] = []  # directions to look at again once their orders are done
        self._counter = 0
        self.totals = Totals()
        self.finished: list[Trade] = []
        self.by_pair: dict[str, dict[str, Decimal]] = {}

    # ---- deciding -------------------------------------------------------------------------

    def _plan(self, pair: Pair, direction: Direction, now: datetime) -> Trade | None:
        kalshi_side, polymarket_side = SIDES[direction]
        kalshi_book, polymarket_book = self.books[pair.kalshi.stream_id], self.books[pair.polymarket.stream_id]
        if not (kalshi_book.ok[kalshi_side] and polymarket_book.ok[polymarket_side]):
            return None
        kalshi_top, polymarket_top = kalshi_book.best(kalshi_side), polymarket_book.best(polymarket_side)
        if kalshi_top is None or polymarket_top is None:
            return None
        # Before anything is built: do the two best prices add up to less than the payout at all?
        first_cost = (kalshi_top if kalshi_side == ASK else ONE - kalshi_top) + (polymarket_top if polymarket_side == ASK else ONE - polymarket_top)
        if first_cost >= ONE:
            return None
        self.totals.evaluations += 1
        kalshi_asks = _to_pay(kalshi_book.ladder(kalshi_side), kalshi_side)
        polymarket_asks = _to_pay(polymarket_book.ladder(polymarket_side), polymarket_side)
        if not kalshi_asks or not polymarket_asks:
            return None
        minimum = max(pair.kalshi.min_order, pair.polymarket.min_order)
        # With a yield floor a contract is only worth buying below a lower price: the 1 it pays at
        # settlement, discounted at that yield. Every contract bought then clears the floor, not
        # just their average.
        worth = ONE
        if self.config.min_annual_yield > 0 and pair.settles_at is not None:
            years = Decimal(max((pair.settles_at - now).total_seconds(), 3600.0)) / Decimal(365 * 86400)
            worth = (ONE / (ONE + self.config.min_annual_yield * years)).quantize(Decimal("0.00000001"), rounding=ROUND_FLOOR)
        with exact_arithmetic():
            feasible = min(sum((level.size for level in kalshi_asks), ZERO), sum((level.size for level in polymarket_asks), ZERO))
            qty = profit_max_qty(kalshi_asks, polymarket_asks, pair.kalshi.fees, pair.polymarket.fees, payout_per_pair=worth, cap=min(feasible, self.config.max_trade_qty))
        qty = _floor(qty)
        if qty < minimum:
            if worth < ONE:
                self.totals.skipped_for_yield += 1
            return None

        def priced(size: Decimal) -> tuple[Decimal, Decimal, Decimal, Decimal]:
            """(what both orders cost with fees, Kalshi's worst price, Polymarket's worst price, the net profit) for a size."""
            with exact_arithmetic():
                kalshi_fills, polymarket_fills = walk_asks(kalshi_asks, size, pair.kalshi.fees), walk_asks(polymarket_asks, size, pair.polymarket.fees)
                total = ZERO
                for fills, fees in ((kalshi_fills, pair.kalshi.fees), (polymarket_fills, pair.polymarket.fees)):
                    cost = sum((fill.cost for fill in fills), ZERO)
                    fee = sum((fill.fee for fill in fills), ZERO)
                    total += cost + fee + fees.order_adjustment(cost=cost, fees=fee)
                return total, kalshi_fills[-1].price, polymarket_fills[-1].price, size * ONE - total

        outlay, kalshi_limit, polymarket_limit, net = priced(qty)
        # Cash: what is left, and what this pair may still tie up.
        room = min(self.cash - self.reserved, self.config.bankroll * self.config.pair_capital_share - self.pair_capital.get(pair.key, ZERO))
        if outlay > room:
            scaled = _floor(qty * room / outlay) if room > 0 else ZERO
            if scaled < minimum:
                if self.cash - self.reserved < outlay:
                    self.totals.skipped_for_cash += 1
                else:
                    self.totals.skipped_for_pair_limit += 1
                return None
            qty = scaled
            outlay, kalshi_limit, polymarket_limit, net = priced(qty)
        if net < self.config.min_net:
            return None

        self._counter += 1
        return Trade(
            seq=self._counter,
            pair=pair,
            direction=direction,
            decided_at=now,
            want_qty=qty,
            expected_net=net,
            kalshi_best=kalshi_asks[0].price,
            polymarket_best=polymarket_asks[0].price,
            reserved=outlay,
            kalshi=Order(Venue.KALSHI, kalshi_side, qty, kalshi_limit, now + timedelta(milliseconds=self.config.kalshi_delay_ms)),
            polymarket=Order(Venue.POLYMARKET, polymarket_side, qty, polymarket_limit, now + timedelta(milliseconds=self.config.polymarket_delay_ms)),
        )

    def _decide(self, pair: Pair, direction: Direction, now: datetime) -> None:
        if (pair.key, direction) in self.in_flight:
            return  # one decision at a time per pair and direction: the next waits for its orders
        trade = self._plan(pair, direction, now)
        if trade is None:
            return
        self.totals.decisions += 1
        self.totals.expected_net += trade.expected_net
        self.reserved += trade.reserved
        self.in_flight[(pair.key, direction)] = trade
        for order in (trade.kalshi, trade.polymarket):
            heapq.heappush(self._arrivals, (order.arrives_at, id(order), trade, order))

    # ---- filling --------------------------------------------------------------------------

    def _fill(self, leg: Leg, order: Order) -> None:
        """What the order gets from the book as it is now: levels at or below its limit, best first."""
        book = self.books[leg.stream_id]
        left = order.qty
        if book.ok[order.side]:
            for price, size in book.ladder(order.side):
                pay = price if order.side == ASK else ONE - price
                if pay > order.limit or left <= 0 or not 0 < pay < 1:
                    break
                take = min(size, left)
                fee = leg.fees.fee_for_fill(price=pay, qty=take)
                with exact_arithmetic():
                    order.cost += take * pay
                order.fees += fee
                order.filled += take
                left -= take
                book.take(order.side, price, take)
                order.fills.append({"price": str(pay), "qty": str(take), "fee": str(fee)})
        if order.filled > 0:
            order.fees += leg.fees.order_adjustment(cost=order.cost, fees=order.fees)
        order.done = True

    def _sell_back(self, leg: Leg, bought_side: str, qty: Decimal) -> tuple[Decimal, Decimal, list[dict[str, str]]]:
        """Sell contracts bought from ``bought_side`` back at once: (proceeds after fees, quantity sold, the fills).

        YES bought from the asks is sold to the bids; NO bought from the bids is sold to the asks,
        each of which is a NO bid at 1 - price.
        """
        book = self.books[leg.stream_id]
        into = BID if bought_side == ASK else ASK
        proceeds, sold, fills = ZERO, ZERO, []
        if book.ok[into]:
            for price, size in book.ladder(into):
                if sold >= qty:
                    break
                get = price if into == BID else ONE - price
                if not 0 < get < 1:
                    break
                take = min(size, qty - sold)
                fee = leg.fees.fee_for_fill(price=get, qty=take)
                with exact_arithmetic():
                    proceeds += take * get - fee
                sold += take
                book.take(into, price, take)
                fills.append({"price": str(get), "qty": str(take), "fee": str(fee)})
        return proceeds, sold, fills

    def _settle(self, trade: Trade) -> None:
        """Both orders are done: what is held, what was sold back, and what the trade is worth."""
        kalshi, polymarket = trade.kalshi, trade.polymarket
        paired = min(kalshi.filled, polymarket.filled)

        def share(order: Order, qty: Decimal) -> Decimal:
            return _money((order.cost + order.fees) * qty / order.filled) if order.filled > 0 else ZERO

        capital = share(kalshi, paired) + share(polymarket, paired)
        locked = _money(paired - capital)
        residual_qty, residual_venue, residual_pnl, sold_back = ZERO, None, ZERO, []
        for leg, order in ((trade.pair.kalshi, kalshi), (trade.pair.polymarket, polymarket)):
            extra = order.filled - paired
            if extra > 0:
                proceeds, sold, sold_back = self._sell_back(leg, order.side, extra)
                residual_qty, residual_venue = extra, leg.venue.value
                residual_pnl = _money(proceeds - share(order, extra))  # what could not be sold is written off
                self.cash += proceeds
                if sold < extra:
                    sold_back.append({"unsold": str(extra - sold)})

        self.cash -= kalshi.cost + kalshi.fees + polymarket.cost + polymarket.fees
        self.reserved -= trade.reserved
        self.pair_capital[trade.pair.key] = self.pair_capital.get(trade.pair.key, ZERO) + capital
        del self.in_flight[(trade.pair.key, trade.direction)]
        # What is left on the books may still pay: look again as soon as these orders are done.
        self._again.append((trade.pair, trade.direction, max(kalshi.arrives_at, polymarket.arrives_at)))

        totals = self.totals
        if paired == trade.want_qty:
            totals.both_filled_in_full += 1
        elif paired > 0:
            totals.partly_filled += 1
        elif kalshi.filled > 0 or polymarket.filled > 0:
            totals.one_leg_only += 1
        else:
            totals.nothing_filled += 1
        totals.paired_qty += paired
        totals.capital += capital
        totals.locked_profit += locked
        totals.residual_qty += residual_qty
        totals.residual_pnl += residual_pnl
        if trade.pair.settles_at is not None and capital > 0:
            years = Decimal(max((trade.pair.settles_at - trade.decided_at).total_seconds(), 3600.0)) / Decimal(365 * 86400)
            totals.yield_weight += capital * years
        pair_totals = self.by_pair.setdefault(trade.pair.key, {"trades": ZERO, "paired_qty": ZERO, "capital": ZERO, "net_profit": ZERO})
        pair_totals["trades"] += 1
        pair_totals["paired_qty"] += paired
        pair_totals["capital"] += capital
        pair_totals["net_profit"] += locked + residual_pnl

        trade.result = {
            "paired_qty": paired,
            "capital": capital,
            "locked_profit": locked,
            "residual_qty": residual_qty,
            "residual_venue": residual_venue,
            "residual_pnl": residual_pnl,
            "net_profit": locked + residual_pnl,
            "sold_back": sold_back,
        }
        self.finished.append(trade)

    def _arrive(self, before: datetime | None, trade_from: datetime) -> None:
        """Fill every order that reaches its venue before ``before``, in arrival order, and decide again where one finished.

        With ``before`` None the ticks have ended: an order still on its way meets no book and is cancelled.
        """
        while True:
            while self._arrivals and (before is None or self._arrivals[0][0] < before):
                _, _, trade, order = heapq.heappop(self._arrivals)
                if before is None:
                    order.done = True
                else:
                    self._fill(trade.pair.kalshi if order.venue is Venue.KALSHI else trade.pair.polymarket, order)
                if trade.kalshi.done and trade.polymarket.done:
                    self._settle(trade)
            again, self._again = self._again, []
            if before is None or not again:
                return
            for pair, direction, moment in again:
                if moment >= trade_from:
                    self._decide(pair, direction, moment)

    # ---- the run --------------------------------------------------------------------------

    def run(self, updates: Iterable[Tick], *, trade_from: datetime) -> None:
        """Feed every update in time order. Books are built from the first update; decisions start at ``trade_from``."""
        now: datetime | None = None
        dirty: dict[tuple[str, Direction], tuple[Pair, Direction]] = {}

        def close(moment: datetime) -> None:
            if moment >= trade_from:
                for pair, direction in dirty.values():
                    self._decide(pair, direction, moment)
            dirty.clear()

        for tick in updates:
            if tick.ts != now:
                if now is not None:
                    close(now)
                self._arrive(tick.ts, trade_from)  # orders that got there before this update see the book without it
                now = tick.ts
            for side in self.books[tick.stream_id].apply(tick):
                for pair, direction in self._by_side.get((tick.stream_id, side), ()):
                    dirty[(pair.key, direction)] = (pair, direction)
        if now is not None:
            close(now)
            self._arrive(now + timedelta(microseconds=1), trade_from)  # orders due at the very last update still see its book
        self._arrive(None, trade_from)

    def summary(self) -> dict[str, Any]:
        totals = self.totals
        net = totals.locked_profit + totals.residual_pnl
        return {
            "decisions": totals.decisions,
            "moments_priced": totals.evaluations,
            "both_filled_in_full": totals.both_filled_in_full,
            "partly_filled": totals.partly_filled,
            "one_leg_only": totals.one_leg_only,
            "nothing_filled": totals.nothing_filled,
            "paired_qty": str(totals.paired_qty),
            "capital": str(_money(totals.capital)),
            "locked_profit": str(_money(totals.locked_profit)),
            "residual_qty": str(totals.residual_qty),
            "residual_pnl": str(_money(totals.residual_pnl)),
            "net_profit": str(_money(net)),
            "expected_net_at_decisions": str(_money(totals.expected_net)),
            "return_on_capital": str((net / totals.capital).quantize(CENT6)) if totals.capital > 0 else None,
            "return_a_year": str((net / totals.yield_weight).quantize(CENT6)) if totals.yield_weight > 0 else None,
            "cash_left": str(_money(self.cash)),
            "skipped_no_cash": totals.skipped_for_cash,
            "skipped_pair_limit": totals.skipped_for_pair_limit,
            "skipped_low_yield": totals.skipped_for_yield,
            "by_pair": {key: {name: str(_money(value)) if name != "trades" else int(value) for name, value in values.items()} for key, values in sorted(self.by_pair.items())},
        }


# --------------------------------------------------------------------------------------------
# A stored run
# --------------------------------------------------------------------------------------------


def _trade_row(run_id: UUID, trade: Trade) -> ExecutorTradeRow:
    result = trade.result or {}
    return ExecutorTradeRow(
        id=uuid4(),
        run_id=run_id,
        seq=trade.seq,
        pair_key=trade.pair.key,
        pair_label=trade.pair.label,
        direction=trade.direction.value,
        decided_at=trade.decided_at,
        kalshi_arrived_at=trade.kalshi.arrives_at,
        polymarket_arrived_at=trade.polymarket.arrives_at,
        want_qty=trade.want_qty,
        expected_net=trade.expected_net,
        kalshi_best=trade.kalshi_best,
        polymarket_best=trade.polymarket_best,
        kalshi_limit=trade.kalshi.limit,
        polymarket_limit=trade.polymarket.limit,
        kalshi_filled=trade.kalshi.filled,
        kalshi_cost=trade.kalshi.cost,
        kalshi_fees=trade.kalshi.fees,
        polymarket_filled=trade.polymarket.filled,
        polymarket_cost=trade.polymarket.cost,
        polymarket_fees=trade.polymarket.fees,
        paired_qty=result["paired_qty"],
        locked_profit=result["locked_profit"],
        residual_qty=result["residual_qty"],
        residual_venue=result["residual_venue"],
        residual_pnl=result["residual_pnl"],
        net_profit=result["net_profit"],
        capital=result["capital"],
        settles_at=trade.pair.settles_at,
        details={"kalshi_fills": trade.kalshi.fills, "polymarket_fills": trade.polymarket.fills, "sold_back": result["sold_back"]},
    )


def replay(session: Session, *, name: str, source: str, start: datetime, end: datetime, config: Config) -> ExecutorRunRow:
    """Run the executor over the stored ticks of ``[start, end)`` and store the run with every trade."""
    pairs = pairs_from(session, source, config)
    if not pairs:
        raise ValueError(f"no pair has both a Kalshi and a Polymarket stream from source {source!r}")
    stream_ids = sorted({leg.stream_id for pair in pairs for leg in (pair.kalshi, pair.polymarket)})
    run = ExecutorRunRow(
        id=uuid4(),
        name=name,
        mode="REPLAY",
        status=RunStatus.RUNNING.value,
        span_start=start,
        span_end=end,
        started_at=datetime.now(timezone.utc),
        config={
            **config.as_json(),
            "version": EXECUTOR_VERSION,
            "source": source,
            "pairs": [{"key": pair.key, "label": pair.label, "settles_at": pair.settles_at.isoformat() if pair.settles_at else None} for pair in pairs],
            "fees": {"kalshi": pairs[0].kalshi.fees.model_dump(mode="json"), "polymarket": pairs[0].polymarket.fees.model_dump(mode="json")},
        },
    )
    session.add(run)
    session.flush()

    executor = Executor(pairs, config)
    # Books are rebuilt from each stream's last restart before the span, so they are right when trading starts.
    warm_from = ticks.checkpoint_before(session, stream_ids, start) or start
    executor.run(ticks.read(session, stream_ids, min(warm_from, start), end), trade_from=start)

    session.add_all(_trade_row(run.id, trade) for trade in executor.finished)
    run.summary = executor.summary()
    run.status, run.finished_at = RunStatus.COMPLETED.value, datetime.now(timezone.utc)
    session.flush()
    return run


def latest_runs(session: Session, limit: int = 30) -> list[ExecutorRunRow]:
    return list(session.scalars(select(ExecutorRunRow).order_by(ExecutorRunRow.started_at.desc()).limit(limit)))


def forget(session: Session, *, name: str, source: str, start: datetime, end: datetime) -> int:
    """Delete the stored runs of this name over this span of this source, trades included. Returns how many there were."""
    found = session.execute(
        delete(ExecutorRunRow).where(
            ExecutorRunRow.name == name,
            ExecutorRunRow.span_start == start,
            ExecutorRunRow.span_end == end,
            ExecutorRunRow.config["source"].astext == source,
        )
    )
    return found.rowcount or 0


# --------------------------------------------------------------------------------------------
# The standard set of runs
# --------------------------------------------------------------------------------------------


def scenarios() -> list[tuple[str, Config]]:
    """The standard set of runs, in the order they are run: the checks first, the plain account last.

    They answer two questions. What would an account of 10,000 have done, with and without a
    floor under the return it accepts? And what did the two books offer in all, whatever the
    cash - under four delays, because a decision is only worth what its orders still find when
    they arrive, and once without Polymarket's fee, which was not charged yet in May 2026.
    """

    def delay(ms: int) -> dict[str, int]:
        return {"kalshi_delay_ms": ms, "polymarket_delay_ms": ms}

    def unlimited(ms: int, **options: Any) -> Config:
        return Config(bankroll=Decimal(1_000_000_000), pair_capital_share=ONE, max_trade_qty=Decimal(10_000), **delay(ms), **options)

    return [
        ("Unlimited cash · 250 ms · no Polymarket fee", unlimited(250, polymarket_fee="none")),
        ("Unlimited cash · 250 ms · only above 100% a year", unlimited(250, min_annual_yield=ONE)),
        ("Unlimited cash · 5 s", unlimited(5000)),
        ("Unlimited cash · 1 s", unlimited(1000)),
        ("Unlimited cash · 250 ms", unlimited(250)),
        ("Unlimited cash · no delay", unlimited(0)),
        ("Account of $10,000 · only above 100% a year", Config(**delay(250), min_annual_yield=ONE)),
        ("Account of $10,000 · only above 25% a year", Config(**delay(250), min_annual_yield=Decimal("0.25"))),
        ("Account of $10,000 · only above 10% a year", Config(**delay(250), min_annual_yield=Decimal("0.10"))),
        ("Account of $10,000 · everything that pays", Config(**delay(250))),
    ]
