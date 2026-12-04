#!/usr/bin/env python3
"""Fetch the Fed-decision order-book events from pmxt's hourly archives.

pmxt (https://archive.pmxt.dev, CC BY 4.0, credit "pmxt") publishes one Parquet file per venue per
UTC hour holding every order-book event of every market. This tool keeps only the Fed-decision
markets and writes them, unchanged, as one small Parquet file per venue per hour:

  polymarket      range-read the hourly files over HTTP (a mirror, or pmxt itself)
  kalshi          the same for Kalshi, where r2kalshi.pmxt.dev is reachable from the terminal
  kalshi-bundles  unpack slices saved from a browser with kalshi_bundle.js, where it is not
  status          what has been fetched so far
  segment         copy one stretch of the fetched data into a folder of its own

Only the footer and the row groups that can hold the wanted markets are downloaded. The source
files are sorted by market, so those are a few row groups out of dozens.

Run it with the backend's interpreter (it needs pyarrow):

  demo/backend/.venv/bin/python -I collectors/pmxt/pmxt_fed.py polymarket --out /path/to/pmxt/polymarket_fed
"""

from __future__ import annotations

import argparse
import collections
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

# First and last hourly file of pmxt's Kalshi archive; its Polymarket archive covers both.
WINDOW_START, WINDOW_END = "2026-05-14T14", "2026-06-11T03"

SOURCES = {
    "polymarket": {
        "hf": "https://huggingface.co/datasets/phobia76/pmxt-l2-dump/resolve/main/hours/{year}/{month}/{day}/polymarket_orderbook_{hour}.parquet",
        "pendulum": "https://dl.pendulumflow.com/pmxt/v2/polymarket_orderbook_{hour}.parquet",
        "pmxt": "https://r2v2.pmxt.dev/polymarket_orderbook_{hour}.parquet",
    },
    "kalshi": {"pmxt": "https://r2kalshi.pmxt.dev/kalshi_orderbook_{hour}.parquet"},
}
MARKET_COLUMN = {"polymarket": "market", "kalshi": "market_ticker"}
AGENT = {"User-Agent": "curl/8"}
FOOTER_READ = 64 * 1024  # what the Parquet reader asks for first, from the end of the file
READ_AHEAD = 256 * 1024
SLICE_MAGIC = b"PQSLICE1"
PAIRS_FILE = Path(__file__).with_name("fed_pairs.json")


# ---------- files made of byte ranges ----------


class RangeFile:
    """A read-only, seekable file of which only some byte ranges are held in memory."""

    closed = False

    def __init__(self, size: int) -> None:
        self.size, self.pos = size, 0
        self.chunks: list[tuple[int, bytes]] = []

    def held(self, start: int, end: int) -> bytes | None:
        """Bytes ``[start, end)`` stitched from the ranges held, or None if any of them is missing."""
        out, cursor = bytearray(), start
        while cursor < end:
            for at, data in self.chunks:
                if at <= cursor < at + len(data):
                    piece = data[cursor - at : end - at]
                    out += piece
                    cursor += len(piece)
                    break
            else:
                return None
        return bytes(out)

    def load(self, start: int, end: int) -> bytes:
        raise OSError(f"bytes {start}..{end} are not part of this slice")

    def need(self, start: int, end: int) -> None:
        if self.held(start, end) is None:
            self.load(start, end)

    def release(self, start: int, end: int) -> None:
        self.chunks = [(at, data) for at, data in self.chunks if not (start <= at and at + len(data) <= end)]

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self.pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.size + offset
        return self.pos

    def read(self, count: int = -1) -> bytes:
        end = self.size if count is None or count < 0 else min(self.size, self.pos + count)
        if end <= self.pos:
            return b""
        data = self.held(self.pos, end)
        if data is None:
            data = self.load(self.pos, end)
        self.pos = end
        return data

    def close(self) -> None:
        self.closed = True


