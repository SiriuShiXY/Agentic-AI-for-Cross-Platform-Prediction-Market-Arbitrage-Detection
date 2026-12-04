"""B2: out_b/markets.json from contracts.jsonl + the public API responses saved by fetch_meta.py."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import json, os, sys
D = os.path.join(FED, "contracts.jsonl"); A = os.path.join(WORK, "out_b/api")
out = []
for l in open(D):
    r = json.loads(l); m = {}
    if r["venue"] == "KALSHI":
        for p in (f"{A}/kalshi/m_{r['id']}.json", f"{A}/kalshi/hm_{r['id']}.json"):
            if os.path.exists(p): m = json.load(open(p))["market"]; break
        rules = (m.get("rules_primary") or r["rules"]) + ("\n\n" + m["rules_secondary"] if m.get("rules_secondary", "").strip() else "")
        e = dict(venue="KALSHI", market_id=r["id"], series=r["series_ref"], event=r["event_ref"], title=r["title"], outcome=r["outcome_label"],
                 rules=rules, close_time=m.get("close_time") or r["close_at"], expected_expiration=m.get("expected_expiration_time"),
                 latest_expiration=m.get("latest_expiration_time"), settled_at=m.get("settlement_ts") or r.get("settled_at"),
                 status=m.get("status") or r["status"], result=(m.get("result") or r.get("result") or None),
                 listed_at=r["listed_at"], fee=r.get("fee"), early_close=m.get("early_close_condition"),
                 contract_terms=f"https://assets.kalshi.com/contract_terms/{(r['series_ref'] or '').replace('KX','',1)}.pdf", api_found=bool(m))
    else:
        for p in (f"{A}/polymarket/m_{r['id']}.json", f"{A}/polymarket/mc_{r['id']}.json"):
            if os.path.exists(p):
                d = json.load(open(p)); m = d[0] if d else {}
                if m: break
        e = dict(venue="POLYMARKET", market_id=r["id"], gamma_id=r.get("market_id"), event=r["event_ref"], title=r["title"], outcome=r["outcome_label"],
                 rules=m.get("description") or r["rules"], close_time=m.get("closedTime") or r["close_at"], end_date=m.get("endDate") or r.get("end_date"),
                 settled_at=r.get("settled_at"), status=r["status"], result=r.get("result"), outcome_prices=m.get("outcomePrices"),
                 uma_resolution_status=m.get("umaResolutionStatus"), listed_at=r["listed_at"], tokens=r["tokens"], neg_risk=r.get("neg_risk"),
                 fee=r.get("fee"), feesEnabled=m.get("feesEnabled"), fee_fields={k: v for k, v in m.items() if "fee" in k.lower()}, api_found=bool(m))
    out.append(e)
json.dump(out, open(os.path.join(WORK, "out_b/markets.json"), "w"), indent=1)
print(len(out), sum(e["api_found"] for e in out), "with API data")
import collections; print(collections.Counter(json.dumps(e.get("fee_fields"), sort_keys=True)[:200] for e in out if e["venue"] == "POLYMARKET").most_common(5))
