"""Past arbitrages, from what the venues and an order-book archive still hold.

The scanner prices what it collected itself. For the time before that, three sources exist:

    Kalshi       the best YES bid and ask of every minute in which the market changed (candlesticks)
    Polymarket   an archive of its public order-book feed: replayed, it gives the real best bid
                 and ask of every minute and the size resting at them (``arbscan.replay``)
    Polymarket   from the venue itself only the midpoint of the book, and every fill

So for each interval:

    Kalshi leg       the worst quote Kalshi showed during the interval - highest ask, lowest bid
    Polymarket leg   where the archive covers the interval: the worst real quote during it, sized
                     at no more than what really rested at the best price when it ended
                     elsewhere (the newest hours, or a hole in the archive): midpoint + half
                     spread, the half spread being the median distance between the midpoint and
                     the prices takers really paid around that time
    net profit       what that size would have earned after both venues' taker fees

Kalshi's size is the one thing no source gives: the notional is an assumption there. That is why
these results are stored and shown apart from the depth-based episodes of live collection.

A fill tells something independent of any quote: a taker who bought paid the best ask of that
moment. Every interval keeps the best price a taker really paid, and an episode counts the
intervals in which such a fill was itself at an arbitrage price.

Pure functions: no I/O and no clock. All arithmetic is ``Decimal``.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from typing import Literal

from arbscan.contracts import Direction, FeeSchedule
from arbscan.pricing import exact_arithmetic
from arbscan.replay import MinuteQuote

HISTORY_VERSION = "h2"
"""Bumped whenever a change here could alter an estimate; stored with every backfill."""

HALF_SPREAD_STEP = Decimal("0.0005")  # half of Polymarket's finest tick: a half spread is a multiple of it
MIN_HALF_SPREAD = HALF_SPREAD_STEP  # and can never be smaller than it
NEAREST_FILL_INTERVALS = 21  # the half spread is the median over this many intervals with fills, nearest in time
MIN_FILL_INTERVALS = 5  # with fewer than this in a market's whole history, the fallback spread is used
MAX_GAP = timedelta(minutes=15)  # an episode is not stretched across a longer hole in the data
POLYMARKET_MIN_ORDER = Decimal(5)  # shares; a best price holding less than this cannot be traded against
QTY_STEP = Decimal("0.01")  # contracts are counted to two decimals on Kalshi

REAL, MIXED, ESTIMATED = "REAL", "MIXED", "ESTIMATED"
_ROUNDING = Context(prec=60)  # for the one deliberate rounding here: a size cut down to whole hundredths

GONE = "GONE"
DATA_GAP = "DATA_GAP"

A = Direction.KALSHI_YES_POLYMARKET_NO
B = Direction.KALSHI_NO_POLYMARKET_YES


# --------------------------------------------------------------------------------------------
# What the venues return
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuoteBar:
    """Kalshi's best YES bid and ask over one minute. ``None``: that side of the book was empty."""

    end: datetime  # the minute covers (end - 60 s, end]
    bid_low: Decimal | None  # lowest best bid during the minute
    bid_close: Decimal | None  # best bid when it ended
    ask_high: Decimal | None  # highest best ask during the minute
    ask_close: Decimal | None  # best ask when it ended


@dataclass(frozen=True)
class Mid:
    """Polymarket's midpoint of the YES token's book, sampled once within ``[at, at + seconds)``."""

    at: datetime
    seconds: int
    price: Decimal | None  # None: the book had only one side


@dataclass(frozen=True)
class Fill:
    """A taker fill on Polymarket, expressed on the YES book.

    A taker who buys YES pays the best YES ask; one who sells NO hits a NO bid, which is the same
    resting order seen from the other side (a NO bid at q is a YES ask at 1 - q). Both therefore
    reveal the YES ask. Selling YES or buying NO reveals the YES bid in the same way.
    """

    at: datetime
    side: Literal["ASK", "BID"]  # the side of the YES book the taker hit
    yes_price: Decimal  # the price of that side on the YES book
    size: Decimal


