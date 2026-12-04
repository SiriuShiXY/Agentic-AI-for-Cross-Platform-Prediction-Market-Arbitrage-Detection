"""C1 step 4: deterministic counts on repetition 1 (reads out_a/gpt-4.1/abstain_doubts_run1.json and bench.load)."""
import json, re, sys
from collections import Counter
import numpy as np
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
import bench
F = json.load(open("out_a/gpt-4.1/abstain_doubts_run1.json", encoding="utf-8"))
norm = lambda s: re.sub(r"\s+", " ", re.sub(r"\d", "#", s.lower())).strip()
allds = [d for f in F for d in f["doubts"]]
c = Counter(norm(d) for d in allds)
print("a. doubt strings in total:", len(allds), "| distinct normalised:", len(c))
for s, n in c.most_common(20): print(f"   {n:3d}  {s}")
items = bench.load("past"); flagged = {f["ticker"] for f in F}
bands = {"1-3": lambda k: 1 <= k <= 3, "4-10": lambda k: 4 <= k <= 10, ">10": lambda k: k > 10}
print("b. flagged / all markets, by number of Polymarket candidates (all", len(items), "markets):")
for b, ok in bands.items():
    g = [i for i in items if ok(len(i["candidates"]))]
    print(f"   {b}: {sum(i['ticker'] in flagged for i in g)} / {len(g)}")
print("   markets with 0 candidates:", sum(len(i["candidates"]) == 0 for i in items))
L = np.array([len(d) for d in allds])
print("c. doubt length in characters: median", float(np.median(L)), "| p10", float(np.percentile(L, 10)), "| p90", float(np.percentile(L, 90)))
