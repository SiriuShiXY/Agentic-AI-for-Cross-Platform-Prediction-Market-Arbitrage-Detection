"""Details of out_b/settlement_check.json for the report (read-only)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import json
from collections import Counter
s = json.load(open("out_b/settlement_check.json"))
P = {p["pair_id"]: p for p in (lambda x: x["pairs"] if isinstance(x, dict) else x)(json.load(open("out_b/pairs.json")))}
by_rel, by_rm, paid = Counter(), Counter(), Counter()
unclear = []
for p in s["pairs"]:
    by_rel[p["relation"]] += 1; by_rm[p["rules_match"]] += 1
    for h in p["hedges"]:
        d = "exactly promised" if h["paid"] == h["payoff_promised"] else ("more than promised" if float(h["paid"]) > float(h["payoff_promised"]) else "less than promised")
        paid[d] += 1
    if p["rules_match"] == "unclear":
        r = list(p["results"].values()); pp = P[p["pair_id"]]
        if p["relation"] == "equivalent":
            held = len(set(r)) == 1
        elif p["relation"] == "subset" and "a" in pp:
            ra = p["results"][f'{pp["a"]["venue"]}:{pp["a"]["market_id"]}']; rb = p["results"][f'{pp["b"]["venue"]}:{pp["b"]["market_id"]}']
            held = not (ra == "yes" and rb == "no")
        else:
            held = all(h["ok"] for h in p["hedges"])
        unclear.append({"pair_id": p["pair_id"], "relation": p["relation"], "results": p["results"], "relation_held": held})
out = {"pairs_fully_settled": len(s["pairs"]), "by_relation": dict(by_rel), "by_rules_match": dict(by_rm),
       "hedges_checked": sum(paid.values()), "hedges_paid": dict(paid),
       "settled_fed_markets_checked": s["summary"]["markets_checked"], "unclear_pairs": unclear}
json.dump(out, open("out_b/settlement_details.json", "w"), indent=1)
print(json.dumps(out, indent=1))
