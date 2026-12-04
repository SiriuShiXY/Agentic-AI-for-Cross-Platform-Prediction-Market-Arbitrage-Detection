#!/usr/bin/env python3
"""Check the rebuilt Kalshi books against Kalshi's own one-minute quotes.

The order books in the backtest are rebuilt from a third party's archive (snapshots and level
changes). Kalshi itself serves, for every minute in which something happened, the best bid and
ask at the minute's close. Where both exist they should be the same number.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/book_check.py \
        --books /Volumes/T7/data/pmxt_fed_0514_0522 --eval /Volumes/T7/data/seeker_eval

For every Kalshi contract with a minute-quote file it rebuilds the book exactly as the backtest
does and compares, at each minute close inside the window, the rebuilt best YES bid and ask with
Kalshi's. It reports the share of closes that agree - over all closes, and over the closes that
fall in a stretch the rebuild itself calls verified (two snapshots with nothing lost between).
Written to ``evaluation/book_check.json``.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import glob
import json
import random
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "pmxt"))  # -I keeps the script's folder off the path

from pmxt_check import kalshi_events  # noqa: E402
from pmxt_replay import StoringDelay, hour_us, hours_between, kalshi_fills, kalshi_timeline  # noqa: E402

KALSHI_FOLDERS = ("kalshi_l2", "kalshi_l2_more")


def quote(side: dict | None) -> int | None:
    """A bar's closing price in ten-thousandths; archived bars say "close", live ones "close_dollars"."""
    if not side:
        return None
    value = side.get("close") if side.get("close") is not None else side.get("close_dollars")
    return None if value is None else int(Decimal(str(value)) * 10000)


def tops(items: list[tuple]) -> list[tuple[int, int, int]]:
    """(moment, best YES bid, best YES ask) at every moment either changes, in ten-thousandths."""
    points: list[tuple[int, int, int]] = []
    books: dict[str, dict[int, int]] = {"yes": {}, "no": {}}
    known = False
    for moment, kind, payload in items:
        if kind == 0:
            books = {"yes": {price: size for (side, price), size in payload.items() if side == "yes"}, "no": {price: size for (side, price), size in payload.items() if side == "no"}}
            known = True
        elif known:
            side, price, size = payload
            books[side][price] = books[side].get(price, 0) + size
            if books[side][price] <= 0:
                del books[side][price]
        else:
            continue
        top = (max(books["yes"]) if books["yes"] else 0, 10000 - max(books["no"]) if books["no"] else 10000)
        if not points or points[-1][1:] != top:
            points.append((moment, *top))
    return points


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--books", type=Path, required=True)
    parser.add_argument("--eval", type=Path, required=True)
    parser.add_argument("--start", default="2026-05-14T14")
    parser.add_argument("--end", default="2026-05-22T23")
    parser.add_argument("--settle", type=float, default=2.0, help="seconds after the close at which the rebuilt book is also read (the bar and the archive stamp the same event a moment apart)")
    args = parser.parse_args()
    start, end = hour_us(args.start), hour_us(args.end) + 3_600_000_000
    hours = hours_between(args.start, args.end)
    late = [(datetime.strptime(args.end, "%Y-%m-%dT%H") + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in (1, 2)]
    contracts = [row for row in map(json.loads, open(args.eval / "universe" / "contracts.jsonl", encoding="utf-8")) if row["venue"] == "KALSHI"]
    candle_folders = [args.eval / "kalshi_official" / "candles", args.books / "kalshi_official" / "candles"]
    trade_folders = [args.eval / "kalshi_official" / "trades", args.books / "kalshi_official" / "trades"]
    bars_of = {}
    for row in contracts:
        found = [path for folder in candle_folders for path in sorted(glob.glob(str(folder / f"{row['id']}_*.json")))]
        if found:
            bars_of[row["id"]] = json.loads(Path(found[-1]).read_text())
    files = []
    for folder in [args.books / "kalshi_fed"] + [args.eval / name for name in KALSHI_FOLDERS]:
        files += [folder / f"kalshi_fed_{hour}.parquet" for hour in hours + late]
    changes, snapshots = kalshi_events([path for path in files if path.exists()], set(bars_of))
    delay = StoringDelay(changes)
    rng, weights = random.Random(20260514), {}
    series_of = {row["id"]: row["series_ref"] for row in contracts}
    per_ticker, per_series = {}, collections.defaultdict(lambda: collections.Counter())
    for ticker, bars in sorted(bars_of.items()):
        fills = next((found for folder in trade_folders if (found := kalshi_fills(folder, ticker))), [])
        items, verified, _ = kalshi_timeline(changes.get(ticker, []), snapshots.get(ticker, []), fills, delay, rng, weights)
        points = tops(items)
        moments = [point[0] for point in points]
        starts = [span[0] for span in verified]
        tally = collections.Counter()
        for bar in bars:
            close = int(bar["end_period_ts"]) * 1_000_000
            wanted = (quote(bar.get("yes_bid")), quote(bar.get("yes_ask")))
            if not start <= close < end or None in wanted:
                continue
            at = bisect.bisect_right(moments, close) - 1
            if at < 0:
                tally["before_first_book"] += 1
                continue
            later = bisect.bisect_right(moments, close + int(args.settle * 1_000_000)) - 1
            equal = points[at][1:] == wanted
            near = equal or any(points[index][1:] == wanted for index in range(at, later + 1))
            span = bisect.bisect_right(starts, close) - 1
            inside = span >= 0 and close <= verified[span][1]
            tally["closes"] += 1
            tally["equal"] += equal
            tally["equal_within_settle"] += near
            if inside:
                tally["verified_closes"] += 1
                tally["verified_equal"] += near
        per_ticker[ticker] = dict(tally)
        per_series[series_of[ticker]].update(tally)
        per_series[series_of[ticker]]["contracts"] += 1
    target = args.eval / "evaluation" / "book_check.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    total = collections.Counter()
    print(f"{'series':<20}{'contracts':>10}{'closes':>10}{'equal':>9}{'within ' + str(args.settle) + 's':>13}{'verified':>10}{'equal there':>12}")
    for series, tally in sorted(per_series.items()):
        total.update(tally)

        def share(part: str, whole: str, tally=tally) -> str:
            return f"{100 * tally[part] / tally[whole]:.1f}%" if tally[whole] else "-"

        print(f"{series:<20}{tally['contracts']:>10}{tally['closes']:>10,}{share('equal', 'closes'):>9}{share('equal_within_settle', 'closes'):>13}{tally['verified_closes']:>10,}{share('verified_equal', 'verified_closes'):>12}")
    print(f"{'ALL':<20}{total['contracts']:>10}{total['closes']:>10,}{100 * total['equal'] / max(1, total['closes']):>8.1f}%{100 * total['equal_within_settle'] / max(1, total['closes']):>12.1f}%{total['verified_closes']:>10,}{100 * total['verified_equal'] / max(1, total['verified_closes']):>11.1f}%")
    target.write_text(json.dumps({"span": [args.start, args.end], "settle_seconds": args.settle, "by_series": {series: dict(tally) for series, tally in per_series.items()}, "by_ticker": per_ticker, "all": dict(total)}, indent=1) + "\n")
    print(f"written to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