@dataclass(frozen=True)
class FillMark:
    """The real fills of one interval."""

    distance: Decimal | None  # median distance between the interval's fills and its midpoint; None without a midpoint
    yes_ask: Decimal | None = None  # lowest YES ask a taker paid
    yes_ask_size: Decimal | None = None  # shares traded at that price
    yes_bid: Decimal | None = None  # highest YES bid a taker hit; the NO ask of that moment is 1 - this
    yes_bid_size: Decimal | None = None


@dataclass(frozen=True)
class Point:
    """Both venues over one interval: everything an estimate is computed from."""

    at: datetime
    seconds: int
    kalshi_yes_bid: Decimal | None  # lowest best YES bid Kalshi showed during the interval
    kalshi_yes_ask: Decimal | None  # highest best YES ask Kalshi showed during the interval
    polymarket_yes_mid: Decimal | None  # the book's midpoint; None only for a real one-sided book
    polymarket_half_spread: Decimal | None = None  # filled in by ``with_half_spreads``
    fills: FillMark | None = None
    # Set where the order-book archive covers the interval: Polymarket's real quotes.
    real: bool = False
    polymarket_yes_bid: Decimal | None = None  # lowest best YES bid during the interval
    polymarket_yes_ask: Decimal | None = None  # highest best YES ask during the interval
    polymarket_yes_bid_size: Decimal | None = None  # size at the best bid when the interval ended; None = not known
    polymarket_yes_ask_size: Decimal | None = None

    @property
    def until(self) -> datetime:
        return self.at + timedelta(seconds=self.seconds)


# --------------------------------------------------------------------------------------------
# Lining the two venues up
# --------------------------------------------------------------------------------------------


def merge_grains(fine: Sequence[Mid], coarse: Sequence[Mid]) -> list[Mid]:
    """One series from two resolutions: every fine sample, and coarse samples where no fine one exists."""
    fine_times = sorted(mid.at for mid in fine)
    kept = list(fine)
    for mid in coarse:
        first = bisect_left(fine_times, mid.at)
        if first == len(fine_times) or fine_times[first] >= mid.at + timedelta(seconds=mid.seconds):
            kept.append(mid)
    return sorted(kept, key=lambda mid: mid.at)