class HttpFile(RangeFile):
    """A remote file read with range requests. Opening it fetches the Parquet footer."""

    def __init__(self, url: str) -> None:
        self.url, self.requests, self.fetched = url, 0, 0
        self.direct: str | None = None  # where the first request was redirected to; reused to skip the redirect
        tail, size = self._tail(FOOTER_READ)
        super().__init__(size)
        self.chunks.append((size - len(tail), tail))
        (footer,) = struct.unpack("<I", tail[-8:-4])
        if footer + 8 > len(tail):
            self.load(size - 8 - footer, size - len(tail))

    def _open(self, headers: dict[str, str]):
        delay = 2.0
        for attempt in range(7):
            try:
                response = urllib.request.urlopen(urllib.request.Request(self.direct or self.url, headers={**AGENT, **headers}), timeout=180)
                if response.geturl() != self.url:
                    self.direct = response.geturl()
                return response
            except urllib.error.HTTPError as error:
                if self.direct and error.code in (400, 401, 403):  # the redirect target has expired: ask again
                    self.direct = None
                    continue
                if error.code == 404:
                    raise FileNotFoundError(self.url) from None
                if error.code not in (408, 425, 429, 500, 502, 503, 504) or attempt == 6:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 6:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 60.0)
        raise OSError("unreachable")

    def _get(self, headers: dict[str, str]) -> tuple[bytes, str]:
        for attempt in range(4):  # a connection dropped mid-body is retried from the start
            try:
                with self._open(headers) as response:
                    if response.status != 206:
                        raise OSError(f"{self.url}: expected a partial response, got {response.status}")
                    data = response.read()
                    self.requests += 1
                    self.fetched += len(data)
                    return data, response.headers.get("Content-Range", "")
            except (ConnectionError, TimeoutError, urllib.error.URLError, OSError) as error:
                if isinstance(error, FileNotFoundError) or attempt == 3:
                    raise
                time.sleep(3.0 * (attempt + 1))
        raise OSError("unreachable")

    def _tail(self, count: int) -> tuple[bytes, int]:
        data, content_range = self._get({"Range": f"bytes=-{count}"})
        return data, int(content_range.rsplit("/", 1)[1])

    def load(self, start: int, end: int) -> bytes:
        data, _ = self._get({"Range": f"bytes={start}-{end - 1}"})
        if len(data) != end - start:
            raise OSError(f"{self.url}: asked for {end - start} bytes, got {len(data)}")
        self.chunks.append((start, data))
        return data

    def read(self, count: int = -1) -> bytes:
        end = self.size if count is None or count < 0 else min(self.size, self.pos + count)
        if end > self.pos and self.held(self.pos, end) is None:  # a stray small read: fetch a little more than asked
            self.load(self.pos, min(self.size, max(end, self.pos + READ_AHEAD)))
        return super().read(count)


# ---------- extraction ----------


def wanted_markets(venue: str) -> dict:
    pairs = json.loads(PAIRS_FILE.read_text())
    if venue == "polymarket":
        return {"keys": sorted(pair["polymarket_condition_id"].lower().encode() for pair in pairs["pairs"])}
    return {"prefix": pairs["kalshi_ticker_prefix"]}


def extract(source: RangeFile, venue: str, wanted: dict) -> tuple[pa.Table, dict]:
    """The wanted markets' rows of one hourly file, in file order, and what had to be read."""
    parquet = pq.ParquetFile(source)
    meta = parquet.metadata
    name = MARKET_COLUMN[venue]
    leaf = [meta.schema.column(index).path for index in range(meta.num_columns)].index(name)
    parts, groups_read = [], []
    for index in range(meta.num_row_groups):
        group = meta.row_group(index)
        stats = group.column(leaf).statistics
        if stats is not None and stats.has_min_max:
            if venue == "polymarket":
                hit = any(stats.min <= key <= stats.max for key in wanted["keys"])
            else:
                hit = stats.min <= wanted["prefix"] + "\x7f" and stats.max >= wanted["prefix"]
            if not hit:
                continue
        starts, ends = [], []
        for column in range(group.num_columns):
            chunk = group.column(column)
            start = chunk.data_page_offset
            if chunk.has_dictionary_page and chunk.dictionary_page_offset:
                start = min(start, chunk.dictionary_page_offset)
            starts.append(start)
            ends.append(start + chunk.total_compressed_size)
        source.need(min(starts), max(ends))
        table = parquet.read_row_group(index)
        if venue == "polymarket":
            mask = pc.is_in(table[name], value_set=pa.array(wanted["keys"], type=table.schema.field(name).type))
        else:
            mask = pc.starts_with(table[name], wanted["prefix"])
        parts.append(table.filter(mask))
        groups_read.append(index)
        source.release(min(starts), max(ends))
    table = pa.concat_tables(parts) if parts else parquet.schema_arrow.empty_table()
    return table, {"source_rows": meta.num_rows, "source_row_groups": meta.num_row_groups, "row_groups_read": groups_read}


def output_name(venue: str, hour: str) -> str:
    return f"{venue}_fed_{hour}.parquet"


