"""Polymarket's past order book, replayed from archived events: the reader and the replay."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from arbscan import history
from arbscan.archive import ArchiveClient, TrackedMarket, parse_events
from arbscan.contracts import FeeSchedule
from arbscan.history import A, B, Estimator
from arbscan.replay import BookEvent, BookReplay, on_yes_book
from arbscan.venues import kalshi

D = Decimal
SAMPLES = Path(__file__).parent / "samples"
T0 = datetime(2026, 11, 30, 13, 0, 0, tzinfo=timezone.utc)

KALSHI = FeeSchedule(model="QUADRATIC", rate="0.07", fill_fee_places=6, fill_fee_rounding="UP", order_charge_step="0.0001", version="kalshi-test")
POLYMARKET = FeeSchedule(model="QUADRATIC", rate="0.01", fill_fee_places=5, fill_fee_rounding="HALF_UP", version="polymarket-test")


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def levels(*pairs: tuple[str, str]) -> tuple[tuple[Decimal, Decimal], ...]:
    return tuple((D(price), D(size)) for price, size in pairs)


def book(minute: float, bids: tuple, asks: tuple, *, yes: bool = True, order: int = 0) -> BookEvent:
    return BookEvent(at=at(minute), order=order, kind="BOOK", is_yes=yes, bids=bids, asks=asks)


def level(minute: float, side: str, price: str, size: str, best: tuple[str | None, str | None] | None = None, *, yes: bool = True, order: int = 0) -> BookEvent:
    """One level now holds ``size``; ``best`` is what the venue said the best bid and ask were afterwards."""
    return BookEvent(
        at=at(minute), order=order, kind="LEVEL", is_yes=yes, side=side, price=D(price), size=D(size),  # type: ignore[arg-type]
        best_bid=None if best is None or best[0] is None else D(best[0]),
        best_ask=None if best is None or best[1] is None else D(best[1]),
        states_quote=best is not None,
    )  # fmt: skip


START = book(0, levels(("0.40", "100"), ("0.39", "500")), levels(("0.42", "80"), ("0.43", "900")))


def replay(events: list[BookEvent], until: float):
    return BookReplay().replay(events, at(until))


# ---- the replay ----------------------------------------------------------------------------------


def test_a_snapshot_gives_prices_and_sizes_minute_by_minute():
    [first, second] = replay([START], until=2)

    assert (first.at, second.at) == (at(0), at(1))
    assert (first.yes_bid, first.yes_ask) == (D("0.40"), D("0.42"))
    assert (first.yes_bid_close, first.yes_ask_close, first.yes_bid_size, first.yes_ask_size) == (D("0.40"), D("0.42"), D("100"), D("80"))
    assert second == first.__class__(**{**first.__dict__, "at": at(1)})  # nothing changed: the quote stands


def test_the_worst_quote_of_the_minute_is_kept_and_the_closing_one_reported():
    events = [
        START,
        level(1.2, "SELL", "0.42", "0", ("0.40", "0.43")),  # the best ask is taken out: the ask steps up to 0.43
        level(1.5, "BUY", "0.38", "300", ("0.40", "0.43")),  # a deeper bid: the best prices stay
        level(1.8, "SELL", "0.41", "60", ("0.40", "0.41")),  # a better ask arrives
    ]

    [_, minute, after] = replay(events, until=3)

    assert (minute.yes_bid, minute.yes_ask) == (D("0.40"), D("0.43"))  # the highest ask seen during the minute
    assert (minute.yes_bid_close, minute.yes_ask_close) == (D("0.40"), D("0.41"))
    assert (minute.yes_bid_size, minute.yes_ask_size) == (D("100"), D("60"))
    assert (after.yes_bid, after.yes_ask) == (D("0.40"), D("0.41"))


def test_events_of_the_no_token_are_the_same_book_seen_from_the_other_side():
    # A NO book: bids 0.57 x 80 and 0.56 x 900, asks 0.60 x 100 and 0.61 x 500 - the YES book of START turned over.
    no_book = book(0, levels(("0.58", "80"), ("0.57", "900")), levels(("0.60", "100"), ("0.61", "500")), yes=False)
    no_level = level(0.5, "BUY", "0.59", "30", ("0.59", "0.60"), yes=False)  # a NO bid at 0.59 is a YES ask at 0.41

    [minute, _] = replay([no_book, no_level], until=2)

    assert (minute.yes_bid_close, minute.yes_ask_close) == (D("0.40"), D("0.41"))
    assert (minute.yes_bid, minute.yes_ask) == (D("0.40"), D("0.42"))  # the ask was 0.42 before the better one came
    assert (minute.yes_bid_size, minute.yes_ask_size) == (D("100"), D("30"))
    turned = on_yes_book(no_level)
    assert (turned.side, turned.price, turned.best_bid, turned.best_ask) == ("SELL", D("0.41"), D("0.40"), D("0.41"))


def test_a_minute_that_did_not_start_with_a_known_quote_is_not_reported():
    quotes = replay([level(0.5, "BUY", "0.40", "10", ("0.40", "0.42"))], until=3)

    # The quote is known from 0:30, so the first minute says nothing about "throughout".
    assert [quote.at for quote in quotes] == [at(1), at(2)]
    assert (quotes[0].yes_bid, quotes[0].yes_ask) == (D("0.40"), D("0.42"))
    assert quotes[0].yes_bid_size is None  # no snapshot yet: the levels are not known, only the venue's best prices


def test_an_empty_side_leaves_no_price():
    events = [START, level(0.5, "BUY", "0.40", "0", ("0.39", "0.42")), level(0.6, "BUY", "0.39", "0", (None, "0.42"))]

    [minute, after] = replay(events, until=2)

    assert minute.yes_bid is None and minute.yes_ask == D("0.42")  # no bid at some point of the minute
    assert (after.yes_bid, after.yes_bid_close, after.yes_bid_size) == (None, None, None)


def test_a_size_is_only_reported_while_the_replayed_book_agrees_with_the_venue():
    # The venue says the best ask is 0.41, but no message ever put a level there: a message was missed.
    [minute, _] = replay([START, level(0.5, "BUY", "0.38", "10", ("0.40", "0.41"))], until=2)

    assert (minute.yes_ask_close, minute.yes_ask_size) == (D("0.41"), None)  # the price is the venue's; the size is not known
    assert (minute.yes_bid_close, minute.yes_bid_size) == (D("0.40"), D("100"))


def test_a_late_copy_of_an_old_snapshot_is_ignored_once_the_book_is_known():
    newer = level(2.0, "SELL", "0.41", "60", ("0.40", "0.41"))
    stale = book(1.0, levels(("0.30", "1")), levels(("0.70", "1")), order=5)  # stamped before the level change, delivered after it

    live = BookReplay()
    live.replay([START, newer], at(3))
    [minute] = live.replay([stale], at(4))

    assert (minute.yes_bid, minute.yes_ask) == (D("0.40"), D("0.41"))


def test_state_carries_over_between_calls_and_reset_forgets_it():
    live = BookReplay()
    first = live.replay([START], at(60))
    second = live.replay([level(61, "SELL", "0.42", "0", ("0.40", "0.43"))], at(120))

    assert len(first) == 60 and len(second) == 60
    assert second[0].at == at(60) and (second[0].yes_ask, second[0].yes_ask_close) == (D("0.42"), D("0.42"))  # the next hour continues the book
    assert (second[1].yes_ask, second[1].yes_ask_close, second[1].yes_ask_size) == (D("0.43"), D("0.43"), D("900"))
    live.reset()
    assert live.replay([], at(180)) == []


# ---- the reader, on a recorded excerpt of the archive --------------------------------------------


def recorded() -> tuple[TrackedMarket, list[BookEvent]]:
    ids = json.loads((SAMPLES / "polymarket_trades.json").read_text())
    market = TrackedMarket.from_ids(ids["condition_id"], ids["tokens"]["YES"], ids["tokens"]["NO"])
    return market, parse_events((SAMPLES / "polymarket_archive_lean.parquet").read_bytes(), [market])[market.condition]


def test_archive_rows_become_book_events():
    market, events = recorded()

    kinds = {kind: sum(1 for event in events if event.kind == kind) for kind in ("BOOK", "LEVEL", "QUOTE")}
    assert kinds == {"BOOK": 16, "LEVEL": 681, "QUOTE": 14}  # trades are not book events and are left out
    change = next(event for event in events if event.kind == "LEVEL")
    assert (change.at, change.is_yes, change.side, change.price, change.size) == (
        datetime(2026, 11, 30, 13, 0, 2, 39000, tzinfo=timezone.utc), True, "SELL", D("0.9720"), D("40.000000"),
    )  # fmt: skip
    assert (change.best_bid, change.best_ask, change.states_quote) == (D("0.9600"), D("0.9610"), True)
    snapshot = next(event for event in events if event.kind == "BOOK")
    assert not snapshot.is_yes and (len(snapshot.bids), len(snapshot.asks)) == (36, 84)  # a snapshot of the NO token's book
    assert market.condition.hex().startswith("8a4196617dcb")


def test_recorded_minutes_replay_to_the_quotes_the_venue_published():
    """2026-11-30 13:00-13:10 UTC: the replayed book against Polymarket's own midpoint series of the same minutes."""
    _, events = recorded()
    published = {int(p["timestamp"]): D(str(p["price"])) for p in json.loads((SAMPLES / "polymarket_price_history.json").read_text())["one_minute"]["data"] if p["resolution_seconds"] == 60}

    quotes = BookReplay().replay(events, at(10))

    assert [quote.at for quote in quotes] == [at(minute) for minute in range(1, 10)]
    for quote in quotes[:-1]:  # 13:01 to 13:08
        assert (quote.yes_bid, quote.yes_ask) == (D("0.9600"), D("0.9610"))
        assert (quote.yes_bid_close + quote.yes_ask_close) / 2 == published[int(quote.at.timestamp())] == D("0.9605")
        assert quote.yes_bid_size > 20000 and quote.yes_ask_size > 15000
    # At 13:09 a taker bought 11,882 NO at 0.04 and emptied the 0.96 bid: the book stepped down.
    last = quotes[-1]
    assert (last.yes_bid, last.yes_ask) == (D("0.9580"), D("0.9610"))
    assert (last.yes_bid_close, last.yes_ask_close, last.yes_bid_size) == (D("0.9580"), D("0.9590"), D("940.040000"))


