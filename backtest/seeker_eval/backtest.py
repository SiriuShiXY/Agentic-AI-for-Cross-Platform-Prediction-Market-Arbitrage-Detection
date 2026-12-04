#!/usr/bin/env python3
"""Replay the window tick by tick and price every basket of every relation.

``collectors/pmxt/pmxt_replay.py`` prices the fifteen name-matched pairs. This does the same for
whatever relations the Seeker derived - two legs, five, or one - with the same rebuilt books:

  for every contract the relations use, its order book is rebuilt in venue time (Kalshi from
  snapshots and level changes, Polymarket from level changes and full books), and after every
  change each basket that contains the contract is priced: walk every leg's asks, charge both
  venues' taker fees, keep the largest size at which one more unit still pays for itself.
  A stretch during which that size earns something is an episode.

Beside the executable prices the same baskets are valued at last traded prices, the figure a
price chart shows: the sum of the legs' last prints against what the basket pays. That needs no
book and usually claims far more than could be bought.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/coverage.py --books ... --eval ...     # once: what is on disk
    demo/backend/.venv/bin/python -I backtest/seeker_eval/backtest.py \
        --books /Volumes/T7/data/pmxt_fed_0514_0522 --eval /Volumes/T7/data/seeker_eval \
        --relations universe/relations_reference.json --out backtest_full

The window holds some forty million order-book rows, so the relations can be split over several
processes (``--shard 0/6`` ... ``--shard 5/6``, then ``--merge 6``); each one replays only the
contracts its own baskets use. Polymarket's hourly files are read as the replay reaches them,
three hours ahead, so a row stored more than two hours after it happened is applied late.

What it rests on, and what it leaves out:
  - only relations whose every leg has an order book on disk (``universe/coverage.json``) are
    priced; the rest are listed;
  - a basket is re-priced whenever a best price of one of its legs moves and at least once a second
    while it is open, so a change deeper in a book can be seen up to a second late;
  - a partition listed on both venues is also priced "mixed": each bucket bought on whichever
    venue asks less at that moment;
  - no latency, no queue, no price impact, every leg filled in full at the same instant;
  - fees as published on 2026-12-02 (Polymarket's May trade rows carry a fee rate of 0);
  - the relations are whatever the claims file says: a wrong claim prices a wrong basket.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
import glob
import heapq
import json
import random
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "pmxt"))  # -I keeps the script's folder off the path

from arbscan.contracts import FeeSchedule, PriceLevel  # noqa: E402
from arbscan.relations.basket import LegBook, quote  # noqa: E402
from arbscan.venues import kalshi as kalshi_venue  # noqa: E402
from arbscan.venues import polymarket as polymarket_venue  # noqa: E402
from pmxt_check import kalshi_events  # noqa: E402
from pmxt_replay import StoringDelay, Token, hour_us, hours_between, iso, kalshi_fills, kalshi_timeline  # noqa: E402

DEFAULT_START, DEFAULT_END = "2026-05-14T14", "2026-05-22T23"
KALSHI_CHARGE_STEP = Decimal("0.0001")
KALSHI_MIN_ORDER = Decimal("0.01")
LADDER_DEPTH = 40
MICRO = Decimal(1_000_000)
REPRICE_US = 1_000_000  # an open basket is re-priced at least this often
EPSILON = 1e-9
AHEAD = 2  # hourly Polymarket files read beyond the hour being replayed
KALSHI_FOLDERS = ("kalshi_l2", "kalshi_l2_more")  # under --eval, beside --books/kalshi_fed
POLYMARKET_FOLDERS = ("polymarket_l2",)  # under --eval, beside --books/polymarket_fed
POLYMARKET_COLUMNS = ["timestamp_received", "timestamp", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"]


def level(price: Decimal, size: Decimal) -> PriceLevel:
    return PriceLevel.model_construct(price=price, size=size)


# --------------------------------------------------------------------------------------------
# One outcome of one contract, as something that can be bought
# --------------------------------------------------------------------------------------------


class Source:
    __slots__ = ("venue", "id", "side", "fees", "min_order", "ready", "best", "baskets", "last", "label")

    def __init__(self, venue: str, ident: str, side: str, fees: FeeSchedule, min_order: Decimal, label: str) -> None:
        self.venue, self.id, self.side, self.fees, self.min_order, self.label = venue, ident, side, fees, min_order, label
        self.ready = False  # the book is known right now
        self.best: float | None = None  # best ask, None when nothing is offered
        self.last: float | None = None  # last traded price of this outcome
        self.baskets: list[Tracked] = []

    def ladder(self) -> list[PriceLevel]:
        raise NotImplementedError

    @property
    def name(self) -> str:
        return f"{'K' if self.venue == 'KALSHI' else 'P'}:{self.label} {self.side}"


class KalshiSource(Source):
    """Asks of one outcome are the other outcome's resting bids, at one minus their price."""

    __slots__ = ("stream", "bids")

    def ladder(self) -> list[PriceLevel]:
        bids = self.stream.books[self.bids]
        return [level(Decimal(10000 - price) / 10000, Decimal(size) / MICRO) for price, size in sorted(bids.items(), reverse=True)[:LADDER_DEPTH] if 0 < price < 10000 and size > 0]


