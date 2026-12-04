"""B1 inventory of the Fed folder (read-only). Usage: python -I inventory.py DATA_DIR OUT_JSON"""
import sys, json, glob, os
import numpy as np, pyarrow.parquet as pq, pyarrow.compute as pc

D, OUT = sys.argv[1], sys.argv[2]
res = {}
def q(a, ps=(0, .5, .9, .99, 1)):
    a = np.asarray(a)
    return {str(p): float(np.quantile(a, p)) for p in ps} if len(a) else None

def gaps(ts_sorted, thr_list=(60_000, 300_000, 900_000)):
    d = np.diff(ts_sorted)
    out = {}
    for thr in thr_list:
        idx = np.where(d > thr)[0]
        out[str(thr)] = {"count": int(len(idx)), "total_hours": float(d[idx].sum() / 3.6e6),
                         "list": [[int(ts_sorted[i]), int(ts_sorted[i + 1]), float(d[i] / 1000)] for i in idx[:200]]}
    return out

for venue, mcol in (("kalshi", "market_ticker"), ("polymarket", "asset_id")):
    recv_all, lat = [], {}
    per_mkt_counts, per_mkt_median = {}, []
    levels = []
    files = sorted(glob.glob(f"{D}/{venue}/*/orderbook/*.parquet"))
    for f in files:
        cols = ["timestamp_received", "timestamp", mcol, "event_type"] + (["yes_bids", "no_bids"] if venue == "kalshi" else ["bids", "asks"])
        t = pq.read_table(f, columns=cols)
        r = t["timestamp_received"].cast("int64").to_numpy()
        recv_all.append(r)
        et = t["event_type"].to_numpy(zero_copy_only=False)
        ts = t["timestamp"].cast("int64").to_numpy(zero_copy_only=False)
        tsms = ts / (1000 if venue == "kalshi" else 1)
        for e in np.unique(et):
            m = (et == e)
            v = r[m] - tsms[m]
            v = v[~np.isnan(v)]
            lat.setdefault(e, []).append(v)
        snap = (et == ("orderbook_snapshot" if venue == "kalshi" else "book"))
        if snap.any():
            st = t.filter(pc.equal(t["event_type"], "orderbook_snapshot" if venue == "kalshi" else "book"))
            if venue == "kalshi":
                levels += [len(a) + len(b) for a, b in zip(st["yes_bids"].to_pylist()[:2000], st["no_bids"].to_pylist()[:2000])]
            else:
                levels += [len(json.loads(a or "[]")) + len(json.loads(b or "[]")) for a, b in zip(st["bids"].to_pylist()[:2000], st["asks"].to_pylist()[:2000])]
        mk = t[mcol].to_numpy(zero_copy_only=False)
        for m, c in zip(*np.unique(mk, return_counts=True)):
            per_mkt_counts[m] = per_mkt_counts.get(m, 0) + int(c)
    recv = np.sort(np.concatenate(recv_all))
    d = np.diff(recv)
    res[venue] = {
        "files": len(files), "rows": int(len(recv)),
        "first_recv_utc": str(np.datetime64(int(recv[0]), "ms")), "last_recv_utc": str(np.datetime64(int(recv[-1]), "ms")),
        "venue_wide_gap_ms_quantiles": q(d), "venue_wide_gaps": gaps(recv),
        "recv_minus_venue_ms_by_event_type": {e: q(np.concatenate(v), (0, .01, .5, .9, .99, 1)) for e, v in lat.items()},
        "snapshot_levels_both_sides_quantiles(sample)": q(levels),
        "books_per_market": len(per_mkt_counts),
        "rows_per_book_quantiles": q(list(per_mkt_counts.values())),
    }
json.dump(res, open(OUT, "w"), indent=1)
print(json.dumps({v: {k: x for k, x in r.items() if k != "venue_wide_gaps"} | {"gaps": {t: {"count": g["count"], "hours": round(g["total_hours"], 2)} for t, g in r["venue_wide_gaps"].items()}} for v, r in res.items()}, indent=1))
