"""S8: numbers for slide 8 from out_b/main_gap900 (headline run). Read-only on raw data.

Per pair: stats over episodes with duration_s >= 1; the largest-net-profit episode and (if different) the
largest net-cents episode among those with size >= 100; for those, the stored fields verbatim, the legs
recomputed with replay.executable_quote on the rebuilt books at the stored moments (checked against the
stored numbers), the quote at the episode's start, and the audit (audit_episodes.py logic) for the
largest-profit episode.
Writes review/s8_slide8_candidates.json.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, json, os, sys, statistics, bisect
from decimal import Decimal as D
B = WORK
sys.path.insert(0, f"{B}/code")
import audit_episodes as A  # noqa: E402  (also puts replay on the path)
replay = A.replay

RUN = f"{B}/out_b/main_gap900"; BOOKS = f"{B}/out_b/books"; DATA = FED
PAIRS = ["cut-at-jun-C25-in-cutby", "dec-jun-C25-in", "dec-jul-C25-in", "dec-jun-H25-in", "hike2026-in-fedhike-dec31",
         "hike-at-jul-H25-in-hikeby", "cut-at-sep-C25-in-cutby", "level-oct-T5.25-in-hit5.25", "dec-sep-H25-in"]
LIST_ALL = {"cut-at-jun-C25-in-cutby", "dec-jun-C25-in"}

pairs = json.load(open(f"{B}/out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
pairs = [p for p in pairs if p["rules_match"] == "yes" and p["pair_id"] in PAIRS]
hedges = replay.hedges_from_pairs(pairs); hmap = {(h.pair_id, h.name): h for h in hedges}
fees = json.load(open(f"{B}/out_b/fees_window.json"))
ffn = replay.fee_functions(fees, hedges)
quote = replay.executable_quote(ffn, min_profit=D("-1e9"))
idx = json.load(open(f"{BOOKS}/books_index.json"))["index"]
contracts = {json.loads(l)["id"]: json.loads(l) for l in open(f"{DATA}/contracts.jsonl")}
books = {}
def book(k):
    if k not in books: books[k] = A.Book(idx["|".join(k)])
    return books[k]
def ms(iso): return int(round(replay.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000))

eps = [e for e in csv.DictReader(open(f"{RUN}/episodes_executable.csv")) if float(e["duration_s"]) >= 1.0 and e["pair_id"] in PAIRS]
f = lambda e, k: float(e[k])
out = {"source": "out_b/main_gap900/episodes_executable.csv, rows with duration_s >= 1 (executable asks, net of fees, Kalshi fee ceil-cent, Polymarket 0)",
       "best_moment": "best_* columns = the moment of the episode with the highest net profit", "pairs": {}}

def legs_at(h, m):
    vals = [book(k).at(m) for k in h.legs]
    q = quote(h, vals)
    return q, vals

def best_detail(e):
    h = hmap[(e["pair_id"], e["hedge"])]
    q, _ = legs_at(h, ms(e["best_utc"]))
    legs = []
    for n, (v, mk, o) in enumerate(h.legs):
        fl = q["fills"][n]
        legs.append({"venue": v, "market": mk, "outcome": o, "levels_taken": [[replay._num(p), replay._num(s)] for p, s in fl],
                     "avg_price": replay._num(q["avg_prices"][n]), "best_ask": replay._num(q["ladders"][n][0][0]),
                     "size_at_best_ask": replay._num(q["ladders"][n][0][1]),
                     "cost": replay._num(sum((p * s for p, s in fl), D(0))), "fee": replay._num(q["fees"][n])})
    rec = {"q": replay._num(q["q"]), "net_profit": replay._num(q["net_profit"]), "outlay": replay._num(q["outlay"]),
           "gross_profit": replay._num(q["gross_profit"])}
    stored = {"q": e["best_q"], "net_profit": e["best_net_profit"], "outlay": e["best_outlay"], "gross_profit": e["best_gross_profit"]}
    return legs, rec == stored, rec

def start_detail(e):
    h = hmap[(e["pair_id"], e["hedge"])]
    vals = [book(k).at(int(e["start_ms"])) for k in h.legs]
    legs, tot = [], D(0)
    for k, raw in zip(h.legs, vals):
        lad = replay.ladder(json.loads(raw) if isinstance(raw, str) else raw)
        p, z = lad[0]; fee = ffn[k]([(p, D(1))]); tot += p + fee
        legs.append({"venue": k[0], "market": k[1], "outcome": k[2], "best_ask": replay._num(p), "size_at_best_ask": replay._num(z),
                     "fee_per_contract_1": replay._num(fee)})
    q = quote(h, vals)
    return {"at_utc": e["start_utc"], "legs": legs, "net_per_contract_for_1_contract": replay._num(h.payoff - tot),
            "stored_first": {"q": e["first_q"], "net_profit": e["first_net_profit"], "net_cents_per_contract": e["first_net_cents_per_contract"],
                             "avg_prices": e["first_avg_prices"], "fees": e["first_fees"]},
            "recomputed_first_matches_stored": q is not None and replay._num(q["q"]) == e["first_q"] and replay._num(q["net_profit"]) == e["first_net_profit"]}

def audit(e):
    h = hmap[(e["pair_id"], e["hedge"])]
    need_k, need_p = {}, {}
    for v, mk, o in h.legs:
        c = contracts[mk]
        if v == "KALSHI": need_k.setdefault(f"{DATA}/kalshi/{c['series_ref']}", set()).add(mk)
        else: need_p.setdefault(f"{DATA}/polymarket/{c['event_ref']}", set()).add(c["tokens"][o])
    krows, ktimes, pmsg, pprint = {}, {}, {}, {}
    for fo, msk in need_k.items():
        for m, rows in A.kalshi_market_rows(fo, msk).items(): krows[m] = rows; ktimes[m] = [r[0] for r in rows]
    for fo, toks in need_p.items(): pmsg.update(A.poly_token_messages(fo, toks)); pprint.update(A.poly_prints(fo))
    legv, detail = [], []
    for label, m in (("start", int(e["start_ms"])), ("best", ms(e["best_utc"]))):
        vals = [book(k).at(m) for k in h.legs]; q = quote(h, vals)
        if q is None: legv.append(("unknown", "unknown")); detail.append(f"{label}: quote not reproduced"); continue
        for n, (v, mk, o) in enumerate(h.legs):
            taken = [(p, z) for p, z in q["fills"][n]]
            if v == "KALSHI":
                vd, dt = A.kalshi_check(krows[mk], ktimes[mk], m, taken, o)
                lv, ldt = A.kalshi_check_levels(krows[mk], ktimes[mk], m, taken, o)
                legv.append(("mismatched (KALSHI)" if vd == "mismatched" else vd, "mismatched (KALSHI)" if lv == "mismatched" else lv))
                detail.append(f"{label} K {mk} {o}: {vd} {dt} / level-wise {lv} {ldt}")
            else:
                tok = contracts[mk]["tokens"][o]; msgs = pmsg[tok]; mt = [x[0] for x in msgs]
                j = bisect.bisect_right(mt, m)
                nxt = next((x for x in msgs[j:] if x[1] == "price_change"), None)
                prv = next((x for x in reversed(msgs[:j]) if x[1] == "price_change"), None)
                used = {round(float(p), 4) for p, _ in taken}
                hit = sorted(used & nxt[2]) if nxt else []
                if hit:
                    pr = pprint.get(mk, []); t_prev = prv[0] if prv else -1
                    k = bisect.bisect_right(pr, t_prev); fp = pr[k] if k < len(pr) and pr[k] <= nxt[0] else None
                    vd = "stale (POLYMARKET)" if (fp is None or fp <= m) else "ok"
                    detail.append(f"{label} P {mk[:10]} {o}: pruned at next price_change {hit}; {vd}")
                else:
                    vd = "ok"; detail.append(f"{label} P {mk[:10]} {o}: ok (venue best_ask prev {prv[3] if prv else None} next {nxt[3] if nxt else None})")
                legv.append((vd, vd))
    def comb(ks):
        for v in ("stale (POLYMARKET)", "mismatched (KALSHI)", "unknown"):
            if v in ks: return v
        return "confirmed"
    return {"verdict": comb([x[0] for x in legv]), "verdict_levelwise": comb([x[1] for x in legv]), "detail": detail}

def ep_block(e, why):
    legs, ok, rec = best_detail(e)
    b = {"why": why, "hedge": e["hedge"], "start_utc": e["start_utc"], "end_utc": e["end_utc"], "duration_s": e["duration_s"],
         "end_reason": e["end_reason"], "at_utc": e["best_utc"], "size": e["best_q"], "outlay": e["best_outlay"],
         "gross_profit": e["best_gross_profit"], "net_profit": e["best_net_profit"], "net_cents_per_contract": e["best_net_cents_per_contract"],
         "stored_avg_prices": e["best_avg_prices"], "stored_fees": e["best_fees"], "stored_levels_used": e["best_levels_used"],
         "legs_at_best": legs, "legs_recomputed_match_stored": ok, "start_quote": start_detail(e)}
    if not ok: b["recomputed_at_best"] = rec
    return b

for pid in PAIRS:
    es = sorted([e for e in eps if e["pair_id"] == pid], key=lambda e: e["start_utc"])
    nc = [f(e, "best_net_cents_per_contract") for e in es]
    st = {"episodes": len(es), "n_best_net_profit_ge_1usd": sum(f(e, "best_net_profit") >= 1 for e in es),
          "median_best_net_cents_per_contract": round(statistics.median(nc), 6), "max_best_net_cents_per_contract": round(max(nc), 6),
          "median_best_size": round(statistics.median(f(e, "best_q") for e in es), 6),
          "hours_in_arbitrage": round(sum(f(e, "duration_s") for e in es) / 3600, 4)}
    top = max(es, key=lambda e: f(e, "best_net_profit"))
    blocks = [ep_block(top, "largest best_net_profit")]
    blocks[0]["audit"] = audit(top)
    big = [e for e in es if f(e, "best_q") >= 100]
    if big:
        tc = max(big, key=lambda e: f(e, "best_net_cents_per_contract"))
        if tc is not top: blocks.append(ep_block(tc, "largest best_net_cents_per_contract with size >= 100"))
        else: blocks[0]["why"] += "; also largest net cents among size >= 100"
    else:
        st["note"] = "no episode with size >= 100"
    rec = {"stats": st, "episodes_detail": blocks}
    if pid in LIST_ALL:
        rec["all_episodes"] = [[e["start_utc"], e["duration_s"], e["best_q"], e["best_net_profit"], e["best_net_cents_per_contract"]] for e in es]
        rec["all_episodes_columns"] = ["start_utc", "duration_s", "size", "net_profit", "net_cents_per_contract"]
    out["pairs"][pid] = rec
    print(pid, json.dumps(st), [b["legs_recomputed_match_stored"] for b in blocks], blocks[0]["audit"]["verdict_levelwise"], flush=True)

os.makedirs(f"{B}/review", exist_ok=True)
s = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
open(f"{B}/review/s8_slide8_candidates.json", "w", encoding="utf-8").write(s)
print("chars", len(s))
