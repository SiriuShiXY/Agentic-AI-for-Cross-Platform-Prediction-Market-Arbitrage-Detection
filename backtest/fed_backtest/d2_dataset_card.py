"""D2: change-only update frequency, Kalshi snapshot cadence, partial-window contracts. Raw parquet, read-only.
Writes review/dataset_card_d2.json."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import glob, json, os, sys
import numpy as np, pyarrow as pa, pyarrow.parquet as pq

ROOT = FED; B = WORK
sys.path.insert(0, str(REPO_ROOT / "backtest" / "fed_replay"))
import replay  # noqa: E402

contracts = [json.loads(l) for l in open(f"{ROOT}/contracts.jsonl")]
tok2mkt = {}
for c in contracts:
    if c["venue"] == "POLYMARKET":
        toks = c["tokens"] if isinstance(c["tokens"], dict) else json.loads(c["tokens"].replace("'", '"'))
        for t in toks.values(): tok2mkt[t] = c["id"]
pairs = json.load(open(f"{B}/out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
legs = {k for h in replay.hedges_from_pairs([p for p in pairs if p["rules_match"] == "yes"]) for k in h.legs}
paired = {"KALSHI": {m for v, m, _ in legs if v == "KALSHI"},
          "POLYMARKET": {t for t, m in tok2mkt.items() if m in {m for v, m, _ in legs if v == "POLYMARKET"}}}

def q(a, ps): return {k: float(np.percentile(np.asarray(a, float), p)) for k, p in ps} if len(a) else None
P5 = [("min", 0), ("p10", 10), ("median", 50), ("p90", 90), ("max", 100)]
P3 = [("p10", 10), ("median", 50), ("p90", 90)]
def iso(us): return np.datetime_as_string(np.datetime64(int(us), "us"), unit="ms") + "Z"

def scan(venue):
    if venue == "KALSHI":
        files = sorted(glob.glob(f"{ROOT}/kalshi/*/orderbook/*.parquet")); kcol = "market_ticker"; chg = "orderbook_delta"; vmul = 1
    else:
        files = sorted(glob.glob(f"{ROOT}/polymarket/*/orderbook/*.parquet")); kcol = "asset_id"; chg = "price_change"; vmul = 1000
    names = {}; CC, CT, SC, SR = [], [], [], []; first, last = {}, {}; nchg = 0
    for f in files:
        t = pq.read_table(f, columns=[kcol, "event_type", "timestamp", "timestamp_received"])
        k = t[kcol].dictionary_encode().combine_chunks()
        dmap = np.array([names.setdefault(x, len(names)) for x in k.dictionary.to_pylist()], np.int64)
        codes = dmap[k.indices.to_numpy()]
        et = t["event_type"].to_numpy(zero_copy_only=False)
        recv = t["timestamp_received"].cast(pa.int64()).to_numpy() * 1000
        vts = t["timestamp"].cast(pa.int64()).fill_null(-1).to_numpy() * vmul
        ch = (et == chg) & (vts >= 0); nchg += int((et == chg).sum())
        CC.append(codes[ch]); CT.append(vts[ch])
        sn = et == ("orderbook_snapshot" if venue == "KALSHI" else "book")
        SC.append(codes[sn]); SR.append(recv[sn])
        for c in np.unique(codes):
            m = codes == c; lo, hi = recv[m].min(), recv[m].max()
            first[c] = min(first.get(c, lo), lo); last[c] = max(last.get(c, hi), hi)
    inv = {v: k for k, v in names.items()}
    key = np.unique((np.concatenate(CC) << 52) | np.concatenate(CT)); cc = key >> 52; ct = key & ((1 << 52) - 1)
    bounds = np.flatnonzero(np.diff(cc)) + 1
    per_n, per_med = {}, {}
    for s, e in zip(np.r_[0, bounds], np.r_[bounds, len(cc)]):
        c = int(cc[s]); per_n[c] = e - s
        g = np.diff(ct[s:e]) / 1e6; g = g[g <= 900]
        if len(g): per_med[c] = float(np.median(g))
    allc = list(names.values()); counts = [per_n.get(c, 0) for c in allc]
    a = [per_med[c] for c in allc if per_n.get(c, 0) >= 100 and c in per_med]
    b = [per_med[c] for c in allc if inv[c] in paired[venue] and c in per_med]
    vfirst, vlast = min(first.values()), max(last.values())
    out = {"change_rows": nchg, "change_moments": int(len(key)),
           "contracts_with_book_rows": len(allc),
           "change_moments_per_contract_all": q(counts, P5),
           "contracts_with_fewer_than_100_change_moments": sum(1 for x in counts if x < 100),
           "contracts_with_no_change_moment": sum(1 for x in counts if x == 0),
           "per_contract_median_gap_s_a_ge_100_change_moments": {"n": len(a), **(q(a, P3) or {})},
           "per_contract_median_gap_s_b_paired": {"n": len(b), "of_paired_contracts_with_book_rows": sum(1 for c in allc if inv[c] in paired[venue]), **(q(b, P3) or {})},
           "partial_window": {"venue_first_book_row_recv_utc": iso(vfirst), "venue_last_book_row_recv_utc": iso(vlast),
                              "first_row_more_than_24h_after_venue_first": sum(1 for c in allc if first[c] - vfirst > 24 * 3600e6),
                              "last_row_more_than_24h_before_venue_last": sum(1 for c in allc if vlast - last[c] > 24 * 3600e6),
                              "either": sum(1 for c in allc if first[c] - vfirst > 24 * 3600e6 or vlast - last[c] > 24 * 3600e6)}}
    if venue == "KALSHI":
        key = np.unique((np.concatenate(SC) << 52) | np.concatenate(SR)); sc = key >> 52; st = key & ((1 << 52) - 1)
        bounds = np.flatnonzero(np.diff(sc)) + 1
        per_msgs, gaps = [], []
        for s, e in zip(np.r_[0, bounds], np.r_[bounds, len(sc)]):
            per_msgs.append(e - s); gaps.append(np.diff(st[s:e]) / 1e6)
        g = np.concatenate(gaps)
        per_t_med = [float(np.median(x)) for x in gaps if len(x)]
        out["kalshi_snapshots"] = {
            "messages_per_ticker": q(per_msgs, P5), "tickers": len(per_msgs),
            "pooled_gap_s": {**q(g, [("p10", 10), ("median", 50), ("p90", 90), ("p99", 99), ("max", 100)]), "n": int(len(g)),
                             "share_gt_900s": float(np.mean(g > 900)), "share_le_200s": float(np.mean(g <= 200)),
                             "sum_of_gaps_le_200s_hours_per_ticker_median": float(np.median([x[x <= 200].sum() / 3600 for x in gaps])),
                             "sum_of_gaps_gt_900s_hours_per_ticker_median": float(np.median([x[x > 900].sum() / 3600 for x in gaps]))},
            "per_ticker_median_gap_s": q(per_t_med, P3),
            "definition": "snapshot message = distinct (market_ticker, timestamp_received) among orderbook_snapshot rows; gaps between consecutive messages of one ticker, pooled over tickers"}
    return out

card = {"generated_by": "code/d2_dataset_card.py", "raw_root": ROOT,
        "definitions": {
            "change_row": "KALSHI orderbook_delta rows; POLYMARKET price_change rows (book and tick_size_change rows excluded)",
            "change_moment": "distinct (contract, venue timestamp) among change rows; contract = KALSHI market_ticker / POLYMARKET asset_id (outcome token); KALSHI venue timestamp in us, POLYMARKET in ms",
            "per_contract_median_gap": "per contract, median seconds between consecutive change moments, gaps > 900 s left out; contracts with no gap left are not in n",
            "a": "contracts with at least 100 change moments",
            "b": "paired markets as in D1: legs of hedges of pairs with rules_match = yes in out_b/pairs.json; POLYMARKET both tokens",
            "change_moments_per_contract_all": "over every contract with any book row, including those with 0 change moments",
            "partial_window": "first/last book row of any kind per contract by timestamp_received, compared with the venue's first/last book row"},
        "venues": {v: scan(v) for v in ("KALSHI", "POLYMARKET")}}
s = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
open(f"{B}/review/dataset_card_d2.json", "w", encoding="utf-8").write(s)
print(s)
