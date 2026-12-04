#!/usr/bin/env python3
"""Replay both venues tick by tick and price every moment the way the live scanner does.

For each Fed-decision pair the Kalshi book (snapshots plus level changes) and the two Polymarket
token books (level changes plus full books) are rebuilt in the venues' own time and merged. After
every change, both ways of holding the two outcomes are priced with the scanner's own functions
(``arbscan.pricing``): walk both ask ladders, charge both venues' taker fees, and keep the largest
size at which one more pair still pays for itself. A stretch during which that size earns a
positive net profit is an episode.

    demo/backend/.venv/bin/python -I collectors/pmxt/pmxt_replay.py /Volumes/T7/data/pmxt --out /Volumes/T7/data/pmxt/replay_0514_0522

What it rests on, and what it leaves out:
  - books as pmxt recorded them; the default span is the part of the archive in which the Kalshi
    capture is almost complete (see the README next to the data)
  - Kalshi level changes the archive stored once although they happened twice are put back from
    Kalshi's own trade list; a snapshot that does not fit the level changes around it restarts the
    book, and the stretch before it is marked unverified
  - Polymarket levels beyond the best prices the venue itself states are dropped; while the level
    at the stated best ask is missing from the rebuilt book, nothing is priced
  - no latency, no queueing, no price impact: a profit here is what the books allowed at an
    instant, not what an order sent at that instant would have earned
  - the pairs are the candidates in fed_pairs.json; nobody has reviewed their rules as equivalent
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Context, Decimal
import glob
import json
from pathlib import Path
import random
import statistics
import sys

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).parent))  # the sibling module below; -I keeps the script's folder off the path

from arbscan.contracts import FeeSchedule, PriceLevel  # noqa: E402
from arbscan.pricing import exact_arithmetic, profit_max_qty, walk_asks  # noqa: E402
from arbscan.venues import kalshi as kalshi_venue  # noqa: E402
from arbscan.venues import polymarket as polymarket_venue  # noqa: E402
from pmxt_check import kalshi_events  # noqa: E402

PAIRS_FILE = Path(__file__).with_name("fed_pairs.json")
DEFAULT_START, DEFAULT_END = "2026-05-14T14", "2026-05-22T23"  # hours, both included
MASK = (1 << 64) - 1
MICRO = Decimal(1_000_000)
ONE = Decimal(1)
ROUNDING = Context(prec=60)
QTY_STEP = Decimal("0.01")  # Kalshi counts contracts to two decimals
KALSHI_CHARGE_STEP = Decimal("0.0001")  # the scanner's default: balance precision of a direct member
LADDER_DEPTH = 40  # price levels per side handed to the pricing functions
CAPPED_QTY = Decimal(100)  # the notional the scanner's history page uses
A, B = "KALSHI_YES_POLYMARKET_NO", "KALSHI_NO_POLYMARKET_YES"


def hour_us(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).timestamp()) * 1_000_000


def hours_between(start: str, end: str) -> list[str]:
    first = datetime.strptime(start, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    last = datetime.strptime(end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    return [(first + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(int((last - first).total_seconds() // 3600) + 1)]


def iso(moment_us: int) -> str:
    return datetime.fromtimestamp(moment_us / 1_000_000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------- Kalshi ----------


def kalshi_fills(folder: Path, ticker: str) -> list[tuple[int, str, int, int]]:
    """Every fill of a market from the cached official trade list, as the level change it caused."""
    found = sorted(glob.glob(str(folder / f"{ticker}_*.json")))
    if not found:
        return []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    out = []
    for trade in json.loads(Path(found[-1]).read_text()):
        moment = (datetime.fromisoformat(trade["created_time"].replace("Z", "+00:00")) - epoch) // timedelta(microseconds=1)
        size = -int(Decimal(trade["count_fp"]) * 1_000_000)
        if trade["taker_side"] == "yes":
            out.append((moment, "no", int(Decimal(trade["no_price_dollars"]) * 10000), size))
        else:
            out.append((moment, "yes", int(Decimal(trade["yes_price_dollars"]) * 10000), size))
    return out


class StoringDelay:
    """How long pmxt took to store a row around a given moment, from the level changes of every ticker."""

    def __init__(self, changes: dict[str, list[tuple]]) -> None:
        pairs = sorted((change[1], change[1] * 1000 - change[0]) for rows in changes.values() for change in rows)
        self.stored = [item[0] for item in pairs]
        self.delays = [item[1] for item in pairs]

    def at(self, received_ms: int) -> int:
        for reach in (5_000, 60_000):
            low, high = bisect.bisect_left(self.stored, received_ms - reach), bisect.bisect_right(self.stored, received_ms + reach)
            if high - low >= 3:
                return max(0, int(statistics.median(self.delays[low:high])))
        return 400_000


def kalshi_timeline(raw_changes: list[tuple], raw_snapshots: list[tuple], fills: list[tuple], delay: StoringDelay, rng: random.Random, weights: dict):
    """One ticker's book as a time-ordered list of restarts and level changes, with the stretches that are verified.

    Level changes run in venue time. A snapshot has only the time it was stored, so it is placed
    by a consistency test: with nothing lost, snapshot k equals a fixed starting book plus every
    level change up to its moment, so a weighted sum over its levels minus the running weighted
    sum of the level changes is the same number for every snapshot. A run of snapshots sharing
    that number is complete in between; where the number changes, events were lost and the book
    restarts from the snapshot.
    """
    raw_changes.sort()
    changes, seen = [], set()
    for change in raw_changes:  # the same event stored twice counts once
        key = (change[0], change[2], change[3], change[4])
        if key not in seen:
            seen.add(key)
            changes.append(change)
    stored_twice = len(raw_changes) - len(changes)
    restored = 0
    if fills:
        have = {(change[0], change[2], change[3], change[4]): change[1] for change in changes}
        for key, count in collections.Counter(fills).items():
            if key in have:
                for _ in range(count - 1):
                    changes.append((key[0], have[key], key[1], key[2], key[3]))
                    restored += 1
        changes.sort()
    times = [change[0] for change in changes]
    running, total = [], 0
    for _, _, side, price, size in changes:
        total = (total + size * weights.setdefault((side, price), rng.getrandbits(64) | 1)) & MASK
        running.append(total)
    snapshots = sorted(raw_snapshots, key=lambda item: item[0])

    cache: dict[int, tuple[dict[int, int], int, int]] = {}

    def candidates(index: int) -> tuple[dict[int, int], int, int]:
        """For every starting-book number this snapshot allows: the level change it would follow, nearest its estimated moment."""
        if index not in cache:
            received, book = snapshots[index]
            lag = delay.at(received)
            estimate = received * 1000 - lag
            reach = max(3_000_000, 3 * lag)
            value = sum(size * weights.setdefault(level, rng.getrandbits(64) | 1) for level, size in book.items()) & MASK
            low = max(bisect.bisect_left(times, estimate - reach) - 1, -1)
            high = max(bisect.bisect_right(times, min(estimate + reach, received * 1000 + 2_000_000)) - 1, low)
            anchor = bisect.bisect_right(times, estimate) - 1
            out: dict[int, int] = {}
            for at in range(low, high + 1):
                base = (value - (running[at] if at >= 0 else 0)) & MASK
                if base not in out or abs(at - anchor) < abs(out[base] - anchor):
                    out[base] = at
            cache[index] = (out, anchor, estimate)
        return cache[index]

    runs = []
    index = 0
    while index < len(snapshots):
        first, anchor, _ = candidates(index)
        possible = set(first)
        last = index
        while last + 1 < len(snapshots):
            common = possible & candidates(last + 1)[0].keys()
            if not common:
                break
            possible = common
            last += 1
        value = min(possible, key=lambda item: abs(first[item] - anchor))
        runs.append((index, [candidates(at)[0][value] for at in range(index, last + 1)]))
        for at in range(index, last):
            cache.pop(at, None)
        index = last + 1

    items: list[tuple[int, int, object]] = []  # (venue us, 0 = restart with this book | 1 = level change, payload)
    verified: list[tuple[int, int]] = []
    position = -1  # the last level change already in the book
    started = False
    for first_snapshot, cuts in runs:
        cut = cuts[0]
        if started:  # the old book runs on, unverified, up to where the new snapshot takes over
            for at in range(position + 1, cut + 1):
                items.append((times[at], 1, changes[at][2:]))
            position = max(position, cut)
        else:
            position = cut
        book = dict(snapshots[first_snapshot][1])
        for at in range(cut + 1, position + 1):  # a snapshot placed before level changes already applied catches up with them
            level = changes[at][2:4]
            book[level] = book.get(level, 0) + changes[at][4]
            if book[level] <= 0:
                del book[level]
        when = times[position] if position >= 0 else candidates(first_snapshot)[2]
        if items:
            when = max(when, items[-1][0])
        items.append((when, 0, book))
        started = True
        for at in range(position + 1, cuts[-1] + 1):
            items.append((times[at], 1, changes[at][2:]))
        position = max(position, cuts[-1])
        verified.append((when, max(when, times[position] if position >= 0 else when)))
    for at in range(position + 1, len(changes)):
        items.append((times[at], 1, changes[at][2:]))
    stats = {"level_changes": len(changes), "snapshots": len(snapshots), "runs": len(runs), "stored_twice": stored_twice, "restored": restored}
    return items, verified, stats


def kalshi_candle_check(items: list[tuple], candles_folder: Path, ticker: str, start: int, end: int) -> tuple[int, int]:
    """(minute closes compared, closes at which the rebuilt best bid and ask equal Kalshi's own candlestick)."""
    found = sorted(glob.glob(str(candles_folder / f"{ticker}_*.json")))
    if not found:
        return 0, 0
    points: list[tuple[int, int, int]] = []
    books: dict[str, dict[int, int]] = {"yes": {}, "no": {}}
    for moment, kind, payload in items:
        if kind == 0:
            books = {"yes": {price: size for (side, price), size in payload.items() if side == "yes"}, "no": {price: size for (side, price), size in payload.items() if side == "no"}}
        else:
            side, price, size = payload
            books[side][price] = books[side].get(price, 0) + size
            if books[side][price] <= 0:
                del books[side][price]
        top = (max(books["yes"]) if books["yes"] else 0, 10000 - max(books["no"]) if books["no"] else 10000)
        if not points or points[-1][1:] != top:
            points.append((moment, *top))
    moments = [point[0] for point in points]
    compared = equal = 0
    for bar in json.loads(Path(found[-1]).read_text()):
        close = int(bar["end_period_ts"]) * 1_000_000
        at = bisect.bisect_right(moments, close) - 1
        if at < 0 or not start <= close < end:
            continue
        compared += 1
        equal += points[at][1:] == (int(Decimal(bar["yes_bid"]["close"]) * 10000), int(Decimal(bar["yes_ask"]["close"]) * 10000))
    return compared, equal


# ---------- Polymarket ----------


def polymarket_tokens(folder: Path, hours: list[str], wanted: set[str]) -> dict[str, list[tuple[int, list[tuple]]]]:
    """Rows of every wanted token, grouped by venue millisecond, in venue time."""
    rows: dict[str, list[tuple]] = collections.defaultdict(list)
    order = 0
    for hour in hours:
        path = folder / f"polymarket_fed_{hour}.parquet"
        if not path.exists():
            continue
        table = pq.read_table(path, columns=["timestamp_received", "timestamp", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"])
        table = table.filter(pc.is_in(table["asset_id"], value_set=pa.array(sorted(wanted))))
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
        )
        for asset, venue, received, kind, bids, asks, price, size, side, best_bid, best_ask in columns:
            if kind in ("book", "price_change"):
                rows[asset].append((venue, received, order, kind, bids, asks, price, size, side, best_bid, best_ask))
                order += 1
    out = {}
    for asset, items in rows.items():
        items.sort(key=lambda item: item[:3])
        groups: list[tuple[int, list[tuple]]] = []
        for item in items:
            if groups and groups[-1][0] == item[0] * 1000:
                groups[-1][1].append(item[3:])
            else:
                groups.append((item[0] * 1000, [item[3:]]))
        out[asset] = groups
    return out


class Token:
    """One Polymarket token's book, advanced one venue millisecond at a time."""

    __slots__ = ("groups", "index", "buy", "sell", "ready", "ask_known", "best_ask", "repairs", "unknown_since", "unknown_us")

    def __init__(self, groups: list[tuple[int, list[tuple]]]) -> None:
        self.groups, self.index = groups, 0
        self.buy: dict[Decimal, Decimal] = {}
        self.sell: dict[Decimal, Decimal] = {}
        self.ready = False
        self.ask_known = False
        self.best_ask: Decimal | None = None
        self.repairs = 0
        self.unknown_since: int | None = None
        self.unknown_us = 0

    def next_time(self) -> int | None:
        return self.groups[self.index][0] if self.index < len(self.groups) else None

    def advance(self) -> bool:
        """Apply the next millisecond; True when the ask side may have changed."""
        moment, rows = self.groups[self.index]
        self.index += 1
        changed = False
        for kind, bids, asks, *_ in rows:
            if kind == "book":
                self.buy = {Decimal(level[0]): Decimal(level[1]) for level in json.loads(bids or "[]")}
                self.sell = {Decimal(level[0]): Decimal(level[1]) for level in json.loads(asks or "[]")}
                self.ready, self.ask_known, changed = True, True, True
        if not self.ready:
            return False
        stated = None
        for kind, _, _, price, size, side, best_bid, best_ask in rows:  # sizes are absolute, so a book in the same millisecond is no problem
            if kind != "price_change":
                continue
            book = self.sell if side == "SELL" else self.buy
            if size == 0:
                book.pop(price, None)
            else:
                book[price] = size
            changed = changed or side == "SELL"
            stated = (best_bid, best_ask)
        if stated is not None and stated[0] is not None and stated[1] is not None:  # the venue's own best prices after this millisecond: nothing can rest beyond them
            for level in [level for level in self.buy if level > stated[0]]:
                del self.buy[level]
            beyond = [level for level in self.sell if level < stated[1]]
            for level in beyond:
                del self.sell[level]
            if beyond:
                self.repairs += 1
                changed = True
            lowest = min(self.sell) if self.sell else None
            known = lowest == stated[1] or (lowest is None and not 0 < stated[1] < 1)
            if known != self.ask_known:
                changed = True
                if not known:
                    self.unknown_since = moment
                elif self.unknown_since is not None:
                    self.unknown_us += moment - self.unknown_since
                    self.unknown_since = None
            self.ask_known = known
        if changed:
            self.best_ask = min(self.sell) if self.sell else None
        return changed


# ---------- pricing ----------


class Pricer:
    """The scanner's depth-and-fees step for one direction: Kalshi asks derived from the opposite bids, Polymarket asks as they are."""

    def __init__(self, kalshi_fees: FeeSchedule, polymarket_fees: FeeSchedule, min_order: Decimal) -> None:
        self.kalshi_fees, self.polymarket_fees, self.min_order = kalshi_fees, polymarket_fees, min_order

    def _net(self, kalshi_asks, polymarket_asks, qty: Decimal) -> Decimal:
        with exact_arithmetic():
            total = qty * ONE
            for asks, fees in ((kalshi_asks, self.kalshi_fees), (polymarket_asks, self.polymarket_fees)):
                fills = walk_asks(asks, qty, fees)
                cost = sum((fill.cost for fill in fills), Decimal(0))
                fee = sum((fill.fee for fill in fills), Decimal(0))
                total -= cost + fee + fees.order_adjustment(cost=cost, fees=fee)
            return total

    def price(self, kalshi_bids: dict[int, int], polymarket_sell: dict[Decimal, Decimal]):
        """(size, net profit, size capped at 100, its net profit, the two best asks and their sizes), or None when nothing is worth buying."""
        kalshi_asks = [
            PriceLevel(price=Decimal(10000 - price) / 10000, size=Decimal(size) / MICRO)
            for price, size in sorted(kalshi_bids.items(), reverse=True)[:LADDER_DEPTH]
            if 0 < price < 10000 and size > 0
        ]
        polymarket_asks = [PriceLevel(price=price, size=size) for price, size in sorted(polymarket_sell.items())[:LADDER_DEPTH] if 0 < price < 1 and size > 0]
        if not kalshi_asks or not polymarket_asks:
            return None
        with exact_arithmetic():
            feasible = min(sum((level.size for level in kalshi_asks), Decimal(0)), sum((level.size for level in polymarket_asks), Decimal(0)))
            qty = profit_max_qty(kalshi_asks, polymarket_asks, self.kalshi_fees, self.polymarket_fees, payout_per_pair=ONE, cap=feasible)
        qty = qty.quantize(QTY_STEP, rounding=ROUND_FLOOR, context=ROUNDING)
        if qty < self.min_order:
            return None
        net = self._net(kalshi_asks, polymarket_asks, qty)
        if net <= 0:
            return None
        capped = min(qty, CAPPED_QTY)
        return qty, net, capped, self._net(kalshi_asks, polymarket_asks, capped), kalshi_asks[0].price, polymarket_asks[0].price, kalshi_asks[0].size, polymarket_asks[0].size


# ---------- one pair ----------


def replay_pair(pair: dict, items: list[tuple], verified: list[tuple[int, int]], yes: Token, no: Token, pricer: Pricer, start: int, end: int):
    """Episodes of both directions for one pair, and how long each direction could be priced at all."""
    books = {"yes": {}, "no": {}}  # Kalshi bids by price x1e4, sizes x1e6
    best = {"yes": None, "no": None}
    kalshi_known = False
    position = 0
    verified_starts = [span[0] for span in verified]

    def is_verified(moment: int) -> bool:
        at = bisect.bisect_right(verified_starts, moment) - 1
        return at >= 0 and moment <= verified[at][1]

    # Direction A buys Kalshi YES (offered by resting NO bids) and Polymarket NO; B the reverse.
    legs = {A: ("no", no), B: ("yes", yes)}
    state = {A: None, B: None}  # the open episode of each direction
    last = {A: None, B: None}  # what the direction was worth after the previous event
    priced_since = {A: None, B: None}
    priced_us = {A: 0, B: 0}
    evaluations = {A: 0, B: 0}
    episodes = []

    def close(direction: str, moment: int, reason: str) -> None:
        episode = state[direction]
        if episode is None:
            return
        if episode["net_after_1s"] is None:
            episode["net_after_1s"] = Decimal(0) if moment - episode["start"] < 1_000_000 else episode["previous_net"]
        episode.update(end=moment, reason=reason, verified=episode["verified"] and is_verified(moment))
        episodes.append(episode)
        state[direction] = None

    def judge(direction: str, moment: int) -> None:
        side, token = legs[direction]
        known = kalshi_known and token.ready and token.ask_known
        if known and priced_since[direction] is None:
            priced_since[direction] = moment
        elif not known and priced_since[direction] is not None:
            priced_us[direction] += moment - priced_since[direction]
            priced_since[direction] = None
        if not known:
            close(direction, moment, "DATA_GAP")
            last[direction] = None
            return
        result = None
        if best[side] is not None and token.best_ask is not None and Decimal(10000 - best[side]) / 10000 + token.best_ask < 1:
            evaluations[direction] += 1
            result = pricer.price(books[side], token.sell)
        episode = state[direction]
        if episode is not None and episode["net_after_1s"] is None and moment - episode["start"] >= 1_000_000:
            episode["net_after_1s"] = episode["previous_net"]  # what the books still allowed one second after it appeared
        if result is None:
            close(direction, moment, "GONE")
        else:
            qty, net, capped, capped_net, kalshi_ask, polymarket_ask, kalshi_size, polymarket_size = result
            if episode is None:
                episode = state[direction] = {
                    "meeting": pair["meeting"], "outcome": pair["outcome"], "kalshi_ticker": pair["kalshi_ticker"], "direction": direction,
                    "start": moment, "open_qty": qty, "open_net": net, "open_net_100": capped_net, "peak_net": Decimal(-1), "net_after_1s": None,
                    "verified": is_verified(moment), "changes": 0,
                }  # fmt: skip
            episode["changes"] += 1
            episode["previous_net"] = net
            if net > episode["peak_net"]:
                episode.update(peak_net=net, peak_qty=qty, peak_at=moment, peak_net_100=capped_net, peak_kalshi_ask=kalshi_ask, peak_polymarket_ask=polymarket_ask, peak_kalshi_size=kalshi_size, peak_polymarket_size=polymarket_size)  # fmt: skip
        last[direction] = result

    while True:
        moments = [value for value in (items[position][0] if position < len(items) else None, yes.next_time(), no.next_time()) if value is not None]
        if not moments:
            break
        moment = min(moments)
        if moment >= end:
            break
        touched = set()
        while position < len(items) and items[position][0] == moment:
            _, kind, payload = items[position]
            position += 1
            if kind == 0:
                books = {"yes": {price: size for (side, price), size in payload.items() if side == "yes"}, "no": {price: size for (side, price), size in payload.items() if side == "no"}}
                best = {name: max(levels) if levels else None for name, levels in books.items()}
                kalshi_known = True
                touched.update((A, B))
            elif kalshi_known:
                side, price, size = payload
                levels = books[side]
                levels[price] = levels.get(price, 0) + size
                if levels[price] <= 0:
                    del levels[price]
                best[side] = max(levels) if levels else None
                touched.add(A if side == "no" else B)
        if yes.next_time() == moment and yes.advance():
            touched.add(B)
        if no.next_time() == moment and no.advance():
            touched.add(A)
        if moment < start:
            continue
        for direction in touched:
            judge(direction, moment)
    for direction in (A, B):
        close(direction, end, "END_OF_SPAN")
        if priced_since[direction] is not None:
            priced_us[direction] += end - priced_since[direction]
    return episodes, priced_us, evaluations


# ---------- driver ----------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("data", help="folder holding kalshi_fed/, polymarket_fed/ and kalshi_official/")
    parser.add_argument("--out", required=True, help="folder for episodes.csv and summary.json")
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default=DEFAULT_END)
    parser.add_argument("--no-polymarket-fee", action="store_true", help="price Polymarket without a taker fee")
    args = parser.parse_args()
    data, out = Path(args.data), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    start, end = hour_us(args.start), hour_us(args.end) + 3_600_000_000
    spec = json.loads(PAIRS_FILE.read_text())
    pairs = spec["pairs"]

    kalshi_fees = kalshi_venue.fee_schedule(spec["kalshi_series"], charge_step=KALSHI_CHARGE_STEP)
    polymarket_fees = polymarket_venue.fee_schedule({"feesEnabled": pairs[0]["polymarket_fees_enabled"], "feeSchedule": pairs[0]["polymarket_fee_schedule"], "feeType": "economics_fees"})
    if args.no_polymarket_fee:
        polymarket_fees = FeeSchedule(model="PER_CONTRACT", rate="0", version="polymarket-no-fees")
    if kalshi_fees is None or polymarket_fees is None:
        raise SystemExit("a fee schedule could not be built from fed_pairs.json")
    pricer = Pricer(kalshi_fees, polymarket_fees, Decimal(pairs[0]["polymarket_min_order"]))
    print(f"span {args.start} to {args.end} UTC | Kalshi fee {kalshi_fees.rate} x p x (1-p) | Polymarket fee {polymarket_fees.rate} ({polymarket_fees.model})", flush=True)

    # Rows stored up to two hours after the span still belong to it: pmxt files rows by storing time.
    files = [data / "kalshi_fed" / f"kalshi_fed_{hour}.parquet" for hour in hours_between(args.start, args.end)]
    late = [(datetime.strptime(args.end, "%Y-%m-%dT%H") + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in (1, 2)]
    files += [data / "kalshi_fed" / f"kalshi_fed_{hour}.parquet" for hour in late]
    changes, snapshots = kalshi_events([path for path in files if path.exists()], None)
    delay = StoringDelay(changes)
    rng, weights = random.Random(20260514), {}
    wanted_tokens = {pair[key] for pair in pairs for key in ("polymarket_yes_token", "polymarket_no_token")}
    tokens = polymarket_tokens(data / "polymarket_fed", hours_between(args.start, args.end) + late, wanted_tokens)
    print(f"loaded {sum(len(rows) for rows in changes.values()):,} Kalshi level changes ({len(changes)} tickers) and {sum(len(group[1]) for groups in tokens.values() for group in groups):,} Polymarket rows ({len(tokens)} tokens)", flush=True)

    episodes, summary = [], []
    for pair in pairs:
        ticker = pair["kalshi_ticker"]
        fills = kalshi_fills(data / "kalshi_official" / "trades", ticker)
        items, verified, stats = kalshi_timeline(changes.get(ticker, []), snapshots.get(ticker, []), fills, delay, rng, weights)
        yes, no = Token(tokens.get(pair["polymarket_yes_token"], [])), Token(tokens.get(pair["polymarket_no_token"], []))
        found, priced_us, evaluations = replay_pair(pair, items, verified, yes, no, pricer, start, end)
        compared, equal = kalshi_candle_check(items, data / "kalshi_official" / "candles", ticker, start, end)
        episodes += found
        verified_us = sum(max(0, min(b, end) - max(a, start)) for a, b in verified)
        summary.append({
            "meeting": pair["meeting"], "outcome": pair["outcome"], "kalshi_ticker": ticker,
            "kalshi": {**stats, "restarts_after_a_loss": stats["runs"] - 1, "verified_hours": round(verified_us / 3.6e9, 1), "minute_closes_compared": compared, "minute_closes_equal": equal},
            "polymarket": {"best_price_repairs": yes.repairs + no.repairs, "hours_with_unknown_best_ask": round((yes.unknown_us + no.unknown_us) / 3.6e9, 2)},
            "priced_hours": {name: round(value / 3.6e9, 1) for name, value in priced_us.items()},
            "moments_with_a_positive_gross_spread": evaluations,
            "episodes": len(found),
        })  # fmt: skip
        print(
            f"{ticker}: {len(found)} episodes | Kalshi restarts after a loss {stats['runs'] - 1}, verified {verified_us / 3.6e9:.0f} h, "
            f"minute closes equal to the venue's {equal:,} of {compared:,} | priced A {priced_us[A] / 3.6e9:.0f} h, B {priced_us[B] / 3.6e9:.0f} h",
            flush=True,
        )

    episodes.sort(key=lambda item: item["start"])
    fields = ["meeting", "outcome", "kalshi_ticker", "direction", "start", "end", "seconds", "reason", "kalshi_verified", "open_net", "open_qty", "open_net_100", "net_after_1s", "peak_net", "peak_qty", "peak_net_100", "peak_at", "peak_kalshi_ask", "peak_polymarket_ask", "peak_kalshi_size", "peak_polymarket_size", "changes"]  # fmt: skip
    with open(out / "episodes.csv", "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for item in episodes:
            writer.writerow({
                **{key: item[key] for key in ("meeting", "outcome", "kalshi_ticker", "direction", "reason", "open_net", "open_qty", "open_net_100", "net_after_1s", "peak_net", "peak_qty", "peak_net_100", "peak_kalshi_ask", "peak_polymarket_ask", "peak_kalshi_size", "peak_polymarket_size", "changes")},
                "start": iso(item["start"]), "end": iso(item["end"]), "peak_at": iso(item["peak_at"]),
                "seconds": f"{(item['end'] - item['start']) / 1e6:.3f}", "kalshi_verified": item["verified"],
            })  # fmt: skip
    (out / "summary.json").write_text(json.dumps({"span": [args.start, args.end], "kalshi_fee": str(kalshi_fees.rate), "polymarket_fee": str(polymarket_fees.rate), "pairs": summary}, indent=2) + "\n")
    print(f"{len(episodes)} episodes written to {out / 'episodes.csv'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
