#!/usr/bin/env python3
"""Reference claims for the Fed contracts of the window, built without a language model.

The Seeker reads rules with a model. To score what it extracts there has to be an answer that
did not come from a model: this file. Each family of contracts gets one hand-written rule that
turns the venue's own structured fields - Kalshi's strike fields and ticker, Polymarket's bucket
label and the dates in its rule text - into a claim. The rules were written by reading the rule
texts of every family (2026-12-02); ``basis`` on each line says what the claim rests on, and the
families no rule covers are listed as unmodelled with the reason.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/reference.py /Volumes/T7/data/seeker_eval/universe

Writes ``reference_claims.jsonl`` next to ``contracts.jsonl``. These are reference labels, not hand
labels by a person: a person should still spot-check them (``--show FAMILY`` prints a family).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from arbscan.relations.claims import (
    AllOf,
    Claim,
    Decision,
    FedChange,
    FedCount,
    FedDissents,
    FedLevel,
    FedSequence,
    FedTouch,
    Numeric,
    OtherBucket,
    Range,
    Unmodelled,
    claim_json,
)
from arbscan.relations.world import FOMC_DECISION_DAYS, FedWorld, RateMove, meeting_key

MONTHS = {name: number for number, name in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1)}
MONTH_NAMES = {name.lower(): number for number, name in enumerate(("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"), start=1)}
MONTH_NAMES |= {name[:3]: number for name, number in MONTH_NAMES.items()}
MEETING_DAY = {meeting_key(day): day for day in FOMC_DECISION_DAYS}
D = Decimal


def load_world(folder: Path, as_of: date) -> FedWorld:
    """The Fed's rate path as it stood on a day, from the settlements in ``fed_history.json``."""
    history = json.loads((folder / "fed_history.json").read_text())
    moves, level = [], None
    for meeting in history["meetings"]:
        day = date.fromisoformat(meeting["day"])
        if day >= as_of:
            break
        change = meeting.get("change_bps")
        if change is None and "no change" in (meeting.get("decision") or "").lower():
            change = 0
        if change is None:
            raise SystemExit(f"the decision of {day} is not known from the settlements")
        if change:
            moves.append(RateMove(day, change, scheduled=True))
        level = meeting.get("level_after") or level
    if level is None:
        raise SystemExit(f"no settled level before {as_of}")
    first = date.fromisoformat(history["meetings"][0]["day"])
    return FedWorld(as_of=as_of, level_bps=int(D(level) * 100), history=tuple(moves), history_from=date(first.year, 1, 1))


def _kalshi_meeting(ticker: str) -> str | None:
    match = re.search(r"-(\d{2})([A-Z]{3})(?:-|$)", ticker)
    if match is None or match.group(2) not in MONTHS:
        return None
    return f"20{match.group(1)}-{MONTHS[match.group(2)]:02d}"


def _strike_range(strike: dict[str, Any]) -> Range | None:
    kind, low, high = strike.get("strike_type"), strike.get("floor_strike"), strike.get("cap_strike")
    if kind == "greater" and low is not None:
        return Range.above(str(low))
    if kind == "greater_or_equal" and low is not None:
        return Range.at_least(str(low))
    if kind == "less" and high is not None:
        return Range.below(str(high))
    if kind == "less_or_equal" and high is not None:
        return Range.at_most(str(high))
    if kind == "between" and low is not None and high is not None:
        return Range(min=D(str(low)), max=D(str(high)))
    return None


def _named_day(text: str) -> date | None:
    """The first "Month D, YYYY" in a text."""
    match = re.search(r"\b([A-Z][a-z]{2,8})\.? (\d{1,2}), (\d{4})\b", text)
    if match is None or match.group(1).lower()[:3] not in MONTH_NAMES:
        return None
    return date(int(match.group(3)), MONTH_NAMES[match.group(1).lower()[:3]], int(match.group(2)))


def _poly_meeting(text: str, close: date) -> str | None:
    """The meeting a Polymarket title names by its month, in the year the contract closes."""
    match = re.search(r"\b(January|March|April|June|July|September|October|December)\b", text)
    if match is None:
        return None
    month = MONTH_NAMES[match.group(1).lower()]
    for year in (close.year, close.year + 1, close.year - 1):
        if f"{year}-{month:02d}" in MEETING_DAY and abs((MEETING_DAY[f'{year}-{month:02d}'] - close).days) < 200:
            return f"{year}-{month:02d}"
    return None


