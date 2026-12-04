"""Pairs behind a run's headline episodes, the compact list of every entry, and counts (read-only)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, json, sys
from collections import Counter, defaultdict
run = sys.argv[1]
pairs = json.load(open("out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
P = {p["pair_id"]: p for p in pairs}
n, prof = Counter(), defaultdict(float)
for e in csv.DictReader(open(f"{run}/episodes_executable.csv")):
    if float(e["duration_s"]) >= 1.0:
        n[e["pair_id"]] += 1; prof[e["pair_id"]] += float(e["best_net_profit"])
behind = []
for pid in sorted(n, key=lambda k: -n[k]):
    p = P[pid]
    behind.append({"pair_id": pid, "relation": p["relation"], "rules_match": p["rules_match"],
                   "titles": p.get("titles") or {"a": p.get("a_title"), "b": p.get("b_title")},
                   "rules_differences": p.get("rules_differences"), "basis": p.get("basis"),
                   "episodes": n[pid], "total_net_profit_at_best_usd": round(prof[pid], 6)})
def side(x): return f'{x["venue"]}:{x["market_id"]}'
compact = []
for p in pairs:
    if p.get("hedges"):
        legs = " ; ".join("+".join(f"{v}:{m}:{o}" for v, m, o in h["legs"]) for h in p["hedges"])
        compact.append(f'{p["pair_id"]} | {p["relation"]} | {p["rules_match"]} | {legs}')
    else:
        compact.append(f'{p["pair_id"]} | {p["relation"]} | {p["rules_match"]} | {side(p["a"])} | {side(p["b"])}')
counts = Counter((p["relation"], p["rules_match"]) for p in pairs)
out = {"pairs_with_headline_episodes": behind, "entries": len(pairs),
       "by_relation": dict(Counter(p["relation"] for p in pairs)), "by_rules_match": dict(Counter(p["rules_match"] for p in pairs)),
       "by_relation_and_rules_match": {f"{a}|{b}": c for (a, b), c in sorted(counts.items())}}
json.dump(out, open(f"{run}/pairs_behind.json", "w"), indent=1)
open("out_b/pairs_compact.txt", "w").write("\n".join(compact) + "\n")
print(json.dumps({k: v for k, v in out.items() if k != "pairs_with_headline_episodes"}, indent=1))
