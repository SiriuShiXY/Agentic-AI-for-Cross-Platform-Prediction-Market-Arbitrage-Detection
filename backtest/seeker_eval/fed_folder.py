#!/usr/bin/env python3
"""Gather the window's tick-level Fed data into one folder, by venue and market.

The order books of the window were fetched in five lots (the scanner's own pull of the decision
markets, two cuts of Kalshi's other series, Polymarket's other events), so one venue's contracts
sit in two or three folders named after how they got there. This writes them out again in one
place, only the contracts that have an order book, laid out by what they are:

    Fed/
      README.md  markets.csv  contracts.csv  contracts.jsonl
      kalshi/<SERIES>/orderbook/<YYYY-MM-DD>.parquet      every snapshot and level change
      kalshi/<SERIES>/trades.parquet                      every trade, from Kalshi's own list
      polymarket/<event>/orderbook/<YYYY-MM-DD>.parquet   every full book and level change
      polymarket/<event>/trades.parquet                   every print

    demo/backend/.venv/bin/python -I backtest/seeker_eval/fed_folder.py \
        --books /Volumes/T7/data/pmxt_fed_0514_0522 --eval /Volumes/T7/data/seeker_eval --out /Volumes/T7/data/Fed

Rows are copied, not changed: a Kalshi file has the archive's columns as they are; a Polymarket
file has them plus the outcome's name and side (``outcome``, ``token``), with ``market`` as text;
prints go to ``trades.parquet`` and take the two columns only they fill with them.
Which rows belong to the window follows ``collectors/pmxt/pmxt_fed.py segment``: everything the
archive stored from the first hour to the last, and from the two hours after that only what
happened before the window closed. Nothing coarser than a tick goes in: Kalshi's one-minute
quotes stay where they are.

The run ends by reading the new folder back and comparing, contract by contract, the number of
snapshots, level changes and prints with the source files (``--check`` does only that).
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import hashlib
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

KALSHI_FOLDERS = ("kalshi_l2", "kalshi_l2_more")  # under --eval, beside --books/kalshi_fed
POLYMARKET_FOLDERS = ("polymarket_l2",)  # under --eval, beside --books/polymarket_fed
BOOK_KINDS = {"KALSHI": ("orderbook_snapshot", "orderbook_delta"), "POLYMARKET": ("book", "price_change", "tick_size_change")}
SNAPSHOT_KINDS = ("orderbook_snapshot", "book")
PRINT_KIND = "last_trade_price"
PRINT_ONLY = ["fee_rate_bps", "transaction_hash"]  # Polymarket columns that only a print fills
MARKER = "tick-level order books of the Fed markets"  # in the README's first line: the folder is one this tool wrote
WRITE = {"compression": "zstd", "compression_level": 9, "row_group_size": 200_000}


def hour(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)


class Span:
    """The window in the archive's terms: the hourly files it covers, and the rows of each that belong to it."""

    def __init__(self, start: str, end: str, late_hours: int) -> None:
        self.start, self.last_hour = hour(start), hour(end)
        self.close = self.last_hour + timedelta(hours=1)  # the window ends here, excluded
        count = int((self.last_hour - self.start).total_seconds() // 3600) + 1
        self.hours = [(self.start + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(count)]
        self.late = [(self.close + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(late_hours)]
        self.days = sorted({name[:10] for name in self.hours})

    def hours_of(self, day: str) -> list[str]:
        """The hourly files that go into one day's file; the last day also takes what was stored late."""
        return [name for name in self.hours if name.startswith(day)] + (self.late if day == self.days[-1] else [])

    def rows_of(self, table: pa.Table, name: str) -> pa.Table:
        if name not in self.late:
            return table
        return table.filter(pc.less(table["timestamp"], pa.scalar(self.close, table["timestamp"].type)))  # a row without a venue time drops out


def read_hours(folders: list[Path], venue: str, names: list[str], span: Span) -> pa.Table | None:
    tables = []
    for name in names:
        for folder in folders:
            path = folder / f"{venue}_fed_{name}.parquet"
            if path.exists():
                tables.append(span.rows_of(pq.read_table(path), name))
    return pa.concat_tables(tables) if tables else None


def as_text(column: pa.ChunkedArray) -> pa.ChunkedArray:
    """Polymarket's condition id is stored as 66 fixed bytes of text."""
    return column.cast(pa.binary()).cast(pa.string()) if not pa.types.is_string(column.type) else column


def lookup(keys: pa.ChunkedArray, known: list[str], values: list[str]) -> tuple[pa.ChunkedArray, pa.ChunkedArray]:
    """For each key its value, and whether the key is known."""
    index = pc.index_in(keys, value_set=pa.array(known, type=pa.string()))
    return pc.take(pa.array(values, type=pa.string()), index), pc.is_valid(index)


def in_order(table: pa.Table, keys: list[tuple[str, str]]) -> pa.Table:
    """Sorted by the given columns, rows that tie staying in the order the archive has them."""
    table = table.append_column("_position", pa.array(range(table.num_rows), type=pa.int64()))
    return table.take(pc.sort_indices(table, sort_keys=keys + [("_position", "ascending")])).drop_columns(["_position"])


def tally(counts: dict, table: pa.Table, key: str) -> None:
    for row in table.group_by([key, "event_type"]).aggregate([([], "count_all"), ("timestamp_received", "min"), ("timestamp_received", "max")]).to_pylist():
        entry = counts[row[key]]
        entry[row["event_type"]] += row["count_all"]
        entry["first"] = min(entry["first"] or row["timestamp_received_min"], row["timestamp_received_min"])
        entry["last"] = max(entry["last"] or row["timestamp_received_max"], row["timestamp_received_max"])


def new_counts() -> dict:
    return collections.defaultdict(lambda: collections.Counter({"first": None, "last": None}))


# --------------------------------------------------------------------------------------------
# Kalshi
# --------------------------------------------------------------------------------------------


def kalshi_books(folders: list[Path], contracts: list[dict], span: Span, out: Path) -> dict:
    tickers = [row["id"] for row in contracts]
    series = [row["series_ref"] for row in contracts]
    counts = new_counts()
    for day in span.days:
        table = read_hours(folders, "kalshi", span.hours_of(day), span)
        if table is None:
            continue
        group, known = lookup(table["market_ticker"], tickers, series)
        table = table.append_column("_series", group).filter(known)
        for name in pc.unique(table["_series"]).to_pylist():
            part = in_order(table.filter(pc.equal(table["_series"], name)).drop_columns(["_series"]), [("market_ticker", "ascending")])
            target = out / "kalshi" / name / "orderbook" / f"{day}.parquet"
            target.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(part, target, **WRITE)
            tally(counts, part, "market_ticker")
        print(f"  kalshi {day}: {table.num_rows:,} rows", flush=True)
    return counts


def kalshi_trades(folders: list[Path], contracts: list[dict], span: Span, out: Path) -> dict:
    """Kalshi's own trade list, cut to the window: one file per series."""
    schema = pa.schema([
        ("created_time", pa.timestamp("us", tz="UTC")), ("ticker", pa.string()), ("trade_id", pa.string()), ("yes_price", pa.decimal128(9, 4)), ("no_price", pa.decimal128(9, 4)),
        ("count", pa.decimal128(18, 6)), ("taker_side", pa.string()), ("is_block_trade", pa.bool_()),
    ])  # fmt: skip
    by_series: dict[str, list[tuple]] = collections.defaultdict(list)
    counts: collections.Counter = collections.Counter()
    for row in contracts:
        found = [path for folder in folders for path in sorted(glob.glob(str(folder / f"{row['id']}_*.json")))]
        seen = set()
        for path in found:
            for trade in json.loads(Path(path).read_text()):
                moment = datetime.fromisoformat(trade["created_time"].replace("Z", "+00:00"))
                if trade["trade_id"] in seen or not span.start <= moment < span.close:
                    continue
                seen.add(trade["trade_id"])
                by_series[row["series_ref"]].append((moment, row["id"], trade["trade_id"], Decimal(trade["yes_price_dollars"]), Decimal(trade["no_price_dollars"]), Decimal(trade["count_fp"]), trade.get("taker_side"), bool(trade.get("is_block_trade"))))
        counts[row["id"]] = len(seen)
    for name in sorted({row["series_ref"] for row in contracts}):
        rows = sorted(by_series[name], key=lambda item: (item[1], item[0], item[2]))
        table = pa.table([pa.array([item[index] for item in rows], type=field.type) for index, field in enumerate(schema)], schema=schema)
        target = out / "kalshi" / name / "trades.parquet"
        target.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, target, **WRITE)
    return counts


# --------------------------------------------------------------------------------------------
# Polymarket
# --------------------------------------------------------------------------------------------


def outcome_of(row: dict) -> str:
    return (row.get("outcome_label") or "").strip() or row["title"]


def polymarket_books(folders: list[Path], contracts: list[dict], span: Span, out: Path) -> dict:
    tokens, events, outcomes, sides = [], [], [], []
    for row in contracts:
        for side, token in sorted(row["tokens"].items(), reverse=True):  # YES before NO
            tokens.append(token), events.append(row["event_ref"]), outcomes.append(outcome_of(row)), sides.append(side)
    counts = new_counts()
    prints: dict[str, list[pa.Table]] = collections.defaultdict(list)
    for day in span.days:
        table = read_hours(folders, "polymarket", span.hours_of(day), span)
        if table is None:
            continue
        group, known = lookup(table["asset_id"], tokens, events)
        outcome, _ = lookup(table["asset_id"], tokens, outcomes)
        side, _ = lookup(table["asset_id"], tokens, sides)
        columns = {name: (as_text(table[name]) if name == "market" else table[name]) for name in table.column_names}
        at = table.column_names.index("asset_id") + 1
        names = table.column_names[:at] + ["outcome", "token"] + table.column_names[at:]
        columns.update(outcome=outcome, token=side)
        table = pa.table({name: columns[name] for name in names}).append_column("_event", group).filter(known)
        for name in pc.unique(table["_event"]).to_pylist():
            part = table.filter(pc.equal(table["_event"], name)).drop_columns(["_event"])
            part = in_order(part, [("outcome", "ascending"), ("token", "descending")])
            tally(counts, part, "asset_id")
            is_print = pc.equal(part["event_type"], PRINT_KIND)
            book = part.filter(pc.invert(is_print)).drop_columns(PRINT_ONLY)
            target = out / "polymarket" / name / "orderbook" / f"{day}.parquet"
            target.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(book, target, **WRITE)
            prints[name].append(part.filter(is_print))
        print(f"  polymarket {day}: {table.num_rows:,} rows", flush=True)
    keep = ["timestamp", "timestamp_received", "market", "asset_id", "outcome", "token", "price", "size", "side", "fee_rate_bps", "transaction_hash"]
    for name, parts in prints.items():
        table = pa.concat_tables(parts).select(keep)
        pq.write_table(in_order(table, [("outcome", "ascending"), ("token", "descending"), ("timestamp", "ascending")]), out / "polymarket" / name / "trades.parquet", **WRITE)
    return counts


# --------------------------------------------------------------------------------------------
# Lists and the README
# --------------------------------------------------------------------------------------------


def stamp(moment) -> str:
    return "" if moment is None else moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def tidy(value: str | None) -> str:
    """A venue's date as 2026-05-19T18:52:18Z; the two venues write theirs differently."""
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return value
    return stamp(moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc))


def write_lists(out: Path, kalshi: list[dict], polymarket: list[dict], book: dict, trades: dict) -> tuple[list[dict], list[dict]]:
    contract_rows, market_rows = [], {}
    for row in kalshi + polymarket:
        venue = row["venue"]
        if venue == "KALSHI":
            market, title, sides = row["series_ref"], row.get("series_title") or "", [book[row["id"]]]
            printed = trades[row["id"]]
        else:
            market, title, sides = row["event_ref"], row.get("event_title") or "", [book[token] for token in row["tokens"].values()]
            printed = sum(entry[PRINT_KIND] for entry in sides)
        snapshots = sum(entry[kind] for entry in sides for kind in SNAPSHOT_KINDS)
        changes = sum(entry[kind] for entry in sides for kind in ("orderbook_delta", "price_change"))
        first = [entry["first"] for entry in sides if entry["first"]]
        last = [entry["last"] for entry in sides if entry["last"]]
        folder = f"{venue.lower()}/{market}"
        contract_rows.append({
            "venue": venue, "market": market, "contract": row["id"], "outcome": outcome_of(row), "question": row["title"],
            "yes_token": row["tokens"]["YES"] if venue == "POLYMARKET" else "", "no_token": row["tokens"]["NO"] if venue == "POLYMARKET" else "",
            "listed_at": tidy(row.get("listed_at")), "close_at": tidy(row.get("close_at")), "status": row.get("status") or "", "result": row.get("result") or "",
            "book_snapshots": snapshots, "book_changes": changes, "trades": printed, "first_row": stamp(min(first) if first else None), "last_row": stamp(max(last) if last else None), "folder": folder,
        })  # fmt: skip
        entry = market_rows.setdefault((venue, market), {"venue": venue, "market": market, "title": title, "contracts": 0, "book_snapshots": 0, "book_changes": 0, "trades": 0, "folder": folder})
        entry["contracts"] += 1
        entry["book_snapshots"] += snapshots
        entry["book_changes"] += changes
        entry["trades"] += printed
    markets = sorted(market_rows.values(), key=lambda item: (item["venue"], item["market"]))
    for name, rows in (("contracts.csv", contract_rows), ("markets.csv", markets)):
        with open(out / name, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    with open(out / "contracts.jsonl", "w", encoding="utf-8") as handle:
        for row in kalshi + polymarket:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return contract_rows, markets


def write_readme(out: Path, span: Span, markets: list[dict], contracts: list[dict], left_out: list[dict], sources: dict, size: int) -> None:
    def total(venue: str, name: str) -> int:
        return sum(row[name] for row in markets if row["venue"] == venue)

    def listing(venue: str) -> str:
        lines = ["| folder | what it is | contracts | snapshots | level changes | trades |", "| --- | --- | ---: | ---: | ---: | ---: |"]
        for row in markets:
            if row["venue"] == venue:
                lines.append(f"| `{row['market']}` | {row['title']} | {row['contracts']} | {row['book_snapshots']:,} | {row['book_changes']:,} | {row['trades']:,} |")
        return "\n".join(lines)

    missing = "\n".join(f"- `{row['event_ref']}` - {outcome_of(row)}: {row['why']}" for row in left_out) or "- none"
    count = {venue: sum(1 for row in contracts if row["venue"] == venue) for venue in ("KALSHI", "POLYMARKET")}
    text = f"""# Fed: {MARKER} on Kalshi and Polymarket

Every order-book event of every Fed-tagged contract that had an order book, on both venues, from
{span.start:%Y-%m-%d %H:%M} to {span.close:%Y-%m-%d %H:%M} UTC: each full book and each change of a price level, one row
per event (level 2: price levels with the size resting at each, not single orders), and beside
them every trade. {count["KALSHI"]} Kalshi contracts in
{sum(1 for row in markets if row["venue"] == "KALSHI")} series, {count["POLYMARKET"]} Polymarket contracts in {sum(1 for row in markets if row["venue"] == "POLYMARKET")} events, {size / 1e6:.0f} MB.

Nothing coarser than a tick is in this folder. Kalshi's own one-minute quotes, which the rebuilt
books were checked against, are kept apart in `{sources["minute_quotes"]}`.

## Layout

```
Fed/
  markets.csv        one line per market: venue, folder, title, contracts, rows
  contracts.csv      one line per contract: market, outcome, question, tokens, dates, result, rows
  contracts.jsonl    the same contracts in full: rule text, fees, settlement
  kalshi/<SERIES>/
      orderbook/<YYYY-MM-DD>.parquet     snapshots and level changes of every contract of the series
      trades.parquet                     every trade of the window, from Kalshi's own trade list
  polymarket/<event>/
      orderbook/<YYYY-MM-DD>.parquet     full books and level changes of both tokens of every outcome
      trades.parquet                     every print of the window
```

A day's file holds what the archive **stored** during that UTC day (`timestamp_received`); a row
that happened a moment before midnight is in the next day's file. The last day's file also holds
what happened before {span.close:%Y-%m-%d %H:%M} and was stored within the two hours after. Inside a file the rows
of one contract (Polymarket: of one token) follow one another in the order the archive has them.

## Kalshi: {count["KALSHI"]} contracts, {total("KALSHI", "book_snapshots"):,} snapshots, {total("KALSHI", "book_changes"):,} level changes, {total("KALSHI", "trades"):,} trades

{listing("KALSHI")}

`orderbook` columns, as in the archive: `timestamp_received` (when the archive stored the row,
ms), `timestamp` (the venue's time, microseconds; empty on snapshots), `market_ticker`,
`market_id`, `event_type` (`orderbook_snapshot` or `orderbook_delta`), `yes_bids` and `no_bids`
(snapshots: every level as price `1` and size `2`; a NO bid at p is a YES offer at 1 - p), and on
level changes `price`, `delta` (signed change of the size resting there) and `side` (`yes`/`no`).

`trades` columns: `created_time`, `ticker`, `trade_id`, `yes_price`, `no_price`, `count`,
`taker_side`, `is_block_trade`.

The archive's Kalshi capture starts at 14:45 on {span.start:%Y-%m-%d}. A book is rebuilt by taking a snapshot
and applying the level changes after it; `arb-scanner/scripts/pmxt/pmxt_replay.py`
(`kalshi_timeline`) does that and marks the stretches in which nothing was lost.

## Polymarket: {count["POLYMARKET"]} contracts, {total("POLYMARKET", "book_snapshots"):,} full books, {total("POLYMARKET", "book_changes"):,} level changes, {total("POLYMARKET", "trades"):,} prints

{listing("POLYMARKET")}

`orderbook` columns: `timestamp_received`, `timestamp` (venue time, ms), `market` (condition id),
`event_type` (`book`: the whole book as JSON in `bids` and `asks`; `price_change`: the new size
at one level in `price`, `size`, `side`, with the venue's best bid and ask after it in `best_bid`
and `best_ask`; `tick_size_change`: `old_tick_size`, `new_tick_size`), `asset_id` (the outcome
token), and two columns added here from `contracts.csv`: `outcome` (the outcome's name) and
`token` (`YES` or `NO`). Each contract has two tokens with a book each. The archive keeps prints
in the same stream (`last_trade_price`); here they are in `trades.parquet`, with the two columns
only they fill.

`trades` columns: `timestamp`, `timestamp_received`, `market`, `asset_id`, `outcome`, `token`,
`price`, `size`, `side`, `fee_rate_bps`, `transaction_hash`.

A full book is sent now and then, level changes all the time; between two full books the book is
the last one with the changes applied (`Token` in the same `pmxt_replay.py`).

## Reading it

```python
import pyarrow.dataset as ds
book = ds.dataset("Fed/kalshi/KXFEDDECISION/orderbook").to_table(filter=ds.field("market_ticker") == "KXFEDDECISION-26JUN-H0")
june = ds.dataset("Fed/polymarket/fed-decision-in-june-825/orderbook").to_table(filter=(ds.field("outcome") == "No change") & (ds.field("token") == "YES"))
```

## Left out

Contracts of the topic that were listed in the window and have no order book in it:

{missing}

Also not here: tickers Kalshi had created but not yet opened (six SOFR contracts for later
quarters, whose only rows are empty snapshots), and anything derived from the data.

## Where it comes from

- Order books and Polymarket prints: pmxt Data Archive, <https://archive.pmxt.dev>, licence CC BY 4.0,
  credit "pmxt". Rows are copied unchanged; only the contracts and the window were selected.
- Kalshi trades: Kalshi's public API (`/markets/trades`, `/historical/trades`).
- Contract list: both venues' public APIs, read on 2026-12-02.
- Written by `arb-scanner/scripts/seeker_eval/fed_folder.py` from {", ".join(f"`{path}`" for path in sources["folders"])}, which it leaves as they are.

## Checked

- Row counts: after writing, the folder was read back and every contract's snapshots, level
  changes and prints compared with the source files; a sample of contracts was compared row by row.
- Kalshi books against Kalshi's own one-minute quotes (`book_check.py`): {sources["book_check"]}
- Polymarket publishes no quote history to check against.
"""
    (out / "README.md").write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------------------------
# Reading it back
# --------------------------------------------------------------------------------------------


def fingerprint(table: pa.Table, columns: list[str]) -> str:
    """A digest of some columns of a table whose row order does not matter."""
    lines = sorted("|".join(str(value) for value in row.values()) for row in table.select(columns).to_pylist())
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def check(out: Path, kalshi_folders: list[Path], polymarket_folders: list[Path], kalshi: list[dict], polymarket: list[dict], span: Span) -> bool:
    """Compare the folder, read back from disk, with the source files."""
    ok = True
    wanted = {"kalshi": ({row["id"] for row in kalshi}, "market_ticker", kalshi_folders), "polymarket": ({token for row in polymarket for token in row["tokens"].values()}, "asset_id", polymarket_folders)}
    for venue, (ids, key, folders) in wanted.items():
        source = new_counts()
        value_set = pa.array(sorted(ids), type=pa.string())
        for name in span.hours + span.late:
            for folder in folders:
                path = folder / f"{venue}_fed_{name}.parquet"
                if path.exists():
                    table = span.rows_of(pq.read_table(path, columns=[key, "event_type", "timestamp", "timestamp_received"]), name)
                    tally(source, table.filter(pc.is_in(table[key], value_set=value_set)), key)
        written = new_counts()
        for path in sorted(glob.glob(str(out / venue / "*" / "orderbook" / "*.parquet"))):
            tally(written, pq.read_table(path, columns=[key, "event_type", "timestamp_received"]), key)
        if venue == "polymarket":
            for path in sorted(glob.glob(str(out / venue / "*" / "trades.parquet"))):
                table = pq.read_table(path, columns=[key, "timestamp_received"])
                tally(written, table.append_column("event_type", pa.array([PRINT_KIND] * table.num_rows, type=pa.string())), key)
        kinds = sorted({kind for entry in list(source.values()) + list(written.values()) for kind in entry if kind not in ("first", "last")})
        differing = [ident for ident in sorted(set(source) | set(written)) if any(source[ident][kind] != written[ident][kind] for kind in kinds)]
        strangers = sorted(set(written) - ids)
        totals = {kind: (sum(entry[kind] for entry in source.values()), sum(entry[kind] for entry in written.values())) for kind in kinds}
        print(f"{venue}: {len(written)} of {len(ids)} ids have rows in the folder; source rows and folder rows by kind: {totals}")
        if differing or strangers:
            ok = False
            print(f"  DIFFERENT for {len(differing)} ids, e.g. {differing[:3]}; ids that should not be there: {strangers[:3]}")
        # Row by row, for the contracts with the most and the fewest rows and three between.
        ranked = sorted(written, key=lambda ident: sum(written[ident][kind] for kind in kinds))
        sample = sorted({ranked[0], ranked[len(ranked) // 4], ranked[len(ranked) // 2], ranked[3 * len(ranked) // 4], ranked[-1]})
        chosen = pa.array(sample, type=pa.string())
        columns = ["timestamp_received", "timestamp", "event_type", key, "price", "side"] + (["delta", "yes_bids", "no_bids"] if venue == "kalshi" else ["size", "bids", "asks", "best_bid", "best_ask", "old_tick_size", "new_tick_size"] + PRINT_ONLY)
        before_parts, after_parts = [], []
        for name in span.hours + span.late:
            for folder in folders:
                path = folder / f"{venue}_fed_{name}.parquet"
                if path.exists():
                    table = span.rows_of(pq.read_table(path, columns=columns), name)
                    before_parts.append(table.filter(pc.is_in(table[key], value_set=chosen)))
        before = pa.concat_tables(before_parts)
        for path in sorted(glob.glob(str(out / venue / "*" / "orderbook" / "*.parquet"))) + sorted(glob.glob(str(out / venue / "*" / "trades.parquet"))):
            if venue == "kalshi" and path.endswith("trades.parquet"):
                continue  # Kalshi's trades come from its own list, not from the archive
            table = pq.read_table(path, filters=[(key, "in", sample)])
            if not table.num_rows:
                continue
            if "event_type" not in table.column_names:  # a file of prints
                table = table.append_column("event_type", pa.array([PRINT_KIND] * table.num_rows, type=pa.string()))
            for name in columns:
                if name not in table.column_names:
                    table = table.append_column(name, pa.nulls(table.num_rows, type=before.schema.field(name).type))
            after_parts.append(table.select(columns).cast(before.select(columns).schema))
        after = pa.concat_tables(after_parts)
        for ident in sample:
            one, two = before.filter(pc.equal(before[key], ident)), after.filter(pc.equal(after[key], ident))
            same = one.num_rows == two.num_rows and fingerprint(one, columns) == fingerprint(two, columns)
            ok = ok and same
            print(f"  {ident[:44]:<44} {one.num_rows:>9,} rows in the sources, {two.num_rows:>9,} in the folder, {'identical' if same else 'NOT identical'}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--books", type=Path, required=True, help="the first pull: kalshi_fed/, polymarket_fed/, kalshi_official/")
    parser.add_argument("--eval", type=Path, required=True, help="the seeker_eval folder: universe/, kalshi_l2/, kalshi_l2_more/, polymarket_l2/, kalshi_official/")
    parser.add_argument("--out", type=Path, required=True, help="the folder to write, for example /Volumes/T7/data/Fed")
    parser.add_argument("--start", default="2026-05-14T14", help="first hour of the window, UTC")
    parser.add_argument("--end", default="2026-05-22T23", help="last hour of the window")
    parser.add_argument("--late-hours", type=int, default=2, help="hours after the window in which rows that happened inside it were still stored")
    parser.add_argument("--overwrite", action="store_true", help="replace a folder this tool wrote earlier")
    parser.add_argument("--check", action="store_true", help="only read an existing folder back and compare it with the sources")
    args = parser.parse_args()
    span = Span(args.start, args.end, args.late_hours)
    kalshi_folders = [args.books / "kalshi_fed"] + [args.eval / name for name in KALSHI_FOLDERS]
    polymarket_folders = [args.books / "polymarket_fed"] + [args.eval / name for name in POLYMARKET_FOLDERS]
    trade_folders = [args.eval / "kalshi_official" / "trades", args.books / "kalshi_official" / "trades"]

    rows = [json.loads(line) for line in open(args.eval / "universe" / "contracts.jsonl", encoding="utf-8")]
    coverage = json.loads((args.eval / "universe" / "coverage.json").read_text())["contracts"]
    with_book = [row for row in rows if coverage[f"{row['venue']}:{row['id']}"]["has_book"]]
    left_out = []
    for row in rows:
        seen = coverage[f"{row['venue']}:{row['id']}"]
        if not seen["has_book"]:
            why = f"{seen['changes']:,} level changes and no full book" if seen["changes"] else "no row at all"
            left_out.append({**row, "why": f"{why} in the window (status now: {row.get('status')}; close date {tidy(row.get('close_at'))[:10]})"})
    kalshi = [row for row in with_book if row["venue"] == "KALSHI"]
    polymarket = [row for row in with_book if row["venue"] == "POLYMARKET"]
    print(f"{len(rows)} contracts in the list, {len(kalshi)} on Kalshi and {len(polymarket)} on Polymarket with an order book; window {span.start:%Y-%m-%d %H:%M} to {span.close:%Y-%m-%d %H:%M} UTC", flush=True)

    if not args.check:
        if args.out.exists() and any(args.out.iterdir()):
            readme = args.out / "README.md"
            if not (args.overwrite and readme.exists() and MARKER in readme.read_text(encoding="utf-8").split("\n", 1)[0]):
                raise SystemExit(f"{args.out} is not empty; --overwrite replaces a folder this tool wrote, nothing else")
            shutil.rmtree(args.out)
        args.out.mkdir(parents=True, exist_ok=True)
        book = kalshi_books(kalshi_folders, kalshi, span, args.out)
        trades = kalshi_trades(trade_folders, kalshi, span, args.out)
        book.update(polymarket_books(polymarket_folders, polymarket, span, args.out))
        contract_rows, markets = write_lists(args.out, kalshi, polymarket, book, trades)
        checked = args.eval / "evaluation" / "book_check.json"
        note = "not run"
        if checked.exists():
            result = json.loads(checked.read_text())["all"]
            note = f"equal at {100 * result['equal'] / result['closes']:.1f}% of {result['closes']:,} minute closes of {result['contracts']} contracts ({100 * result['verified_equal'] / result['verified_closes']:.1f}% inside the stretches rebuilt without a gap)."
        size = sum(path.stat().st_size for path in args.out.rglob("*") if path.is_file())
        sources = {"folders": [str(path) for path in kalshi_folders + polymarket_folders + trade_folders[:1]], "minute_quotes": str(args.eval / "kalshi_official" / "candles"), "book_check": note}
        write_readme(args.out, span, markets, contract_rows, left_out, sources, size)
        print(f"written: {len(markets)} markets, {len(contract_rows)} contracts, {size / 1e6:.0f} MB under {args.out}", flush=True)
    good = check(args.out, kalshi_folders, polymarket_folders, kalshi, polymarket, span)
    print("the folder matches the sources" if good else "THE FOLDER DOES NOT MATCH THE SOURCES")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
