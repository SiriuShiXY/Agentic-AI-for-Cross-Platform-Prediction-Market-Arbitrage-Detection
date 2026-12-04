"""Polymarket's order book of the past, replayed from archived market-channel events.

Polymarket publishes no past bid or ask. An archive that recorded its public market channel
holds what the venue sent at the time: full book snapshots, single level changes, and the best
bid and ask after each change. Replaying those events in the venue's own time order gives, for
every minute:

    the worst best bid and ask the venue showed during the minute   (prices, as stated by the venue)
    the size resting at the best bid and ask when the minute ended  (from the replayed book)

Everything is expressed on the YES book. Events of the NO token are the same resting orders seen
from the other side - a NO bid at q is a YES ask at 1 - q - so they are turned over and applied
to the same book.

Prices are taken from what the venue itself said the best prices were. Sizes come from the
replayed levels and are only reported while the replayed book agrees with the venue's best
price, so a missed message can cost a size but never invents a price.

Pure code: no I/O and no clock.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

MINUTE = timedelta(minutes=1)

Level = tuple[Decimal, Decimal]  # (price, size)


@dataclass(frozen=True)
class BookEvent:
    """One archived message about one outcome token.

    ``BOOK``   a full snapshot: ``bids`` and ``asks``
    ``LEVEL``  one price level now holds ``size`` on ``side`` (0 removes it), with the best prices after it
    ``QUOTE``  the best prices changed
    """

    at: datetime  # the venue's time for the message
    order: int  # tie-break within one instant: the archive's row number
    kind: Literal["BOOK", "LEVEL", "QUOTE"]
    is_yes: bool  # the token it is about
    bids: tuple[Level, ...] = ()
    asks: tuple[Level, ...] = ()
    side: Literal["BUY", "SELL"] | None = None
    price: Decimal | None = None
    size: Decimal | None = None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    states_quote: bool = False  # the message carried best prices; a missing side then means an empty one


@dataclass(frozen=True)
class MinuteQuote:
    """Polymarket's YES book over one minute. ``None`` for a price: that side was empty at some point."""

    at: datetime  # start of the minute
    yes_bid: Decimal | None  # lowest best bid during the minute
    yes_ask: Decimal | None  # highest best ask during the minute
    yes_bid_close: Decimal | None  # best bid when the minute ended
    yes_ask_close: Decimal | None  # best ask when the minute ended
    yes_bid_size: Decimal | None  # size at that best bid; None when the replayed book cannot vouch for it
    yes_ask_size: Decimal | None


def _price(value: Decimal | None) -> Decimal | None:
    """A tradable price, or None: the venue writes 0 (or nothing) for an empty side."""
    return value if value is not None and 0 < value < 1 else None


def on_yes_book(event: BookEvent) -> BookEvent:
    """The same message expressed on the YES book."""
    if event.is_yes:
        return event

    def turned(levels: tuple[Level, ...]) -> tuple[Level, ...]:
        return tuple((1 - price, size) for price, size in levels)

    return replace(
        event,
        is_yes=True,
        bids=turned(event.asks),
        asks=turned(event.bids),
        side=None if event.side is None else ("SELL" if event.side == "BUY" else "BUY"),
        price=None if event.price is None else 1 - event.price,
        best_bid=None if _price(event.best_ask) is None else 1 - event.best_ask,  # type: ignore[operator]
        best_ask=None if _price(event.best_bid) is None else 1 - event.best_bid,  # type: ignore[operator]
    )


