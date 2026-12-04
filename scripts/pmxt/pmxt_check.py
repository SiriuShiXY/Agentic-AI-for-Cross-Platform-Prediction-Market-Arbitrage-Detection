#!/usr/bin/env python3
"""Check the hourly Fed files written by pmxt_fed.py for missing events.

  kalshi      replay every market from its snapshots and level changes across all hours, in the
              venue's own time; every snapshot must fit the level changes around it. With
              --candles, also compare the rebuilt best bid and ask at each minute's end with
              Kalshi's own one-minute candlesticks (fetched from its public API, cached there).
  polymarket  replay each token in the venue's own time; compare the best bid and ask that every
              level change states with the top of the rebuilt book, and every later full book
              with the rebuilt one.

A mismatch means the archive is missing events there; the files themselves are read correctly.
"""

from __future__ import annotations

import argparse
import bisect
import collections
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import time
import urllib.request

import pyarrow as pa
import pyarrow.compute  # noqa: F401  (pa.compute)
import pyarrow.parquet as pq

ZERO, ONE = Decimal(0), Decimal(1)
KALSHI_CANDLES = "https://api.elections.kalshi.com/trade-api/v2/historical/markets/{ticker}/candlesticks?start_ts={start}&end_ts={end}&period_interval=1"
KALSHI_TRADES = "https://api.elections.kalshi.com/trade-api/v2/historical/trades?ticker={ticker}&min_ts={start}&max_ts={end}&limit=1000"
CANDLES_PER_CALL = 4500  # the venue refuses a time range of more than 5000 periods
PAIRS_FILE = Path(__file__).with_name("fed_pairs.json")


