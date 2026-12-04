"""Which clock places Polymarket 'book' rows correctly? Rebuild each token's book under several
orderings and count how often the rebuilt best bid / best ask differ from the best_bid / best_ask
that the venue sent with each price_change. Usage: check_poly_order.py FOLDER [FOLDER ...]"""
import sys, json, glob
import pyarrow.parquet as pq, numpy as np
from collections import Counter
def rows_of(folder):
    cols = ["timestamp_received", "timestamp", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"]
    for f in sorted(glob.glob(f"{folder}/orderbook/*.parquet")):
        t = pq.read_table(f, columns=cols)
        d = {c: t[c].to_pylist() for c in cols}
        for i in range(t.num_rows):
            yield {c: d[c][i] for c in cols}
PRUNE = True
def replay(rows, order, use_books=True):
    rows = sorted(rows, key=order)
    last_of_msg = [i + 1 == len(rows) or (rows[i + 1]["timestamp"], rows[i + 1]["event_type"]) != (r["timestamp"], r["event_type"]) for i, r in enumerate(rows)]
    bids, asks, have = {}, {}, False
    n = bad = 0; diffs = Counter()
    for i, r in enumerate(rows):
        if r["event_type"] == "book":
            if use_books or not have:
                bids = {float(p): float(s) for p, s in json.loads(r["bids"] or "[]")}
                asks = {float(p): float(s) for p, s in json.loads(r["asks"] or "[]")}
                have = True
        elif r["event_type"] == "price_change" and have:
            book = bids if r["side"] == "BUY" else asks
            p, s = float(r["price"]), float(r["size"])
            if s == 0: book.pop(p, None)
            else: book[p] = s
            if r["best_bid"] is None or r["best_ask"] is None or not last_of_msg[i]: continue
            if PRUNE:   # trades remove liquidity without a price_change: drop levels better than the venue's own best
                vb, va = float(r["best_bid"]), float(r["best_ask"])
                for q in [q for q in bids if q > vb + 1e-12]: del bids[q]
                for q in [q for q in asks if q < va - 1e-12]: del asks[q]
            bb = max((p for p, s in bids.items() if s > 0), default=0.0)
            ba = min((p for p, s in asks.items() if s > 0), default=1.0)
            n += 1
            e = max(abs(bb - float(r["best_bid"])), abs(ba - float(r["best_ask"])))
            if e > 1e-9: bad += 1; diffs[round(e, 3)] += 1
    return n, bad, diffs.most_common(3)
for folder in sys.argv[1:]:
    allrows = list(rows_of(folder))
    by = {}
    for i, r in enumerate(allrows):
        r["seq"] = i; by.setdefault(r["asset_id"], []).append(r)
    tot = Counter()
    for aid, rs in by.items():
        for name, order, ub in (("venue_ts", lambda r: (r["timestamp"], r["seq"]), True),
                                ("recv_ts", lambda r: (r["timestamp_received"], r["seq"]), True),
                                ("archive_order", lambda r: r["seq"], True),
                                ("venue_ts_first_book_only", lambda r: (r["timestamp"], r["seq"]), False)):
            n, bad, _ = replay(rs, order, ub)
            tot[(name, "n")] += n; tot[(name, "bad")] += bad
    print(folder.split("/")[-1], {k: f"{tot[(k,'bad')]}/{tot[(k,'n')]} = {tot[(k,'bad')]/max(1,tot[(k,'n')]):.4%}" for k in ("venue_ts", "recv_ts", "archive_order", "venue_ts_first_book_only")})
