#!/usr/bin/env python3
"""Fetch the order-book events of the window's other Polymarket Fed markets from pmxt's archive.

``collectors/pmxt/pmxt_fed.py`` fetched the fifteen decision markets. This fetches every other
Polymarket contract of the universe (``universe/contracts.jsonl``) the same way - footer first,
then only the row groups that can hold the wanted markets - and writes one small Parquet file per
hour in the same shape, into a folder of its own.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/polymarket_extra.py /Volumes/T7/data/seeker_eval \
        --have /Volumes/T7/data/pmxt_fed_0514_0522/polymarket_fed --out polymarket_l2

The archive is CC BY 4.0, credit "pmxt"; the files are read from its mirrors. Fetching is
resumable: hours already written are skipped.
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "collectors" / "pmxt"))  # -I keeps the script's folder off the path

from pmxt_fed import SOURCES, collect, fetch_hour, hours_between, output_name  # noqa: E402


def markets_on_disk(folder: Path) -> set[str]:
    found: set[str] = set()
    for path in sorted(glob.glob(str(folder / "polymarket_fed_*.parquet")))[:6]:  # every file of that pull holds the same markets
        for value in pc.unique(pq.read_table(path, columns=["market"])["market"]).to_pylist():
            found.add((value.decode() if isinstance(value, bytes) else str(value)).lower())
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path, help="the seeker_eval folder")
    parser.add_argument("--have", type=Path, help="folder of an earlier pull; its markets are left out")
    parser.add_argument("--out", default="polymarket_l2")
    parser.add_argument("--start", default="2026-05-14T14")
    parser.add_argument("--end", default="2026-05-23T01", help="rows are filed by storing time, so read two hours past the span")
    parser.add_argument("--mirror", default="hf,pendulum")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    have = markets_on_disk(args.have) if args.have else set()
    contracts = [json.loads(line) for line in open(args.root / "universe" / "contracts.jsonl", encoding="utf-8")]
    wanted = sorted({row["id"].lower() for row in contracts if row["venue"] == "POLYMARKET"} - have)
    out = args.root / args.out
    out.mkdir(parents=True, exist_ok=True)
    (out / "markets.json").write_text(json.dumps(wanted, indent=1) + "\n")
    mirrors = [name.strip() for name in args.mirror.split(",") if name.strip()]
    todo = [hour for hour in hours_between(args.start, args.end) if not (out / output_name("polymarket", hour)).exists()]
    print(f"{len(wanted)} markets ({len(have)} already on disk left out), {len(todo)} hours to fetch into {out} with {args.workers} workers, mirrors {mirrors}", flush=True)
    if not todo:
        return 0
    keys = {"keys": [market.encode() for market in wanted]}
    with ProcessPoolExecutor(args.workers) as pool:
        futures = {}
        for hour in todo:
            urls = [SOURCES["polymarket"][name].format(hour=hour, year=hour[:4], month=hour[5:7], day=hour[8:10]) for name in mirrors]
            futures[pool.submit(fetch_hour, "polymarket", hour, urls, keys, str(out))] = hour
        failed = collect(futures, out, "polymarket")
    print(f"finished, {failed} hours failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
