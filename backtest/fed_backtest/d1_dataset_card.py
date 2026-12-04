"""D1: dataset card from the raw parquet files in /Volumes/T7/data/Fed (read-only). Writes review/dataset_card.json."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import glob, json, os, sys
from collections import Counter
import numpy as np, pandas as pd
import pyarrow as pa, pyarrow.parquet as pq, pyarrow.compute as pc

ROOT = FED; B = WORK
sys.path.insert(0, str(REPO_ROOT / "backtest" / "fed_replay"))
import replay  # noqa: E402  (only for the legs of the pairs)

def iso_us(us): return pd.Timestamp(int(us), unit="us", tz="UTC").isoformat().replace("+00:00", "Z")
def pct(a, q): return float(np.percentile(np.asarray(a, float), q)) if len(a) else None
def dist(a): return {"n": len(a), "p10": pct(a, 10), "median": pct(a, 50), "p90": pct(a, 90)} if len(a) else {"n": 0}
def dist_depth(a): return {"n": len(a), "median": pct(a, 50), "p90": pct(a, 90), "max": int(np.max(a)) if len(a) else None,
                           "most_common_counts": [[int(k), int(v)] for k, v in Counter(np.asarray(a).tolist()).most_common(5)]} if len(a) else {"n": 0}

# ---------------------------------------------------------------- contracts, rules, pairs
contracts = [json.loads(l) for l in open(f"{ROOT}/contracts.jsonl")]
crules = {c["id"]: bool((c.get("rules") or "").strip()) for c in contracts}
tok2mkt = {}
for c in contracts:
    if c["venue"] == "POLYMARKET":
        toks = c["tokens"] if isinstance(c["tokens"], dict) else json.loads(c["tokens"].replace("'", '"'))
        for t in toks.values(): tok2mkt[t] = c["id"]
pairs = json.load(open(f"{B}/out_b/pairs.json")); pairs = pairs["pairs"] if isinstance(pairs, dict) else pairs
pairs = [p for p in pairs if p["rules_match"] == "yes"]
legs = {k for h in replay.hedges_from_pairs(pairs) for k in h.legs}
paired_k = {m for v, m, _ in legs if v == "KALSHI"}
paired_pm = {m for v, m, _ in legs if v == "POLYMARKET"}
paired_ptok = {t for t, m in tok2mkt.items() if m in paired_pm}

def resolution(vals_us):
    v = vals_us[vals_us != 0] if len(vals_us) else vals_us
    sub_ms = int(np.count_nonzero(v % 1000)); sub_s = int(np.count_nonzero(v % 1_000_000))
    unit = "microseconds" if sub_ms else ("ms" if sub_s else "s")
    return {"smallest_nonzero_unit": unit, "values": int(len(v)), "values_with_nonzero_sub_ms_part": sub_ms, "values_with_nonzero_sub_second_part": sub_s}

def silences(recv_us):
    t = np.unique(recv_us); g = np.diff(t); i = int(np.argmax(g))
    first, last = int(t[0]), int(t[-1])
    long900 = g[g > 900e6]
    return ({"gt_60s": int(np.count_nonzero(g > 60e6)), "gt_900s": int(len(long900)),
             "longest_s": float(g[i] / 1e6), "longest_starts_utc": iso_us(t[i]), "longest_ends_utc": iso_us(t[i + 1])},
            (last - first - float(long900.sum())) / 1e6, first, last)

def per_contract_gaps(codes, ts_us, keep_codes=None, min_moments=None, cap_s=900):
    """codes/ts sorted by (code, ts), unique. Median gap per contract, gaps > cap_s left out."""
    out = {}
    bounds = np.flatnonzero(np.diff(codes)) + 1
    for s, e in zip(np.r_[0, bounds], np.r_[bounds, len(codes)]):
        c = int(codes[s]); n = e - s
        if keep_codes is not None and c not in keep_codes: continue
        if min_moments is not None and n < min_moments: continue
        g = np.diff(ts_us[s:e]) / 1e6
        if cap_s is not None: g = g[g <= cap_s]
        if len(g): out[c] = float(np.median(g))
    return out

def uniq_sorted(codes, ts):
    key = (codes.astype(np.int64) << 52) | ts.astype(np.int64)
    key = np.unique(key)
    return (key >> 52).astype(np.int64), key & ((1 << 52) - 1)

card = {"generated_by": "code/d1_dataset_card.py", "raw_root": ROOT,
        "paired_markets_b": {"definition": "markets that are legs of a hedge of a pair with rules_match = yes in out_b/pairs.json (replay.hedges_from_pairs); for POLYMARKET both outcome tokens of each such market",
                             "KALSHI_markets": len(paired_k), "POLYMARKET_markets": len(paired_pm), "POLYMARKET_tokens": len(paired_ptok)},
        "venues": {}}

# ---------------------------------------------------------------- KALSHI
def kalshi():
    files = sorted(glob.glob(f"{ROOT}/kalshi/*/orderbook/*.parquet")); tfiles = sorted(glob.glob(f"{ROOT}/kalshi/*/trades.parquet"))
    names = {}; C, T, R = [], [], []         # update moments (code, venue-or-recv us), all recv us
    SC, ST = [], []                          # snapshot messages (code, recv us)
    n_snap = n_delta = 0; vts_all = []; recv_res = []; n_delta_no_vts = [0]
    depth = {"a": {"yes_bids": [], "no_bids": []}, "b": {"yes_bids": [], "no_bids": []}}
    best_b = {"yes_bids": [], "no_bids": []}
    for f in files:
        t = pq.read_table(f)
        tick = t["market_ticker"].to_numpy(zero_copy_only=False)
        codes = np.array([names.setdefault(x, len(names)) for x in tick], np.int64)
        recv = t["timestamp_received"].cast(pa.int64()).to_numpy() * 1000
        vts = t["timestamp"].cast(pa.int64()).fill_null(-1).to_numpy()
        snap = (t["event_type"].to_numpy(zero_copy_only=False) == "orderbook_snapshot")
        n_snap += int(snap.sum()); n_delta += int((~snap).sum())
        nov = (~snap) & (vts < 0); n_delta_no_vts[0] += int(nov.sum())
        vts_all.append(vts[(~snap) & (vts >= 0)]); recv_res.append(recv)
        when = np.where(snap | nov, recv, vts)
        C.append(codes); T.append(when); R.append(recv); SC.append(codes[snap]); ST.append(recv[snap])
        st = t.filter(pa.array(snap))
        sc = codes[snap]; sk = tick[snap]
        for side in ("yes_bids", "no_bids"):
            col = st[side].combine_chunks()
            flat = pc.list_flatten(col); par = pc.list_parent_indices(col).to_numpy()
            sz = flat.field("2").cast(pa.float64()).to_numpy(); pr = flat.field("1").cast(pa.float64()).to_numpy()
            nz = sz > 0
            cnt = np.bincount(par[nz], minlength=len(sk))
            depth["a"][side].append(cnt)
            inb = np.array([k in paired_k for k in sk], bool)
            depth["b"][side].append(cnt[inb])
            df = pd.DataFrame({"p": par[nz], "price": pr[nz], "size": sz[nz]})
            df = df[inb[df["p"].to_numpy()]] if len(df) else df
            if len(df):
                top = df.sort_values(["p", "price"]).groupby("p").tail(1)       # highest bid price
                best_b[side].append(top["size"].to_numpy())
        print("K", os.path.basename(os.path.dirname(os.path.dirname(f))), os.path.basename(f), flush=True)
    inv = {v: k for k, v in names.items()}
    C = np.concatenate(C); T = np.concatenate(T); R = np.concatenate(R)
    uc, ut = uniq_sorted(C, T)
    sil, rec_s, first_r, last_r = silences(R)
    vts_all = np.concatenate(vts_all)
    a_codes = None
    gaps_a = per_contract_gaps(uc, ut, min_moments=100)
    keep_b = {c for c, k in inv.items() if k in paired_k}
    gaps_b = per_contract_gaps(uc, ut, keep_codes=keep_b)
    sc, stt = uniq_sorted(np.concatenate(SC), np.concatenate(ST))
    snapgap = per_contract_gaps(sc, stt, cap_s=None)
    trows = sum(pq.ParquetFile(f).metadata.num_rows for f in tfiles)
    dA = {s: np.concatenate(v) for s, v in depth["a"].items()}; dB = {s: np.concatenate(v) for s, v in depth["b"].items()}
    return {
        "files": {"orderbook": len(files), "trades": len(tfiles), "total": len(files) + len(tfiles),
                  "bytes_orderbook": sum(os.path.getsize(f) for f in files), "bytes_trades": sum(os.path.getsize(f) for f in tfiles),
                  "bytes_total": sum(os.path.getsize(f) for f in files + tfiles)},
        "book_rows_venue_timestamp_utc": {"first": iso_us(vts_all.min()), "last": iso_us(vts_all.max()),
                                          "note": "KALSHI snapshot rows carry no venue timestamp; first/last are over delta rows"},
        "book_rows_receive_timestamp_utc": {"first": iso_us(first_r), "last": iso_us(last_r)},
        "rows": {"snapshot_rows": n_snap, "snapshot_messages": int(len(sc)), "delta_rows": n_delta, "trade_rows": trows,
                 "delta_rows_without_venue_timestamp": n_delta_no_vts[0], "snapshot_messages_definition": "distinct (market_ticker, timestamp_received) among orderbook_snapshot rows (each snapshot row holds one market's whole book)"},
        "contracts": {"market_tickers_with_book_rows": len(names),
                      "with_nonempty_rules": sum(1 for k in names if crules.get(k)),
                      "rules_fields": "contracts.jsonl field 'rules' (built from the Kalshi API fields rules_primary and rules_secondary)"},
        "timestamp_resolution": {"venue_timestamp_delta_rows": resolution(vts_all), "receive_timestamp_book_rows": resolution(np.concatenate(recv_res))},
        "update_frequency": {
            "update_moment_definition": "distinct (market_ticker, time) with any book row; time = venue timestamp (us) for delta rows and timestamp_received for snapshot rows, which have no venue timestamp",
            "update_moments": int(len(uc)),
            "hours_recorded": rec_s / 3600, "hours_recorded_definition": "last minus first book-row receive time, less venue-wide silences longer than 900 s",
            "update_moments_per_second": len(uc) / rec_s,
            "per_contract_median_gap_s_definition": "per contract, median of seconds between consecutive update moments, gaps > 900 s left out",
            "per_contract_median_gap_s_a_contracts_ge_100_moments": dist(list(gaps_a.values())),
            "per_contract_median_gap_s_b_paired_markets": dist(list(gaps_b.values())),
            "per_contract_median_gap_between_snapshots_s": dist(list(snapgap.values())),
            "snapshot_gap_definition": "per contract, median seconds between consecutive snapshot messages (timestamp_received), no gap left out"},
        "depth": {"definition": "orderbook_snapshot rows: number of price levels with size > 0 per side (yes_bids, no_bids); every snapshot row counted",
                  "a_all_contracts": {s: dist_depth(v) for s, v in dA.items()},
                  "b_paired_markets": {s: dist_depth(v) for s, v in dB.items()},
                  "b_median_size_at_best_level": {s: (float(np.median(np.concatenate(v))) if v else None) for s, v in best_b.items()},
                  "best_level_definition": "highest-priced bid with size > 0 (a NO bid at p is a YES offer at 1-p)"},
        "silences": {**sil, "definition": "venue-wide stretches between consecutive distinct timestamp_received values of book rows (any contract)"},
    }

# ---------------------------------------------------------------- POLYMARKET
def polymarket():
    files = sorted(glob.glob(f"{ROOT}/polymarket/*/orderbook/*.parquet")); tfiles = sorted(glob.glob(f"{ROOT}/polymarket/*/trades.parquet"))
    names = {}; mkts = set(); C, T, R, V = [], [], [], []; SC, ST = [], []
    kinds = Counter(); depth = {"a": {"bids": [], "asks": []}, "b": {"bids": [], "asks": []}}; best_b = {"bids": [], "asks": []}
    for f in files:
        t = pq.read_table(f, columns=["timestamp_received", "timestamp", "market", "event_type", "asset_id"])
        aid = t["asset_id"].dictionary_encode().combine_chunks()
        dmap = np.array([names.setdefault(x, len(names)) for x in aid.dictionary.to_pylist()], np.int64)
        codes = dmap[aid.indices.to_numpy()]
        mkts.update(pc.unique(t["market"]).to_pylist())
        recv = t["timestamp_received"].cast(pa.int64()).to_numpy() * 1000
        vts = t["timestamp"].cast(pa.int64()).to_numpy() * 1000
        et = t["event_type"].to_numpy(zero_copy_only=False)
        kinds.update(Counter(et.tolist()))
        C.append(codes); T.append(vts); R.append(recv); V.append(vts)
        isb = et == "book"
        SC.append(codes[isb]); ST.append(vts[isb])
        if isb.any():
            bt = pq.read_table(f, columns=["event_type", "asset_id", "bids", "asks"]).filter(pa.array(isb))
            for a, bj, aj in zip(bt["asset_id"].to_pylist(), bt["bids"].to_pylist(), bt["asks"].to_pylist()):
                inb = a in paired_ptok
                for side, js in (("bids", bj), ("asks", aj)):
                    lv = [(float(p), float(z)) for p, z in json.loads(js or "[]") if float(z) > 0]
                    depth["a"][side].append(len(lv))
                    if inb:
                        depth["b"][side].append(len(lv))
                        if lv: best_b[side].append((max(lv) if side == "bids" else min(lv))[1])
        print("P", os.path.basename(os.path.dirname(os.path.dirname(f))), os.path.basename(f), flush=True)
    inv = {v: k for k, v in names.items()}
    C = np.concatenate(C); T = np.concatenate(T); R = np.concatenate(R); V = np.concatenate(V)
    uc, ut = uniq_sorted(C, T)
    sil, rec_s, first_r, last_r = silences(R)
    gaps_a = per_contract_gaps(uc, ut, min_moments=100)
    gaps_b = per_contract_gaps(uc, ut, keep_codes={c for c, k in inv.items() if k in paired_ptok})
    sc, stt = uniq_sorted(np.concatenate(SC), np.concatenate(ST))
    snapgap = per_contract_gaps(sc, stt, cap_s=None)
    trows = sum(pq.ParquetFile(f).metadata.num_rows for f in tfiles)
    toks_with_rules = sum(1 for k in names if crules.get(tok2mkt.get(k)))
    return {
        "files": {"orderbook": len(files), "trades": len(tfiles), "total": len(files) + len(tfiles),
                  "bytes_orderbook": sum(os.path.getsize(f) for f in files), "bytes_trades": sum(os.path.getsize(f) for f in tfiles),
                  "bytes_total": sum(os.path.getsize(f) for f in files + tfiles)},
        "book_rows_venue_timestamp_utc": {"first": iso_us(V.min()), "last": iso_us(V.max())},
        "book_rows_receive_timestamp_utc": {"first": iso_us(first_r), "last": iso_us(last_r)},
        "rows": {"book_snapshot_rows": kinds.get("book", 0), "book_snapshot_messages": int(len(sc)), "price_change_rows": kinds.get("price_change", 0),
                 "tick_size_change_rows": kinds.get("tick_size_change", 0), "other_event_types": {k: v for k, v in kinds.items() if k not in ("book", "price_change", "tick_size_change")},
                 "trade_rows": trows,
                 "book_snapshot_messages_definition": "distinct (asset_id, venue timestamp) among 'book' rows (each book row holds one token's whole book)"},
        "contracts": {"markets_condition_ids_with_book_rows": len(mkts), "outcome_tokens_with_book_rows": len(names),
                      "markets_with_nonempty_rules": sum(1 for m in mkts if crules.get(m)), "tokens_whose_market_has_nonempty_rules": toks_with_rules,
                      "rules_fields": "contracts.jsonl field 'rules' (the Polymarket API field description)"},
        "timestamp_resolution": {"venue_timestamp_book_rows": resolution(V), "receive_timestamp_book_rows": resolution(R)},
        "update_frequency": {
            "contract_unit": "outcome token (asset_id): each token has its own book",
            "update_moment_definition": "distinct (asset_id, venue timestamp) with any book row (book, price_change, tick_size_change)",
            "update_moments": int(len(uc)),
            "hours_recorded": rec_s / 3600, "hours_recorded_definition": "last minus first book-row receive time, less venue-wide silences longer than 900 s",
            "update_moments_per_second": len(uc) / rec_s,
            "per_contract_median_gap_s_definition": "per token, median of seconds between consecutive update moments, gaps > 900 s left out",
            "per_contract_median_gap_s_a_contracts_ge_100_moments": dist(list(gaps_a.values())),
            "per_contract_median_gap_s_b_paired_markets": dist(list(gaps_b.values())),
            "per_contract_median_gap_between_snapshots_s": dist(list(snapgap.values())),
            "snapshot_gap_definition": "per token, median seconds between consecutive book messages (venue timestamp), no gap left out"},
        "depth": {"definition": "'book' rows: number of price levels with size > 0 per side (bids, asks) of the token; every book row counted",
                  "a_all_contracts": {s: dist_depth(v) for s, v in depth["a"].items()},
                  "b_paired_markets": {s: dist_depth(v) for s, v in depth["b"].items()},
                  "b_median_size_at_best_level": {s: (float(np.median(v)) if v else None) for s, v in best_b.items()},
                  "best_level_definition": "highest bid / lowest ask with size > 0"},
        "silences": {**sil, "definition": "venue-wide stretches between consecutive distinct timestamp_received values of book rows (any token)"},
    }

card["venues"]["KALSHI"] = kalshi()
card["venues"]["POLYMARKET"] = polymarket()
for v in card["venues"].values():
    d = v["depth"]
    caps = {f"{s}": d["a_all_contracts"][s].get("max") for s in d["a_all_contracts"]}
    d["truncation_check"] = {"max_levels_per_side_a": caps,
                             "note": "see most_common_counts: a fixed cap would show as a large share of snapshots at exactly the max"}
card["not_computed"] = []
s = json.dumps(card, ensure_ascii=False, indent=1, default=str)
open(f"{B}/review/dataset_card.json", "w", encoding="utf-8").write(s)
print("written", len(s))
