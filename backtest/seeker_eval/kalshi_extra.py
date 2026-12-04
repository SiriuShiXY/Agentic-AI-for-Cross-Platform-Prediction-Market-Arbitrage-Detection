#!/usr/bin/env python3
"""Cut more Kalshi tickers out of the raw pmxt slices that are already on disk.

``collectors/pmxt/pmxt_fed.py`` kept only the ``KXFEDDECISION-`` rows of each hourly slice. The slices
themselves are whole row groups of pmxt's files, which are sorted by ticker, so they also hold the
tickers that sort next to it: ``KXFED-`` (the rate after each meeting), ``KXFEDCHGCOUNT-``,
``KXFEDCOMBO-``, ``KXFOMCDISSENTCOUNT-`` and others. This tool writes those rows, unchanged, as
one Parquet file per hour in the same shape as ``kalshi_fed_*.parquet``. Nothing is downloaded.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/kalshi_extra.py /Volumes/T7/data/pmxt/kalshi_raw \
        --out /Volumes/T7/data/seeker_eval/kalshi_l2 --start 2026-05-14T14 --end 2026-05-23T01

A row group ends where pmxt's writer cut it, so a prefix can be split between the group on disk
and one that is not. ``manifest.jsonl`` says, per hour and prefix, whether the group on disk is
known to hold all of it (``complete``): only then is an hour without rows an hour without events.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
import sys
import time

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "collectors" / "pmxt"))  # -I keeps the script's folder off the path

from pmxt_fed import RangeFile, slices  # noqa: E402

DEFAULT_PREFIXES = ("KXFED-", "KXFEDCHGCOUNT-", "KXFEDCOMBO-", "KXFEDDISSENT-", "KXFEDMEET-", "KXFEDREFORM-", "KXFOMCDISSENTCOUNT-")


def unpack(bundle: str, header: dict, offset: int, prefixes: tuple[str, ...], out: str) -> dict:
    began = time.time()
    hour = header["name"].rsplit("_", 1)[1].removesuffix(".parquet")
    source = RangeFile(int(header["size"]))
    with open(bundle, "rb") as handle:
        handle.seek(offset)
        for piece in header["pieces"]:
            source.chunks.append((int(piece["offset"]), handle.read(int(piece["length"]))))
    try:
        parquet = pq.ParquetFile(source)
        meta = parquet.metadata
        leaf = [meta.schema.column(index).path for index in range(meta.num_columns)].index("market_ticker")
        parts, held = [], []
        for index in range(meta.num_row_groups):
            group = meta.row_group(index)
            first = min(group.column(column).data_page_offset for column in range(group.num_columns))
            if source.held(first, first + 8) is None:
                continue
            stats = group.column(leaf).statistics
            held.append((stats.min, stats.max))
            table = parquet.read_row_group(index)
            mask = None
            for prefix in prefixes:
                hit = pc.starts_with(table["market_ticker"], prefix)
                mask = hit if mask is None else pc.or_(mask, hit)
            parts.append(table.filter(mask))
        table = pa.concat_tables(parts) if parts else parquet.schema_arrow.empty_table()
    except Exception as error:  # reported per hour; the other hours still run
        return {"hour": hour, "error": repr(error)}
    # A prefix is complete when one held group starts before it and ends after everything it can hold.
    complete = {prefix: any(low < prefix and high > prefix + "\x7f" for low, high in held) for prefix in prefixes}
    target = Path(out) / f"kalshi_fed_{hour}.parquet"  # the name the replay's reader expects
    partial = target.with_suffix(".parquet.part")
    pq.write_table(table, partial, compression="zstd", compression_level=9)
    partial.replace(target)
    rows = {prefix: pc.sum(pc.starts_with(table["market_ticker"], prefix)).as_py() or 0 for prefix in prefixes} if table.num_rows else {prefix: 0 for prefix in prefixes}
    return {
        "hour": hour,
        "rows": table.num_rows,
        "rows_by_prefix": rows,
        "complete": complete,
        "groups_held": [list(item) for item in held],
        "tickers": len(pc.unique(table["market_ticker"])) if table.num_rows else 0,
        "seconds": round(time.time() - began, 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("raw", type=Path, help="folder holding the kalshi_fed_*.bin slice bundles")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--start", default="2026-05-14T14", help="first hour, UTC")
    parser.add_argument("--end", default="2026-05-23T01", help="last hour; rows are filed by storing time, so read two hours past the span")
    parser.add_argument("--prefix", action="append", help="ticker prefix to keep (repeatable); default: the Fed series that sort next to KXFEDDECISION")
    parser.add_argument("--pattern", default="kalshi_fed_*.bin", help="bundle file names; kalshi_bundle_more.js saves kalshi_more_*.bin")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    prefixes = tuple(args.prefix) if args.prefix else DEFAULT_PREFIXES
    args.out.mkdir(parents=True, exist_ok=True)

    jobs = []
    for bundle in sorted(args.raw.glob(args.pattern)):
        for header, offset in slices(bundle):
            hour = header["name"].rsplit("_", 1)[1].removesuffix(".parquet")
            if args.start <= hour <= args.end and not (args.out / f"kalshi_fed_{hour}.parquet").exists():
                jobs.append((str(bundle), header, offset))
    print(f"{len(jobs)} hours to unpack, prefixes {', '.join(prefixes)}", flush=True)
    failed = 0
    with open(args.out / "manifest.jsonl", "a") as manifest, ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(unpack, bundle, header, offset, prefixes, str(args.out)) for bundle, header, offset in jobs]
        for done, future in enumerate(as_completed(futures), start=1):
            record = future.result()
            manifest.write(json.dumps(record) + "\n")
            manifest.flush()
            if "error" in record:
                failed += 1
                print(f"  {record['hour']}: FAILED {record['error']}", flush=True)
            elif done % 20 == 0 or done == len(futures):
                print(f"  {done}/{len(futures)} hours ({record['hour']}: {record['rows']:,} rows, {record['tickers']} tickers)", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