class PolymarketSource(Source):
    __slots__ = ("token",)

    def ladder(self) -> list[PriceLevel]:
        return [level(price, size) for price, size in sorted(self.token.sell.items())[:LADDER_DEPTH] if 0 < price < 1 and size > 0]


class KalshiStream:
    """One ticker's book in venue time. Updates its two sources and says which changed."""

    def __init__(self, ticker: str, items: list[tuple], verified: list[tuple[int, int]], yes: KalshiSource, no: KalshiSource) -> None:
        self.ticker, self.items, self.position = ticker, items, 0
        self.books: dict[str, dict[int, int]] = {"yes": {}, "no": {}}
        self.known = False
        self.verified, self.verified_starts = verified, [span[0] for span in verified]
        # Buying YES takes the NO bids; buying NO takes the YES bids.
        self.sources = {"no": yes, "yes": no}
        yes.stream, yes.bids, no.stream, no.bids = self, "no", self, "yes"

    def next_time(self) -> int | None:
        return self.items[self.position][0] if self.position < len(self.items) else None

    def is_verified(self, moment: int) -> bool:
        at = bisect.bisect_right(self.verified_starts, moment) - 1
        return at >= 0 and moment <= self.verified[at][1]

    def _refresh(self, side: str, touched: set) -> None:
        source, levels = self.sources[side], self.books[side]
        best = (10000 - max(levels)) / 10000 if levels else None
        if best != source.best or not source.ready:
            source.best, source.ready = best, True
        touched.add(source)

    def advance(self, moment: int, touched: set) -> None:
        while self.position < len(self.items) and self.items[self.position][0] == moment:
            _, kind, payload = self.items[self.position]
            self.position += 1
            if kind == 0:
                self.books = {"yes": {price: size for (side, price), size in payload.items() if side == "yes"}, "no": {price: size for (side, price), size in payload.items() if side == "no"}}
                self.known = True
                self._refresh("yes", touched)
                self._refresh("no", touched)
            elif self.known:
                side, price, size = payload
                levels = self.books[side]
                levels[price] = levels.get(price, 0) + size
                if levels[price] <= 0:
                    del levels[price]
                self._refresh(side, touched)


class FeedToken(Token):
    """A Polymarket token whose rows arrive one hourly file at a time."""

    __slots__ = ()

    def extend(self, groups: list[tuple[int, list[tuple]]], floor: int | None) -> None:
        """Add rows grouped by venue time. Rows from before `floor`, which the replay has passed, are applied at `floor`."""
        if self.index:
            del self.groups[: self.index]
            self.index = 0
        if floor is not None and groups[0][0] < floor:
            late = [row for moment, rows in groups if moment < floor for row in rows]
            groups = [(floor, late)] + [group for group in groups if group[0] >= floor]
        elif not self.groups or groups[0][0] > self.groups[-1][0]:
            self.groups.extend(groups)
            return
        merged: dict[int, list[tuple]] = {}
        for moment, rows in self.groups + groups:  # rows kept before rows read later, as they were stored
            merged.setdefault(moment, []).extend(rows)
        self.groups = sorted(merged.items())


class PolymarketStream:
    def __init__(self, token: Token, source: PolymarketSource) -> None:
        self.token, self.source = token, source
        source.token = token

    def next_time(self) -> int | None:
        return self.token.next_time()

    def is_verified(self, moment: int) -> bool:
        return True

    def advance(self, moment: int, touched: set) -> None:
        changed = self.token.advance()
        ready = self.token.ready and self.token.ask_known
        best = float(self.token.best_ask) if self.token.best_ask is not None else None
        if changed or ready != self.source.ready or best != self.source.best:
            self.source.ready, self.source.best = ready, best
            touched.add(self.source)


