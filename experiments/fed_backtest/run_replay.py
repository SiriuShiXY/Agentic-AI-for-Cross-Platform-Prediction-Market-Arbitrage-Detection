"""B4/B5: run experiments/fed_replay/replay.py on the books rebuilt by build_books.py.

Nothing of the replay is re-implemented: hedges_from_pairs, executable_quote, naive_quote, fee_functions,
run, merge, summarize, write_csv, cases, spans_from_times, alive_events, union, overlap, read_prices_csv
and update_stats come from the repository's replay.py (unchanged). This file only feeds it events.

Liveness: a venue counts as recorded between stream messages of any of its markets (Kalshi deltas and
snapshots, Polymarket price_change rows) that are at most --max-gap-ms apart, on the chosen clock.
The work is split by pair across processes (each hedge sees every event of its legs); `--check-shards`
compares the split run with a single process on a window.

Usage:
  run_replay.py --books out_b/books --pairs out_b/pairs.json --match yes --fees FEES --out DIR
                [--clock venue|recv] [--max-gap-ms 60000] [--procs 8] [--prices CSV --price-label L]
                [--start-ms A --end-ms B]
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import argparse, heapq, json, os, sys, pickle, time
from collections import Counter, defaultdict
from decimal import Decimal
from functools import reduce
from multiprocessing import Pool
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq

REPO = REPO_ROOT
sys.path.insert(0, str(REPO / "experiments" / "fed_replay"))
import replay  # noqa: E402  (the team's replay, unchanged)
D = Decimal


def book_rows(path, key, col, start, end):
    pf = pq.ParquetFile(path)
    for b in pf.iter_batches(batch_size=50_000, columns=[col, "asks"]):
        ts = b.column(0).to_pylist(); asks = b.column(1).to_pylist()
        for t, a in zip(ts, asks):
            if start is not None and t < start:
                continue
            if end is not None and t > end:
                return
            yield (t, replay.ROW, key, a)


def first_row_before(path, col, start):
    """The last book before `start` (so that a window starts with every book known)."""
    if start is None:
        return None
    t = pq.read_table(path, columns=[col, "asks"])
    ts = t.column(0).to_numpy()
    i = np.searchsorted(ts, start, side="left") - 1
    return (int(start), t.column(1)[int(i)].as_py()) if i >= 0 else None


def intervals_for(books, clock, max_gap, start, end):
    out = {}
    for v in ("KALSHI", "POLYMARKET"):
        times = np.load(f"{books}/live_{v}_{clock}.npy")
        if start is not None: times = times[times >= start]
        if end is not None: times = times[times <= end]
        out[v] = replay.spans_from_times(times.tolist(), max_gap)
    return out


def load(a):
    pairs = json.load(open(a.pairs)); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
    keep = set(a.match.split(","))
    pairs = [p for p in pairs if p["rules_match"] in keep]
    if a.only:
        pairs = [p for p in pairs if p["pair_id"] in set(a.only.split(","))]
    fees = json.load(open(a.fees))
    idx = json.load(open(f"{a.books}/books_index.json"))["index"]
    return pairs, fees, idx


def shard_job(args):
    a, pair_ids, shard_no = args
    pairs, fees, idx = load(a)
    pairs = [p for p in pairs if p["pair_id"] in pair_ids]
    hedges = replay.hedges_from_pairs(pairs)
    keys = sorted({k for h in hedges for k in h.legs})
    col = "ts_v" if a.clock == "venue" else "ts_r"
    intervals = intervals_for(a.books, a.clock, a.max_gap_ms, a.start_ms, a.end_ms)
    streams = []
    for k in keys:
        path = idx["|".join(k)]
        pre = first_row_before(path, col, a.start_ms)
        it = book_rows(path, k, col, a.start_ms, a.end_ms)
        if pre:
            it = heapq.merge([(pre[0], replay.ROW, k, pre[1])], it, key=lambda e: e[0])
        streams.append(it)
    books = heapq.merge(*streams, key=lambda e: e[0])
    events = heapq.merge(books, sorted(replay.alive_events(intervals), key=lambda e: e[0]), key=lambda e: e[0])
    quote = replay.executable_quote(replay.fee_functions(fees, hedges), min_profit=D(a.min_profit))
    t0 = time.time()
    eps = replay.run(events, hedges, quote, gated=intervals)
    res = {"episodes": eps, "unreadable": quote.unreadable, "seconds": time.time() - t0}
    if a.prices:
        price_rows = replay.read_prices_csv(a.prices, set(keys))
        if a.start_ms is not None: price_rows = [r for r in price_rows if r[0] >= a.start_ms]
        if a.end_ms is not None: price_rows = [r for r in price_rows if r[0] <= a.end_ms]
        ev = heapq.merge(price_rows, sorted(replay.alive_events(intervals), key=lambda e: e[0]), key=lambda e: e[0])
        res["naive"] = replay.run(ev, hedges, replay.naive_quote(replay.fee_functions(fees, hedges, rounded=False), min_profit=D(a.min_profit)), gated=intervals)
        res["price_rows"] = len(price_rows)
    return res


def plan_shards(a, n):
    pairs, fees, idx = load(a)
    # weight = number of rows of the books a pair reads
    size = {}
    w = []
    for p in pairs:
        hs = replay.hedges_from_pairs([p]); ks = {k for h in hs for k in h.legs}
        tot = 0
        for k in ks:
            f = idx["|".join(k)]
            if f not in size: size[f] = pq.ParquetFile(f).metadata.num_rows
            tot += size[f]
        w.append((tot * len(hs), p["pair_id"]))
    w.sort(reverse=True)
    bins = [[0, []] for _ in range(n)]
    for wt, pid in w:
        b = min(bins, key=lambda x: x[0]); b[0] += wt; b[1].append(pid)
    return [set(b[1]) for b in bins if b[1]]


def combine(a, results, intervals):
    pairs, fees, idx = load(a)
    hedges = replay.hedges_from_pairs(pairs)
    keys = {k for h in hedges for k in h.legs}
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    episodes = replay.merge([e for r in results for e in r["episodes"]], a.merge_ms)
    replay.write_csv(out / "episodes_executable.csv", episodes)
    (out / "cases.json").write_text(json.dumps(replay.cases(episodes, top=a.top, min_ms=a.min_ms), indent=1), encoding="utf-8")
    col = "ts_v" if a.clock == "venue" else "ts_r"
    change_gaps = defaultdict(Counter)
    for v in ("KALSHI", "POLYMARKET"):
        ts = np.unique(np.concatenate([pq.read_table(idx["|".join(k)], columns=[col]).column(0).to_numpy() for k in keys if k[0] == v] or [np.array([], np.int64)]))
        if a.start_ms is not None: ts = ts[ts >= a.start_ms]
        if a.end_ms is not None: ts = ts[ts <= a.end_ms]
        change_gaps[v].update(Counter(np.diff(ts).tolist()))
    ex = replay.summarize(episodes, min_ms=a.min_ms)
    ex["n_at_least_5s"] = replay.summarize(episodes, min_ms=5000)["n"]
    ex["n_at_least_15s"] = replay.summarize(episodes, min_ms=15000)["n"]
    summary = {
        "what": "arbitrage episodes at executable asks, net of fees",
        "settings": {"merge_ms": a.merge_ms, "min_ms": a.min_ms, "max_gap_ms": a.max_gap_ms, "min_profit": a.min_profit,
                     "clock": a.clock, "rules_match": a.match, "window_ms": [a.start_ms, a.end_ms], "fees": fees,
                     "books": "code/build_books.py from /Volumes/T7/data/Fed (pmxt archive)", "processes": len(results)},
        "pairs": len(pairs), "hedges": len(hedges),
        "markets_in_pairs": {v: len({m for vv, m, _ in keys if vv == v}) for v in sorted({k[0] for k in keys})},
        "sources": [{"liveness": "stream messages of any market of the venue (Kalshi deltas and snapshots, Polymarket price_change), split where more than max_gap_ms apart"}],
        "recorded_utc": {v: [[replay._iso(s), replay._iso(e)] for s, e in replay.union(sp)] for v, sp in intervals.items()},
        "hours_recorded": {**{v: round(sum(e - s for s, e in replay.union(sp)) / 3.6e6, 3) for v, sp in intervals.items()},
                           "all venues at once": round(sum(e - s for s, e in reduce(replay.overlap, intervals.values())) / 3.6e6, 3)},
        "window_utc": [replay._iso(max(min(s for s, _ in sp) for sp in intervals.values())),
                       replay._iso(min(max(e for _, e in sp) for sp in intervals.values()))],
        "median_ms_between_watched_book_changes": {v: replay._median_of_counts(c) for v, c in change_gaps.items()},
        "unreadable_books": sum(r["unreadable"] for r in results),
        "replay_seconds_per_process": [round(r["seconds"], 1) for r in results],
        "executable": ex,
    }
    if a.prices:
        naive = replay.merge([e for r in results for e in r["naive"]], a.merge_ms)
        replay.write_csv(out / "episodes_naive.csv", naive)
        nv = replay.summarize(naive, min_ms=a.min_ms)
        nv["n_at_least_5s"] = replay.summarize(naive, min_ms=5000)["n"]; nv["n_at_least_15s"] = replay.summarize(naive, min_ms=15000)["n"]
        summary["naive"] = {"prices": a.price_label, "rows": max(r.get("price_rows", 0) for r in results), **nv}
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    print(f"{ex['n']} episodes >= {a.min_ms/1000:g}s ({ex['n_all']} all; >=5s {ex['n_at_least_5s']}, >=15s {ex['n_at_least_15s']}) -> {out}", flush=True)
    return episodes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--books", required=True); ap.add_argument("--pairs", required=True); ap.add_argument("--fees", required=True)
    ap.add_argument("--out", required=True); ap.add_argument("--match", default="yes"); ap.add_argument("--only")
    ap.add_argument("--clock", default="venue", choices=["venue", "recv"]); ap.add_argument("--max-gap-ms", type=int, default=60000)
    ap.add_argument("--merge-ms", type=int, default=1000); ap.add_argument("--min-ms", type=int, default=1000)
    ap.add_argument("--min-profit", default="0"); ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--procs", type=int, default=8); ap.add_argument("--prices"); ap.add_argument("--price-label", default="last trade")
    ap.add_argument("--start-ms", type=int); ap.add_argument("--end-ms", type=int)
    ap.add_argument("--check-shards", action="store_true", help="also run one process and compare episode lists")
    a = ap.parse_args()
    intervals = intervals_for(a.books, a.clock, a.max_gap_ms, a.start_ms, a.end_ms)
    shards = plan_shards(a, a.procs)
    with Pool(len(shards)) as pool:
        results = pool.map(shard_job, [(a, s, i) for i, s in enumerate(shards)])
    eps = combine(a, results, intervals)
    if a.check_shards:
        pairs, _, _ = load(a)
        single = shard_job((a, {p["pair_id"] for p in pairs}, 0))
        one = replay.merge(single["episodes"], a.merge_ms)
        sig = lambda es: sorted((e.hedge.pair_id, e.hedge.name, e.start_ms, e.end_ms, e.end_reason, str(e.best["net_profit"])) for e in es)
        same = sig(one) == sig(eps)
        print(f"check: single process {len(one)} episodes, split run {len(eps)}; identical = {same}", flush=True)
        Path(a.out, "shard_check.json").write_text(json.dumps({"single": len(one), "split": len(eps), "identical": same}))


if __name__ == "__main__":
    main()