def _upper_median(values: Sequence[Decimal]) -> Decimal:
    """The median; for an even count the larger of the two middle values (the cautious one for a spread)."""
    return sorted(values)[len(values) // 2]


def fill_marks(mids: Sequence[Mid], fills: Sequence[Fill]) -> dict[datetime, FillMark]:
    """Summarise the fills that fall inside each interval of ``mids`` (sorted, non-overlapping)."""
    starts = [mid.at for mid in mids]
    grouped: dict[int, list[Fill]] = {}
    for fill in fills:
        index = bisect_right(starts, fill.at) - 1
        if index >= 0 and fill.at < mids[index].at + timedelta(seconds=mids[index].seconds):
            grouped.setdefault(index, []).append(fill)

    marks: dict[datetime, FillMark] = {}
    for index, inside in grouped.items():
        mid = mids[index].price
        asks = [fill for fill in inside if fill.side == "ASK"]
        bids = [fill for fill in inside if fill.side == "BID"]
        best_ask = min((fill.yes_price for fill in asks), default=None)
        best_bid = max((fill.yes_price for fill in bids), default=None)
        marks[mids[index].at] = FillMark(
            distance=None if mid is None else _upper_median([fill.yes_price - mid if fill.side == "ASK" else mid - fill.yes_price for fill in inside]),
            yes_ask=best_ask,
            yes_ask_size=sum((fill.size for fill in asks if fill.yes_price == best_ask), Decimal(0)) if asks else None,
            yes_bid=best_bid,
            yes_bid_size=sum((fill.size for fill in bids if fill.yes_price == best_bid), Decimal(0)) if bids else None,
        )
    return marks


def align(bars: Sequence[QuoteBar], mids: Sequence[Mid], marks: dict[datetime, FillMark] | None = None) -> list[Point]:
    """One ``Point`` per Polymarket interval, with the worst Kalshi quote seen during it.

    Kalshi only reports a minute in which something changed, so a quote stands until the next bar.
    The quote of an interval is the one standing when it began together with every bar inside it;
    the worst of them is kept, so that an estimate does not depend on where inside the interval
    Polymarket took its sample. Intervals before Kalshi's first bar are dropped: no quote is known.
    """
    bars = sorted(bars, key=lambda bar: bar.end)
    points: list[Point] = []
    cursor = 0  # bars[:cursor] ended at or before the interval's start
    for mid in sorted(mids, key=lambda m: m.at):
        while cursor < len(bars) and bars[cursor].end <= mid.at:
            cursor += 1
        if cursor == 0:
            continue
        standing = bars[cursor - 1]
        bids: list[Decimal | None] = [standing.bid_close]
        asks: list[Decimal | None] = [standing.ask_close]
        until = mid.at + timedelta(seconds=mid.seconds)
        inside = cursor
        while inside < len(bars) and bars[inside].end <= until:
            bids.append(bars[inside].bid_low)
            asks.append(bars[inside].ask_high)
            inside += 1
        points.append(
            Point(
                at=mid.at,
                seconds=mid.seconds,
                # An empty side at any moment of the interval means there was nothing to trade against.
                kalshi_yes_bid=None if any(bid is None for bid in bids) else min(bids),  # type: ignore[type-var]
                kalshi_yes_ask=None if any(ask is None for ask in asks) else max(asks),  # type: ignore[type-var]
                polymarket_yes_mid=mid.price,
                fills=(marks or {}).get(mid.at),
            )
        )
    return points


def quote_mids(quotes: Sequence[MinuteQuote]) -> list[Mid]:
    """The minutes of archived quotes as intervals, each with the midpoint of the book when it ended."""
    return [
        Mid(at=quote.at, seconds=60, price=None if quote.yes_bid_close is None or quote.yes_ask_close is None else (quote.yes_bid_close + quote.yes_ask_close) / 2)
        for quote in quotes
    ]


def real_points(bars: Sequence[QuoteBar], quotes: Sequence[MinuteQuote], marks: dict[datetime, FillMark] | None = None) -> list[Point]:
    """One ``Point`` per archived minute: Kalshi's worst quote next to Polymarket's real worst quote."""
    by_minute = {quote.at: quote for quote in quotes}
    points = []
    for point in align(bars, quote_mids(quotes), marks):
        quote = by_minute[point.at]
        points.append(
            replace(
                point,
                real=True,
                polymarket_yes_bid=quote.yes_bid,
                polymarket_yes_ask=quote.yes_ask,
                polymarket_yes_bid_size=quote.yes_bid_size,
                polymarket_yes_ask_size=quote.yes_ask_size,
            )
        )
    return points


def merge_points(real: Sequence[Point], estimated: Sequence[Point]) -> list[Point]:
    """One series: every interval with real quotes, and estimated intervals only where no real one exists."""
    real_times = sorted(point.at for point in real)
    kept = list(real)
    for point in estimated:
        first = bisect_left(real_times, point.at)
        if first == len(real_times) or real_times[first] >= point.until:
            kept.append(point)
    return sorted(kept, key=lambda point: point.at)


def _ceil_to_step(value: Decimal) -> Decimal:
    return (value / HALF_SPREAD_STEP).to_integral_value(rounding=ROUND_CEILING) * HALF_SPREAD_STEP


def with_half_spreads(points: Sequence[Point], *, fallback: Decimal | None) -> list[Point]:
    """Give every point Polymarket's half spread at that time, measured from real fills.

    A fill sits half a spread away from the midpoint, on one side or the other. Each interval that
    had fills contributes the median of those distances; a point takes the median over the
    ``NEAREST_FILL_INTERVALS`` such intervals nearest to it in time, rounded up to the price grid.
    So the spread follows the market as it widens, narrows or changes tick, instead of being
    assumed constant. A market that has hardly traded uses ``fallback`` (half the spread measured
    on its live book) throughout; without either, the half spread stays unknown.
    """
    points = sorted(points, key=lambda point: point.at)
    samples = [(point.at, point.fills.distance) for point in points if point.fills is not None and point.fills.distance is not None]
    if len(samples) < MIN_FILL_INTERVALS:
        known = None if fallback is None else max(MIN_HALF_SPREAD, _ceil_to_step(fallback))
        return [replace(point, polymarket_half_spread=known) for point in points]

    times = [at for at, _ in samples]
    wanted = min(NEAREST_FILL_INTERVALS, len(samples))
    result: list[Point] = []
    low = 0  # samples[low : low + wanted] are the nearest to the current point; it only ever moves right
    for point in points:
        while low + wanted < len(samples) and point.at - times[low] > times[low + wanted] - point.at:
            low += 1
        median = _upper_median([distance for _, distance in samples[low : low + wanted]])
        result.append(replace(point, polymarket_half_spread=max(MIN_HALF_SPREAD, _ceil_to_step(median))))
    return result


# --------------------------------------------------------------------------------------------
# Pricing one interval
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Estimate:
    """One direction over one interval."""

    kalshi_ask: Decimal
    polymarket_ask: Decimal
    gross_spread: Decimal  # per pair of contracts, before fees
    edge: Decimal  # per pair of contracts after both taker fees, before the venues' rounding
    qty: Decimal  # contracts priced; 0 when Polymarket's best price held less than its minimum order
    fees: Decimal
    net_profit: Decimal  # for ``qty``
    real: bool  # Polymarket's price is a real quote from the archive, not midpoint plus half spread


class Estimator:
    """Prices a direction at given top-of-book asks, with the venues' own fees.

    The size is ``notional_qty`` contracts, or less where Polymarket's best price is known to have
    held less. Kalshi's size is the one thing no source confirms: the notional is assumed there.

    Callers that price many intervals do so inside one ``exact_arithmetic()`` block (``episodes``
    and ``series`` below do), so a rounded result raises instead of passing.
    """

    def __init__(
        self,
        *,
        notional_qty: Decimal,
        kalshi_fees: FeeSchedule,
        polymarket_fees: FeeSchedule,
        payout_per_pair: Decimal = Decimal(1),
        min_order_qty: Decimal = POLYMARKET_MIN_ORDER,
    ) -> None:
        self.notional_qty = notional_qty
        self.payout_per_pair = payout_per_pair
        self.min_order_qty = min_order_qty
        self._schedules = (kalshi_fees, polymarket_fees)
        self._charges: tuple[dict[tuple[Decimal, Decimal], tuple[Decimal, Decimal]], dict[tuple[Decimal, Decimal], tuple[Decimal, Decimal]]] = ({}, {})

    def _leg(self, venue: int, price: Decimal, qty: Decimal) -> tuple[Decimal, Decimal]:
        """(cost, fee) of ``qty`` contracts at ``price`` on one venue. Prices repeat, so results are kept."""
        charge = self._charges[venue].get((price, qty))
        if charge is None:
            schedule = self._schedules[venue]
            cost = qty * price
            fee = schedule.fee_for_fill(price=price, qty=qty)
            fee += schedule.order_adjustment(cost=cost, fees=fee)
            charge = self._charges[venue][(price, qty)] = (cost, fee)
        return charge

    def price(self, kalshi_ask: Decimal | None, polymarket_ask: Decimal | None, *, size: Decimal | None = None, real: bool = False) -> Estimate | None:
        """Both legs at these asks. ``size`` is what Polymarket's best price is known to hold, if known.

        None when either leg has nothing to buy: no quote, or a price outside (0, payout).
        """
        if kalshi_ask is None or polymarket_ask is None:
            return None
        if not (0 < kalshi_ask < self.payout_per_pair and 0 < polymarket_ask < self.payout_per_pair):
            return None
        gross = self.payout_per_pair - kalshi_ask - polymarket_ask
        edge = gross - self._schedules[0].unit_fee(kalshi_ask) - self._schedules[1].unit_fee(polymarket_ask)
        qty = self.notional_qty
        if size is not None and size < qty:
            qty = size.quantize(QTY_STEP, rounding=ROUND_FLOOR, context=_ROUNDING)
        if qty < self.min_order_qty:
            return Estimate(kalshi_ask, polymarket_ask, gross, edge, qty=Decimal(0), fees=Decimal(0), net_profit=Decimal(0), real=real)
        kalshi_cost, kalshi_fee = self._leg(0, kalshi_ask, qty)
        polymarket_cost, polymarket_fee = self._leg(1, polymarket_ask, qty)
        fees = kalshi_fee + polymarket_fee
        return Estimate(
            kalshi_ask=kalshi_ask,
            polymarket_ask=polymarket_ask,
            gross_spread=gross,
            edge=edge,
            qty=qty,
            fees=fees,
            net_profit=qty * self.payout_per_pair - kalshi_cost - polymarket_cost - fees,
            real=real,
        )

    def estimate(self, point: Point, direction: Direction) -> Estimate | None:
        """The direction over the interval, at each venue's worst quote during it.

        Polymarket's quote is the real one where the archive covers the interval, sized at what its
        best price held; otherwise it is the midpoint plus the measured half spread, at the notional.
        """
        kalshi_ask = point.kalshi_yes_ask if direction is A else (None if point.kalshi_yes_bid is None else 1 - point.kalshi_yes_bid)
        if point.real:
            if direction is A:  # buying NO: its ask is one minus the YES bid, and so is its size
                ask = None if point.polymarket_yes_bid is None else 1 - point.polymarket_yes_bid
                return self.price(kalshi_ask, ask, size=point.polymarket_yes_bid_size, real=True)
            return self.price(kalshi_ask, point.polymarket_yes_ask, size=point.polymarket_yes_ask_size, real=True)
        half, mid = point.polymarket_half_spread, point.polymarket_yes_mid
        if half is None or mid is None:
            return None
        return self.price(kalshi_ask, (1 - mid if direction is A else mid) + half)

    def at_fill(self, point: Point, direction: Direction) -> tuple[Estimate, Decimal] | None:
        """The direction at the best price a taker really paid on Polymarket in the interval, with the size traded there."""
        marks = point.fills
        if marks is None:
            return None
        if direction is A:
            if marks.yes_bid is None or marks.yes_bid_size is None:
                return None
            estimate, size = self.price(point.kalshi_yes_ask, 1 - marks.yes_bid), marks.yes_bid_size
        else:
            if marks.yes_ask is None or marks.yes_ask_size is None:
                return None
            estimate, size = self.price(None if point.kalshi_yes_bid is None else 1 - point.kalshi_yes_bid, marks.yes_ask), marks.yes_ask_size
        return None if estimate is None else (estimate, size)


# --------------------------------------------------------------------------------------------
# Episodes
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Episode:
    """Consecutive intervals in which a direction showed a positive net profit.

    It held at every observation from ``started_at`` to ``seen_until`` and was gone by ``ended_at``
    (``None`` while it still holds at the end of the series). Durations are only as fine as the
    intervals: ``resolution_seconds`` is the coarsest one inside. Polymarket's own one-minute
    series skips quiet minutes, so observations can be up to ``MAX_GAP`` apart.
    """

    direction: Direction
    started_at: datetime
    seen_until: datetime
    intervals: int
    resolution_seconds: int
    first_net_profit: Decimal
    peak_net_profit: Decimal
    peak_at: datetime
    peak_kalshi_ask: Decimal
    peak_polymarket_ask: Decimal
    peak_qty: Decimal  # contracts the peak profit is for
    real_intervals: int = 0  # intervals priced on Polymarket's real quotes; the others used midpoint plus half spread
    fill_intervals: int = 0  # intervals in which a real Polymarket fill was itself at an arbitrage price
    fill_size: Decimal = Decimal(0)  # shares traded in those fills
    ended_at: datetime | None = None
    end_reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.ended_at is None

    @property
    def confirmed(self) -> bool:
        """At least one real Polymarket fill inside it was itself at an arbitrage price."""
        return self.fill_intervals > 0

    @property
    def quotes(self) -> str:
        """What Polymarket's side rests on: real quotes throughout, in part, or the midpoint estimate only."""
        if self.real_intervals == self.intervals:
            return REAL
        return MIXED if self.real_intervals else ESTIMATED

    @property
    def duration(self) -> timedelta:
        return (self.ended_at or self.seen_until) - self.started_at


def episodes(points: Sequence[Point], direction: Direction, estimator: Estimator) -> list[Episode]:
    """Every estimated arbitrage of one direction, oldest first. The last one may still be open."""
    with exact_arithmetic():
        return _episodes(points, direction, estimator)


def _episodes(points: Sequence[Point], direction: Direction, estimator: Estimator) -> list[Episode]:
    found: list[Episode] = []
    current: Episode | None = None
    previous: Point | None = None
    for point in sorted(points, key=lambda p: p.at):
        if current is not None and previous is not None and point.at - previous.until > MAX_GAP:
            # Nothing is known about the time in between, so the episode is not stretched across it.
            found.append(replace(current, ended_at=current.seen_until, end_reason=DATA_GAP))
            current = None
        previous = point

        estimate = estimator.estimate(point, direction)
        if estimate is None or estimate.net_profit <= 0:
            if current is not None:
                found.append(replace(current, ended_at=point.at, end_reason=GONE))
                current = None
            continue

        confirmed = estimator.at_fill(point, direction)
        fill_size = confirmed[1] if confirmed is not None and confirmed[0].net_profit > 0 else None
        if current is None:
            current = Episode(
                direction=direction,
                started_at=point.at,
                seen_until=point.until,
                intervals=0,
                resolution_seconds=point.seconds,
                first_net_profit=estimate.net_profit,
                peak_net_profit=estimate.net_profit,
                peak_at=point.at,
                peak_kalshi_ask=estimate.kalshi_ask,
                peak_polymarket_ask=estimate.polymarket_ask,
                peak_qty=estimate.qty,
            )
        current = replace(
            current,
            seen_until=point.until,
            intervals=current.intervals + 1,
            resolution_seconds=max(current.resolution_seconds, point.seconds),
            real_intervals=current.real_intervals + estimate.real,
            fill_intervals=current.fill_intervals + (fill_size is not None),
            fill_size=current.fill_size + (fill_size or Decimal(0)),
        )
        if estimate.net_profit > current.peak_net_profit:
            current = replace(
                current,
                peak_net_profit=estimate.net_profit,
                peak_at=point.at,
                peak_kalshi_ask=estimate.kalshi_ask,
                peak_polymarket_ask=estimate.polymarket_ask,
                peak_qty=estimate.qty,
            )
    if current is not None:
        found.append(current)
    return found


# --------------------------------------------------------------------------------------------
# A series to draw
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SeriesBin:
    """The best edge of each direction within one stretch of time, at the best prices, for the notional."""

    at: datetime
    seconds: int
    net_profit: dict[Direction, Decimal | None]  # None: nothing to price in the bin (an empty side, or no data)


def series(points: Sequence[Point], estimator: Estimator, *, start: datetime, end: datetime, bins: int) -> list[SeriesBin]:
    """The window ``[start, end)`` cut into ``bins`` equal stretches, each with its best value.

    The value of an interval is its edge per contract times the notional: what the notional would
    earn at the best prices after fees, whatever size really stood there. It is the quantity whose
    sign decides whether an arbitrage is claimed, so the line crosses zero exactly where episodes
    begin and end; an interval whose best price held less than a minimum order counts as zero.
    The best value of a bin is kept rather than its last one, so a short-lived opportunity still
    shows at any zoom level. Bins without data are left out.
    """
    width = (end - start) / bins
    best: dict[int, dict[Direction, Decimal | None]] = {}
    with exact_arithmetic():
        for point in points:
            if not start <= point.at < end:
                continue
            slot = best.setdefault(min(bins - 1, int((point.at - start) / width)), {A: None, B: None})
            for direction in (A, B):
                estimate = estimator.estimate(point, direction)
                if estimate is None:
                    continue
                value = estimate.edge * estimator.notional_qty
                if estimate.qty == 0 and value > 0:
                    value = Decimal(0)  # a positive edge on less than a minimum order is nothing to trade
                if slot[direction] is None or value > slot[direction]:
                    slot[direction] = value
    return [SeriesBin(at=start + index * width, seconds=int(width.total_seconds()), net_profit=best[index]) for index in sorted(best)]