class TradeStream:
    """Every print of every contract, in time order: the last traded price of each outcome."""

    def __init__(self, trades: list[tuple[int, tuple[str, str], float]], sources: dict[tuple[str, str, str], Source]) -> None:
        self.trades, self.position, self.sources = trades, 0, sources

    def next_time(self) -> int | None:
        return self.trades[self.position][0] if self.position < len(self.trades) else None

    def extend(self, prints: list[tuple[int, tuple[str, str], float]], floor: int | None) -> None:
        if not prints:
            return
        if floor is not None:
            prints = [(max(moment, floor), key, price) for moment, key, price in prints]
        self.trades = sorted(self.trades[self.position :] + prints, key=lambda item: item[0])
        self.position = 0

    def advance(self, moment: int, touched_last: set) -> None:
        while self.position < len(self.trades) and self.trades[self.position][0] == moment:
            _, (venue, ident), yes_price = self.trades[self.position]
            self.position += 1
            for side, price in (("YES", yes_price), ("NO", 1.0 - yes_price)):
                source = self.sources.get((venue, ident, side))
                if source is not None:
                    source.last = price
                    touched_last.add(source)


# --------------------------------------------------------------------------------------------
# A basket being followed through the window
# --------------------------------------------------------------------------------------------


class Tracked:
    def __init__(self, relation: dict, name: str, floor: int, exact: bool, cells: list[list[Source]]) -> None:
        self.relation, self.name, self.exact, self.cells = relation, name, exact, cells
        self.floor, self.floor_f = Decimal(floor), float(floor)
        self.episode: dict | None = None
        self.last_episode: dict | None = None
        self.episodes: list[dict] = []
        self.last_episodes: list[dict] = []
        self.priced_since: int | None = None
        self.priced_us = 0
        self.evaluations = 0
        self.quoted_at = -(10**18)
        self.quoted_total: float | None = None
        for cell in cells:
            for source in cell:
                source.baskets.append(self)

    def choose(self) -> list[Source] | None:
        """The leg bought for each cell: where a cell can be bought on either venue, the one asking less. None while a book is unknown."""
        chosen = []
        for cell in self.cells:
            if len(cell) == 1:
                source = cell[0]
                if not source.ready:
                    return None
            else:
                if not all(option.ready for option in cell):
                    return None
                source = min(cell, key=lambda option: option.best if option.best is not None else 9.0)
            chosen.append(source)
        return chosen


def judge(tracked: Tracked, moment: int, streams: dict[Source, object]) -> None:
    legs = tracked.choose()
    if legs is None:
        if tracked.priced_since is not None:
            tracked.priced_us += moment - tracked.priced_since
            tracked.priced_since = None
        close(tracked, moment, "DATA_GAP", streams)
        return
    if tracked.priced_since is None:
        tracked.priced_since = moment
    total = 0.0
    for source in legs:
        if source.best is None:
            total = 9e9
            break
        total += source.best
    episode = tracked.episode
    if total >= tracked.floor_f - EPSILON:
        close(tracked, moment, "GONE", streams)
        return
    if episode is not None and total == tracked.quoted_total and moment - tracked.quoted_at < REPRICE_US:
        return  # best prices unchanged and priced less than a second ago
    tracked.evaluations += 1
    tracked.quoted_at, tracked.quoted_total = moment, total
    result = quote([LegBook(source.ladder(), source.fees, source.min_order) for source in legs], tracked.floor)
    if result is None:
        close(tracked, moment, "GONE", streams)
        return
    if episode is None:
        episode = tracked.episode = {
            "start": moment, "open_net": result.net, "open_qty": result.qty, "open_cost": result.first_unit_cost, "peak_net": Decimal(-1), "changes": 0,
            "verified": all(streams[source].is_verified(moment) for source in legs), "net_after_1s": None, "previous_net": result.net,
        }  # fmt: skip
    if episode["net_after_1s"] is None and moment - episode["start"] >= 1_000_000:
        episode["net_after_1s"] = episode["previous_net"]  # what the books still allowed one second after it appeared
    episode["changes"] += 1
    episode["previous_net"] = result.net
    if result.net > episode["peak_net"]:
        episode.update(
            peak_net=result.net, peak_qty=result.qty, peak_at=moment, peak_cost=result.first_unit_cost, peak_fees=result.fees, peak_outlay=result.cost,
            peak_legs=" + ".join(f"{source.name} @{fill.best_ask} x{fill.size_at_best}" for source, fill in zip(legs, result.legs)),
        )  # fmt: skip


def close(tracked: Tracked, moment: int, reason: str, streams: dict[Source, object]) -> None:
    episode = tracked.episode
    if episode is None:
        return
    if episode["net_after_1s"] is None:
        episode["net_after_1s"] = Decimal(0) if moment - episode["start"] < 1_000_000 else episode["previous_net"]
    legs = tracked.choose()
    episode.update(end=moment, reason=reason, verified=episode["verified"] and (legs is None or all(streams[source].is_verified(moment) for source in legs)))
    tracked.episodes.append(episode)
    tracked.episode = None
    tracked.quoted_total = None