def stamp(value: int, unit: int) -> str:
    return datetime.fromtimestamp(value / unit, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def hourly_files(folder: Path, venue: str) -> list[Path]:
    return sorted(folder.glob(f"{venue}_fed_*.parquet"))


# ---------- Kalshi ----------
#
# pmxt stamps every row with the time it was stored (timestamp_received), which in this archive
# runs from under a second to over an hour behind the venue. Level changes also carry the venue's
# own time; snapshots do not. So the replay orders level changes by venue time and has to work out
# where each snapshot belongs among them.
#
# With no event lost, every snapshot equals one fixed starting book plus all level changes up to
# the snapshot's (unknown) moment. Sizes add up, so a weighted sum over levels turns that into
# plain arithmetic: for snapshot k with weighted sum A_k taken after level change i, A_k - G_i is
# the same number B for every snapshot, G_i being the running weighted sum of the level changes.
# A run of snapshots that share such a B is internally complete; where B changes, events were lost.

MASK = (1 << 64) - 1
WINDOW_US = 2 * 3600 * 1_000_000  # how far behind the venue a stored snapshot may be
SLACK_US = 2_000_000


def kalshi_events(files: list[Path], wanted: set[str] | None):
    """Level changes and snapshots of every wanted ticker, as plain integers."""
    changes: dict[str, list[tuple]] = collections.defaultdict(list)  # (venue us, received ms, side, price x1e4, size change x1e6)
    snapshots: dict[str, list[tuple]] = collections.defaultdict(list)  # (received ms, {(side, price): size})
    for path in files:
        table = pq.read_table(path)
        if wanted is not None:
            table = table.filter(pa.compute.is_in(table["market_ticker"], value_set=pa.array(sorted(wanted))))
        columns = zip(
            table["market_ticker"].to_pylist(),
            table["timestamp_received"].cast(pa.int64()).to_pylist(),
            table["timestamp"].cast(pa.int64()).to_pylist(),
            table["event_type"].to_pylist(),
            table["yes_bids"].to_pylist(),
            table["no_bids"].to_pylist(),
            table["price"].to_pylist(),
            table["delta"].to_pylist(),
            table["side"].to_pylist(),
        )
        for ticker, received, venue, kind, yes, no, price, delta, side in columns:
            if kind == "orderbook_snapshot":
                book = {("yes", int(level["1"] * 10000)): int(level["2"] * 1_000_000) for level in yes or []}
                book.update({("no", int(level["1"] * 10000)): int(level["2"] * 1_000_000) for level in no or []})
                snapshots[ticker].append((received, book))
            else:
                changes[ticker].append((venue, received, side, int(price * 10000), int(delta * 1_000_000)))
    return changes, snapshots


def kalshi_ticker(ticker: str, raw_changes: list[tuple], raw_snapshots: list[tuple], weights: dict, rng, fills: list[tuple] | None = None) -> dict:
    """Place every snapshot among the level changes and split the ticker's history into complete runs."""
    raw_changes.sort()
    changes, seen = [], set()
    for change in raw_changes:  # the same event stored twice counts once
        key = (change[0], change[2], change[3], change[4])
        if key not in seen:
            seen.add(key)
            changes.append(change)
    restored = orphans = 0
    if fills:
        # The archive keeps one row for level changes that are identical down to the microsecond, so a
        # sweep through two resting orders of the same size loses one of them. Kalshi's trade list has
        # every fill; put back the copies that are missing.
        wanted = collections.Counter(fills)
        received_at = {(change[0], change[2], change[3], change[4]): change[1] for change in changes}
        for key, count in wanted.items():
            if key in received_at:
                for _ in range(count - 1):
                    changes.append((key[0], received_at[key], key[1], key[2], key[3]))
                    restored += 1
            else:
                orphans += count  # a fill with no level change stored at all: the capture was down
        changes.sort()
    times = [change[0] for change in changes]
    running, total = [], 0
    for _, _, side, price, size in changes:
        total = (total + size * weights.setdefault((side, price), rng.getrandbits(64) | 1)) & MASK
        running.append(total)
    snapshots = sorted(raw_snapshots, key=lambda item: item[0])

    def candidates(index: int) -> dict[int, int]:
        """Every value B this snapshot allows, with the latest level change it would then follow (-1: none)."""
        received, book = snapshots[index]
        value = sum(size * weights.setdefault(level, rng.getrandbits(64) | 1) for level, size in book.items()) & MASK
        low = bisect.bisect_left(times, received * 1000 - WINDOW_US) - 1
        high = bisect.bisect_right(times, received * 1000 + SLACK_US) - 1
        out = {}
        for at in range(max(low, -1), high + 1):
            out[(value - (running[at] if at >= 0 else 0)) & MASK] = at
        return out

    runs = []  # each: first snapshot, last snapshot, the values still possible, cut of the first snapshot per value
    index = 0
    cache: dict[int, dict[int, int]] = {}
    while index < len(snapshots):
        first = cache.pop(index, None) or candidates(index)
        possible = set(first)
        last = index
        while last + 1 < len(snapshots):
            following = cache.get(last + 1) or candidates(last + 1)
            common = possible & following.keys()
            if not common:
                cache[last + 1] = following
                break
            possible = common
            last += 1
        runs.append({"first": index, "last": last, "values": possible, "cuts": first})
        index = last + 1

    # Rebuild the book through each run and note every change of the best bid and ask in venue time.
    tops: list[tuple[int, int, int]] = []  # (venue us, best YES bid x1e4, best YES ask x1e4)
    spans = []  # (from us, to us, verified): verified spans lie between two snapshots of one run
    lags = []
    for number, run in enumerate(runs):
        value = max(run["values"], key=lambda item: run["cuts"][item])  # any is right; they describe the same book
        received, book = snapshots[run["first"]]
        cut = run["cuts"][value]
        start = times[cut] if cut >= 0 else min(received * 1000, times[0] if times else received * 1000) - 1
        if cut >= 0 and number == 0:
            start = times[cut]
        book = dict(book)
        stop = len(changes)
        if number + 1 < len(runs):
            following = runs[number + 1]
            next_value = max(following["values"], key=lambda item: following["cuts"][item])
            stop = following["cuts"][next_value] + 1
        last_received = snapshots[run["last"]][0]
        last_cut = candidates(run["last"]).get(value, cut) if run["last"] != run["first"] else cut
        verified_until = times[last_cut] if last_cut >= 0 else start

        def top() -> tuple[int, int]:
            bids = [price for (side, price), size in book.items() if side == "yes" and size > 0]
            offers = [price for (side, price), size in book.items() if side == "no" and size > 0]
            return (max(bids) if bids else 0, 10000 - max(offers) if offers else 10000)

        tops.append((start, *top()))
        for at in range(cut + 1, max(cut + 1, stop)):
            when, _, side, price, size = changes[at]
            level = (side, price)
            book[level] = book.get(level, 0) + size
            if book[level] <= 0:
                del book[level]
            current = top()
            if tops[-1][1:] != current:
                tops.append((when, *current))
        end = times[stop - 1] if stop - 1 >= 0 and stop > cut + 1 else start
        spans.append((start, verified_until, True))
        if end > verified_until:
            spans.append((verified_until, end, False))
        for at in range(run["first"], run["last"] + 1):
            where = candidates(at).get(value)
            if where is not None and where >= 0:
                lags.append(snapshots[at][0] * 1000 - times[where])
        del last_received
    return {
        "changes": len(changes),
        "repeats": len(raw_changes) - (len(changes) - restored),
        "restored": restored,
        "orphans": orphans,
        "fills": len(fills or []),
        "snapshots": len(snapshots),
        "runs": runs,
        "tops": tops,
        "spans": spans,
        "lags": lags,
        "snapshot_times": [item[0] for item in snapshots],
    }


def kalshi_candles(ticker: str, start: int, end: int, cache: Path) -> dict[int, tuple[int, int]]:
    target = cache / f"{ticker}_{start}_{end}.json"
    if target.exists():
        bars = json.loads(target.read_text())
    else:
        bars, cursor = [], start
        while cursor < end:
            chunk_end = min(end, cursor + CANDLES_PER_CALL * 60)
            request = urllib.request.Request(KALSHI_CANDLES.format(ticker=ticker, start=cursor, end=chunk_end), headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(request, timeout=120) as response:
                bars.extend(json.load(response).get("candlesticks") or [])
            cursor = chunk_end
            time.sleep(0.2)
        target.write_text(json.dumps(bars))
    return {int(bar["end_period_ts"]): (int(Decimal(bar["yes_bid"]["close"]) * 10000), int(Decimal(bar["yes_ask"]["close"]) * 10000)) for bar in bars}


def kalshi_trades(ticker: str, start: int, end: int, cache: Path) -> list[tuple[int, str, int, int]]:
    """Every trade of a market from Kalshi's public API as the level change it caused: (venue us, side, price x1e4, size change x1e6)."""
    target = cache / f"{ticker}_{start}_{end}.json"
    if target.exists():
        trades = json.loads(target.read_text())
    else:
        trades, cursor = [], ""
        while True:
            url = KALSHI_TRADES.format(ticker=ticker, start=start, end=end) + (f"&cursor={cursor}" if cursor else "")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}), timeout=120) as response:
                page = json.load(response)
            trades.extend(page.get("trades") or [])
            cursor = page.get("cursor") or ""
            if not cursor or not page.get("trades"):
                break
            time.sleep(0.15)
        target.write_text(json.dumps(trades))
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    out = []
    for trade in trades:
        moment = (datetime.fromisoformat(trade["created_time"].replace("Z", "+00:00")) - epoch) // timedelta(microseconds=1)
        size = -int(Decimal(trade["count_fp"]) * 1_000_000)
        if trade["taker_side"] == "yes":  # the taker bought YES from resting NO bids
            out.append((moment, "no", int(Decimal(trade["no_price_dollars"]) * 10000), size))
        else:
            out.append((moment, "yes", int(Decimal(trade["yes_price_dollars"]) * 10000), size))
    return out