def kalshi_claim(row: dict[str, Any]) -> tuple[Claim, str]:
    ticker, series, strike = row["id"], row["series_ref"], row.get("strike") or {}
    meeting = _kalshi_meeting(ticker)
    listed = date.fromisoformat(row["listed_at"][:10])
    if series == "KXFEDDECISION" and meeting:
        custom = strike.get("custom_strike") or {}
        (move, size), = custom.items() if len(custom) == 1 else ((None, None),)
        sign = -1 if move == "Cut" else 1
        if size in ("0", "25"):
            return FedChange(meeting=meeting, bps=Range.exactly(sign * int(size))), "custom_strike; the rules name the decision of that meeting day"
        if size == ">25":
            return FedChange(meeting=meeting, bps=Range.below(-25) if move == "Cut" else Range.above(25)), "custom_strike '>25' (the rule text lost its '>' sign; title and label keep it)"
    if series == "KXFED" and meeting and (values := _strike_range(strike)) is not None:
        return FedLevel(after_meeting=meeting, percent=values), "strike fields; rules: upper bound of the target rate following the meeting"
    if series == "KXRATECUTCOUNT" and (values := _strike_range(strike)) is not None:
        return FedCount(what="cuts", unit="steps_25bp", start=date(2026, 1, 1), end=date(2026, 12, 31), count=values), "strike fields; rules: cuts from Jan 1, 2026 and before 2027, 25 bp of cuts equal one cut"
    if series == "KXRATECUT":
        start = _named_day(row["rules"]) or listed
        return FedCount(what="cuts", start=start, end=date(2026, 12, 31), count=Range.at_least(1)), f"rules: cuts its target range at least once between {start} and December 31, 2026"
    if series == "KXLARGECUT":
        return FedCount(what="cuts", larger_than_bps=25, start=date(2026, 1, 1), end=date(2026, 12, 30), count=Range.at_least(1)), "rules: a cut of more than 25 bp in one day before Dec 31, 2026, non-scheduled meetings included"
    if series == "KXEMERCUTS" and (values := _strike_range(strike)) is not None:
        return FedCount(what="cuts", unit="steps_25bp", meetings="unscheduled", start=date(2026, 1, 1), end=date(2026, 12, 31), count=values), "strike fields; rules: cuts at emergency meetings in 2026, counted per 25 bp"
    if series == "KXFEDCHGCOUNT" and (values := _strike_range(strike)) is not None:
        return FedCount(what="changes", start=date(2026, 1, 1), end=date(2026, 12, 31), count=values), "strike fields; rules: single decisions that change the range before 2027 (start taken as Jan 1, 2026; nothing changed before the listing on Feb 26)"
    if series == "KXFEDHIKE":
        end = _named_day(row["title"]) or _named_day(row["rules"])
        if end is not None:
            return FedCount(what="hikes", start=listed, end=end, count=Range.at_least(1)), f"rules: hikes again by {end}; counted from the listing day {listed}"
    if series == "KXZERORATE":
        return FedTouch(direction="at_or_below", percent=D("0.25"), start=date(2026, 1, 1), end=date(2026, 12, 30)), "rules: the target range is set to 0.00-0.25% or lower before Dec 31, 2026"
    if series == "KXFOMCDISSENTCOUNT" and meeting and (values := _strike_range(strike)) is not None:
        return FedDissents(meeting=meeting, count=values), "strike fields; rules: exactly that many dissenting votes at the meeting"
    if series == "KXFEDCOMBO" and meeting:
        combo = (strike.get("custom_strike") or {}).get("Combo", "")
        decision, _, dissents = combo.partition(" + ")
        change = {"No change": Range.exactly(0), "25bp cut": Range.exactly(-25)}.get(decision)
        count = Range.exactly(0) if dissents == "0" else Range.at_least(1) if dissents == ">0" else None
        if change is not None and count is not None:
            return AllOf(parts=(FedChange(meeting=meeting, bps=change), FedDissents(meeting=meeting, count=count))), "custom_strike: both parts have to come true"
    if series in ("KXDOTPLOT", "KXUSTYLD", "KXBALANCESHEET", "KX3MTBILL", "KXCREDITC") and (values := _strike_range(strike)) is not None:
        # The direction is taken from the words: one event (KXBALANCESHEET-26JUNR) carries strike_type "less" on
        # contracts whose title and rules say "above", and it settled the way the words say.
        number = strike.get("floor_strike") if strike.get("floor_strike") is not None else strike.get("cap_strike")
        words = f"{row['title']} {row.get('outcome_label') or ''}".lower()
        if " above " in f" {words} " and number is not None:
            direction = Range.above(str(number))
            basis = "threshold from the strike fields, direction from the title ('above')" + ("; the strike_type field says 'less' and is wrong" if strike.get("strike_type") == "less" else "")
            return Numeric(variable=f"kalshi:{row['event_ref']}", values=direction), basis
        return Numeric(variable=f"kalshi:{row['event_ref']}", values=values), "strike fields; one number per event, named by the event"
    reason = {
        "KXFEDDISSENT": "pays on one member's vote; the claims have no per-member vote",
        "KXFEDMEET": "pays on an unscheduled meeting being held, not on a rate move",
        "KXFEDREFORM": "pays on an institutional precedent, not on the rate path",
    }.get(series, f"no reference rule for series {series}")
    return Unmodelled(reason=reason), "none"


