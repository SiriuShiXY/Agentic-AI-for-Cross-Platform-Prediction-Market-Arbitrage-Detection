#!/usr/bin/env python3
"""Load the Fed order books of a pmxt segment into the scanner's tick store (``arbscan.ticks``).

Every pair of fed_pairs.json becomes two streams - Kalshi's YES book and Polymarket's YES book -
written as the tick store's rows: a restart with the full book, then one row per level whose size
changed, in the venue's own time. The cleaning is the one the replay validated:

  Kalshi      level changes in venue time; changes stored once although they happened twice are
              put back from Kalshi's own trade list; snapshots are placed by the consistency test
              of pmxt_replay.kalshi_timeline, and a snapshot that does not fit restarts the book.
              Only the stretches that test confirms are marked usable. Kalshi lists bids on both
              sides; its NO bids are written as YES asks at 1 - price.
  Polymarket  the YES token: full books and level changes by venue millisecond, levels beyond the
              best prices the venue itself states dropped. A side whose best price is not the one
              the venue states is marked unusable until it is again. (The NO token mirrors the YES
              token level for level, so it is not stored.)

The full book is written again at every UTC midnight, so a reader can start at any day.

    export DATABASE_URL=postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/arbscan
    demo/backend/.venv/bin/python -I collectors/pmxt/pmxt_to_sql.py load /Volumes/T7/data/pmxt_fed_0514_0522
    demo/backend/.venv/bin/python -I collectors/pmxt/pmxt_to_sql.py check /Volumes/T7/data/pmxt_fed_0514_0522

``check`` reads the stored quotes back from SQL and compares Kalshi's best bid and ask at every
minute end with Kalshi's own one-minute candlesticks.
"""

from __future__ import annotations

import argparse
import bisect
import glob
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # the sibling modules below; -I keeps the script's folder off the path

from sqlalchemy import select  # noqa: E402

from arbscan import ticks  # noqa: E402
from arbscan.db.models import TickQuoteRow  # noqa: E402
from arbscan.db.session import session_scope  # noqa: E402
from arbscan.venues import kalshi as kalshi_venue  # noqa: E402
from arbscan.venues import polymarket as polymarket_venue  # noqa: E402
from pmxt_check import kalshi_events  # noqa: E402
from pmxt_replay import DEFAULT_END, DEFAULT_START, KALSHI_CHARGE_STEP, PAIRS_FILE, StoringDelay, hour_us, hours_between, kalshi_fills, kalshi_timeline, polymarket_tokens  # noqa: E402

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY_US = 86_400_000_000
UpdateRows = list[tuple]


def moment(us: int) -> datetime:
    return EPOCH + timedelta(microseconds=us)


def price_text(pips: int) -> str:
    """A price held as whole ten-thousandths, as a decimal string."""
    return f"{pips // 10000}.{pips % 10000:04d}"


def size_text(millionths: int) -> str:
    return f"{millionths // 1_000_000}.{millionths % 1_000_000:06d}"


class Emitter:
    """One stream's rows as they are produced: the updates, and the quote after each change of the top of the book."""

    def __init__(self) -> None:
        self.updates: UpdateRows = []
        self.quotes: list[tuple] = []
        self.seq = 0
        self._last_quote: tuple | None = None
        self._quoted_at = 0

    def add(self, us: int, kind: str, side: str | None = None, price: object = None, size: object = None) -> None:
        self.seq += 1
        self.updates.append((self.seq, moment(us), kind, side, price, size))

    def quote(self, us: int, bid: object, bid_size: object, ask: object, ask_size: object, usable: bool) -> None:
        key = (bid, bid_size, ask, ask_size, usable)
        if key != self._last_quote and self.seq > self._quoted_at:
            self.quotes.append((self.seq, moment(us), bid, bid_size, ask, ask_size, usable))
            self._last_quote, self._quoted_at = key, self.seq


# ---------- Kalshi ----------


