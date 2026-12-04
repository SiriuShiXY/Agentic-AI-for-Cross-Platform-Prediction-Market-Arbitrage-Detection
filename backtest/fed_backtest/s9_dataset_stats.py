"""Numbers for the dataset slide: rule coverage of the pmxt Fed contracts, and book depth of the paired markets
(rebuilt books in out_b/books, venue clock): ask levels per book and size at the best ask, over all book rows."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import json, statistics, numpy as np, pyarrow.parquet as pq
from collections import Counter
B = WORK
rows = [json.loads(l) for l in open(os.path.join(FED, "contracts.jsonl"))]
cov = Counter((r["venue"], bool((r.get("rules") or "").strip())) for r in rows)
print("rules coverage", dict(cov))
idx = json.load(open(f"{B}/out_b/books/books_index.json"))["index"]
s = json.load(open(f"{B}/out_b/main_gap900/summary.json"))
import sys; sys.path.insert(0, str(REPO_ROOT / "backtest" / "fed_replay")); import replay
pairs = json.load(open(f"{B}/out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
pairs = [p for p in pairs if p["rules_match"] == "yes"]
keys = sorted({k for h in replay.hedges_from_pairs(pairs) for k in h.legs})
out = {}
for v in ("KALSHI", "POLYMARKET"):
    lv, top, nrows, per_book_rows = [], [], 0, []
    for k in [k for k in keys if k[0] == v]:
        t = pq.read_table(idx["|".join(k)], columns=["asks"])
        a = t.column(0).to_pylist(); nrows += len(a); per_book_rows.append(len(a))
        for x in a:
            l = json.loads(x) if isinstance(x, str) else (x or [])
            lv.append(len(l))
            if l: top.append(float(min(l, key=lambda z: float(z[0]))[1]))
    out[v] = {"books": sum(1 for k in keys if k[0] == v), "book_states": nrows,
              "ask_levels_per_book_median": statistics.median(lv), "p10": float(np.percentile(lv, 10)), "p90": float(np.percentile(lv, 90)),
              "size_at_best_ask_median": statistics.median(top)}
    print(v, out[v], flush=True)
json.dump({"rules_coverage": {f"{a}|{b}": c for (a, b), c in cov.items()}, "depth": out}, open(f"{B}/review/s9_dataset_stats.json", "w"), indent=1)
