"""Audit episodes of a replay run against the venues' own quotes (read-only on the raw data).

For every audited episode, at its start and at its best moment, each leg's quote is recomputed with the
repository's replay.executable_quote on the rebuilt books (same fees as the run), which gives the exact
levels and sizes taken. Then:

POLYMARKET leg (token book):
  * stale: a price taken at moment m was removed by the stale-level repair (asks below the venue's
    best_ask) at the token's first price_change message after m, AND the level was already gone at m:
    the first trade print of that market after the token's previous price_change (<= m) came at or
    before m, or there was no print between that previous price_change and the next one.
    (`stale_strict` also counts levels pruned at the next message whatever the prints say.)
  * informational: leg best ask vs the venue best_ask of the price_change messages just before and after m.
KALSHI leg (market book, YES ask = 1 - NO bid):
  * the levels taken are compared with the nearest snapshot before and after m (archive order). A side is
    checked only when no delta of that market lies between the snapshot and the state at m. A checked
    snapshot must show each taken price with at least the size taken; otherwise the leg is "mismatched".
    If neither side can be checked, the leg is "unknown".
Episode verdict: stale (POLYMARKET) > mismatched (venue) > unknown > confirmed, over both moments and all legs.

Usage: audit_episodes.py RUN_DIR BOOKS_DIR PAIRS FEES DATA_DIR [--seed 4011]
Writes RUN_DIR/audit.csv and RUN_DIR/audit_summary.json.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import argparse, bisect, csv, glob, json, os, random, sys
from collections import Counter, defaultdict
from decimal import Decimal
import numpy as np
import pyarrow as pa, pyarrow.parquet as pq, pyarrow.compute as pc

REPO = str(REPO_ROOT / "experiments" / "fed_replay")
sys.path.insert(0, REPO)
import replay  # noqa: E402
D = Decimal
EPS = 1e-9


class Book:
    def __init__(self, path, col="ts_v"):
        t = pq.read_table(path, columns=[col, "asks"])
        self.ts = t.column(0).to_numpy(); self.asks = t.column(1)

    def at(self, m):
        i = int(np.searchsorted(self.ts, m, side="right")) - 1
        return self.asks[i].as_py() if i >= 0 else None


# ------------------------------------------------------------- Polymarket raw replay (same rules as build_books)
def poly_token_messages(folder, tokens):
    files = sorted(glob.glob(f"{folder}/orderbook/*.parquet"))
    cols = ["timestamp", "event_type", "asset_id", "bids", "asks", "price", "size", "side", "best_bid", "best_ask"]
    parts = []
    for f in files:
        t = pq.read_table(f, columns=cols)
        parts.append(t.filter(pc.is_in(t["asset_id"], value_set=pa.array(list(tokens), pa.string()))))
    t = pa.concat_tables(parts)
    t = t.append_column("seq", pa.array(np.arange(t.num_rows), pa.int64()))
    out = {}
    for aid in tokens:
        s = t.filter(pc.equal(t["asset_id"], aid)).sort_by([("timestamp", "ascending"), ("seq", "ascending")])
        V = s["timestamp"].cast(pa.int64()).to_pylist(); ET = s["event_type"].to_pylist()
        B = s["bids"].to_pylist(); A = s["asks"].to_pylist(); P = s["price"].to_pylist(); S = s["size"].to_pylist()
        SD = s["side"].to_pylist(); BB = s["best_bid"].to_pylist(); BA = s["best_ask"].to_pylist()
        bids = asks = None
        msgs = []          # (V, kind, pruned_ask_prices, venue_best_ask)
        pruned = set(); n = len(V)
        for i in range(n):
            et = ET[i]
            if et == "book":
                bids = {float(p): float(z) for p, z in json.loads(B[i] or "[]")}
                asks = {float(p): float(z) for p, z in json.loads(A[i] or "[]")}
            elif et == "price_change":
                if bids is None: continue
                p, z = float(P[i]), float(S[i])
                book = bids if SD[i] == "BUY" else asks
                if z <= 0: book.pop(p, None)
                else: book[p] = z
                if BB[i] is not None and BA[i] is not None:
                    vb, va = float(BB[i]), float(BA[i])
                    for q in [q for q in bids if q > vb + 1e-12]: del bids[q]
                    for q in [q for q in asks if q < va - 1e-12]: del asks[q]; pruned.add(round(q, 4))
            else:
                continue
            if i + 1 < n and V[i + 1] == V[i] and ET[i + 1] == et:
                continue
            msgs.append((V[i], et, pruned, float(BA[i]) if et == "price_change" and BA[i] is not None else None))
            pruned = set()
        out[aid] = msgs
    return out


def poly_prints(folder):
    t = pq.read_table(f"{folder}/trades.parquet", columns=["timestamp", "market"])
    d = defaultdict(list)
    for ts, m in zip(t["timestamp"].cast(pa.int64()).to_pylist(), t["market"].to_pylist()):
        d[m].append(ts)
    return {m: sorted(v) for m, v in d.items()}


# ------------------------------------------------------------- Kalshi raw rows (same row times as build_books)
def kalshi_market_rows(folder, markets):
    files = sorted(glob.glob(f"{folder}/orderbook/*.parquet"))
    cols = ["timestamp_received", "timestamp", "market_ticker", "event_type", "yes_bids", "no_bids", "price", "delta", "side"]
    per = defaultdict(list)
    for f in files:
        t = pq.read_table(f, columns=cols)
        for m in markets:
            sub = t.filter(pc.equal(t["market_ticker"], m))
            if sub.num_rows: per[m].append(sub)
    out = {}
    for m in markets:
        t = pa.concat_tables(per[m])
        R = t["timestamp_received"].cast(pa.int64()).to_pylist(); V = t["timestamp"].cast(pa.int64()).to_pylist()
        ET = t["event_type"].to_pylist(); YB = t["yes_bids"].to_pylist(); NB = t["no_bids"].to_pylist()
        PR = t["price"].to_pylist(); DL = t["delta"].to_pylist(); SD = t["side"].to_pylist()
        rows = []          # (row_time_on_book_clock, is_snapshot, yes_asks, no_asks)
        tv = -1; last_r = None; started = False
        for i in range(len(R)):
            if ET[i] == "orderbook_snapshot":
                ya = {round(1 - float(x["1"]), 4): float(x["2"]) for x in NB[i]}
                na = {round(1 - float(x["1"]), 4): float(x["2"]) for x in YB[i]}
                if not started or (last_r is not None and R[i] - last_r > 60_000):
                    started = True; tv = max(tv, R[i])
                rows.append((tv, True, ya, na, R[i]))
            else:
                if started:
                    tv = max(tv, V[i] // 1000 if V[i] is not None else R[i])
                rows.append((tv, False, None, None, R[i], (SD[i], round(float(PR[i]), 4), float(DL[i]))))
            last_r = R[i]
        out[m] = rows
    return out


def kalshi_check_levels(rows, times, m, taken, outcome):
    """Level-wise variant: a snapshot is compared at a taken level when no delta that could change that level
    (the opposite-side bid at 1-price, or a new same-side bid that would cross it) lies in between."""
    j = bisect.bisect_right(times, m) - 1
    sb = j
    while sb >= 0 and not rows[sb][1]: sb -= 1
    sa = j + 1
    while sa < len(rows) and not rows[sa][1]: sa += 1
    opp = "no" if outcome == "YES" else "yes"; same = "yes" if outcome == "YES" else "no"
    def touched(lo, hi, a):
        for k in range(lo, hi):
            r = rows[k]
            if r[1]: continue
            sd, p, d = r[5]
            if sd == opp and abs(p - round(1 - a, 4)) < 1e-9: return True
            if sd == same and d > 0 and p >= a - 1e-9: return True
        return False
    verdicts = []
    for p, z in taken:
        a = round(float(p), 4); checks = []
        if sb >= 0 and not touched(sb + 1, j + 1, a): checks.append(("before", rows[sb]))
        if sa < len(rows) and not touched(j + 1, sa, a): checks.append(("after", rows[sa]))
        if not checks: verdicts.append(("unknown", f"{p}: no untouched snapshot")); continue
        bad = [f"{sd} snapshot {p} has {(r[2] if outcome == 'YES' else r[3]).get(a, 0.0):g}, took {z}"
               for sd, r in checks if (r[2] if outcome == "YES" else r[3]).get(a, 0.0) + 1e-6 < float(z)]
        verdicts.append(("mismatched", "; ".join(bad)) if bad else ("ok", f"{p}: " + "+".join(sd for sd, _ in checks)))
    ks = [v for v, _ in verdicts]
    v = "mismatched" if "mismatched" in ks else ("unknown" if "unknown" in ks else "ok")
    return v, "; ".join(d for _, d in verdicts)


def kalshi_check(rows, times, m, taken, outcome):
    """taken: [(price, size)]. Returns (verdict, detail)."""
    j = bisect.bisect_right(times, m) - 1
    res = []
    # before
    s = j
    while s >= 0 and not rows[s][1]: s -= 1
    if s >= 0 and all(rows[k][1] for k in range(s, j + 1)):
        res.append(("before", rows[s]))
    s = j + 1
    while s < len(rows) and not rows[s][1]: s += 1
    if s < len(rows) and all(rows[k][1] for k in range(j + 1, s + 1)):
        res.append(("after", rows[s]))
    if not res:
        return "unknown", "no snapshot without a delta in between"
    bad = []
    for side, r in res:
        lad = r[2] if outcome == "YES" else r[3]
        for p, z in taken:
            have = lad.get(round(float(p), 4), 0.0)
            if have + 1e-6 < float(z):
                bad.append(f"{side} snapshot: {p} has {have:g}, took {z}")
    if bad:
        return "mismatched", "; ".join(bad)
    return "ok", "+".join(side for side, _ in res)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run"); ap.add_argument("books"); ap.add_argument("pairs"); ap.add_argument("fees"); ap.add_argument("data")
    ap.add_argument("--seed", type=int, default=4011); ap.add_argument("--match", default="yes")
    ap.add_argument("--suspect", action="store_true", help="audit only episodes with net edge > 5 cents lasting > 60 s; writes audit_suspect.*")
    a = ap.parse_args()
    pairs = json.load(open(a.pairs)); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
    pairs = [p for p in pairs if p["rules_match"] in set(a.match.split(","))]
    hedges = replay.hedges_from_pairs(pairs)
    hmap = {(h.pair_id, h.name): h for h in hedges}
    fees = json.load(open(a.fees))
    quote = replay.executable_quote(replay.fee_functions(fees, hedges), min_profit=D("0"))
    idx = json.load(open(f"{a.books}/books_index.json"))["index"]
    contracts = {json.loads(l)["id"]: json.loads(l) for l in open(f"{a.data}/contracts.jsonl")}

    eps = list(csv.DictReader(open(f"{a.run}/episodes_executable.csv")))
    head = [e for e in eps if float(e["duration_s"]) >= 1.0]
    tag = ""
    if a.suspect:
        head = [e for e in head if float(e["best_net_cents_per_contract"]) > 5 and float(e["duration_s"]) > 60]; tag = "_suspect"
    if a.suspect:
        chosen, how = head, f"all {len(head)} episodes with a net edge above 5 cents lasting more than 60 s"
    elif len(head) <= 300:
        chosen, how = head, f"all {len(head)} headline episodes"
    else:
        srt = sorted(head, key=lambda e: -float(e["best_net_profit"]))
        top, rest = srt[:100], srt[100:]
        rnd = random.Random(a.seed).sample(rest, 200)
        chosen, how = top + rnd, f"the 100 with the largest net profit plus 200 drawn at random from the other {len(rest)} (random.Random({a.seed}).sample)"

    need_k, need_p = defaultdict(set), defaultdict(set)
    for e in chosen:
        for v, mk, o in hmap[(e["pair_id"], e["hedge"])].legs:
            c = contracts[mk]
            if v == "KALSHI": need_k[f"{a.data}/kalshi/{c['series_ref']}"].add(mk)
            else: need_p[f"{a.data}/polymarket/{c['event_ref']}"].add(c["tokens"][o])
    print("reading raw:", sum(map(len, need_k.values())), "Kalshi markets,", sum(map(len, need_p.values())), "Polymarket tokens", flush=True)
    krows, ktimes = {}, {}
    for f, ms in need_k.items():
        for m, rows in kalshi_market_rows(f, ms).items():
            krows[m] = rows; ktimes[m] = [r[0] for r in rows]
    pmsg, pprint = {}, {}
    for f, toks in need_p.items():
        pmsg.update(poly_token_messages(f, toks)); pprint.update(poly_prints(f))
    books = {}

    def book(key):
        if key not in books: books[key] = Book(idx["|".join(key)])
        return books[key]

    out_rows = []; verdicts = Counter(); verdicts_l = Counter(); strict = Counter()
    for e in chosen:
        h = hmap[(e["pair_id"], e["hedge"])]
        legv, detail, strict_stale = [], [], False
        for label, m in (("start", int(e["start_ms"])), ("best", replay.datetime.fromisoformat(e["best_utc"].replace("Z", "+00:00")).timestamp() * 1000)):
            m = int(round(m))
            vals = [book(k).at(m) for k in h.legs]
            q = quote(h, vals)
            if q is None:
                legv.append(("unknown", "unknown")); detail.append(f"{label}: quote not reproduced"); continue
            for n, (v, mk, o) in enumerate(h.legs):
                taken = [(p, z) for p, z in q["fills"][n]]
                if v == "KALSHI":
                    vd, dt = kalshi_check(krows[mk], ktimes[mk], m, taken, o)
                    lv, ldt = kalshi_check_levels(krows[mk], ktimes[mk], m, taken, o)
                    legv.append(("mismatched (KALSHI)" if vd == "mismatched" else vd, "mismatched (KALSHI)" if lv == "mismatched" else lv))
                    detail.append(f"{label} K {mk} {o}: {vd} {dt} / level-wise {lv} {ldt}")
                else:
                    tok = contracts[mk]["tokens"][o]; msgs = pmsg[tok]
                    mt = [x[0] for x in msgs]
                    j = bisect.bisect_right(mt, m)
                    nxt = next((x for x in msgs[j:] if x[1] == "price_change"), None)
                    prv = next((x for x in reversed(msgs[:j]) if x[1] == "price_change"), None)
                    used = {round(float(p), 4) for p, _ in taken}
                    hit = sorted(used & nxt[2]) if nxt else []
                    best_ask = float(json.loads(vals[n])[0][0])
                    info = f"best {best_ask:g} vs venue prev {prv[3] if prv else None} next {nxt[3] if nxt else None}"
                    if hit:
                        strict_stale = True
                        pr = pprint.get(mk, [])
                        t_prev = prv[0] if prv else -1
                        k = bisect.bisect_right(pr, t_prev)
                        first_print = pr[k] if k < len(pr) and pr[k] <= nxt[0] else None
                        gone_by_m = first_print is None or first_print <= m
                        vd = "stale (POLYMARKET)" if gone_by_m else "ok"
                        detail.append(f"{label} P {mk[:10]} {o}: pruned at next price_change {hit}; first print after prev change {first_print}; {vd}; {info}")
                    else:
                        vd = "ok"; detail.append(f"{label} P {mk[:10]} {o}: ok; {info}")
                    legv.append((vd, vd))
        def combine(kinds):
            if "stale (POLYMARKET)" in kinds: return "stale (POLYMARKET)"
            if "mismatched (KALSHI)" in kinds: return "mismatched (KALSHI)"
            if "unknown" in kinds: return "unknown"
            return "confirmed"
        v = combine([x[0] for x in legv]); vl = combine([x[1] for x in legv])
        verdicts[v] += 1; verdicts_l[vl] += 1; strict["pruned at next price_change (strict)"] += strict_stale
        out_rows.append({"pair_id": e["pair_id"], "hedge": e["hedge"], "start_utc": e["start_utc"], "best_utc": e["best_utc"],
                         "duration_s": e["duration_s"], "best_net_profit": e["best_net_profit"], "verdict": v, "verdict_levelwise": vl,
                         "pm_pruned_next_strict": strict_stale, "detail": " | ".join(detail)})
    with open(f"{a.run}/audit{tag}.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys())); w.writeheader(); w.writerows(out_rows)

    # headline twice: all episodes, and confirmed ones only (rebuilt as replay.Episode for replay.summarize)
    def as_ep(e):
        def q(p):
            return {"q": D(e[f"{p}_q"]), "net_profit": D(e[f"{p}_net_profit"]), "outlay": D(e[f"{p}_outlay"])}
        best_ms = int(round(replay.datetime.fromisoformat(e["best_utc"].replace("Z", "+00:00")).timestamp() * 1000))
        return replay.Episode(hmap[(e["pair_id"], e["hedge"])], int(e["start_ms"]), q("first"), q("best"), best_ms,
                              int(e["end_ms"]), e["end_reason"])
    conf_keys = {(r["pair_id"], r["hedge"], r["start_utc"]) for r in out_rows if r["verdict"] == "confirmed"}
    conf_keys_l = {(r["pair_id"], r["hedge"], r["start_utc"]) for r in out_rows if r["verdict_levelwise"] == "confirmed"}
    all_eps = [as_ep(e) for e in eps]
    conf_eps = [as_ep(e) for e in eps if (e["pair_id"], e["hedge"], e["start_utc"]) in conf_keys]
    conf_eps_l = [as_ep(e) for e in eps if (e["pair_id"], e["hedge"], e["start_utc"]) in conf_keys_l]
    def top_of(ce):
        if not ce: return None
        tb = max(ce, key=lambda x: x.best["net_profit"])
        qq = quote(tb.hedge, [book(k).at(tb.best_ms) for k in tb.hedge.legs])
        return replay.cases([replay.Episode(tb.hedge, tb.start_ms, tb.first, qq, tb.best_ms, tb.end_ms, tb.end_reason)], top=1)
    top = None
    if False:
        tb = max(conf_eps, key=lambda x: x.best["net_profit"])
        vals = [book(k).at(tb.best_ms) for k in tb.hedge.legs]
        qq = quote(tb.hedge, vals)
        top = replay.cases([replay.Episode(tb.hedge, tb.start_ms, tb.first, qq, tb.best_ms, tb.end_ms, tb.end_reason)], top=1)
    summ = {"audited": len(chosen), "how_chosen": how, "verdicts": dict(verdicts), "verdicts_levelwise": dict(verdicts_l), **strict,
            "all_episodes": replay.summarize(all_eps), "confirmed_only": replay.summarize(conf_eps), "confirmed_levelwise_only": replay.summarize(conf_eps_l),
            "confirmed_note": "confirmed_only covers audited episodes with verdict confirmed" + ("" if len(chosen) == len(head) else " (a sample: not all headline episodes were audited)"),
            "top_case_confirmed": top_of(conf_eps), "top_case_confirmed_levelwise": top_of(conf_eps_l)}
    json.dump(summ, open(f"{a.run}/audit{tag}_summary.json", "w"), indent=1, default=str)
    print(json.dumps({k: summ[k] for k in ("audited", "how_chosen", "verdicts", "verdicts_levelwise")}, indent=1))


if __name__ == "__main__":
    main()