def save(venue: str, hour: str, table: pa.Table, info: dict, out: Path, began: float) -> dict:
    target = out / output_name(venue, hour)
    partial = target.with_suffix(".parquet.part")
    pq.write_table(table, partial, compression="zstd", compression_level=9)
    partial.replace(target)
    received = table["timestamp_received"]
    record = {
        "venue": venue,
        "hour": hour,
        "rows": table.num_rows,
        "markets": len(pc.unique(table[MARKET_COLUMN[venue]])),
        "event_types": {item["values"]: item["counts"] for item in pc.value_counts(table["event_type"]).to_pylist()},
        "first_received": pc.min(received).as_py().isoformat() if table.num_rows else None,
        "last_received": pc.max(received).as_py().isoformat() if table.num_rows else None,
        "file_bytes": target.stat().st_size,
        "seconds": round(time.time() - began, 1),
        **info,
    }
    return record


def fetch_hour(venue: str, hour: str, urls: list[str], wanted: dict, out: str) -> dict:
    began, problems = time.time(), []
    for url in urls:
        try:
            source = HttpFile(url)
            table, info = extract(source, venue, wanted)
        except FileNotFoundError:
            problems.append(f"{url}: not found")
            continue
        except Exception as error:  # try the next mirror, report if none works
            problems.append(f"{url}: {error!r}")
            continue
        info.update(source=url, source_bytes=source.size, bytes_fetched=source.fetched, requests=source.requests)
        return save(venue, hour, table, info, Path(out), began)
    return {"venue": venue, "hour": hour, "error": "; ".join(problems)}


# ---------- slices saved from a browser ----------


def slices(bundle: Path):
    """Yield (header, offset of its first piece) for every slice in a bundle file."""
    with open(bundle, "rb") as handle:
        while True:
            magic = handle.read(8)
            if not magic:
                return
            if magic != SLICE_MAGIC:
                raise SystemExit(f"{bundle}: not a slice bundle at byte {handle.tell() - 8}")
            (length,) = struct.unpack("<I", handle.read(4))
            header = json.loads(handle.read(length))
            yield header, handle.tell()
            handle.seek(sum(int(piece["length"]) for piece in header["pieces"]), 1)


def unpack_slice(bundle: str, header: dict, offset: int, wanted: dict, out: str) -> dict:
    began = time.time()
    hour = header["name"].rsplit("_", 1)[1].removesuffix(".parquet")
    source = RangeFile(int(header["size"]))
    with open(bundle, "rb") as handle:
        handle.seek(offset)
        for piece in header["pieces"]:
            source.chunks.append((int(piece["offset"]), handle.read(int(piece["length"]))))
    try:
        table, info = extract(source, "kalshi", wanted)
    except Exception as error:
        return {"venue": "kalshi", "hour": hour, "error": repr(error)}
    info.update(source=SOURCES["kalshi"]["pmxt"].format(hour=hour), source_bytes=int(header["size"]), bytes_fetched=sum(int(piece["length"]) for piece in header["pieces"]), via="browser slice")
    return save("kalshi", hour, table, info, Path(out), began)


# ---------- command line ----------