def test_recorded_minutes_price_as_an_arbitrage_on_real_quotes():
    """The same ten minutes as in test_history, now with Polymarket's real book in place of its midpoint."""
    _, events = recorded()
    bars = kalshi.quote_bars(json.loads((SAMPLES / "kalshi_candlesticks.json").read_text())["candlesticks"])
    estimator = Estimator(notional_qty=D("100"), kalshi_fees=KALSHI, polymarket_fees=POLYMARKET)

    points = history.real_points(bars, BookReplay().replay(events, at(10)))
    [episode] = history.episodes(points, A, estimator)

    assert all(point.real and point.seconds == 60 for point in points) and len(points) == 9
    first = estimator.estimate(points[0], A)
    # Kalshi offered YES at 0.95; NO really cost 1 - 0.96 = 0.04 on Polymarket, with over 20,000 there.
    assert (first.kalshi_ask, first.polymarket_ask, first.qty, first.net_profit, first.real) == (D("0.9500"), D("0.0400"), D("100"), D("0.6291"), True)
    assert (episode.started_at, episode.intervals, episode.real_intervals, episode.quotes) == (at(1), 9, 9, history.REAL)
    assert (episode.peak_net_profit, episode.peak_qty) == (D("0.6291"), D("100"))
    assert history.episodes(points, B, estimator) == []


def test_manifest_entries_are_picked_by_category():
    manifest = {
        "files": [
            {"file": "h.economy.parquet", "role": "lean", "category": "economy", "sub_tag": None},
            {"file": "h.economy.provenance.parquet", "role": "provenance", "category": "economy", "sub_tag": None},
            {"file": "h.crypto.bitcoin.parquet", "role": "lean", "category": "crypto", "sub_tag": "bitcoin"},
            {"file": "h.opening_state.parquet", "role": "opening_state"},
        ]
    }

    assert [entry["file"] for entry in ArchiveClient.lean_files(manifest, {("economy", None)})] == ["h.economy.parquet"]
    assert [entry["file"] for entry in ArchiveClient.lean_files(manifest, {("crypto", "bitcoin")})] == ["h.crypto.bitcoin.parquet"]
