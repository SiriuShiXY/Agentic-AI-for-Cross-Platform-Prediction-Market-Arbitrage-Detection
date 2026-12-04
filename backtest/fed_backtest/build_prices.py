"""B5: last-trade price CSV (ts_ms,venue,market_id,outcome,price) from the recorded trades (read-only).
Kalshi: created_time, YES price (the replay derives NO = 1 - price). Polymarket: venue timestamp, the print's token and price.
Usage: build_prices.py DATA_DIR OUT_CSV"""
import sys, glob, csv
import pyarrow.parquet as pq, pyarrow as pa
D, OUT = sys.argv[1], sys.argv[2]
rows = []
for f in glob.glob(f"{D}/kalshi/*/trades.parquet"):
    t = pq.read_table(f)
    if t.num_rows == 0: continue
    for ts, tk, yp in zip(t["created_time"].cast(pa.int64()).to_pylist(), t["ticker"].to_pylist(), t["yes_price"].to_pylist()):
        rows.append((ts // 1000, "KALSHI", tk, "YES", format(yp, "f")))
for f in glob.glob(f"{D}/polymarket/*/trades.parquet"):
    t = pq.read_table(f, columns=["timestamp", "market", "token", "price"])
    for ts, m, tok, p in zip(t["timestamp"].cast(pa.int64()).to_pylist(), t["market"].to_pylist(), t["token"].to_pylist(), t["price"].to_pylist()):
        rows.append((ts, "POLYMARKET", m, tok, format(p, "f")))
rows.sort()
with open(OUT, "w", newline="") as fh:
    w = csv.writer(fh); w.writerow(["ts_ms", "venue", "market_id", "outcome", "price"]); w.writerows(rows)
print(len(rows), "prints")