def hours_between(start: str, end: str) -> list[str]:
    first = datetime.strptime(start, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    last = datetime.strptime(end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    return [(first + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(int((last - first).total_seconds() // 3600) + 1)]


def collect(futures: dict, out: Path, label: str) -> int:
    """Log each finished hour, append it to the manifest, and return how many failed."""
    began, done, failed, fetched = time.time(), 0, 0, 0
    with open(out / "manifest.jsonl", "a") as manifest:
        for future in as_completed(futures):
            record = future.result()
            done += 1
            if "error" in record:
                failed += 1
                print(f"[{done}/{len(futures)}] {record['hour']} FAILED {record['error']}", flush=True)
                continue
            manifest.write(json.dumps(record) + "\n")
            manifest.flush()
            fetched += record.get("bytes_fetched", 0)
            elapsed = time.time() - began
            remaining = elapsed / done * (len(futures) - done)
            print(
                f"[{done}/{len(futures)}] {label} {record['hour']} rows {record['rows']:,} in {record['markets']} markets, "
                f"read {record.get('bytes_fetched', 0) / 1e6:.1f} MB in {record['seconds']}s | total {fetched / 1e9:.2f} GB, "
                f"{fetched / 1e6 / max(elapsed, 1):.1f} MB/s, elapsed {elapsed / 60:.1f} min, about {remaining / 60:.0f} min left",
                flush=True,
            )
    return failed


def run_http(venue: str, args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    wanted = wanted_markets(venue)
    mirrors = [name.strip() for name in args.mirror.split(",") if name.strip()]
    todo = [hour for hour in hours_between(args.start, args.end) if not (out / output_name(venue, hour)).exists()]
    print(f"{venue}: {len(todo)} hours to fetch into {out} with {args.workers} workers, mirrors {mirrors}", flush=True)
    if not todo:
        return 0
    with ProcessPoolExecutor(args.workers) as pool:
        futures = {}
        for hour in todo:
            urls = [SOURCES[venue][name].format(hour=hour, year=hour[:4], month=hour[5:7], day=hour[8:10]) for name in mirrors]
            futures[pool.submit(fetch_hour, venue, hour, urls, wanted, str(out))] = hour
        failed = collect(futures, out, venue)
    print(f"{venue}: finished, {failed} hours failed", flush=True)
    return 1 if failed else 0


def run_bundles(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    wanted = wanted_markets("kalshi")
    status = 0
    for name in args.bundles:
        bundle = Path(name).expanduser()
        deadline = time.time() + args.wait
        while True:  # a browser download is complete once the file has its final size
            size = bundle.stat().st_size if bundle.exists() else -1
            if size >= 0 and (args.expect_bytes is None or size == args.expect_bytes):
                break
            if time.time() > deadline:
                raise SystemExit(f"{bundle}: not there, or not {args.expect_bytes} bytes, after {args.wait}s (now {size})")
            time.sleep(1.0)
        with ProcessPoolExecutor(args.workers) as pool:
            futures = {pool.submit(unpack_slice, str(bundle), header, offset, wanted, str(out)): header["name"] for header, offset in slices(bundle)}
            failed = collect(futures, out, "kalshi")
        if failed:
            status = 1
            print(f"{bundle}: {failed} slices failed, bundle left in place", flush=True)
        elif args.move_to:
            Path(args.move_to).mkdir(parents=True, exist_ok=True)
            shutil.move(str(bundle), str(Path(args.move_to) / bundle.name))
            print(f"{bundle.name}: unpacked, moved to {args.move_to}", flush=True)
    return status


def run_status(args: argparse.Namespace) -> int:
    out = Path(args.out)
    for venue in ("polymarket", "kalshi"):
        folder = out / f"{venue}_fed"
        hours = hours_between(args.start, args.end)
        have = [hour for hour in hours if (folder / output_name(venue, hour)).exists()]
        records = {}
        if (folder / "manifest.jsonl").exists():
            for line in (folder / "manifest.jsonl").read_text().splitlines():
                record = json.loads(line)
                records[record["hour"]] = record
        rows = sum(records[hour]["rows"] for hour in have if hour in records)
        size = sum((folder / output_name(venue, hour)).stat().st_size for hour in have)
        kinds: collections.Counter = collections.Counter()
        for hour in have:
            kinds.update(records.get(hour, {}).get("event_types", {}))
        missing = [hour for hour in hours if hour not in set(have)]
        print(f"{venue}: {len(have)} of {len(hours)} hours, {rows:,} rows, {size / 1e6:.1f} MB on disk, events {dict(kinds)}")
        if have:
            print(f"    first {have[0]}, last {have[-1]}; missing {len(missing)}" + (f" (first few: {', '.join(missing[:6])})" if missing else ""))
    return 0


def run_segment(args: argparse.Namespace) -> int:
    """Copy the hours of one stretch, with what belongs to it, into a self-contained folder.

    Hourly files hold what pmxt stored in that hour, so rows that happened just before the stretch
    ended can sit in the following files; those rows, and only those, are taken from them.
    """
    source, target = Path(args.source), Path(args.to)
    hours = hours_between(args.start, args.end)
    begin = datetime.strptime(args.start, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    end = datetime.strptime(args.end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc) + timedelta(hours=1)
    late_hours = [(end + timedelta(hours=step)).strftime("%Y-%m-%dT%H") for step in range(args.late_hours)]
    for venue in ("kalshi", "polymarket"):
        origin, folder = source / f"{venue}_fed", target / f"{venue}_fed"
        folder.mkdir(parents=True, exist_ok=True)
        records = {}
        for line in (origin / "manifest.jsonl").read_text().splitlines():
            record = json.loads(line)
            records[record["hour"]] = record
        lines, copied, rows, missing = [], 0, 0, []
        for hour in hours:
            name = output_name(venue, hour)
            if not (origin / name).exists():
                missing.append(hour)
                continue
            shutil.copy2(origin / name, folder / name)
            copied += 1
            rows += records.get(hour, {}).get("rows", 0)
            if hour in records:
                lines.append(records[hour])
        late_rows = 0
        for hour in late_hours:
            name = output_name(venue, hour)
            if not (origin / name).exists():
                continue
            table = pq.read_table(origin / name)
            kept = table.filter(pc.less(table["timestamp"], pa.scalar(end, table["timestamp"].type)))  # rows without a venue time drop out
            if kept.num_rows:
                pq.write_table(kept, folder / name, compression="zstd", compression_level=9)
                late_rows += kept.num_rows
                lines.append({"venue": venue, "hour": hour, "rows": kept.num_rows, "note": f"only the rows that happened before {end:%Y-%m-%dT%H:%M}Z and were stored late", "source_rows": table.num_rows})
        (folder / "manifest.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        print(f"{venue}: {copied} hourly files copied ({rows:,} rows), {late_rows} rows stored late added" + (f", {len(missing)} hours missing: {missing[:5]}" if missing else ""))
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    first, last = int((begin - epoch).total_seconds()), int((end - epoch).total_seconds())
    for kind in ("candles", "trades"):  # the venue's own figures that the checks compare against, cut to the same stretch
        if not (source / "kalshi_official" / kind).is_dir():
            continue
        folder = target / "kalshi_official" / kind
        folder.mkdir(parents=True, exist_ok=True)
        kept_total = 0
        for item in sorted((source / "kalshi_official" / kind).glob("*.json")):
            ticker = item.name.rsplit("_", 2)[0]
            entries = json.loads(item.read_text())
            if kind == "candles":
                kept = [entry for entry in entries if first < int(entry["end_period_ts"]) <= last]
            else:
                kept = [entry for entry in entries if begin <= datetime.fromisoformat(entry["created_time"].replace("Z", "+00:00")) < end]
            (folder / f"{ticker}_{first}_{last}.json").write_text(json.dumps(kept))
            kept_total += len(kept)
        print(f"kalshi official {kind}: {kept_total:,} kept")
    shutil.copy2(PAIRS_FILE, target / PAIRS_FILE.name)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for venue in ("polymarket", "kalshi"):
        sub = commands.add_parser(venue, help=f"fetch {venue} hours over HTTP")
        sub.add_argument("--out", required=True, help="folder for the hourly files")
        sub.add_argument("--start", default=WINDOW_START)
        sub.add_argument("--end", default=WINDOW_END)
        sub.add_argument("--workers", type=int, default=4)
        sub.add_argument("--mirror", default="hf,pendulum" if venue == "polymarket" else "pmxt", help="comma-separated, tried in order: " + ", ".join(SOURCES[venue]))
    sub = commands.add_parser("kalshi-bundles", help="unpack slice bundles saved from a browser")
    sub.add_argument("bundles", nargs="+")
    sub.add_argument("--out", required=True)
    sub.add_argument("--workers", type=int, default=6)
    sub.add_argument("--wait", type=float, default=0, help="seconds to wait for a bundle that is still downloading")
    sub.add_argument("--expect-bytes", type=int, default=None, help="final size of the bundle, to tell a finished download from a partial one")
    sub.add_argument("--move-to", default=None, help="folder to move each bundle to once it is unpacked")
    sub = commands.add_parser("segment", help="copy one stretch into a folder of its own")
    sub.add_argument("--from", dest="source", required=True, help="folder holding polymarket_fed/, kalshi_fed/ and kalshi_official/")
    sub.add_argument("--to", required=True, help="folder to create")
    sub.add_argument("--start", required=True, help="first hour, YYYY-MM-DDTHH")
    sub.add_argument("--end", required=True, help="last hour, YYYY-MM-DDTHH")
    sub.add_argument("--late-hours", type=int, default=2, help="how many following hourly files to search for rows stored late")
    sub = commands.add_parser("status", help="what has been fetched")
    sub.add_argument("--out", required=True, help="folder holding polymarket_fed/ and kalshi_fed/")
    sub.add_argument("--start", default=WINDOW_START)
    sub.add_argument("--end", default=WINDOW_END)
    args = parser.parse_args()
    if args.command in ("polymarket", "kalshi"):
        return run_http(args.command, args)
    if args.command == "kalshi-bundles":
        return run_bundles(args)
    if args.command == "segment":
        return run_segment(args)
    return run_status(args)


if __name__ == "__main__":
    sys.exit(main())
