"""B2: out_b/pairs.json — cross-venue relations reviewed from the full rules text (see markets.json).
rules_match: yes   = same quantity, period and bucket boundaries; the relation holds in every scenario except the
                     listed tail scenarios (moves not a multiple of 25 bp, a cancelled/moved FOMC meeting, a change of
                     range width, data unavailability), where at least one rule text is silent or the venues could differ.
             unclear = a difference that can bite in an ordinary scenario, or a relation that relies on an assumption
                       not in the rules.
Relations use the replay's format (experiments/fed_replay/README.md)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import json, os
M = {m["market_id"]: m for m in json.load(open(os.path.join(WORK, "out_b/markets.json")))}
P = {}  # (event, outcome_label) -> condition id
for m in M.values():
    if m["venue"] == "POLYMARKET": P[(m["event"], (m["outcome"] or "").strip() or None)] = m["market_id"]
pairs = []
TAIL_DEC = ["Tail: a move that is not a multiple of 25 bp. Polymarket rounds the change of the upper bound up to the next 25 bp bucket; Kalshi's text names 25 bp and >25 bp cuts/hikes and says nothing about rounding (FEDDECISION terms).",
            "Tail: a cancelled or moved meeting. Kalshi: a cancelled meeting resolves 'Fed maintains rate' (series note: 'canceled and does not occur on its scheduled date'); Polymarket: 'No change' only if no statement by the end date of the next scheduled meeting, otherwise the statement decides.",
            "Measured: Kalshi = FOMC action on the target range at the named meeting (Source: Federal Reserve); Polymarket = change of the upper bound versus the level before the meeting, from the FOMC statement. Differ only if the range width changes (tail).",
            "Timing: Kalshi trading closes 1:55 PM ET on decision day, expiry the first 2:05 PM ET after the decision; Polymarket may resolve as soon as the statement is out. Same event."]
import re
def sentences(text):
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text or "") if x.strip()]
def quote(mid, kw):
    ss = sentences(M[mid]["rules"]); out = [ss[0]] if ss else []
    for x in ss[1:]:
        if len(out) >= 2: break
        if any(k.lower() in x.lower() for k in kw): out.append(x)
    return " ".join(out)
DEFAULT_KW = ["round", "emergency", "between", "cancel", "upper bound", "25 bp", "basis point", "dissent", "lower than", "higher than"]
def add(pid, rel, a=None, b=None, hedges=None, diffs=(), match="yes", note="", kw=None):
    e = {"pair_id": pid, "relation": rel}
    if a: e["a"] = {"venue": a[0], "market_id": a[1]}; e["a_title"] = M[a[1]]["title"]
    if b: e["b"] = {"venue": b[0], "market_id": b[1]}; e["b_title"] = M[b[1]]["title"]
    if hedges:
        e["hedges"] = hedges
        e["leg_titles"] = {f"{v}:{mid}": M[mid]["title"] for h in hedges for v, mid, _ in h["legs"]}
    e["rules_differences"] = list(diffs); e["rules_match"] = match
    if note: e["note"] = note
    mids = [a[1], b[1]] if a else list(dict.fromkeys(l[1] for h in hedges for l in h["legs"]))
    e["basis"] = {f"{M[m]['venue']}:{m}": quote(m, kw or DEFAULT_KW) for m in (mids if len(mids) <= 3 else mids[:2])}
    if len(mids) > 3: e["basis"]["note"] = "the other Polymarket legs are buckets of the same event with the same rules text"
    e["status"] = {mid: (M[mid]["status"], M[mid]["result"]) for mid in ([a[1], b[1]] if a else sorted({l[1] for h in hedges for l in h["legs"]}))}
    pairs.append(e)
K, PM = "KALSHI", "POLYMARKET"
# 1. Meeting decisions: KXFEDDECISION-26{JUN,JUL,SEP} vs Polymarket fed-decision-in-{june,july,september}
for mon, ev in (("JUN", "fed-decision-in-june-825"), ("JUL", "fed-decision-in-july-181"), ("SEP", "fed-decision-in-september-762")):
    for code, lab, extra in (("C25", "25 bps decrease", ["Bucket: Kalshi 'Cut 25bps' = exactly 25 bp; Polymarket '25 bps decrease' = 25 bp after rounding up (so also 1-24 bp, tail)."]),
                             ("C26", "50+ bps decrease", ["Bucket: Kalshi 'Cut >25bps' against Polymarket '50+ bps decrease'; equal for multiples of 25 bp; a 26-49 bp cut is >25 on Kalshi and rounds up to 50 on Polymarket (same answer)."]),
                             ("H0", "No change", []),
                             ("H25", "25 bps increase", ["Bucket: exactly 25 bp on Kalshi; 1-25 bp after rounding up on Polymarket (tail)."]),
                             ("H26", "50+ bps increase", ["Bucket: >25 bp on Kalshi; 50+ after rounding up on Polymarket; same for every move."])):
        if code in ("C25", "H25"):
            add(f"dec-{mon.lower()}-{code}", "equivalent", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[(ev, lab)]), diffs=extra + TAIL_DEC, match="unclear",
                note="Breaks if the move is 1-24 bp: Polymarket rounds it up to this 25 bp bucket (YES); Kalshi's 'Cut/Hike of 25bps' is then not met (NO). The guaranteed direction is listed as the subset pair with suffix -in.")
            add(f"dec-{mon.lower()}-{code}-in", "subset", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[(ev, lab)]), diffs=["A move of exactly 25 bp is in Polymarket's 25 bp bucket (1-25 bp after rounding up), so Kalshi YES implies Polymarket YES in every outcome the texts define."] + TAIL_DEC[1:])
        else:
            add(f"dec-{mon.lower()}-{code}", "equivalent", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[(ev, lab)]), diffs=extra + TAIL_DEC)
# 2. Number of cuts in 2026
cuts = "how-many-fed-rate-cuts-in-2026"
labels = {0: "0 (0 bps)", 1: "1 (25 bps)", 2: "2 (50 bps)", 3: "3 (75 bps)", 4: "4 (100 bps)", 5: "5 (125 bps)", 6: "6 (150 bps)", 7: "7 (175 bps)", 8: "8 (200 bps)", 9: "9 (225 bps)", 10: "10 (250 bps)", 11: "11 (275 bps)"}
CUTD = ["Period: both count cuts made in calendar 2026, emergency cuts included (Kalshi 'starting Jan 1, 2026 and before 2027'; Polymarket open to Dec 31, 2026 11:59 PM ET).",
        "Counting: both count 25 bp = 1, 50 bp = 2; 1-24 bp counts as 1 on both. Tail: a single cut of 26-49 bp (or 51-74...) is 2 (3...) on Kalshi (RATECUTS terms: >25 bp = two cuts); Polymarket's text ('exact amount of cuts of 25 basis points') does not settle it.",
        "Hikes are not netted on either venue (both count cuts only).",
        "Source: Kalshi = FOMC / openmarket.htm (upper limit of the range); Polymarket = FOMC statements and openmarket.htm.",
        "Early resolution: Polymarket resolves a bucket early to No once more cuts have occurred; Kalshi's Exactly-k contracts may close early likewise (can_close_early). No effect on the payoff."]
for k, lab in labels.items():
    d = CUTD if k else [CUTD[0], "Counting: 0 against at least one cut of any size: same on both, so the 26-49 bp tail does not matter.", CUTD[2], CUTD[3]]
    add(f"cuts2026-{k}", "equivalent", (K, f"KXRATECUTCOUNT-26DEC31-T{k}"), (PM, P[(cuts, lab)]), diffs=d, match="yes" if k == 0 else "unclear",
        note="" if k == 0 else "Breaks if a single cut is 26-49 bp (or 51-74, ...): Kalshi counts it as 2 (3, ...), Polymarket's text does not say. No exact-k bucket is then guaranteed inside the other, so no subset pair is listed.",
        kw=["25 basis", "25bp", "emergency", "1-24", "1–24", "at least 1 basis"])
add("ratecut2026-vs-zero-cuts", "complement", (K, "KXRATECUT-26DEC31"), (PM, P[(cuts, "0 (0 bps)")]),
    diffs=["Period: Kalshi counts a cut 'between February 26, 2026 and December 31, 2026'; Polymarket's 0 bucket is all of 2026. They differ only if a cut happened Jan 1 - Feb 25, 2026. None did: Polymarket 'Fed rate cut by June 2026 meeting' (window Dec 16, 2025 - Jun 17, 2026) resolved No, and that period was already past in May 2026."] + CUTD[2:4],
    note="Complement relies on a fact that was public at the time of the window (no cut Jan 1 - Feb 25, 2026), not on the rules alone.")
# 3. Cut-by-meeting (Polymarket, cumulative from Dec 16, 2025) against a cut at that meeting (Kalshi)
for mon, lab in (("JUN", "June Meeting"), ("JUL", "July Meeting"), ("SEP", "September 2026 Meeting")):
    for code in ("C25", "C26"):
        add(f"cut-at-{mon.lower()}-{code}-in-cutby", "subset", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[("fed-rate-cut-by-629", lab)]),
            diffs=["A cut at the named meeting is a decrease of the upper bound before the completion of that meeting, so Kalshi YES implies Polymarket YES.",
                   "Tail: if the meeting is moved by more than 3 weeks, Polymarket resolves No unless a cut was announced by its deadline, while Kalshi waits for the meeting.", TAIL_DEC[0]])
add("cutby-dec-in-ratecut2026", "subset", (PM, P[("fed-rate-cut-by-629", "December 2026 Meeting")]), (K, "KXRATECUT-26DEC31"),
    diffs=["Polymarket: decrease between Dec 16, 2025 and completion of the December 2026 meeting. Kalshi: cut between Feb 26 and Dec 31, 2026. No cut happened Dec 16, 2025 - Feb 25, 2026 (Polymarket cut-by-June resolved No), so a Polymarket YES implies a Kalshi YES.",
           "Tail: a December meeting moved into 2027 with a cut (Polymarket YES if by Jan 7, 2027; Kalshi NO)."], match="yes",
    note="Relies on a fact public at the time (no cut Dec 16, 2025 - Feb 25, 2026).")
# 4. Hikes
for mon, lab in (("JUN", "June Meeting"), ("JUL", "July Meeting"), ("SEP", "September Meeting")):
    for code in ("H25", "H26"):
        add(f"hike-at-{mon.lower()}-{code}-in-hikeby", "subset", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[("fed-rate-hike-by", lab)]),
            diffs=["A hike at the named meeting is an increase before that meeting's completion (Polymarket includes the hike announced at the meeting).", "Tail: meeting moved more than 7 days.", TAIL_DEC[0]])
        add(f"hike-at-{mon.lower()}-{code}-in-hike2026", "subset", (K, f"KXFEDDECISION-26{mon}-{code}"), (PM, P[("fed-rate-hike-in-2026", None)]),
            diffs=["A hike at a 2026 meeting before December is an increase between Jan 1, 2026 and the December meeting.", TAIL_DEC[0]])
add("hikeby-jun-in-fedhike-jun30", "subset", (PM, P[("fed-rate-hike-by", "June Meeting")]), (K, "FEDHIKE-26JUN30"),
    diffs=["Polymarket: increase Dec 16, 2025 - completion of the June 16-17 meeting (or within 7 days if it moves). Kalshi: hike announced between issuance (listed 2026-01-06) and Jun 30, 2026.",
           "No hike happened Dec 16, 2025 - Jan 6, 2026 (the window's Kalshi books and the later No of Polymarket hike-by-June), so Polymarket YES implies Kalshi YES.",
           "Tail: June meeting moved into July 1-7 with a hike."], note="Relies on no hike Dec 16, 2025 - Jan 6, 2026 (public at the time).")
for lab in ("June Meeting", "July Meeting", "September Meeting", "October Meeting"):
    add(f"hikeby-{lab.split()[0].lower()}-in-fedhike-dec31", "subset", (PM, P[("fed-rate-hike-by", lab)]), (K, "FEDHIKE-26DEC31"),
        diffs=["Kalshi: hike announced between issuance (2025-03-19) and Dec 31, 2026, so it covers the whole Polymarket window (Dec 16, 2025 - the listed meeting).", "Tail: meeting moved past Dec 31, 2026."])
add("hike2026-in-fedhike-dec31", "subset", (PM, P[("fed-rate-hike-in-2026", None)]), (K, "FEDHIKE-26DEC31"),
    diffs=["Polymarket: increase Jan 1, 2026 - the December 2026 meeting. Kalshi: Mar 19, 2025 - Dec 31, 2026. Polymarket's window is inside Kalshi's.", "Tail: December meeting moved into 2027."])
# 5. Large cut
for ev in ("fed-decision-in-june-825", "fed-decision-in-july-181", "fed-decision-in-september-762"):
    add(f"{ev.split('-')[3]}-50plus-cut-in-largecut", "subset", (PM, P[(ev, "50+ bps decrease")]), (K, "KXLARGECUT-26"),
        diffs=["Polymarket 50+ bps decrease = a cut of more than 25 bp at that meeting after rounding up; Kalshi LARGECUT = a cut of more than 25 bp in one move after issuance (2026-01-06) and before Dec 31, 2026; meeting is inside the window.",
               "Tail: meeting cancelled or moved into 2027."])
# 6. Rate level end of 2026: KXFED-26DEC-T(x) against the partition of Polymarket buckets
lvl_ev = "what-will-the-fed-rate-be-at-the-end-of-2026"
buckets = {"≤1.0%": 1.00, "1.25": 1.25, "1.5%": 1.50, "1.75%": 1.75, "2.0%": 2.00, "2.25%": 2.25, "2.5%": 2.50, "2.75%": 2.75, "3.0%": 3.00, "3.25%": 3.25, "3.5%": 3.50, "3.75%": 3.75, "4.0%": 4.00, "4.25%": 4.25, "≥ 4.5%": 4.50}
LVL = ["Measured: both the upper bound of the target range after the December 2026 meeting (Kalshi FED terms: latest entry on openmarket.htm; Polymarket: openmarket.htm).",
       "Rounding: Polymarket rounds to the nearest 25 bp (halves away from zero); Kalshi is strictly above x. Same answer whenever the upper bound is on the 25 bp grid (tail otherwise).",
       "Tail: if no December statement, Kalshi reads the level one week after the meeting's last day (or resolves No if no data), Polymarket the level on Dec 31, 2026; differ only if the meeting slips or there is an intermeeting move Dec 16-31.",
       "Polymarket's 15 buckets (≤1.0 ... ≥4.5) cover every level, so the group pays $1 in every outcome."]
for t in ("2.75", "3.00", "3.25", "3.50", "3.75", "4.00", "4.25"):
    x = float(t); km = f"KXFED-26DEC-T{t}"
    above = [P[(lvl_ev, b)] for b, v in buckets.items() if v > x]; below = [P[(lvl_ev, b)] for b, v in buckets.items() if v <= x]
    add(f"level-dec26-T{t}-le", "group", hedges=[{"legs": [[K, km, "YES"]] + [[PM, c, "YES"] for c in below], "payoff": 1}],
        diffs=LVL + ["Guaranteed: if Kalshi is NO the upper bound is at most x, so it rounds to a bucket at most x; one of these Polymarket legs pays."], kw=["round", "upper bound"])
    add(f"level-dec26-T{t}-gt", "group", hedges=[{"legs": [[K, km, "NO"]] + [[PM, c, "YES"] for c in above], "payoff": 1}],
        diffs=LVL, match="unclear", note="Breaks if the upper bound is off the 25 bp grid and less than x + 0.125 above x (e.g. 3.80 against x = 3.75): Kalshi YES and it rounds to the x bucket, so every leg of this hedge pays 0.", kw=["round", "upper bound"])
for t in ("4.50", "4.75", "5.00", "5.25"):
    km = f"KXFED-26DEC-T{t}"
    add(f"level-dec26-T{t}", "subset", (K, km), (PM, P[(lvl_ev, "≥ 4.5%")]), kw=["round", "upper bound"], diffs=LVL[:3] + ["Kalshi above x ≥ 4.50 implies the upper bound rounds to 4.5 or more, the ≥ 4.5% bucket."])
# 7. Rate level against the path market ("hit before 2027")
hit_ev = "what-will-fed-rate-hit-before-2027"
for mon in ("JUN", "JUL", "SEP", "OCT", "DEC"):
    for t, y, ok in (("4.25", "↑ 4.25%", 1), ("4.50", "↑ 4.5%", 1), ("4.75", "↑ 4.75%", 1), ("5.00", "↑ 5.0%", 1), ("5.25", "↑ 5.25%", 1),
                     ("4.00", "↑ 4.25%", 0), ("4.25", "↑ 4.5%", 0), ("4.50", "↑ 4.75%", 0), ("4.75", "↑ 5.0%", 0), ("5.00", "↑ 5.25%", 0), ("5.25", "↑ 5.5%", 0)):
        km = f"KXFED-26{mon}-T{t}"
        if km in M and (hit_ev, y) in P:
            add(f"level-{mon.lower()}-T{t}-in-hit{y[2:-1]}", "subset", (K, km), (PM, P[(hit_ev, y)]), match="yes" if ok else "unclear", kw=["reach", "Emergency"],
                note=("Guaranteed: above x means the upper bound reached a level higher than x, and Polymarket's title reads 'reach x or higher'." if ok else
                      "Breaks if the upper bound ends off the 25 bp grid between x and x + 0.25 (above x on Kalshi, never reaching x + 0.25)."),
                diffs=["Kalshi: upper bound strictly above x after the named 2026 meeting; on the 25 bp grid that means at least x + 0.25. Polymarket: lower or upper bound reaches the level at any point by Dec 31, 2026, 12:59 PM ET.",
                       "Tail: an upper bound off the 25 bp grid (e.g. x + 0.10) is above x on Kalshi without reaching x + 0.25.",
                       "'Reaches' is not defined for a jump over the level; for these upward levels the upper bound ends at or above the level, so it applies."])
# 8. 10-year yield
hi, lo = "how-high-will-10-year-treasury-yield-go-before-2027", "how-low-will-10-year-treasury-yield-get-before-2027"
YD = ["Source: both the Daily Treasury Par Yield Curve Rates, 10 Yr (Kalshi 'U.S. Treasury Daily Yield Curve Rate (10 Yr)'; the Kalshi settlement_sources field lists BLS pages, which looks like a generic field; the rules text names the Treasury curve).",
      "Kalshi: the value for June 30, 2026, strictly above x. Polymarket high: the value is at or above y on any date Nov 11, 2025 - Dec 31, 2026; low: strictly below z on any date in that period.",
      "Tail: revisions after publication; data missing for June 30."]
for t, y in (("4.50", "4.5%"), ("4.60", "4.6%"), ("4.70", "4.6%"), ("4.80", "4.8%"), ("4.90", "4.8%"), ("5.00", "5.0%")):
    add(f"ust10-T{t}-in-high{y[:-1]}", "subset", (K, f"KXUSTYLD-10Y26JUN30-T{t}"), (PM, P[(hi, y)]), diffs=YD)
for t, z in (("3.60", "Below 3.7%"), ("3.70", "Below 3.8%"), ("3.80", "Below 3.9%")):
    add(f"ust10-T{t}-vs-low{z[6:-1]}", "group", hedges=[{"legs": [[K, f"KXUSTYLD-10Y26JUN30-T{t}", "YES"], [PM, P[(lo, z)], "YES"]], "payoff": 1}],
        diffs=YD + [f"Kalshi NO means the June 30 value is at most {t}, which is below {z[6:]}, so the Polymarket market is YES."])
# 9. Unclear relations kept apart
add("emergency-cut-none", "complement", (K, "KXEMERCUTS-26-T0"), (PM, P[("fed-emergency-rate-cut-before-2027", None)]),
    diffs=["Period: Kalshi counts cuts at unscheduled meetings in 2026; Polymarket counts an emergency meeting followed by a lower upper bound between Nov 11, 2025 and Dec 31, 2026 (includes late 2025).",
           "Definition: Kalshi 'unscheduled meetings'; Polymarket 'any unscheduled meeting ... apart from the regular eight' and a lower upper bound. A cut by notation vote or a conference call is not settled the same way by both texts."],
    match="unclear")
dis = "how-many-dissent-at-the-next-fed-meeting-822"
DIS = ["Kalshi counts a dissent on 'the primary monetary policy decision' and its terms give a vote against the balance-sheet runoff decision as a dissent; Polymarket counts dissents 'on the Fed Funds Rate decision'. A dissent only on the balance sheet counts on Kalshi and not on Polymarket.",
       "Source: Kalshi lists the Fed and 15 news outlets; Polymarket the FOMC statement plus a consensus of credible reporting.",
       "Moved meeting: Kalshi treats it as the same meeting; Polymarket names the June 16-17 meeting."]
for k in ("0", "1", "2", "3"):
    add(f"dissent-jun-{k}", "equivalent", (K, f"KXFOMCDISSENTCOUNT-26JUN-{k}"), (PM, P[(dis, k)]), diffs=DIS, match="unclear")
add("dissent-jun-4-in-4plus", "subset", (K, "KXFOMCDISSENTCOUNT-26JUN-4"), (PM, P[(dis, "4+")]), diffs=DIS + ["Bucket: Kalshi exactly 4 inside Polymarket 4+."], match="unclear")
json.dump({"generated_by": "code/build_pairs.py", "review_standard": __doc__, "pairs": pairs}, open(os.path.join(WORK, "out_b/pairs.json"), "w"), indent=1, ensure_ascii=False)
import collections
print(len(pairs), collections.Counter((p["relation"], p["rules_match"]) for p in pairs))

# 10. Relation example (B7): a cut at the December 2026 meeting implies at least one cut in 2026.
# k - 1 = 0 cuts made in 2026 as of the window (Kalshi KXFEDDECISION-26JAN/MAR/APR-H0 all resolved 'Fed maintains rate';
# Polymarket 'Fed rate cut by June 2026 meeting' resolved No), so k = 1 and B = NOT '0 (0 bps)' on Polymarket.
for code in ("C25", "C26"):
    add(f"dec26-{code}-implies-atleast1cut", "group",
        hedges=[{"legs": [[K, f"KXFEDDECISION-26DEC-{code}", "NO"], [PM, P[(cuts, "0 (0 bps)")], "NO"]], "payoff": 1}],
        diffs=["A (Kalshi): the Fed cuts at the December 9, 2026 meeting (25 bp / more than 25 bp). B (Polymarket): at least one cut in 2026 = NO on the '0 (0 bps)' bucket (cuts of 1-24 bp count as one; emergency cuts count).",
               "A implies B whatever happens at the other meetings, so NO on A plus YES on B (= NO on the 0 bucket) pays at least 1.",
               "Tail: if the December meeting slips into 2027, Kalshi still resolves on that meeting while Polymarket counts only 2026 cuts."],
        kw=["25 basis", "emergency", "December"], note="B7 relation example, a subset written as one hedge because B is the NO side of a Polymarket bucket.")
json.dump({"generated_by": "code/build_pairs.py", "review_standard": __doc__, "pairs": pairs}, open(os.path.join(WORK, "out_b/pairs.json"), "w"), indent=1, ensure_ascii=False)
print(len(pairs))