def judge_last(tracked: Tracked, moment: int) -> None:
    """The same basket at last traded prices: what a price chart would call an opportunity."""
    cost, fee = 0.0, 0.0
    for cell in tracked.cells:
        prices = [(option.last, option) for option in cell if option.last is not None]
        if len(prices) != len(cell):
            close_last(tracked, moment)
            return
        price, source = min(prices, key=lambda item: item[0])
        cost += price
        fee += float(source.fees.rate) * price * (1.0 - price) if source.fees.model == "QUADRATIC" else float(source.fees.rate)
    edge, net = tracked.floor_f - cost, tracked.floor_f - cost - fee
    if net <= EPSILON:
        close_last(tracked, moment)
        return
    episode = tracked.last_episode
    if episode is None:
        episode = tracked.last_episode = {"start": moment, "open_net": net, "peak_net": -1.0}
    if net > episode["peak_net"]:
        episode.update(peak_net=net, peak_edge=edge, peak_at=moment)


def close_last(tracked: Tracked, moment: int) -> None:
    if tracked.last_episode is not None:
        tracked.last_episode["end"] = moment
        tracked.last_episodes.append(tracked.last_episode)
        tracked.last_episode = None


# --------------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------------


def mixed_partitions(relations: list[dict]) -> list[dict]:
    """A partition listed on both venues, as one relation whose buckets can each be bought on either venue."""
    same = {}
    for relation in relations:
        if relation["shape"] == "SAME" and relation["strength"] == "STRICT" and relation["cross_venue"]:
            a, b = relation["members"]
            same[(a["venue"], a["id"])] = (b["venue"], b["id"])
            same[(b["venue"], b["id"])] = (a["venue"], a["id"])
    partitions = [relation for relation in relations if relation["shape"] == "ONE_OF" and relation["strength"] == "STRICT"]
    by_members = {frozenset((m["venue"], m["id"]) for m in relation["members"]): relation for relation in partitions}
    out = []
    for relation in partitions:
        members = relation["members"]
        if members[0]["venue"] != "KALSHI":
            continue
        twins = [same.get((m["venue"], m["id"])) for m in members]
        if any(twin is None for twin in twins) or frozenset(twins) not in by_members:
            continue
        other = {(m["venue"], m["id"]): m for m in by_members[frozenset(twins)]["members"]}
        cells = [[member, other[twin]] for member, twin in zip(members, twins)]
        count = len(cells)
        out.append({
            "key": "ONE_OF_MIXED:" + "|".join(f"{m['venue']}:{m['id']}" for m in members),
            "type": relation["type"], "shape": "ONE_OF_MIXED", "strength": "STRICT", "cross_venue": True,
            "statement": f"exactly one of {count} buckets pays, and each bucket is listed on both venues ({members[0]['event']} and {other[twins[0]]['event']})",
            "must_hold": "sum over buckets of the cheaper venue's price = 1", "notes": [], "outcome": None,
            "members": [member for cell in cells for member in cell],
            "cells": cells,
            "baskets": [
                {"name": "every yes, cheaper venue per bucket", "floor": 1, "exact": True, "side": "YES"},
                {"name": "every no, cheaper venue per bucket", "floor": count - 1, "exact": True, "side": "NO"},
            ],
        })  # fmt: skip
    return out


def kalshi_trade_prints(folders: list[Path], tickers: set[str]) -> list[tuple[int, tuple[str, str], float]]:
    epoch_start = datetime(1970, 1, 1, tzinfo=timezone.utc)
    prints, seen = [], set()
    for ticker in tickers:
        for folder in folders:
            for path in sorted(glob.glob(str(folder / f"{ticker}_*.json"))):
                for trade in json.loads(Path(path).read_text()):
                    if trade["trade_id"] in seen:
                        continue
                    seen.add(trade["trade_id"])
                    moment = (datetime.fromisoformat(trade["created_time"].replace("Z", "+00:00")) - epoch_start) // timedelta(microseconds=1)
                    prints.append((moment, ("KALSHI", ticker), float(trade["yes_price_dollars"])))
    return prints


def polymarket_hour(folders: list[Path], hour: str, wanted: pa.Array, tokens: dict[str, tuple[str, str]]):
    """One hour of Polymarket: each wanted token's book rows grouped by venue millisecond, and the prints."""
    rows: dict[str, list[tuple]] = collections.defaultdict(list)
    prints: list[tuple[int, tuple[str, str], float]] = []
    order = 0
    for folder in folders:
        path = folder / f"polymarket_fed_{hour}.parquet"
        if not path.exists():
            continue
        table = pq.read_table(path, columns=POLYMARKET_COLUMNS)
        table = table.filter(pc.is_in(table["asset_id"], value_set=wanted))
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
            if kind == "last_trade_price":
                condition, outcome = tokens[asset]
                value = float(price)
                prints.append((venue * 1000, ("POLYMARKET", condition), value if outcome == "YES" else 1.0 - value))
            elif kind in ("book", "price_change"):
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
    return out, prints


