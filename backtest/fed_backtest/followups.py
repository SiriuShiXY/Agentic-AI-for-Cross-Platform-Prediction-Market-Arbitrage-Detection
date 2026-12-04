"""Follow-ups on a replay run (read-only on everything but RUN_DIR/capital.csv and RUN_DIR/followups.json).

2. Return against the cost of capital, headline episodes (>= 1 s), best-moment quote:
   holding period = days from best_utc to the latest expected settlement among the hedge's legs.
     KALSHI     : markets.json `expected_expiration` (API expected_expiration_time)
     POLYMARKET : markets.json `end_date` (Gamma endDate)
   Also, as a check, the same with the actual settlement time (`settled_at`) where every leg has one.
   holding return = net_profit / outlay; annualised = holding return * 365 / days.
3. Last-trade (naive) episodes against executable episodes of the same hedge: overlap counts, coverage of
   naive time by executable time, hedge-hours, distinct hedges and pairs.

Usage: followups.py RUN_DIR
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, json, sys
from datetime import datetime, timezone
from collections import defaultdict

run = sys.argv[1]
M = json.load(open("out_b/markets.json")); M = M["markets"] if isinstance(M, dict) else M
MK = {(m["venue"], m["market_id"]): m for m in M}
pairs = json.load(open("out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
sys.path.insert(0, str(REPO_ROOT / "backtest" / "fed_replay"))
import replay  # noqa: E402
H = {(h.pair_id, h.name): h for h in replay.hedges_from_pairs(pairs)}


def ts(s):
    if not s: return None
    s = s.replace(" ", "T").replace("Z", "+00:00")
    if s.endswith("+00"): s += ":00"
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def q(xs, p):
    return replay._quantile(sorted(xs), p)


eps = [e for e in csv.DictReader(open(f"{run}/episodes_executable.csv"))]
head = [e for e in eps if float(e["duration_s"]) >= 1.0]
rows = []
for e in head:
    h = H[(e["pair_id"], e["hedge"])]
    best = ts(e["best_utc"])
    exp, act = [], []
    for v, m, o in h.legs:
        mk = MK[(v, m)]
        exp.append(ts(mk["expected_expiration"] if v == "KALSHI" else mk["end_date"]))
        act.append(ts(mk.get("settled_at")))
    end = max(exp)
    days = (end - best).total_seconds() / 86400
    hr = float(e["best_net_profit"]) / float(e["best_outlay"])
    r = {"pair_id": e["pair_id"], "hedge": e["hedge"], "best_utc": e["best_utc"], "net_profit": e["best_net_profit"],
         "outlay": e["best_outlay"], "latest_expected_settlement_utc": end.isoformat().replace("+00:00", "Z"),
         "days": round(days, 4), "holding_return_pct": hr * 100, "annualised_pct": hr * 365 / days * 100}
    if all(act):
        da = (max(act) - best).total_seconds() / 86400
        r.update(actual_settlement_utc=max(act).isoformat().replace("+00:00", "Z"), days_actual=round(da, 4), annualised_actual_pct=hr * 365 / da * 100)
    rows.append(r)
cols = ["pair_id", "hedge", "best_utc", "net_profit", "outlay", "latest_expected_settlement_utc", "days", "holding_return_pct",
        "annualised_pct", "actual_settlement_utc", "days_actual", "annualised_actual_pct"]
with open(f"{run}/capital.csv", "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=cols); w.writeheader(); w.writerows(rows)
Q = (("p10", .1), ("p25", .25), ("median", .5), ("p75", .75), ("p90", .9))
big = [r for r in rows if float(r["net_profit"]) >= 1]
act = [r for r in rows if "days_actual" in r]
cap = {
    "episodes": len(rows),
    "settlement_fields": {"KALSHI": "expected_expiration (API expected_expiration_time)", "POLYMARKET": "end_date (Gamma endDate)"},
    "days_to_settlement": {k: q([r["days"] for r in rows], p) for k, p in Q},
    "holding_return_pct": {k: q([r["holding_return_pct"] for r in rows], p) for k, p in Q},
    "annualised_return_pct": {k: q([r["annualised_pct"] for r in rows], p) for k, p in Q},
    "n_annualised_at_least_4pct": sum(r["annualised_pct"] >= 4 for r in rows),
    "n_annualised_at_least_10pct": sum(r["annualised_pct"] >= 10 for r in rows),
    "net_profit_at_least_1usd": {"n": len(big), "n_annualised_at_least_4pct": sum(r["annualised_pct"] >= 4 for r in big),
                                 "n_annualised_at_least_10pct": sum(r["annualised_pct"] >= 10 for r in big)},
    "check_with_actual_settlement": {"episodes_with_all_legs_settled": len(act),
                                     "annualised_pct": {k: q([r["annualised_actual_pct"] for r in act], p) for k, p in Q},
                                     "n_at_least_4pct": sum(r["annualised_actual_pct"] >= 4 for r in act),
                                     "n_at_least_10pct": sum(r["annualised_actual_pct"] >= 10 for r in act)},
    "dec_jun_H0_may15": [r for r in rows if r["pair_id"] == "dec-jun-H0" and r["best_utc"].startswith("2026-05-15T15:14")],
}

# 3. naive vs executable
out = {"capital": cap}
try:
    nv = [e for e in csv.DictReader(open(f"{run}/episodes_naive.csv"))]
except FileNotFoundError:
    nv = None
if nv is not None:
    def spans(es):
        d = defaultdict(list)
        for e in es:
            if float(e["duration_s"]) >= 1.0:
                d[(e["pair_id"], e["hedge"])].append((int(e["start_ms"]), int(e["end_ms"])))
        return d
    X, N = spans(eps), spans(nv)

    def overl(a, lst):
        return sum(max(0, min(a[1], b[1]) - max(a[0], b[0])) for b in lst)

    def any_overlap(a, lst):
        return any(min(a[1], b[1]) > max(a[0], b[0]) for b in lst)
    n_naive = sum(len(v) for v in N.values()); n_ex = sum(len(v) for v in X.values())
    naive_ms = sum(b - a for v in N.values() for a, b in v); ex_ms = sum(b - a for v in X.values() for a, b in v)
    covered = sum(overl(s, X.get(k, [])) for k, v in N.items() for s in v)
    out["naive_vs_executable"] = {
        "rule": "headline episodes (>= 1 s) of each run; same hedge; executable episodes of one hedge do not overlap each other",
        "a_naive_episodes": n_naive,
        "a_naive_overlapping_an_executable_episode": sum(any_overlap(s, X.get(k, [])) for k, v in N.items() for s in v),
        "a_share_of_naive_time_covered_by_executable_pct": covered / naive_ms * 100 if naive_ms else None,
        "b_executable_episodes": n_ex,
        "b_executable_overlapping_a_naive_episode": sum(any_overlap(s, N.get(k, [])) for k, v in X.items() for s in v),
        "c_hedge_hours": {"executable": ex_ms / 3.6e6, "naive": naive_ms / 3.6e6},
        "c_distinct_hedges": {"executable": len(X), "naive": len(N)},
        "c_distinct_pairs": {"executable": len({k[0] for k in X}), "naive": len({k[0] for k in N})},
    }
json.dump(out, open(f"{run}/followups.json", "w"), indent=1, default=str)
print(json.dumps(out, indent=1, default=str))