def kalshi_stream(items: list[tuple], verified: list[tuple[int, int]], end_us: int) -> tuple[Emitter, dict]:
    """A ticker's cleaned timeline as tick-store rows of its YES book."""
    out = Emitter()
    yes: dict[int, int] = {}  # resting YES bids: price in pips -> size in millionths
    no: dict[int, int] = {}  # resting NO bids; each is a YES ask at 10000 - price
    started = usable = False
    span = 0
    day: int | None = None
    restarts = checkpoints = 0
    usable_us = 0
    usable_since = 0
    last = 0

    def quote(us: int) -> None:
        bid, ask_from = (max(yes) if yes else None), (max(no) if no else None)
        out.quote(
            us,
            price_text(bid) if bid is not None else None,
            size_text(yes[bid]) if bid is not None else None,
            price_text(10000 - ask_from) if ask_from is not None else None,
            size_text(no[ask_from]) if ask_from is not None else None,
            usable,
        )

    def whole_book(us: int) -> None:
        out.add(us, ticks.RESET)
        for price in sorted(yes, reverse=True):
            out.add(us, ticks.LEVEL, ticks.BID, price_text(price), size_text(yes[price]))
        for price in sorted(no, reverse=True):
            out.add(us, ticks.LEVEL, ticks.ASK, price_text(10000 - price), size_text(no[price]))

    for when, kind, payload in items:
        if when >= end_us:
            break
        # Confirmed stretches can touch: one ends at the very event the next starts from. So whether
        # this event lies in one is asked of the clock, not of the order the stretches came in.
        while span < len(verified) and verified[span][1] < when:
            span += 1
        confirmed = span < len(verified) and verified[span][0] <= when
        if usable and not confirmed:  # the confirmed stretch ended before this event
            ended = verified[span - 1][1]
            out.add(ended, ticks.UNUSABLE)
            usable_us += ended - usable_since
            usable = False
            quote(ended)
        if started and day is not None and when // DAY_US != day:  # a new UTC day: write the book again
            midnight = (when // DAY_US) * DAY_US
            whole_book(midnight)
            out.add(midnight, ticks.USABLE if usable else ticks.UNUSABLE)
            checkpoints += 1
        day = when // DAY_US
        if kind == 0:
            new_yes = {price: size for (side, price), size in payload.items() if side == "yes" and size > 0}
            new_no = {price: size for (side, price), size in payload.items() if side == "no" and size > 0}
            if not started:
                yes, no, started = new_yes, new_no, True
                whole_book(when)
            else:  # the book starts again after a loss: write what differs
                restarts += 1
                for price in sorted(yes.keys() | new_yes.keys()):
                    if yes.get(price) != new_yes.get(price):
                        out.add(when, ticks.LEVEL, ticks.BID, price_text(price), size_text(new_yes.get(price, 0)))
                for price in sorted(no.keys() | new_no.keys()):
                    if no.get(price) != new_no.get(price):
                        out.add(when, ticks.LEVEL, ticks.ASK, price_text(10000 - price), size_text(new_no.get(price, 0)))
                yes, no = new_yes, new_no
        elif started:
            side, price, delta = payload
            book = yes if side == "yes" else no
            size = book.get(price, 0) + delta
            if size <= 0:
                book.pop(price, None)
                size = 0
            else:
                book[price] = size
            out.add(when, ticks.LEVEL, ticks.BID if side == "yes" else ticks.ASK, price_text(price if side == "yes" else 10000 - price), size_text(size))
        else:
            continue
        if confirmed and not usable:  # after the rows of the snapshot that starts the stretch
            out.add(when, ticks.USABLE)
            usable, usable_since = True, when
        last = when
        quote(when)
    if usable:  # nothing after the last confirmed event is confirmed
        closing = max(last, min(verified[span][1], end_us)) if span < len(verified) else last
        out.add(closing, ticks.UNUSABLE)
        usable_us += closing - usable_since
        usable = False
        quote(closing)
    return out, {"restarts_after_a_loss": restarts, "daily_checkpoints": checkpoints, "usable_hours": round(usable_us / 3.6e9, 2)}


# ---------- Polymarket ----------


def polymarket_stream(groups: list[tuple[int, list[tuple]]], end_us: int) -> tuple[Emitter, dict]:
    """A YES token's rows, grouped by venue millisecond, as tick-store rows."""
    out = Emitter()
    buy: dict[Decimal, Decimal] = {}
    sell: dict[Decimal, Decimal] = {}
    ready = False
    known = {ticks.BID: False, ticks.ASK: False}
    day: int | None = None
    books = repairs = checkpoints = 0
    unknown_us = {ticks.BID: 0, ticks.ASK: 0}
    unknown_since: dict[str, int | None] = {ticks.BID: None, ticks.ASK: None}
    last = 0

    def quote(us: int) -> None:
        bid, ask = (max(buy) if buy else None), (min(sell) if sell else None)
        out.quote(us, bid, buy[bid] if bid is not None else None, ask, sell[ask] if ask is not None else None, known[ticks.BID] and known[ticks.ASK])

    def whole_book(us: int) -> None:
        out.add(us, ticks.RESET)
        for price in sorted(buy, reverse=True):
            out.add(us, ticks.LEVEL, ticks.BID, price, buy[price])
        for price in sorted(sell):
            out.add(us, ticks.LEVEL, ticks.ASK, price, sell[price])

    for when, rows in groups:
        if when >= end_us:
            break
        if ready and day is not None and when // DAY_US != day:
            midnight = (when // DAY_US) * DAY_US
            whole_book(midnight)
            for side in (ticks.BID, ticks.ASK):
                out.add(midnight, ticks.USABLE if known[side] else ticks.UNUSABLE, side)
            checkpoints += 1
        day = when // DAY_US

        before: dict[tuple[str, Decimal], Decimal | None] = {}  # every level this millisecond touches, as it was
        got_book = False
        for kind, bids, asks, *_ in rows:
            if kind == "book":
                new_buy = {Decimal(level[0]): Decimal(level[1]) for level in json.loads(bids or "[]")}
                new_sell = {Decimal(level[0]): Decimal(level[1]) for level in json.loads(asks or "[]")}
                for price in buy.keys() | new_buy.keys():
                    before.setdefault((ticks.BID, price), buy.get(price))
                for price in sell.keys() | new_sell.keys():
                    before.setdefault((ticks.ASK, price), sell.get(price))
                buy, sell, got_book = new_buy, new_sell, True
                books += 1
        if not ready and not got_book:
            continue  # level changes before the first full book have nothing to change
        first, ready = not ready, True
        now_known = dict(known)
        if got_book:
            now_known = {ticks.BID: True, ticks.ASK: True}
        stated = None
        for kind, _, _, price, size, side, best_bid, best_ask in rows:  # sizes are absolute, so a book in the same millisecond is no problem
            if kind != "price_change":
                continue
            book, tag = (sell, ticks.ASK) if side == "SELL" else (buy, ticks.BID)
            before.setdefault((tag, price), book.get(price))
            if size == 0:
                book.pop(price, None)
            else:
                book[price] = size
            stated = (best_bid, best_ask)
        if stated is not None and stated[0] is not None and stated[1] is not None:  # the venue's own best prices: nothing can rest beyond them
            beyond = [(ticks.BID, level) for level in buy if level > stated[0]] + [(ticks.ASK, level) for level in sell if level < stated[1]]
            for tag, level in beyond:
                book = buy if tag == ticks.BID else sell
                before.setdefault((tag, level), book[level])
                del book[level]
            repairs += bool(beyond)
            highest, lowest = (max(buy) if buy else None), (min(sell) if sell else None)
            now_known = {
                ticks.BID: highest == stated[0] or (highest is None and not 0 < stated[0] < 1),
                ticks.ASK: lowest == stated[1] or (lowest is None and not 0 < stated[1] < 1),
            }

        if first:
            whole_book(when)
        else:
            for (tag, price), was in before.items():
                size = (buy if tag == ticks.BID else sell).get(price)
                if size != was:
                    out.add(when, ticks.LEVEL, tag, price, size if size is not None else Decimal(0))
        for side in (ticks.BID, ticks.ASK):
            if first or now_known[side] != known[side]:
                out.add(when, ticks.USABLE if now_known[side] else ticks.UNUSABLE, side)
                if not now_known[side]:
                    unknown_since[side] = when
                elif unknown_since[side] is not None:
                    unknown_us[side] += when - unknown_since[side]
                    unknown_since[side] = None
        known = now_known
        last = when
        quote(when)
    for side in (ticks.BID, ticks.ASK):
        if unknown_since[side] is not None:
            unknown_us[side] += last - unknown_since[side]
    stats = {
        "full_books": books,
        "best_price_repairs": repairs,
        "daily_checkpoints": checkpoints,
        "hours_bid_side_unusable": round(unknown_us[ticks.BID] / 3.6e9, 2),
        "hours_ask_side_unusable": round(unknown_us[ticks.ASK] / 3.6e9, 2),
    }
    return out, stats


# ---------- commands ----------


def load(args: argparse.Namespace) -> int:
    data = Path(args.data)
    spec = json.loads((data / "fed_pairs.json").read_text()) if (data / "fed_pairs.json").exists() else json.loads(PAIRS_FILE.read_text())
    pairs = spec["pairs"]
    start, end = hour_us(args.start), hour_us(args.end) + 3_600_000_000
    hours = hours_between(args.start, args.end)
    late = [(datetime.strptime(args.end, "%Y-%m-%dT%H") + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in (1, 2)]  # rows of the span that were stored after it

    kalshi_fees = kalshi_venue.fee_schedule(spec["kalshi_series"], charge_step=KALSHI_CHARGE_STEP)
    files = [data / "kalshi_fed" / f"kalshi_fed_{hour}.parquet" for hour in hours + late]
    changes, snapshots = kalshi_events([path for path in files if path.exists()], None)
    delay = StoringDelay(changes)
    rng, weights = random.Random(20260514), {}
    tokens = polymarket_tokens(data / "polymarket_fed", hours + late, {pair["polymarket_yes_token"] for pair in pairs})
    print(f"read {sum(len(rows) for rows in changes.values()):,} Kalshi level changes and {sum(len(group[1]) for groups in tokens.values() for group in groups):,} Polymarket rows of the YES tokens", flush=True)

    totals = {"updates": 0, "quotes": 0}
    for pair in pairs:
        ticker = pair["kalshi_ticker"]
        key = ticker.split("-", 1)[1] if "-" in ticker else ticker  # "26JUN-H0": the name both streams of the pair share
        label = f"{pair['meeting']} · {pair['outcome']}"
        settles = datetime.fromisoformat(pair["meeting"]).replace(tzinfo=timezone.utc) + timedelta(hours=18)  # the decision is announced at 18:00 UTC

        fills = kalshi_fills(data / "kalshi_official" / "trades", ticker)
        items, verified, stats = kalshi_timeline(changes.get(ticker, []), snapshots.get(ticker, []), fills, delay, rng, weights)
        kalshi_rows, kalshi_stats = kalshi_stream(items, verified, end)
        polymarket_fees = polymarket_venue.fee_schedule({"feesEnabled": pair["polymarket_fees_enabled"], "feeSchedule": pair["polymarket_fee_schedule"], "feeType": "economics_fees"})
        polymarket_rows, polymarket_stats = polymarket_stream(tokens.get(pair["polymarket_yes_token"], []), end)

        with session_scope() as session:
            common = dict(source=ticks.SOURCE_PMXT, label=label, pair_key=key, settles_at=settles)
            kalshi = ticks.ensure_stream(
                session, venue="KALSHI", instrument=ticker, market_ref=ticker.rsplit("-", 1)[0], price_tick=Decimal("0.01"), min_order=Decimal("0.01"),
                fee_schedule=kalshi_fees.model_dump(mode="json") if kalshi_fees else None, **common,
            )  # fmt: skip
            written = ticks.replace_stream(session, kalshi, kalshi_rows.updates, kalshi_rows.quotes, {"span": [args.start, args.end], **stats, **kalshi_stats})
            polymarket = ticks.ensure_stream(
                session, venue="POLYMARKET", instrument=pair["polymarket_yes_token"], market_ref=pair["polymarket_condition_id"], price_tick=Decimal("0.001"),
                min_order=Decimal(pair["polymarket_min_order"]), fee_schedule=polymarket_fees.model_dump(mode="json") if polymarket_fees else None, **common,
            )  # fmt: skip
            also = ticks.replace_stream(session, polymarket, polymarket_rows.updates, polymarket_rows.quotes, {"span": [args.start, args.end], **polymarket_stats})
        totals["updates"] += written[0] + also[0]
        totals["quotes"] += written[1] + also[1]
        print(
            f"{key:<11} Kalshi {written[0]:>7,} updates, {written[1]:>7,} quotes, {kalshi_stats['restarts_after_a_loss']:>2} restarts, usable {kalshi_stats['usable_hours']:>6.1f} h | "
            f"Polymarket {also[0]:>8,} updates, {also[1]:>8,} quotes, {polymarket_stats['best_price_repairs']:>5,} repairs, "
            f"unusable bid {polymarket_stats['hours_bid_side_unusable']:.2f} h / ask {polymarket_stats['hours_ask_side_unusable']:.2f} h",
            flush=True,
        )
    print(f"stored {totals['updates']:,} updates and {totals['quotes']:,} quotes in {2 * len(pairs)} streams (source {ticks.SOURCE_PMXT})")
    return 0


def check(args: argparse.Namespace) -> int:
    """Kalshi's stored best bid and ask at every minute end against Kalshi's own one-minute candlesticks."""
    data = Path(args.data)
    start, end = hour_us(args.start), hour_us(args.end) + 3_600_000_000
    compared = equal = 0
    with session_scope() as session:
        for stream in ticks.streams_of(session, ticks.SOURCE_PMXT):
            if stream.venue != "KALSHI":
                continue
            found = sorted(glob.glob(str(data / "kalshi_official" / "candles" / f"{stream.instrument}_*.json")))
            if not found:
                continue
            rows = session.execute(select(TickQuoteRow.ts, TickQuoteRow.bid, TickQuoteRow.ask).where(TickQuoteRow.stream_id == stream.id).order_by(TickQuoteRow.seq)).all()
            moments = [int((row.ts - EPOCH) / timedelta(microseconds=1)) for row in rows]
            mine = same = 0
            for bar in json.loads(Path(found[-1]).read_text()):
                close = int(bar["end_period_ts"]) * 1_000_000
                at = bisect.bisect_right(moments, close) - 1
                if at < 0 or not start <= close < end:
                    continue
                mine += 1
                top = (rows[at].bid or Decimal(0), rows[at].ask or Decimal(1))  # the candlestick reports an empty side as 0 or 1
                same += top == (Decimal(bar["yes_bid"]["close"]), Decimal(bar["yes_ask"]["close"]))
            compared, equal = compared + mine, equal + same
            # Kept with the stream, so that whatever shows the stream can also show what it was checked against.
            stream.quality = {**(stream.quality or {}), "candle_check": {"minutes": mine, "equal": same}}
            print(f"{stream.pair_key:<11} minute closes equal to Kalshi's own {same:>5,} of {mine:>5,}")
    print(f"all Kalshi streams: {equal:,} of {compared:,} minute closes equal ({100 * equal / compared:.2f}%)" if compared else "no candlesticks found")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler in (("load", load), ("check", check)):
        command = commands.add_parser(name)
        command.add_argument("data", help="segment folder holding kalshi_fed/, polymarket_fed/, kalshi_official/ and fed_pairs.json")
        command.add_argument("--start", default=DEFAULT_START)
        command.add_argument("--end", default=DEFAULT_END)
        command.set_defaults(handler=handler)
    args = parser.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