_PARLAY = {"pause": "hold", "cut": "cut", "hike": "hike"}


def polymarket_claim(row: dict[str, Any]) -> tuple[Claim, str]:
    event, label, title, rules = row.get("event_ref") or "", (row.get("outcome_label") or "").strip(), row["title"], row["rules"]
    close = date.fromisoformat(str(row.get("end_date") or row["close_at"])[:10])
    if event.startswith("fed-decision-in-"):
        meeting = _poly_meeting(title, close) or _poly_meeting(rules, close)
        buckets = {"50+ bps decrease": Range.at_most(-50), "25 bps decrease": Range.exactly(-25), "No change": Range.exactly(0), "25 bps increase": Range.exactly(25), "50+ bps increase": Range.at_least(50)}
        if meeting and label in buckets:
            return FedChange(meeting=meeting, bps=buckets[label]), "bucket label; rules: change of the upper bound versus the level before that meeting"
    if event in ("fed-rate-cut-by-629", "fed-rate-hike-by"):
        meeting = _poly_meeting(title, close)
        start = _named_day(rules.split(" and ")[0]) if "between" in rules else None
        if meeting and start:
            return FedCount(what="cuts" if "cut" in event else "hikes", start=start, end=MEETING_DAY[meeting], count=Range.at_least(1)), f"rules: any {'decrease' if 'cut' in event else 'increase'} between {start} and the end of that meeting, emergency moves included"
    if event == "fed-rate-hike-in-2026":
        return FedCount(what="hikes", start=date(2026, 1, 1), end=MEETING_DAY["2026-12"], count=Range.at_least(1)), "rules: increased at any point between January 1, 2026 and the December 2026 meeting"
    if event == "how-many-fed-rate-cuts-in-2026":
        match = re.match(r"(\d+)(\+)?", label)
        if match:
            count = Range.at_least(match.group(1)) if match.group(2) else Range.exactly(match.group(1))
            return FedCount(what="cuts", unit="steps_25bp", start=date(2026, 1, 1), end=date(2026, 12, 31), count=count), "bucket label; rules: cuts of 25 bp in 2026, emergency cuts count, a 50 bp cut is two"
    if event == "what-will-the-fed-rate-be-at-the-end-of-2026":
        match = re.search(r"(≥|≤)?\s*(\d+(?:\.\d+)?)", label)
        if match:
            level = D(match.group(2))
            values = Range.at_least(level) if match.group(1) == "≥" else Range.at_most(level) if match.group(1) == "≤" else Range.exactly(level)
            return FedLevel(after_meeting="2026-12", percent=values), "bucket label; rules: the upper bound after the December 2026 meeting"
    if event == "what-will-fed-rate-hit-before-2027":
        match = re.search(r"(↑|↓)\s*(\d+(?:\.\d+)?)", label)
        if match:
            level, start = D(match.group(2)), date.fromisoformat(row["listed_at"][:10])
            if match.group(1) == "↑":
                return FedTouch(direction="at_or_above", percent=level, start=start, end=date(2026, 12, 31)), "title: the upper bound reaches the level or higher before 2027"
            return FedTouch(direction="at_or_below", percent=level + D("0.25"), start=start, end=date(2026, 12, 31)), "title: the lower bound reaches the level or lower, i.e. the upper bound reaches the level plus 0.25"
    if event.startswith("fed-decisions-"):
        if label == "Other":
            return OtherBucket(), "rules: any other combination, any rate hike included"
        months = re.search(r"\((\w+)[–-](\w+)[–-](\w+)\)", title)
        moves = [part.strip().lower() for part in re.split(r"[–-]", label)]
        if months and len(moves) == 3 and all(move in _PARLAY for move in moves):
            keys = []
            for name in months.groups():
                month = MONTH_NAMES[name.lower()[:3]]
                keys.append(next(key for key, day in MEETING_DAY.items() if day.month == month and abs((day - close).days) < 200))
            return FedSequence(decisions=tuple(Decision(meeting=key, move=_PARLAY[move]) for key, move in zip(keys, moves))), "bucket label; rules: the decision of each named scheduled meeting, emergency cuts not considered"
    if event == "kevin-warsh-cuts-rates-at-first-fed-meeting":
        return FedChange(meeting="2026-06", bps=Range.below(0)), "rules: the upper bound is decreased at the first meeting Warsh chairs, taken to be June 2026; resolves No if he never chairs one"
    if event == "fed-emergency-rate-cut-before-2027":
        return FedCount(what="cuts", meetings="unscheduled", start=date(2025, 11, 11), end=date(2026, 12, 31), count=Range.at_least(1)), "rules: an emergency meeting after which the upper bound is lowered, November 11, 2025 to December 31, 2026"
    if event.startswith("how-many-dissent-at-the-next-fed-meeting"):
        match = re.match(r"(\d+)(\+)?", label)
        meeting = _poly_meeting(rules, close)
        if match and meeting:
            return FedDissents(meeting=meeting, count=Range.at_least(match.group(1)) if match.group(2) else Range.exactly(match.group(1))), "bucket label; rules: dissenting votes on the rate decision at that meeting"
    return Unmodelled(reason="no reference rule: not a contract on the rate path"), "none"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", type=Path, help="folder holding contracts.jsonl")
    parser.add_argument("--show", help="print the claims of events whose reference contains this text")
    args = parser.parse_args()
    rows = [json.loads(line) for line in open(args.folder / "contracts.jsonl", encoding="utf-8")]
    out, counts = [], {}
    for row in rows:
        try:
            claim, basis = kalshi_claim(row) if row["venue"] == "KALSHI" else polymarket_claim(row)
        except Exception as error:  # a field the rule did not expect: recorded, never guessed
            claim, basis = Unmodelled(reason=f"the reference rule failed: {error!r}"), "none"
        kind = claim.kind
        counts[(row["venue"], kind)] = counts.get((row["venue"], kind), 0) + 1
        out.append({"venue": row["venue"], "id": row["id"], "event": row.get("event_ref"), "label": row.get("outcome_label"), "title": row["title"], "claim": claim_json(claim), "basis": basis})
    with open(args.folder / "reference_claims.jsonl", "w", encoding="utf-8") as handle:
        for item in out:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    for (venue, kind), count in sorted(counts.items()):
        print(f"{venue:<11} {kind:<14} {count:>4}")
    if args.show:
        from arbscan.relations.claims import describe, parse_claim

        for item in out:
            if args.show in (item["event"] or ""):
                print(f"  {item['id'][:30]:<30} {str(item['label'])[:24]:<24} {describe(parse_claim(item['claim']))}")
    failed = [item for item in out if "reference rule failed" in item["claim"].get("reason", "")]
    for item in failed:
        print("FAILED:", item["id"], item["claim"]["reason"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
