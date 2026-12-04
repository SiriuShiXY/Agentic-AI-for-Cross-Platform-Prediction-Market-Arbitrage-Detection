"""B7: NO on A (Kalshi: cut at the December 2026 meeting) + YES on B (Polymarket: at least one cut in 2026 = NO
on the '0 (0 bps)' bucket), at the latest common time and at the time their best asks summed lowest,
on the venue clock, only while both venues were recorded (60 s rule). Fees for one contract of each.
Usage: relation_example.py BOOKS_DIR OUT_JSON"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import sys, json, math
from decimal import Decimal as D, ROUND_CEILING
import numpy as np, pyarrow.parquet as pq
sys.path.insert(0, str(REPO_ROOT / "experiments" / "fed_replay"))
import replay
B, OUT = sys.argv[1], sys.argv[2]
idx = json.load(open(f"{B}/books_index.json"))["index"]
ZERO_NO = "POLYMARKET|0xd4e77ba6f29fc093509d24f508631abd445ecf506bbdc9c4c80e60256a318527|NO"
spans = {v: replay.spans_from_times(np.load(f"{B}/live_{v}_venue.npy").tolist(), 60000) for v in ("KALSHI", "POLYMARKET")}
both = replay.overlap(spans["KALSHI"], spans["POLYMARKET"])
def best(asks):
    a = json.loads(asks)
    return (D(a[0][0]), D(a[0][1])) if a else (None, None)
def fee_k_window(p): return (D("0.07") * p * (1 - p) / D("0.01")).to_integral_value(rounding=ROUND_CEILING) * D("0.01")
def fee_k_today(p): return D("0.07") * p * (1 - p)
def fee_p_today(p): return D("0.01") * p * (1 - p)
def inside(t):
    for s, e in both:
        if s <= t <= e: return True
    return False
out = {"k_minus_1": 0, "k": 1,
       "evidence_k_minus_1": ["Kalshi KXFEDDECISION-26JAN-H0, -26MAR-H0, -26APR-H0: finalized, result yes ('Fed maintains rate'); the C25 markets of those meetings: no (public API /historical/markets, read 2026-12-03).",
                              "Polymarket 'Fed rate cut by June 2026 meeting?' (decrease at any point Dec 16, 2025 - Jun 17, 2026, emergency cuts included): resolved No, so no cut and no emergency cut before the window either.",
                              "So as of May 14-22, 2026, the Fed had made 0 cuts in 2026: k - 1 = 0, k = 1."],
       "relation": "A implies B (subset): a cut at the December meeting is a cut in 2026, whatever the other meetings do. Not an equivalence: in May, June to October meetings were still to come.",
       "cases": {}}
for code in ("C25", "C26"):
    ka = f"KALSHI|KXFEDDECISION-26DEC-{code}|NO"
    tk = pq.read_table(idx[ka]); tp = pq.read_table(idx[ZERO_NO])
    ev = sorted([(t, 0, a) for t, a in zip(tk["ts_v"].to_pylist(), tk["asks"].to_pylist())] + [(t, 1, a) for t, a in zip(tp["ts_v"].to_pylist(), tp["asks"].to_pylist())])
    cur = [None, None]; mins = None; last = None
    for t, w, a in ev:
        cur[w] = best(a)
        if cur[0] and cur[1] and cur[0][0] is not None and cur[1][0] is not None and inside(t):
            s = cur[0][0] + cur[1][0]
            rec = (t, cur[0], cur[1])
            last = rec
            if mins is None or s < mins[0]: mins = (s, rec)
    def describe(rec):
        t, (pa, sa), (pb, sb) = rec
        g = 1 - pa - pb
        return {"utc": replay._iso(t), "ask_NO_A_kalshi": str(pa), "size_at_that_ask": str(sa), "ask_YES_B_polymarket(NO of '0 (0 bps)')": str(pb), "size_at_that_ask_B": str(sb),
                "sum_of_asks": str(pa + pb), "gross_edge_per_pair": str(g),
                "fees_window": {"kalshi": str(fee_k_window(pa)), "polymarket": "0", "net_edge": str(g - fee_k_window(pa))},
                "fees_today": {"kalshi": str(round(fee_k_today(pa), 6)), "polymarket": str(round(fee_p_today(pb), 6)), "net_edge": str(round(g - fee_k_today(pa) - fee_p_today(pb), 6))}}
    out["cases"][f"A = KXFEDDECISION-26DEC-{code}"] = {"latest_common_timestamp": describe(last), "lowest_sum": describe(mins[1])}
json.dump(out, open(OUT, "w"), indent=1)
print(json.dumps(out, indent=1))
