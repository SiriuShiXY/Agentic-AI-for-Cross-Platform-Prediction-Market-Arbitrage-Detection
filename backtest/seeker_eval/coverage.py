#!/usr/bin/env python3
"""What is on disk for every contract of the universe, counted from the files themselves.

Before any backtest number is read, this says which contracts have a tick-level order book in
the window and which have none - and for those, whether the venue's own trade list shows that
anything happened at all.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/coverage.py \
        --books /Volumes/T7/data/pmxt_fed_0514_0522 --eval /Volumes/T7/data/seeker_eval

Per contract it writes (``universe/coverage.json``):
  - Kalshi: order-book snapshots and level changes, the first and last moment either was stored,
    the hours with at least one row, and the trades and one-minute quotes Kalshi itself returned;
  - Polymarket: full books (``book``), level changes (``price_change``) and prints per market,
    the first and last moment, the hours with rows, and whether both outcome tokens got a book.

A contract "has a book" when a snapshot (Kalshi) or a full book of both tokens (Polymarket) is on
disk: without one the level changes cannot be turned into a book. A contract with no rows is not
proof of a hole in the archive: nothing may have rested or changed in it during the window.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

KALSHI_FOLDERS = ("kalshi_l2", "kalshi_l2_more")
POLYMARKET_FOLDERS = ("polymarket_l2",)


def hours_between(start: str, end: str) -> list[str]:
    first = datetime.strptime(start, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    last = datetime.strptime(end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    return [(first + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(int((last - first).total_seconds() // 3600) + 1)]


def iso(moment_ms: int | None) -> str | None:
    return None if moment_ms is None else datetime.fromtimestamp(moment_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def counted(table: pa.Table, key: str) -> list[dict]:
    grouped = table.group_by([key, "event_type"]).aggregate([([], "count_all"), ("timestamp_received", "min"), ("timestamp_received", "max")])
    return grouped.to_pylist()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--books", type=Path, required=True, help="folder holding kalshi_fed/ and polymarket_fed/")
    parser.add_argument("--eval", type=Path, required=True, help="the seeker_eval folder")
    parser.add_argument("--start", default="2026-05-14T14")
    parser.add_argument("--end", default="2026-05-23T01", help="last hourly file; rows are filed by storing time")
    parser.add_argument("--out", default="universe/coverage.json")
    args = parser.parse_args()
    hours = hours_between(args.start, args.end)
    contracts = [json.loads(line) for line in open(args.eval / "universe" / "contracts.jsonl", encoding="utf-8")]

    def blank() -> dict:
        return {"snapshots": 0, "changes": 0, "prints": 0, "first": None, "last": None, "hours": set()}

    def add(entry: dict, kind: str, count: int, low, high, hour: str) -> None:
        entry[kind] += count
        low, high = int(low.timestamp() * 1000), int(high.timestamp() * 1000)
        entry["first"] = low if entry["first"] is None else min(entry["first"], low)
        entry["last"] = high if entry["last"] is None else max(entry["last"], high)
        entry["hours"].add(hour)

    # Kalshi: rows by ticker and kind.
    kalshi: dict[str, dict] = collections.defaultdict(blank)
    kalshi_files = 0
    for folder in [args.books / "kalshi_fed"] + [args.eval / name for name in KALSHI_FOLDERS]:
        for hour in hours:
            path = folder / f"kalshi_fed_{hour}.parquet"
            if not path.exists():
                continue
            kalshi_files += 1
            table = pq.read_table(path, columns=["market_ticker", "event_type", "timestamp_received"])
            for row in counted(table, "market_ticker"):
                kind = "snapshots" if row["event_type"] == "orderbook_snapshot" else "changes"
                add(kalshi[row["market_ticker"]], kind, row["count_all"], row["timestamp_received_min"], row["timestamp_received_max"], hour)

    # Polymarket: rows by token and kind.
    tokens: dict[str, dict] = collections.defaultdict(blank)
    polymarket_files = 0
    for folder in [args.books / "polymarket_fed"] + [args.eval / name for name in POLYMARKET_FOLDERS]:
        for hour in hours:
            path = folder / f"polymarket_fed_{hour}.parquet"
            if not path.exists():
                continue
            polymarket_files += 1
            table = pq.read_table(path, columns=["asset_id", "event_type", "timestamp_received"])
            for row in counted(table, "asset_id"):
                kind = {"book": "snapshots", "price_change": "changes", "last_trade_price": "prints"}.get(row["event_type"])
                if kind:
                    add(tokens[row["asset_id"]], kind, row["count_all"], row["timestamp_received_min"], row["timestamp_received_max"], hour)

    window = (int(datetime.strptime(args.start, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).timestamp()), int(datetime.strptime(args.end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).timestamp()))

    def official(ticker: str) -> tuple[int | None, int | None]:
        """(trades inside the window, one-minute quotes) from Kalshi's own endpoints; None when not fetched."""
        trades = minutes = None
        for folder in (args.eval / "kalshi_official", args.books / "kalshi_official"):
            for path in glob.glob(str(folder / "trades" / f"{ticker}_*.json")):
                rows = json.loads(Path(path).read_text())
                inside = sum(1 for row in rows if window[0] <= datetime.fromisoformat(row["created_time"].replace("Z", "+00:00")).timestamp() < window[1])
                trades = max(trades or 0, inside)
            for path in glob.glob(str(folder / "candles" / f"{ticker}_*.json")):
                minutes = max(minutes or 0, len(json.loads(Path(path).read_text())))
        return trades, minutes

    out = {}
    for row in contracts:
        if row["venue"] == "KALSHI":
            entry = kalshi.get(row["id"]) or blank()
            trades, minutes = official(row["id"])
            out[f"KALSHI:{row['id']}"] = {
                "venue": "KALSHI", "id": row["id"], "group": row["series_ref"], "has_book": entry["snapshots"] > 0,
                "snapshots": entry["snapshots"], "changes": entry["changes"], "hours_with_rows": len(entry["hours"]),
                "first": iso(entry["first"]), "last": iso(entry["last"]), "official_trades_in_window": trades, "official_minute_quotes": minutes,
                "listed_at": row.get("listed_at"), "close_at": row.get("close_at"), "status": row.get("status"),
            }  # fmt: skip
        else:
            sides = {side: tokens.get(token) or blank() for side, token in row["tokens"].items()}
            first = [entry["first"] for entry in sides.values() if entry["first"] is not None]
            last = [entry["last"] for entry in sides.values() if entry["last"] is not None]
            out[f"POLYMARKET:{row['id']}"] = {
                "venue": "POLYMARKET", "id": row["id"], "group": row["event_ref"], "label": (row.get("outcome_label") or "").strip(),
                "has_book": all(entry["snapshots"] > 0 for entry in sides.values()),
                "snapshots": sum(entry["snapshots"] for entry in sides.values()), "changes": sum(entry["changes"] for entry in sides.values()),
                "prints": sum(entry["prints"] for entry in sides.values()), "hours_with_rows": len(set().union(*(entry["hours"] for entry in sides.values()))),
                "first": iso(min(first)) if first else None, "last": iso(max(last)) if last else None,
                "listed_at": row.get("listed_at"), "close_at": row.get("close_at"), "status": row.get("status"),
            }  # fmt: skip
    target = args.eval / args.out
    target.write_text(json.dumps({"span": [args.start, args.end], "hours": len(hours), "kalshi_files": kalshi_files, "polymarket_files": polymarket_files, "contracts": out}, indent=1) + "\n")

    for venue in ("KALSHI", "POLYMARKET"):
        rows = [entry for entry in out.values() if entry["venue"] == venue]
        with_book = [entry for entry in rows if entry["has_book"]]
        print(f"{venue}: {len(rows)} contracts, {len(with_book)} with a book on disk, {len(rows) - len(with_book)} without")
        groups = collections.defaultdict(list)
        for entry in rows:
            groups[entry["group"]].append(entry)
        for group, members in sorted(groups.items()):
            have = sum(1 for entry in members if entry["has_book"])
            events = sum(entry["snapshots"] + entry["changes"] for entry in members)
            hours_seen = max((entry["hours_with_rows"] for entry in members), default=0)
            note = ""
            if have < len(members):
                idle = [entry for entry in members if not entry["has_book"]]
                if venue == "KALSHI":
                    traded = sum(1 for entry in idle if entry["official_trades_in_window"])
                    quoted = sum(1 for entry in idle if entry["official_minute_quotes"])
                    note = f"   <- {len(idle)} without a book: {traded} of them traded in the window, {quoted} have minute quotes"
                else:
                    note = f"   <- {len(idle)} without a full book of both tokens ({sum(1 for entry in idle if entry['changes'])} with level changes only)"
            print(f"  {group:55} {have:3}/{len(members):<3} book events {events:>10,}  most hours with rows {hours_seen:3}{note}")
    print(f"written to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