def merge(out: Path, count: int) -> int:
    """Join the files the shards wrote into the ones a single run writes."""
    summaries = [json.loads((out / f"summary.{index}of{count}.json").read_text()) for index in range(count)]
    merged = dict(summaries[0])
    merged["relations_priced"] = sum(summary["relations_priced"] for summary in summaries)
    merged["baskets"] = [basket for summary in summaries for basket in summary["baskets"]]
    merged["kalshi"] = {ticker: stats for summary in summaries for ticker, stats in summary["kalshi"].items()}
    merged["polymarket"] = {token: stats for summary in summaries for token, stats in summary["polymarket"].items()}
    merged["seconds"] = max(summary["seconds"] for summary in summaries)
    merged.pop("shard", None)
    (out / "summary.json").write_text(json.dumps(merged, indent=1) + "\n")
    for name in ("episodes", "last_trade_episodes"):
        rows = 0
        with open(out / f"{name}.csv", "w", newline="") as target:
            for index in range(count):
                with open(out / f"{name}.{index}of{count}.csv", newline="") as source:
                    header = source.readline()
                    if index == 0:
                        target.write(header)
                    for line in source:
                        target.write(line)
                        rows += 1
        print(f"{name}.csv: {rows:,} rows from {count} shards")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--books", type=Path, required=True, help="folder holding kalshi_fed/, polymarket_fed/ and kalshi_official/")
    parser.add_argument("--eval", type=Path, required=True, help="the seeker_eval folder: universe/, kalshi_l2/, kalshi_l2_more/, polymarket_l2/, kalshi_official/")
    parser.add_argument("--relations", default="universe/relations_reference.json")
    parser.add_argument("--out", default="backtest_full")
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default=DEFAULT_END)
    parser.add_argument("--no-polymarket-fee", action="store_true")
    parser.add_argument("--only", help="keep relations whose key contains this text (for a quick run)")
    parser.add_argument("--keys", type=Path, help="keep the relations whose keys this file lists, one a line")
    parser.add_argument("--shard", help="I/N: price every N-th relation, starting at the I-th; files are written as name.IofN.ext")
    parser.add_argument("--merge", type=int, metavar="N", help="join the files of N finished shards and stop")
    args = parser.parse_args()
    began = time.time()
    out = args.eval / args.out
    out.mkdir(parents=True, exist_ok=True)
    if args.merge:
        return merge(out, args.merge)
    shard = tuple(int(part) for part in args.shard.split("/")) if args.shard else None
    suffix = f".{shard[0]}of{shard[1]}" if shard else ""
    start, end = hour_us(args.start), hour_us(args.end) + 3_600_000_000
    hours = hours_between(args.start, args.end)
    late = [(datetime.strptime(args.end, "%Y-%m-%dT%H") + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in (1, 2)]

    contracts = {(row["venue"], row["id"]): row for row in map(json.loads, open(args.eval / "universe" / "contracts.jsonl", encoding="utf-8"))}
    spec = json.loads((args.eval / args.relations).read_text())
    coverage_file = args.eval / "universe" / "coverage.json"
    if not coverage_file.exists():
        raise SystemExit(f"{coverage_file} is missing: run backtest/seeker_eval/coverage.py first")
    coverage = json.loads(coverage_file.read_text())["contracts"]

    def has_book(member: dict) -> bool:
        return bool(coverage.get(f"{member['venue']}:{member['id']}", {}).get("has_book"))

    relations = spec["relations"] + mixed_partitions(spec["relations"])
    with_books = [relation for relation in relations if all(has_book(member) for member in relation["members"])]
    unpriced = collections.Counter((relation["type"], relation["strength"]) for relation in relations if not all(has_book(member) for member in relation["members"]))
    bookless = sorted({f"{member['venue']}:{member['id']}" for relation in relations for member in relation["members"] if not has_book(member)})
    priced = with_books
    if args.only:
        priced = [relation for relation in priced if args.only in relation["key"]]
    if args.keys:
        listed = set(args.keys.read_text().split("\n"))
        priced = [relation for relation in priced if relation["key"] in listed]
    if shard:
        priced = [relation for index, relation in enumerate(priced) if index % shard[1] == shard[0]]
    print(f"{len(relations)} relations, {len(with_books)} with an order book for every leg, {len(priced)} priced here", flush=True)

    # Fees, per contract.
    def fees_of(venue: str, ident: str) -> tuple[FeeSchedule, Decimal]:
        row = contracts[(venue, ident)]
        if venue == "KALSHI":
            schedule = kalshi_venue.fee_schedule(row["fee"], charge_step=KALSHI_CHARGE_STEP)
            return schedule, KALSHI_MIN_ORDER
        if args.no_polymarket_fee:
            return FeeSchedule(model="PER_CONTRACT", rate="0", version="polymarket-no-fees"), Decimal(row.get("min_order") or "5")
        fee = row["fee"]
        schedule = polymarket_venue.fee_schedule({"feesEnabled": fee.get("enabled"), "feeSchedule": {"rate": fee.get("rate"), "exponent": fee.get("exponent")}, "feeType": fee.get("fee_type")})
        return schedule, Decimal(row.get("min_order") or "5")

    sources: dict[tuple[str, str, str], Source] = {}

    def source(venue: str, ident: str, side: str) -> Source:
        key = (venue, ident, side)
        if key not in sources:
            schedule, min_order = fees_of(venue, ident)
            if schedule is None:
                raise SystemExit(f"no fee schedule for {venue} {ident}")
            row = contracts[(venue, ident)]
            label = ident if venue == "KALSHI" else f"{row['event_ref']}[{(row.get('outcome_label') or '').strip()}]"
            sources[key] = (KalshiSource if venue == "KALSHI" else PolymarketSource)(venue, ident, side, schedule, min_order, label)
        return sources[key]

    tracked: list[Tracked] = []
    for relation in priced:
        for basket in relation["baskets"]:
            if "cells" in relation:
                cells = [[source(member["venue"], member["id"], basket["side"]) for member in cell] for cell in relation["cells"]]
            else:
                cells = [[source(leg["venue"], leg["id"], leg["side"])] for leg in basket["legs"]]
            tracked.append(Tracked(relation, basket["name"], basket["floor"], basket["exact"], cells))
    # Both outcomes of every contract exist as sources, so that prints reach both.
    for venue, ident, _ in list(sources):
        source(venue, ident, "YES"), source(venue, ident, "NO")
    kalshi_tickers = sorted({ident for venue, ident, _ in sources if venue == "KALSHI"})
    polymarket_ids = sorted({ident for venue, ident, _ in sources if venue == "POLYMARKET"})
    print(f"{len(tracked)} baskets over {len(kalshi_tickers)} Kalshi tickers and {len(polymarket_ids)} Polymarket markets", flush=True)

    # Kalshi books: small enough to rebuild whole before the replay starts.
    files = []
    for folder in [args.books / "kalshi_fed"] + [args.eval / name for name in KALSHI_FOLDERS]:
        files += [folder / f"kalshi_fed_{hour}.parquet" for hour in hours + late]
    changes, snapshots = kalshi_events([path for path in files if path.exists()], set(kalshi_tickers))
    delay = StoringDelay(changes)
    rng, weights = random.Random(20260514), {}
    trade_folders = [args.eval / "kalshi_official" / "trades", args.books / "kalshi_official" / "trades"]
    streams: list[object] = []
    stream_of: dict[Source, object] = {}
    kalshi_stats = {}
    for ticker in kalshi_tickers:
        fills = next((found for folder in trade_folders if (found := kalshi_fills(folder, ticker))), [])
        items, verified, stats = kalshi_timeline(changes.get(ticker, []), snapshots.get(ticker, []), fills, delay, rng, weights)
        stream = KalshiStream(ticker, items, verified, sources[("KALSHI", ticker, "YES")], sources[("KALSHI", ticker, "NO")])
        streams.append(stream)
        stream_of[sources[("KALSHI", ticker, "YES")]] = stream_of[sources[("KALSHI", ticker, "NO")]] = stream
        kalshi_stats[ticker] = {**stats, "verified_hours": round(sum(max(0, min(b, end) - max(a, start)) for a, b in verified) / 3.6e9, 1), "official_fills": len(fills)}
    print(f"Kalshi: {sum(len(rows) for rows in changes.values()):,} level changes of {len(changes)} tickers ({time.time() - began:.0f}s)", flush=True)
    del changes, snapshots

    # Polymarket books: one stream per outcome token, filled as the replay goes.
    token_of: dict[str, tuple[str, str]] = {}
    token_stream: dict[str, int] = {}
    for ident in polymarket_ids:
        for side, token in contracts[("POLYMARKET", ident)]["tokens"].items():
            token_of[token] = (ident, side)
            stream = PolymarketStream(FeedToken([]), sources[("POLYMARKET", ident, side)])
            token_stream[token] = len(streams)
            streams.append(stream)
            stream_of[sources[("POLYMARKET", ident, side)]] = stream
    polymarket_folders = [args.books / "polymarket_fed"] + [args.eval / name for name in POLYMARKET_FOLDERS]
    wanted = pa.array(sorted(token_of), type=pa.string())
    token_rows: collections.Counter = collections.Counter()

    # Prints: Kalshi's from its own trade lists, Polymarket's from the same hourly files as its books.
    prints = kalshi_trade_prints(trade_folders, set(kalshi_tickers))
    prints.sort(key=lambda item: item[0])
    trade_stream = TradeStream(prints, sources)
    counted_prints = len(prints)

    heap = [(moment, index) for index, stream in enumerate(streams) if (moment := stream.next_time()) is not None]
    heapq.heapify(heap)
    feed_hours, fed = hours + late, 0

    def feed(upto: int, floor: int | None) -> None:
        """Read hourly Polymarket files until `upto` of them are in; rows from before `floor` are applied at `floor`."""
        nonlocal fed, counted_prints
        if not token_of:  # nothing on Polymarket is priced here
            return
        while fed < min(upto, len(feed_hours)):
            groups, hour_prints = polymarket_hour(polymarket_folders, feed_hours[fed], wanted, token_of)
            for token, new in groups.items():
                index = token_stream[token]
                book = streams[index].token
                before = book.next_time()
                book.extend(new, floor)
                token_rows[token] += sum(len(rows) for _, rows in new)
                after = book.next_time()
                if after != before:
                    heapq.heappush(heap, (after, index))
            trade_stream.extend(hour_prints, floor)
            counted_prints += len(hour_prints)
            fed += 1

    # The replay, an hour at a time.
    events = 0
    reported = time.time()
    for step, hour in enumerate(hours):
        feed(step + 1 + AHEAD, hour_us(hour) if step else None)
        boundary = hour_us(hour) + 3_600_000_000
        while True:
            book_time = heap[0][0] if heap else None
            trade_time = trade_stream.next_time()
            if book_time is None and trade_time is None:
                break
            moment = min(value for value in (book_time, trade_time) if value is not None)
            if moment >= boundary:
                break
            touched: set = set()
            touched_last: set = set()
            while heap and heap[0][0] == moment:
                _, index = heapq.heappop(heap)
                stream = streams[index]
                if stream.next_time() != moment:
                    continue  # an entry left behind when rows were added in front of it
                stream.advance(moment, touched)
                following = stream.next_time()
                if following is not None:
                    heapq.heappush(heap, (following, index))
                events += 1
            if trade_time == moment:
                trade_stream.advance(moment, touched_last)
            if moment < start:
                continue
            if touched:
                for basket in {basket for changed in touched for basket in changed.baskets}:
                    judge(basket, moment, stream_of)
            if touched_last:
                for basket in {basket for changed in touched_last for basket in changed.baskets}:
                    judge_last(basket, moment)
        if time.time() - reported > 60:
            reported = time.time()
            print(f"  {hour}  {events:,} book events, {sum(basket.evaluations for basket in tracked):,} baskets priced  ({time.time() - began:.0f}s)", flush=True)
    for basket in tracked:
        close(basket, end, "END_OF_SPAN", stream_of)
        close_last(basket, end)
        if basket.priced_since is not None:
            basket.priced_us += end - basket.priced_since
    print(f"Polymarket: {sum(token_rows.values()):,} rows of {len(token_rows)} tokens; {counted_prints:,} prints on both venues", flush=True)

    # Output.
    fields = ["relation", "type", "shape", "strength", "needs_move_cap", "cross_venue", "basket", "floor", "start", "end", "seconds", "reason", "kalshi_verified", "open_net", "open_qty", "open_cost_per_unit", "net_after_1s",
              "peak_net", "peak_qty", "peak_net_per_unit", "peak_cost_per_unit", "peak_outlay", "peak_fees", "peak_at", "peak_legs", "changes"]  # fmt: skip
    rows = []
    with open(out / f"episodes{suffix}.csv", "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for basket in tracked:
            relation = basket.relation
            for episode in basket.episodes:
                row = {
                    "relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": relation["strength"], "needs_move_cap": bool(relation.get("needs_move_cap")), "cross_venue": relation["cross_venue"],
                    "basket": basket.name, "floor": int(basket.floor), "start": iso(episode["start"]), "end": iso(episode["end"]), "seconds": f"{(episode['end'] - episode['start']) / 1e6:.3f}",
                    "reason": episode["reason"], "kalshi_verified": episode["verified"], "open_net": episode["open_net"], "open_qty": episode["open_qty"], "open_cost_per_unit": episode["open_cost"],
                    "net_after_1s": episode["net_after_1s"], "peak_net": episode["peak_net"], "peak_qty": episode["peak_qty"], "peak_net_per_unit": f"{episode['peak_net'] / episode['peak_qty']:.6f}",
                    "peak_cost_per_unit": episode["peak_cost"], "peak_outlay": episode["peak_outlay"], "peak_fees": episode["peak_fees"], "peak_at": iso(episode["peak_at"]), "peak_legs": episode["peak_legs"], "changes": episode["changes"],
                }  # fmt: skip
                writer.writerow(row)
                rows.append(row)
    with open(out / f"last_trade_episodes{suffix}.csv", "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["relation", "type", "shape", "strength", "needs_move_cap", "cross_venue", "basket", "floor", "start", "end", "seconds", "open_net_per_unit", "peak_net_per_unit", "peak_edge_per_unit", "peak_at"])
        writer.writeheader()
        for basket in tracked:
            relation = basket.relation
            for episode in basket.last_episodes:
                writer.writerow({
                    "relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": relation["strength"], "needs_move_cap": bool(relation.get("needs_move_cap")), "cross_venue": relation["cross_venue"], "basket": basket.name, "floor": int(basket.floor),
                    "start": iso(episode["start"]), "end": iso(episode["end"]), "seconds": f"{(episode['end'] - episode['start']) / 1e6:.3f}", "open_net_per_unit": f"{episode['open_net']:.6f}",
                    "peak_net_per_unit": f"{episode['peak_net']:.6f}", "peak_edge_per_unit": f"{episode['peak_edge']:.6f}", "peak_at": iso(episode["peak_at"]),
                })  # fmt: skip

    baskets = []
    for basket in tracked:
        relation = basket.relation
        durations = [(episode["end"] - episode["start"]) / 1e6 for episode in basket.episodes]
        last_durations = [(episode["end"] - episode["start"]) / 1e6 for episode in basket.last_episodes]
        best = max(basket.episodes, key=lambda episode: episode["peak_net"], default=None)
        baskets.append({
            "relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": relation["strength"], "needs_move_cap": bool(relation.get("needs_move_cap")), "cross_venue": relation["cross_venue"], "statement": relation["statement"],
            "basket": basket.name, "floor": int(basket.floor), "legs": [[option.name for option in cell] for cell in basket.cells],
            "priced_hours": round(basket.priced_us / 3.6e9, 1), "evaluations": basket.evaluations,
            "episodes": len(durations), "seconds_open": round(sum(durations), 1), "median_seconds": round(statistics.median(durations), 3) if durations else None,
            "sum_open_net": str(sum((episode["open_net"] for episode in basket.episodes), Decimal(0))), "sum_peak_net": str(sum((episode["peak_net"] for episode in basket.episodes), Decimal(0))),
            "best": None if best is None else {"peak_net": str(best["peak_net"]), "peak_qty": str(best["peak_qty"]), "peak_at": iso(best["peak_at"]), "legs": best["peak_legs"], "start": iso(best["start"]), "end": iso(best["end"]), "cost_per_unit": str(best["peak_cost"])},
            "last_trade": {"episodes": len(last_durations), "seconds_open": round(sum(last_durations), 1), "best_net_per_unit": max((episode["peak_net"] for episode in basket.last_episodes), default=None)},
        })  # fmt: skip
    polymarket_stats = {}
    for token, (ident, side) in token_of.items():
        book = streams[token_stream[token]].token
        unknown = book.unknown_us + (end - book.unknown_since if book.unknown_since is not None else 0)
        polymarket_stats[token] = {"market": ident, "side": side, "rows": token_rows[token], "book_seen": book.ready, "best_ask_unknown_hours": round(unknown / 3.6e9, 2), "repairs": book.repairs}
    (out / f"summary{suffix}.json").write_text(json.dumps({
        "span": [args.start, args.end], "relations_file": args.relations, "polymarket_fee": "none" if args.no_polymarket_fee else "published", "shard": args.shard,
        "relations": len(relations), "relations_with_books": len(with_books), "relations_priced": len(priced),
        "relations_without_books": {f"{kind} {strength}": count for (kind, strength), count in sorted(unpriced.items())}, "contracts_without_books": bookless,
        "baskets": baskets, "kalshi": kalshi_stats, "polymarket": polymarket_stats, "seconds": round(time.time() - began),
    }, indent=1) + "\n")  # fmt: skip
    print(f"{len(rows)} episodes written to {out / f'episodes{suffix}.csv'} in {time.time() - began:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