def check_kalshi(args: argparse.Namespace) -> int:
    import random

    files = hourly_files(Path(args.folder), "kalshi")
    paired = [pair["kalshi_ticker"] for pair in json.loads(PAIRS_FILE.read_text())["pairs"]]
    changes, snapshots = kalshi_events(files, None if args.all else set(paired))
    rng, weights = random.Random(20260514), {}
    first = datetime.strptime(files[0].stem.rsplit("_", 1)[1], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    last = datetime.strptime(files[-1].stem.rsplit("_", 1)[1], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    start, end = int(first.timestamp()), int(last.timestamp()) + 3600
    fills: dict[str, list[tuple]] = {}
    if args.trades:
        Path(args.trades).mkdir(parents=True, exist_ok=True)
        for ticker in sorted(set(changes) | set(snapshots)):
            fills[ticker] = kalshi_trades(ticker, start - 7200, end, Path(args.trades))
    results = {ticker: kalshi_ticker(ticker, changes[ticker], snapshots[ticker], weights, rng, fills.get(ticker)) for ticker in sorted(set(changes) | set(snapshots))}
    if args.trades:
        print(f"kalshi trades: {sum(len(items) for items in fills.values()):,} fills from the venue; identical level changes put back: {sum(result['restored'] for result in results.values()):,}; fills with no level change stored at all: {sum(result['orphans'] for result in results.values()):,}")

    total_changes = sum(result["changes"] for result in results.values())
    total_snapshots = sum(result["snapshots"] for result in results.values())
    total_repeats = sum(result["repeats"] for result in results.values())
    breaks = sum(len(result["runs"]) - 1 for result in results.values())
    lone = sum(1 for result in results.values() for run in result["runs"] if run["first"] == run["last"])
    lags = sorted(lag for result in results.values() for lag in result["lags"])
    print(f"kalshi: {len(files)} hourly files, {len(results)} tickers, {total_changes:,} level changes (after dropping {total_repeats:,} stored twice), {total_snapshots:,} snapshots")
    print(f"    runs of snapshots that agree with the level changes between them: {sum(len(result['runs']) for result in results.values()):,}; breaks between runs: {breaks:,}; runs of a single snapshot: {lone:,}")
    if lags:
        print(f"    how far behind the venue snapshots were stored, seconds: median {lags[len(lags) // 2] / 1e6:.1f}, p90 {lags[int(len(lags) * 0.9)] / 1e6:.1f}, p99 {lags[int(len(lags) * 0.99)] / 1e6:.1f}, max {lags[-1] / 1e6:.1f}")
    break_hours: collections.Counter = collections.Counter()
    for result in results.values():
        for run in result["runs"][1:]:
            break_hours[stamp(result["snapshot_times"][run["first"]], 1000)[:13]] += 1
    print(f"    hours in which a break shows up: {len(break_hours)}; busiest: " + ", ".join(f"{hour}h x{n}" for hour, n in break_hours.most_common(10)))
    print("    ticker | level changes | snapshots | complete runs | breaks at (when the first snapshot after the break was stored)")
    for ticker in paired:
        result = results.get(ticker)
        if result is None:
            print(f"    {ticker} | no rows")
            continue
        at = [stamp(result["snapshot_times"][run["first"]], 1000)[5:16] for run in result["runs"][1:]]
        print(f"    {ticker} | {result['changes']:,} | {result['snapshots']:,} | {len(result['runs'])} | {', '.join(at[:8]) or '-'}{' ...' if len(at) > 8 else ''}")

    if args.candles:
        cache = Path(args.candles)
        cache.mkdir(parents=True, exist_ok=True)
        print("    against Kalshi's one-minute candlesticks (closing best bid and ask): ticker | candles | compared | equal | of those, in unverified stretches: compared / equal | first mismatches")
        sums = collections.Counter()
        wrong_hours: collections.Counter = collections.Counter()
        for ticker in paired:
            result = results.get(ticker)
            if result is None:
                continue
            bars = kalshi_candles(ticker, start, end, cache)
            points = result["tops"]
            moments = [point[0] for point in points]
            loose = [(a, b) for a, b, verified in result["spans"] if not verified]
            count = collections.Counter()
            wrong = []
            for minute_end, bar in sorted(bars.items()):
                moment = minute_end * 1_000_000
                at = bisect.bisect_right(moments, moment) - 1
                if at < 0:
                    continue
                unverified = any(a < moment <= b for a, b in loose)
                count["compared"] += 1
                count["loose compared"] += unverified
                if points[at][1:] == bar:
                    count["equal"] += 1
                    count["loose equal"] += unverified
                else:
                    wrong_hours[stamp(minute_end, 1)[:13]] += 1
                    if len(wrong) < 3:
                        wrong.append(f"{stamp(minute_end, 1)[5:16]} {points[at][1] / 10000:g}/{points[at][2] / 10000:g} vs {bar[0] / 10000:g}/{bar[1] / 10000:g}")
            count["candles"] = len(bars)
            sums.update(count)
            print(f"    {ticker} | {len(bars):,} | {count['compared']:,} | {count['equal']:,} | {count['loose compared']:,} / {count['loose equal']:,} | {'; '.join(wrong) or '-'}")
        print(f"    all paired tickers: {sums['candles']:,} candles, {sums['compared']:,} compared, {sums['equal']:,} equal ({sums['equal'] / max(sums['compared'], 1):.2%}); in unverified stretches {sums['loose compared']:,} compared, {sums['loose equal']:,} equal")
        print(f"    hours holding the mismatches: {len(wrong_hours)}; busiest: " + ", ".join(f"{hour}h x{n}" for hour, n in wrong_hours.most_common(10)))
    return 0


# ---------- Polymarket ----------


def check_polymarket(args: argparse.Namespace) -> int:
    """Replay every token in the venue's own time and compare with what the venue itself states.

    Rows are replayed by venue timestamp, not by when pmxt stored them: a full book is stored up
    to tens of seconds after the moment it describes. Each level change carries the best bid and
    ask after it; where the rebuilt top disagrees, a level change is missing from the archive, and
    the stated prices are used to drop levels that can no longer be resting.
    """
    files = hourly_files(Path(args.folder), "polymarket")
    books: dict[str, dict[str, dict[Decimal, Decimal]]] = {}
    total: collections.Counter = collections.Counter()
    by_day: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    markets, tokens = set(), set()
    carry: dict[str, list[tuple]] = {}  # rows whose venue time falls after the end of their file's hour stay for the next file
    for number, path in enumerate(files):
        table = pq.read_table(path, columns=["timestamp_received", "timestamp", "market", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"])
        columns = zip(
            table["asset_id"].to_pylist(),
            table["timestamp"].cast(pa.int64()).to_pylist(),
            table["timestamp_received"].cast(pa.int64()).to_pylist(),
            table["event_type"].to_pylist(),
            table["bids"].to_pylist(),
            table["asks"].to_pylist(),
            table["price"].to_pylist(),
            table["size"].to_pylist(),
            table["side"].to_pylist(),
            table["best_bid"].to_pylist(),
            table["best_ask"].to_pylist(),
            table["market"].to_pylist(),
        )
        groups: dict[str, list[tuple]] = collections.defaultdict(list)
        for order, row in enumerate(columns):
            groups[row[0]].append((row[1], row[2], order, row))
            markets.add(row[11])
        day = path.stem.rsplit("_", 1)[1][:10]
        for asset in set(groups) | set(carry):
            rows = sorted(carry.pop(asset, []) + groups.get(asset, []), key=lambda item: item[:3])
            if number + 1 < len(files) and rows:  # keep the last two minutes back: later files may hold earlier venue times
                horizon = max(item[0] for item in rows) - 120_000
                carry[asset] = [item for item in rows if item[0] > horizon]
                rows = [item for item in rows if item[0] <= horizon]
            tokens.add(asset)
            book = books.get(asset)
            count = by_day[day]
            at = 0
            while at < len(rows):  # one venue millisecond at a time: a full book and level changes can share it, in either order
                until = at
                while until < len(rows) and rows[until][0] == rows[at][0]:
                    until += 1
                group = [item[3] for item in rows[at:until]]
                at = until
                changes = [row for row in group if row[3] == "price_change"]
                full = [row for row in group if row[3] == "book"]
                count["trades"] += sum(1 for row in group if row[3] == "last_trade_price")
                before = None
                if full and book is not None:
                    before = {"BUY": dict(book["BUY"]), "SELL": dict(book["SELL"])}
                for _, _, _, _, _, _, price, size, side, best_bid, best_ask, _ in changes:
                    count["changes"] += 1
                    if book is None:
                        count["changes before a book"] += 1
                        continue
                    if size == 0:
                        book[side].pop(price, None)
                    else:
                        book[side][price] = size
                if changes and book is not None:  # the stated best prices hold once the whole millisecond is applied
                    best_bid, best_ask = changes[-1][9], changes[-1][10]
                    top = (max(book["BUY"]) if book["BUY"] else ZERO, min(book["SELL"]) if book["SELL"] else ONE)
                    count["tops compared"] += 1
                    if top == (best_bid, best_ask):
                        count["tops equal"] += 1
                    else:  # nothing can rest beyond the best prices the venue states
                        for level in [level for level in book["BUY"] if level > best_bid]:
                            del book["BUY"][level]
                        for level in [level for level in book["SELL"] if level < best_ask]:
                            del book["SELL"][level]
                for row in full:
                    fresh = {
                        "BUY": {Decimal(level[0]): Decimal(level[1]) for level in json.loads(row[4] or "[]")},
                        "SELL": {Decimal(level[0]): Decimal(level[1]) for level in json.loads(row[5] or "[]")},
                    }
                    count["books"] += 1
                    if book is not None:
                        count["books compared"] += 1
                        best = None
                        for state in (book, before):  # the book may describe the moment before or after this millisecond's changes
                            if state is None:
                                continue
                            differing = sum(1 for name in ("BUY", "SELL") for level in set(state[name]) | set(fresh[name]) if state[name].get(level) != fresh[name].get(level))
                            top_then = (max(state["BUY"]) if state["BUY"] else ZERO, min(state["SELL"]) if state["SELL"] else ONE)
                            top_now = (max(fresh["BUY"]) if fresh["BUY"] else ZERO, min(fresh["SELL"]) if fresh["SELL"] else ONE)
                            same_top = top_then == top_now and state["BUY"].get(top_then[0]) == fresh["BUY"].get(top_now[0]) and state["SELL"].get(top_then[1]) == fresh["SELL"].get(top_now[1])
                            if best is None or differing < best[0]:
                                best = (differing, same_top)
                        count["books differing"] += best[0] > 0
                        count["levels compared"] += len(fresh["BUY"]) + len(fresh["SELL"])
                        count["levels differing"] += best[0]
                        count["books with the same best prices and sizes"] += best[1]
                    book = books[asset] = fresh
                    for _, _, _, _, _, _, price, size, side, _, _, _ in changes:  # sizes are absolute, so repeating them is harmless
                        if size == 0:
                            book[side].pop(price, None)
                        else:
                            book[side][price] = size
    for count in by_day.values():
        total.update(count)
    share = lambda part, whole: f"{total[part]:,} of {total[whole]:,} ({total[part] / max(total[whole], 1):.2%})"
    print(f"polymarket: {len(files)} hourly files, {len(tokens)} tokens in {len(markets)} markets, {total['changes']:,} level changes, {total['books']:,} full books, {total['trades']:,} trades")
    print(f"    rebuilt best bid and ask equal to the ones each level change states: {share('tops equal', 'tops compared')}")
    print(f"    later full books identical to the rebuilt book: {total['books compared'] - total['books differing']:,} of {total['books compared']:,} ({1 - total['books differing'] / max(total['books compared'], 1):.2%}); levels differing: {share('levels differing', 'levels compared')}")
    print(f"    later full books whose best prices and sizes equal the rebuilt ones: {share('books with the same best prices and sizes', 'books compared')}")
    print(f"    level changes before a token's first full book: {total['changes before a book']:,}")
    print("    by day: day | level changes | tops equal | full books identical | best prices and sizes equal at full books")
    for day in sorted(by_day):
        count = by_day[day]
        print(
            f"    {day[5:]} | {count['changes']:,} | {count['tops equal'] / max(count['tops compared'], 1):.2%} | "
            f"{1 - count['books differing'] / max(count['books compared'], 1):.1%} of {count['books compared']:,} | {count['books with the same best prices and sizes'] / max(count['books compared'], 1):.1%}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("kalshi")
    sub.add_argument("folder", help="folder holding kalshi_fed_*.parquet")
    sub.add_argument("--candles", default=None, help="folder to cache Kalshi's candlesticks in; giving it turns the comparison on")
    sub.add_argument("--trades", default=None, help="folder to cache Kalshi's trades in; giving it puts back level changes the archive stored only once")
    sub.add_argument("--all", action="store_true", help="every Fed-decision ticker, not only the ones paired with Polymarket")
    sub = commands.add_parser("polymarket")
    sub.add_argument("folder", help="folder holding polymarket_fed_*.parquet")
    args = parser.parse_args()
    return check_kalshi(args) if args.command == "kalshi" else check_polymarket(args)


if __name__ == "__main__":
    sys.exit(main())
