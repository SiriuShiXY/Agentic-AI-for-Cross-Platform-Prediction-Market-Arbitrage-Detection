"""B4 stage 1: rebuild ask ladders of every book used in out_b/pairs.json from the Fed archive (read-only).

For every (venue, market_id, outcome) leg it writes out_b/books/<venue>/<n>.parquet with one row each
time the ask side of that book changed:
    ts_v   time on the venue clock (ms): Kalshi delta = venue `timestamp`; Kalshi snapshot = its receive
           time (snapshots carry no venue time); Polymarket = venue `timestamp`. Made non-decreasing per book.
    ts_r   time on the archive's receive clock (ms), made non-decreasing per book.
    asks   JSON text [["price","size"], ...] ascending (dollars, contracts)
It also writes, per venue and clock, the times of every stream message of every market of that venue
(Kalshi deltas and snapshots, Polymarket price_change rows), used for recorder liveness, and the checks.

Kalshi: books are bids only. YES asks = 1 - NO bids, NO asks = 1 - YES bids. A snapshot starts a book, and
restarts it when the market had no row for more than RESET_GAP_MS on the receive clock; otherwise it is
only compared with the book rebuilt from deltas (it never overwrites newer deltas).
Polymarket: each outcome token has its own book. Rows of a token are put in venue-time order (ties: archive
order). `book` replaces the book; `price_change` sets the size at one level; after each price_change,
levels better than the venue's own best_bid / best_ask (sent with the row) are removed, because fills
remove liquidity without a price_change of their own. A book is emitted at the last row of a message.

Usage: build_books.py DATA_DIR PAIRS_JSON OUT_DIR [--procs N]
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import sys, os, json, glob, argparse
from collections import defaultdict, Counter
from multiprocessing import Pool
import numpy as np
import pyarrow as pa, pyarrow.parquet as pq, pyarrow.compute as pc

RESET_GAP_MS = 60_000
QUIET_MS = 5_000      # a snapshot that disagrees at the best ask repairs the book only if no delta of that market came in the 5 s before it


def fmt(x, nd):
    s = f"{x:.{nd}f}".rstrip("0").rstrip(".")
    return s if s else "0"


def ladder_json(levels):  # levels: dict price->size (floats); ascending by price
    return json.dumps([[fmt(p, 4), fmt(s, 2)] for p, s in sorted(levels.items()) if s > 0], separators=(",", ":"))


def write_book(path, ts_v, ts_r, asks):
    pq.write_table(pa.table({"ts_v": pa.array(ts_v, pa.int64()), "ts_r": pa.array(ts_r, pa.int64()), "asks": pa.array(asks, pa.string())}),
                   path, compression="zstd")


# ------------------------------------------------------------------ Kalshi
def kalshi_folder(args):
    folder, wanted, out = args            # wanted: {ticker: {outcome: file}}
    files = sorted(glob.glob(f"{folder}/orderbook/*.parquet"))
    cols = ["timestamp_received", "timestamp", "market_ticker", "event_type", "yes_bids", "no_bids", "price", "delta", "side"]
    live_v, live_r = [], []
    stats = Counter(); snap_diff = Counter()
    per = defaultdict(list)                # ticker -> list of tables (archive order)
    for f in files:
        t = pq.read_table(f, columns=cols)
        r = t["timestamp_received"].cast(pa.int64()).to_numpy()
        v = t["timestamp"].cast(pa.int64()).to_numpy(zero_copy_only=False)
        snap = np.array(t["event_type"].to_pylist()) == "orderbook_snapshot"
        live_r.append(r)
        vv = np.where(snap, r, np.floor_divide(np.nan_to_num(v, nan=0).astype(np.int64), 1000))
        live_v.append(vv)
        tick = t["market_ticker"]
        for m in wanted:
            sub = t.filter(pc.equal(tick, m))
            if sub.num_rows: per[m].append(sub)
    checks = {}
    for m, outs in wanted.items():
        if m not in per:
            stats["missing_market"] += 1; continue
        t = pa.concat_tables(per[m])
        R = t["timestamp_received"].cast(pa.int64()).to_pylist()
        V = t["timestamp"].cast(pa.int64()).to_pylist()
        ET = t["event_type"].to_pylist(); P = t["price"].to_pylist(); DL = t["delta"].to_pylist(); SD = t["side"].to_pylist()
        YB = t["yes_bids"].to_pylist(); NB = t["no_bids"].to_pylist()
        yes, no = None, None
        last_r = None; last_delta_r = -10**15; tv = tr = -1
        em = {"YES": ([], [], []), "NO": ([], [], [])}
        last = {"YES": None, "NO": None}
        c = Counter(); diffs = []
        def emit(tsv, tsr):
            for o, bids in (("YES", no), ("NO", yes)):         # YES asks come from NO bids, and the reverse
                if o not in outs: continue
                a = ladder_json({round(1 - p, 4): s for p, s in bids.items()})
                if a != last[o]:
                    last[o] = a; em[o][0].append(tsv); em[o][1].append(tsr); em[o][2].append(a)
            # spot checks on the rebuilt book (best bid below best ask on YES: yes_bid + no_bid < 1)
            if yes and no:
                by, bn = max(yes), max(no)
                c["checked"] += 1
                if by + bn >= 1 - 1e-9: c["crossed_or_locked"] += 1
            for side in (yes, no):
                for p, s in side.items():
                    if not (0 < p < 1): c["price_out_of_range"] += 1
                    if s < 0: c["negative_size"] += 1
        for i in range(len(R)):
            r = R[i]
            if ET[i] == "orderbook_snapshot":
                sy = {float(x["1"]): float(x["2"]) for x in YB[i]}; sn = {float(x["1"]): float(x["2"]) for x in NB[i]}
                if yes is None or (last_r is not None and r - last_r > RESET_GAP_MS):
                    c["snapshot_start_or_restart"] += 1
                    yes, no = sy, sn
                    tv = max(tv, r); tr = max(tr, r); emit(tv, tr)
                else:
                    c["snapshot_compared"] += 1
                    eq_full = all(abs(a.get(p, 0) - b.get(p, 0)) < 1e-6 for a, b in ((sy, yes), (sn, no)) for p in set(a) | set(b))
                    rb_ya = 1 - max(no) if no else None; sn_ya = 1 - max(sn) if sn else None
                    rb_na = 1 - max(yes) if yes else None; sn_na = 1 - max(sy) if sy else None
                    if not eq_full: c["snapshot_differs_somewhere"] += 1
                    if rb_ya != sn_ya or rb_na != sn_na:
                        c["snapshot_differs_at_best_ask"] += 1
                        d = max(abs((rb_ya or 0) - (sn_ya or 0)), abs((rb_na or 0) - (sn_na or 0)))
                        diffs.append(round(d, 4))
                        if r - last_delta_r > QUIET_MS:
                            c["snapshot_repair_after_quiet"] += 1
                            yes, no = sy, sn
                            tv = max(tv, r); tr = max(tr, r); emit(tv, tr)
            else:
                if yes is None:
                    c["delta_before_first_snapshot"] += 1; last_r = r; continue
                p = float(P[i]); d = float(DL[i])
                book = yes if SD[i] == "yes" else no
                ns = book.get(p, 0.0) + d
                if ns <= 1e-9:
                    if ns < -1e-6: c["delta_below_zero"] += 1
                    book.pop(p, None)
                else:
                    book[p] = ns
                if d > 0:      # a new bid that crosses the other side would have traded: those opposite levels are stale
                    opp = no if book is yes else yes
                    stale = [q for q in opp if q + p >= 1 - 1e-9]
                    for q in stale: del opp[q]
                    c["pruned_crossing_levels"] += len(stale)
                last_delta_r = r
                vt = V[i] // 1000 if V[i] is not None else r
                tv = max(tv, vt); tr = max(tr, r); emit(tv, tr)
            last_r = r
        for o, fn in outs.items():
            write_book(fn, *em[o])
            c[f"events_{o}"] = len(em[o][0])
        dd = Counter(diffs)
        c_out = dict(c); c_out["best_ask_diff_cents_quantiles"] = (np.quantile(np.array(diffs) * 100, [.5, .9, .99, 1]).round(2).tolist() if diffs else None)
        checks[m] = c_out
    return {"venue": "KALSHI", "folder": folder, "live_v": np.unique(np.concatenate(live_v)), "live_r": np.unique(np.concatenate(live_r)), "checks": checks}


# ------------------------------------------------------------------ Polymarket
def poly_folder(args):
    folder, wanted, out = args            # wanted: {asset_id: file}
    files = sorted(glob.glob(f"{folder}/orderbook/*.parquet"))
    cols = ["timestamp_received", "timestamp", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"]
    live_v, live_r = [], []
    tables = []
    for f in files:
        t = pq.read_table(f, columns=cols)
        pcm = pc.equal(t["event_type"], "price_change")
        live_v.append(pc.filter(t["timestamp"], pcm).cast(pa.int64()).to_numpy())
        live_r.append(pc.filter(t["timestamp_received"], pcm).cast(pa.int64()).to_numpy())
        keep = pc.is_in(t["asset_id"], value_set=pa.array(list(wanted), pa.string()))
        tables.append(t.filter(keep))
    t = pa.concat_tables(tables)
    t = t.append_column("seq", pa.array(np.arange(t.num_rows), pa.int64()))
    checks = {}
    for aid, fn in wanted.items():
        s = t.filter(pc.equal(t["asset_id"], aid))
        if s.num_rows == 0:
            checks[aid] = {"missing": True}; write_book(fn, [], [], []); continue
        s = s.sort_by([("timestamp", "ascending"), ("seq", "ascending")])
        V = s["timestamp"].cast(pa.int64()).to_pylist(); R = s["timestamp_received"].cast(pa.int64()).to_pylist()
        ET = s["event_type"].to_pylist(); B = s["bids"].to_pylist(); A = s["asks"].to_pylist()
        P = s["price"].to_pylist(); S = s["size"].to_pylist(); SD = s["side"].to_pylist()
        BB = s["best_bid"].to_pylist(); BA = s["best_ask"].to_pylist()
        bids = asks = None
        tv = tr = -1; last = None
        ev = ([], [], []); c = Counter()
        n = len(V)
        for i in range(n):
            et = ET[i]
            tr = max(tr, R[i])
            if et == "book":
                bids = {float(p): float(z) for p, z in json.loads(B[i] or "[]")}
                asks = {float(p): float(z) for p, z in json.loads(A[i] or "[]")}
                c["book_rows"] += 1
            elif et == "price_change":
                if bids is None:
                    c["change_before_first_book"] += 1; continue
                p, z = float(P[i]), float(S[i])
                book = bids if SD[i] == "BUY" else asks
                if z <= 0: book.pop(p, None)
                else: book[p] = z
                if BB[i] is not None and BA[i] is not None:
                    vb, va = float(BB[i]), float(BA[i])
                    for q in [q for q in bids if q > vb + 1e-12]: del bids[q]; c["pruned_bid_levels"] += 1
                    for q in [q for q in asks if q < va - 1e-12]: del asks[q]; c["pruned_ask_levels"] += 1
            else:
                continue
            if i + 1 < n and V[i + 1] == V[i] and ET[i + 1] == et:
                continue                                   # emit at the last row of a message
            tv = max(tv, V[i])
            if et == "price_change" and BB[i] is not None and BA[i] is not None:
                c["checked_vs_venue_best"] += 1
                rb = max(bids) if bids else None; ra = min(asks) if asks else None
                if (rb is not None and abs(rb - float(BB[i])) > 1e-9) or (ra is not None and abs(ra - float(BA[i])) > 1e-9):
                    c["differs_from_venue_best"] += 1
            if bids and asks and max(bids) >= min(asks) - 1e-12: c["crossed_or_locked"] += 1
            for side in (bids, asks):
                for p, z in side.items():
                    if not (0 < p < 1): c["price_out_of_range"] += 1
                    if z < 0: c["negative_size"] += 1
            a = ladder_json(asks)
            if a != last:
                last = a; ev[0].append(tv); ev[1].append(tr); ev[2].append(a)
        write_book(fn, *ev)
        c["events"] = len(ev[0])
        checks[aid] = dict(c)
    return {"venue": "POLYMARKET", "folder": folder, "live_v": np.unique(np.concatenate(live_v)), "live_r": np.unique(np.concatenate(live_r)), "checks": checks}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data"); ap.add_argument("pairs"); ap.add_argument("out"); ap.add_argument("--procs", type=int, default=10)
    a = ap.parse_args()
    pairs = json.load(open(a.pairs)); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
    keys = set()
    for p in pairs:
        if p.get("hedges"):
            for h in p["hedges"]:
                for v, m, o in h["legs"]: keys.add((v, m, o))
        else:
            for x in ("a", "b"):
                for o in ("YES", "NO"): keys.add((p[x]["venue"], p[x]["market_id"], o))
    contracts = {json.loads(l)["id"]: json.loads(l) for l in open(f"{a.data}/contracts.jsonl")}
    os.makedirs(f"{a.out}/KALSHI", exist_ok=True); os.makedirs(f"{a.out}/POLYMARKET", exist_ok=True)
    index = {}
    kal, pol = defaultdict(dict), defaultdict(dict)
    for n, (v, m, o) in enumerate(sorted(keys)):
        fn = f"{a.out}/{v}/{n:04d}.parquet"; index[f"{v}|{m}|{o}"] = fn
        c = contracts[m]
        folder = f"{a.data}/{'kalshi' if v == 'KALSHI' else 'polymarket'}/{c['series_ref'] if v == 'KALSHI' else c['event_ref']}"
        if v == "KALSHI": kal[folder].setdefault(m, {})[o] = fn
        else: pol[folder][c["tokens"][o]] = fn
    jobs = [(kalshi_folder, (f, w, a.out)) for f, w in kal.items()] + [(poly_folder, (f, w, a.out)) for f, w in pol.items()]
    # liveness needs every folder of each venue, even those with no wanted market
    for f in glob.glob(f"{a.data}/kalshi/*"):
        if f not in kal: jobs.append((kalshi_folder, (f, {}, a.out)))
    for f in glob.glob(f"{a.data}/polymarket/*"):
        if f not in pol: jobs.append((poly_folder, (f, {}, a.out)))
    jobs.sort(key=lambda j: -sum(os.path.getsize(x) for x in glob.glob(f"{j[1][0]}/orderbook/*.parquet")))
    live = defaultdict(lambda: {"v": [], "r": []}); checks = {}
    with Pool(a.procs) as pool:
        for res in pool.imap_unordered(_call, jobs):
            live[res["venue"]]["v"].append(res["live_v"]); live[res["venue"]]["r"].append(res["live_r"])
            checks[res["folder"]] = res["checks"]
            print("done", res["folder"], flush=True)
    for v, d in live.items():
        np.save(f"{a.out}/live_{v}_venue.npy", np.unique(np.concatenate(d["v"])))
        np.save(f"{a.out}/live_{v}_recv.npy", np.unique(np.concatenate(d["r"])))
    json.dump({"index": index, "checks": checks}, open(f"{a.out}/books_index.json", "w"), indent=1)


def _call(job):
    fn, args = job
    return fn(args)


if __name__ == "__main__":
    main()
