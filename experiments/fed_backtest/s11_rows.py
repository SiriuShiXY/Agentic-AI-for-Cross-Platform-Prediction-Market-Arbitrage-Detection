"""S11: raw rows and gap facts for the slide-11 episode (dec-jun-H0). Reads out_b only. Writes review/s11_rows.json."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, json, numpy as np
from datetime import datetime, timezone
B = WORK
H = "YES@KALSHI:KXFEDDECISION-26JUN-H0 + NO@POLYMARKET:0xde04b189b3f19eaccda02529a3ea67abfc46bff5c0c8fc42d8a2d0ed7b8f0d41"
def raw(path):
    lines = open(path, encoding="utf-8").read().split("\n")
    return lines[0], [l for l in lines[1:] if l]
def iso(ms): return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
h9, r9 = raw(f"{B}/out_b/main_gap900/episodes_executable.csv")
h6, r6 = raw(f"{B}/out_b/main/episodes_executable.csv")
rows9 = [l for l, d in zip(r9, csv.DictReader([h9] + r9)) if d["pair_id"] == "dec-jun-H0"]
rows6 = [l for l, d in zip(r6, csv.DictReader([h6] + r6)) if d["pair_id"] == "dec-jun-H0" and d["hedge"] == H]
best = int(datetime(2026, 5, 15, 15, 14, 14, 731000, tzinfo=timezone.utc).timestamp() * 1000)
E9 = [d for d in csv.DictReader([h9] + rows9) if d["hedge"] == H and int(d["start_ms"]) <= best <= int(d["end_ms"])]
assert len(E9) == 1; e9 = E9[0]; s9, t9 = int(e9["start_ms"]), int(e9["end_ms"])
ins = sorted([d for d in csv.DictReader([h6] + rows6) if int(d["start_ms"]) >= s9 and int(d["end_ms"]) <= t9], key=lambda d: int(d["start_ms"]))
between = [(int(b["start_ms"]) - int(a["end_ms"]), a["end_utc"], b["start_utc"]) for a, b in zip(ins, ins[1:])]
lg = max(between) if between else None
inside = {"definition": "rows of item 2 with start_ms >= and end_ms <= those of the main_gap900 episode of the same hedge that contains 2026-05-15T15:14:14.731Z",
          "gap900_episode": {"start_utc": e9["start_utc"], "end_utc": e9["end_utc"], "duration_s": e9["duration_s"], "end_reason": e9["end_reason"]},
          "count": len(ins), "sum_duration_s": round(sum(float(d["duration_s"]) for d in ins), 3),
          "earliest_start_utc": ins[0]["start_utc"] if ins else None, "latest_end_utc": ins[-1]["end_utc"] if ins else None,
          "longest_stretch_between_s": lg[0] / 1000 if lg else None, "longest_stretch_from_end_utc": lg[1] if lg else None, "longest_stretch_to_start_utc": lg[2] if lg else None,
          "rows_of_item2_not_inside": len(rows6) - len(ins)}
gaps = {"per_pair_gap_record": "none: out_b holds no record of recording gaps per pair or per book",
        "files_used": {}}
inv = json.load(open(f"{B}/out_b/inventory/inventory.json"))
for v in ("kalshi", "polymarket"):
    L = [g for g in inv[v]["venue_wide_gaps"]["60000"]["list"] if g[1] > s9 and g[0] < t9]
    gaps["files_used"].setdefault("out_b/inventory/inventory.json", {"what": "venue-wide gaps > 60 s between consecutive rows of ANY market of the venue, receive clock ([start_ms, end_ms, seconds]); not specific to this pair"})
    gaps[f"{v}_inventory_gt60s_in_window"] = {"count": len(L), "total_s": round(sum(g[2] for g in L), 3), "list": L}
for v in ("KALSHI", "POLYMARKET"):
    t = np.load(f"{B}/out_b/books/live_{v}_venue.npy"); t = t[(t >= s9 - 3_600_000) & (t <= t9 + 3_600_000)]
    d = np.diff(t); i = np.flatnonzero(d > 60_000)
    sel = [(int(t[k]), int(t[k + 1])) for k in i if t[k + 1] > s9 and t[k] < t9]
    gaps["files_used"][f"out_b/books/live_{v}_venue.npy"] = {"what": "the replay's liveness record: venue-clock times of stream messages of any market of the venue (run_replay.py intervals_for); not specific to this pair"}
    gaps[f"{v.lower()}_liveness_gt60s_in_window"] = {"count": len(sel), "total_s": round(sum(b - a for a, b in sel) / 1000, 3),
                                                    "list": [[iso(a), iso(b), round((b - a) / 1000, 3)] for a, b in sel]}
gaps["window"] = [e9["start_utc"], e9["end_utc"]]
out = {"gap900_header": h9, "gap900_rows": rows9, "gap60_header": h6, "gap60_rows": rows6, "inside": inside, "gaps": gaps}
s = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
open(f"{B}/review/s11_rows.json", "w", encoding="utf-8").write(s)
print(len(s)); print(json.dumps(inside)); print({k: (v["count"], v["total_s"]) for k, v in gaps.items() if isinstance(v, dict) and "count" in v})
