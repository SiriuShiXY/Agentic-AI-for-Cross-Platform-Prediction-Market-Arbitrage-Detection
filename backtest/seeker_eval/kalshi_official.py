#!/usr/bin/env python3
"""Kalshi's own trades and one-minute quotes for the contracts the relations use.

Two things the backtest needs beside the order books:

* every trade of each contract - the "last traded price" the executable prices are compared with,
  and the list that restores level changes pmxt stored once although they happened twice;
* the best bid and ask of every minute (candlesticks): real quotes, without sizes. They stand in
  for a contract whose order book is not on disk, and with ``--all-candles`` they are fetched for
  every contract, so that the rebuilt books can be checked against them (``book_check.py``).

    demo/backend/.venv/bin/python -I backtest/seeker_eval/kalshi_official.py /Volumes/T7/data/seeker_eval \
        --relations universe/relations_reference.json

Files are named ``<ticker>_<start>_<end>.json`` like the ones ``collectors/pmxt/pmxt_check.py``
caches, so the replay reads both. A contract that settled before Kalshi's historical cutoff is
served by ``/historical/...``, a later one by the live endpoints; both are tried.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues.http import JsonHttp, VenueError

L2_PREFIXES = ("KXFEDDECISION-", "KXFED-", "KXFEDCHGCOUNT-", "KXFEDCOMBO-", "KXFOMCDISSENTCOUNT-")


def epoch(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def pages(http: JsonHttp, url: str, params: dict, key: str, pause: float) -> list[dict]:
    rows: list[dict] = []
    cursor = ""
    while True:
        page = http.get(url, {**params, **({"cursor": cursor} if cursor else {})})
        rows += page.get(key) or []
        cursor = page.get("cursor") or ""
        time.sleep(pause)
        if not cursor:
            return rows


def trades(http: JsonHttp, base: str, ticker: str, start: int, end: int, pause: float) -> list[dict]:
    found: dict[str, dict] = {}
    for path in ("historical/trades", "markets/trades"):
        try:
            for trade in pages(http, f"{base}/{path}", {"ticker": ticker, "min_ts": start, "max_ts": end, "limit": 1000}, "trades", pause):
                found[trade["trade_id"]] = trade
        except VenueError:
            continue
    return sorted(found.values(), key=lambda trade: trade["created_time"])


def candles(http: JsonHttp, base: str, series: str, ticker: str, start: int, end: int, pause: float) -> list[dict]:
    bars: dict[int, dict] = {}
    for template in (f"{base}/historical/markets/{ticker}/candlesticks", f"{base}/series/{series}/markets/{ticker}/candlesticks"):
        cursor = start
        try:
            while cursor < end:
                chunk = min(end, cursor + 4500 * 60)
                for bar in http.get(template, {"start_ts": cursor, "end_ts": chunk, "period_interval": 1}).get("candlesticks") or []:
                    bars[int(bar["end_period_ts"])] = bar
                time.sleep(pause)
                cursor = chunk
        except VenueError:
            continue
        if bars:
            break
    return [bars[moment] for moment in sorted(bars)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path, help="the seeker_eval folder")
    parser.add_argument("--relations", default="universe/relations_reference.json")
    parser.add_argument("--start", default="2026-05-14T14:00:00")
    parser.add_argument("--end", default="2026-05-23T00:00:00")
    parser.add_argument("--trades-from", default="2026-04-14T00:00:00", help="trades are read from earlier, so that a last traded price is known when the window opens")
    parser.add_argument("--pause", type=float, default=0.35)
    parser.add_argument("--skip-prefix", action="append", default=["KXUSTYLD", "KXBALANCESHEET", "KXDOTPLOT", "KX3MTBILL", "KXCREDITC"], help="series left out (ladders with no counterpart on the other venue)")
    parser.add_argument("--all-series", action="store_true", help="leave no series out")
    parser.add_argument("--all-contracts", action="store_true", help="every Kalshi contract of the universe, not only those in a relation")
    parser.add_argument("--all-candles", action="store_true", help="minute quotes also for the contracts that have an order book, to check the rebuilt books against (book_check.py)")
    args = parser.parse_args()
    if args.all_series:
        args.skip_prefix = []

    relations = json.loads((args.root / args.relations).read_text())["relations"]
    contracts = {row["id"]: row for row in map(json.loads, open(args.root / "universe" / "contracts.jsonl", encoding="utf-8")) if row["venue"] == "KALSHI"}
    tickers = sorted(contracts) if args.all_contracts else sorted({member["id"] for relation in relations for member in relation["members"] if member["venue"] == "KALSHI"})
    tickers = [ticker for ticker in tickers if not args.skip_prefix or not ticker.startswith(tuple(args.skip_prefix))]
    start, end, early = epoch(args.start), epoch(args.end), epoch(args.trades_from)
    for name in ("trades", "candles"):
        (args.root / "kalshi_official" / name).mkdir(parents=True, exist_ok=True)

    http = JsonHttp(timeout=30.0, attempts=5, backoff=2.0)
    base = kalshi_venue.DEFAULT_BASE
    done = failed = 0
    try:
        for ticker in tickers:
            trade_file = args.root / "kalshi_official" / "trades" / f"{ticker}_{early}_{end}.json"
            candle_file = args.root / "kalshi_official" / "candles" / f"{ticker}_{start}_{end}.json"
            needs_candles = args.all_candles or not ticker.startswith(L2_PREFIXES)
            try:
                if not trade_file.exists():
                    trade_file.write_text(json.dumps(trades(http, base, ticker, early, end, args.pause)))
                if needs_candles and not candle_file.exists():
                    candle_file.write_text(json.dumps(candles(http, base, contracts[ticker]["series_ref"], ticker, start, end, args.pause)))
            except VenueError as error:
                failed += 1
                print(f"  {ticker}: FAILED {error}", flush=True)
                continue
            done += 1
            if done % 25 == 0:
                print(f"  {done}/{len(tickers)} tickers", flush=True)
    finally:
        http.close()
    print(f"{done} tickers read, {failed} failed; files under {args.root / 'kalshi_official'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
