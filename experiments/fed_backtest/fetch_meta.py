"""B2: fetch public metadata for every contract in contracts.jsonl (read-only public endpoints).
Kalshi: /markets/{t}, falling back to /historical/markets/{t}; /series/{s}.  Polymarket: Gamma /markets?condition_ids=, /events?slug=.
Raw responses go to OUT/api/. Usage: fetch_meta.py CONTRACTS_JSONL OUT_DIR"""
import sys, json, os, time, urllib.request, urllib.parse
src, out = sys.argv[1], sys.argv[2]
os.makedirs(f"{out}/api/kalshi", exist_ok=True); os.makedirs(f"{out}/api/polymarket", exist_ok=True)
K = "https://api.elections.kalshi.com/trade-api/v2"; G = "https://gamma-api.polymarket.com"
def get(url, path):
    if os.path.exists(path) and os.path.getsize(path) > 2:
        return json.load(open(path))
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "research-client/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            json.dump(d, open(path, "w")); time.sleep(0.15); return d
        except urllib.error.HTTPError as e:
            if e.code == 404: return None
            time.sleep(2 ** i)
        except Exception:
            time.sleep(2 ** i)
    return None
rows = [json.loads(l) for l in open(src)]
series, events = set(), set()
for r in rows:
    if r["venue"] == "KALSHI":
        t = r["id"]
        d = get(f"{K}/markets/{t}", f"{out}/api/kalshi/m_{t}.json") or get(f"{K}/historical/markets/{t}", f"{out}/api/kalshi/hm_{t}.json")
        if d is None: print("kalshi missing", t)
        series.add(r["series_ref"])
    else:
        d = get(f"{G}/markets?condition_ids={r['id']}", f"{out}/api/polymarket/m_{r['id']}.json")
        if not d: d = get(f"{G}/markets?condition_ids={r['id']}&closed=true", f"{out}/api/polymarket/mc_{r['id']}.json")
        if not d: print("poly missing", r["id"])
        events.add(r["event_ref"])
for s in series: get(f"{K}/series/{s}", f"{out}/api/kalshi/series_{s}.json")
for e in events: get(f"{G}/events?slug={urllib.parse.quote(e)}", f"{out}/api/polymarket/event_{e}.json")
print("done", len(rows), len(series), len(events))
