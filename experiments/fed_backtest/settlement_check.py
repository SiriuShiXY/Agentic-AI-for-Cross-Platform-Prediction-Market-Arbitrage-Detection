"""B8: for every pair whose markets have all settled, each leg's result and what every hedge of the pair paid.
Usage: settlement_check.py MARKETS_JSON PAIRS_JSON OUT_JSON"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import sys, json
from decimal import Decimal as D
M = {m["market_id"]: m for m in json.load(open(sys.argv[1]))}
pairs = json.load(open(sys.argv[2]))["pairs"]
sys.path.insert(0, str(REPO_ROOT / "experiments" / "fed_replay"))
import replay
def res(mid):
    m = M[mid]; r = (m.get("result") or "").lower()
    return r if r in ("yes", "no") else None
out = []; n_markets = set()
for p in pairs:
    hs = replay.hedges_from_pairs([p])
    mids = sorted({k[1] for h in hs for k in h.legs})
    results = {mid: res(mid) for mid in mids}
    if any(v is None for v in results.values()): continue
    n_markets.update(mids)
    paid = []
    for h in hs:
        got = sum(D(1) if results[m] == o.lower() else D(0) for _, m, o in h.legs)
        paid.append({"hedge": h.name, "payoff_promised": str(h.payoff), "paid": str(got), "ok": got >= h.payoff})
    out.append({"pair_id": p["pair_id"], "relation": p["relation"], "rules_match": p["rules_match"],
                "results": {f"{M[m]['venue']}:{m}": results[m] for m in mids},
                "settled_at": {f"{M[m]['venue']}:{m}": M[m].get("settled_at") for m in mids},
                "hedges": paid, "all_hedges_paid_at_least_promised": all(x["ok"] for x in paid),
                "exactly_promised": all(D(x["paid"]) == D(x["payoff_promised"]) for x in paid)})
summary = {"pairs_in_list": len(pairs), "pairs_fully_settled": len(out), "markets_checked": len(n_markets),
           "pairs_where_a_hedge_paid_less_than_promised": [o["pair_id"] for o in out if not o["all_hedges_paid_at_least_promised"]],
           "pairs_settled_by_rules_match": {k: sum(o["rules_match"] == k for o in out) for k in ("yes", "unclear")}}
json.dump({"summary": summary, "pairs": out}, open(sys.argv[3], "w"), indent=1)
print(json.dumps(summary, indent=1))