class BookReplay:
    """The YES book of one market, advanced event by event.

    ``replay`` takes the events of a stretch of time and returns the quotes of the minutes that
    ended within it. The state carries over to the next call, so consecutive hours join up; call
    ``reset`` when a stretch is missing, because the book is then no longer known.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}
        self._book_known = False  # a snapshot has been applied, so the levels mean something
        self._quote: tuple[Decimal | None, Decimal | None] | None = None  # standing best bid and ask; None = not known yet
        self._last: datetime | None = None  # venue time of the latest message applied
        self._minute: datetime | None = None  # start of the minute being followed
        self._whole = False  # the quote was already known when that minute began
        self._low: Decimal | None = None
        self._high: Decimal | None = None
        self._no_bid = False
        self._no_ask = False

    # ---- the minute being followed ---------------------------------------------------------

    def _observe(self) -> None:
        """Fold the standing quote into the minute's worst prices."""
        assert self._quote is not None
        bid, ask = self._quote
        if bid is None:
            self._no_bid = True
        elif self._low is None or bid < self._low:
            self._low = bid
        if ask is None:
            self._no_ask = True
        elif self._high is None or ask > self._high:
            self._high = ask

    def _begin(self, minute: datetime, *, whole: bool) -> None:
        self._minute, self._whole = minute, whole
        self._low = self._high = None
        self._no_bid = self._no_ask = False
        self._observe()

    def _size(self, levels: dict[Decimal, Decimal], best: Decimal | None, *, highest: bool) -> Decimal | None:
        if not self._book_known or best is None or not levels:
            return None
        replayed = max(levels) if highest else min(levels)
        return levels[best] if replayed == best else None  # the replayed book must agree with the venue's own best price

    def _roll(self, moment: datetime, done: list[MinuteQuote]) -> None:
        """Close every minute that ended at or before ``moment``."""
        while self._minute is not None and self._minute + MINUTE <= moment:
            assert self._quote is not None
            bid, ask = self._quote
            if self._whole:  # a minute the quote was not known for from its start says nothing about "throughout"
                done.append(
                    MinuteQuote(
                        at=self._minute,
                        yes_bid=None if self._no_bid else self._low,
                        yes_ask=None if self._no_ask else self._high,
                        yes_bid_close=bid,
                        yes_ask_close=ask,
                        yes_bid_size=self._size(self._bids, bid, highest=True),
                        yes_ask_size=self._size(self._asks, ask, highest=False),
                    )
                )
            self._begin(self._minute + MINUTE, whole=True)

    # ---- applying messages -----------------------------------------------------------------

    def _apply(self, event: BookEvent) -> None:
        if event.kind == "BOOK":
            self._bids = {price: size for price, size in event.bids if 0 < price < 1 and size > 0}
            self._asks = {price: size for price, size in event.asks if 0 < price < 1 and size > 0}
            self._book_known = True
            self._quote = (max(self._bids, default=None), min(self._asks, default=None))
            return
        if event.kind == "LEVEL" and self._book_known and event.price is not None and event.size is not None and 0 < event.price < 1:
            levels = self._bids if event.side == "BUY" else self._asks
            if event.size > 0:
                levels[event.price] = event.size
            else:
                levels.pop(event.price, None)
        if event.states_quote:
            self._quote = (_price(event.best_bid), _price(event.best_ask))
        elif self._book_known:
            self._quote = (max(self._bids, default=None), min(self._asks, default=None))

    def replay(self, events: Iterable[BookEvent], until: datetime) -> list[MinuteQuote]:
        """Apply ``events`` and return the quotes of every followed minute that ended at or before ``until``."""
        done: list[MinuteQuote] = []
        for raw in sorted(events, key=lambda event: (event.at, event.order)):
            event = on_yes_book(raw)
            if self._last is not None and event.at < self._last:
                # Older than what is already applied. A snapshot can arrive long after the state it
                # describes; it is only useful while no book is known at all.
                if event.kind != "BOOK" or self._book_known:
                    continue
                moment = self._last
            else:
                moment = event.at
            self._roll(moment, done)
            self._apply(event)
            self._last = moment
            if self._quote is not None:
                if self._minute is None:
                    minute = moment.replace(second=0, microsecond=0)
                    self._begin(minute, whole=moment == minute)
                else:
                    self._observe()
        self._roll(until, done)
        return done
