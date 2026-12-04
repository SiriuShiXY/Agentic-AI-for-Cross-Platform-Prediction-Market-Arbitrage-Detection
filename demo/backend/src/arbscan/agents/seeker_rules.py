"""Claims the Seeker can state without a model: the families of Fed contracts both venues list the same way.

A ticker like ``KXFED-26JUN-T3.50`` or a Polymarket bucket label like ``50+ bps decrease`` says
what the contract pays on as plainly as its rules do. For those families one small rule turns the
name into a claim, the way ``arbscan.pairing.fed`` pairs the decision markets by name. Everything
else is left to the reading model (``arbscan.agents.seeker_prompt``) - a rule that does not
recognise a contract returns nothing rather than guess.

Where a model also states a claim for the same contract the two are compared, and a disagreement
is reported instead of settled silently: the rule can be wrong about a renamed bucket, the model
about a date.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from arbscan.relations.claims import AllOf, Claim, Decision, FedChange, FedCount, FedDissents, FedLevel, FedSequence, FedTouch, OtherBucket, Range
from arbscan.relations.world import FOMC_DECISION_DAYS, meeting_key

RULES_VERSION = "fed-names-1"

_MONTHS = {name: number for number, name in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1)}
_MEETING_DAY = {meeting_key(day): day for day in FOMC_DECISION_DAYS}
_MONTH_WORD = re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b")
_NAMED_DAY = re.compile(r"\b([A-Z][a-z]{2,8})\.? (\d{1,2}), (\d{4})\b")
_MOVES = {"pause": "hold", "cut": "cut", "hike": "hike"}
D = Decimal


class Listed(Protocol):
    venue: Any
    external_id: str
    title: str
    event_ref: str | None
    series_ref: str | None
    outcome_label: str | None
    listed_at: datetime | None
    close_at: datetime | None
    rules: str


def _day(value: datetime | None) -> date | None:
    return value.date() if value is not None else None


def _named_day(text: str) -> date | None:
    match = _NAMED_DAY.search(text)
    if match is None or match.group(1)[:3].upper() not in _MONTHS:
        return None
    return date(int(match.group(3)), _MONTHS[match.group(1)[:3].upper()], int(match.group(2)))


def _ticker_meeting(ticker: str) -> str | None:
    match = re.search(r"-(\d{2})([A-Z]{3})(?:-|$)", ticker)
    if match is None or match.group(2) not in _MONTHS:
        return None
    key = f"20{match.group(1)}-{_MONTHS[match.group(2)]:02d}"
    return key if key in _MEETING_DAY else None


def _named_meeting(text: str, near: date | None) -> str | None:
    """The scheduled meeting a text names by its month: the one closest to the day the contract closes."""
    match = _MONTH_WORD.search(text)
    if match is None or near is None:
        return None
    month = _MONTHS[match.group(1)[:3].upper()]
    days = [day for day in FOMC_DECISION_DAYS if day.month == month and abs((day - near).days) < 250]
    return meeting_key(min(days, key=lambda day: abs((day - near).days))) if days else None


def _kalshi(contract: Listed) -> tuple[Claim, str] | None:
    ticker, series, title = contract.external_id, contract.series_ref, contract.title.lower()
    meeting = _ticker_meeting(ticker)
    if series == "KXFEDDECISION" and meeting and (match := re.search(r"-([CH])(\d+)$", ticker)):
        sign, size = (-1 if match.group(1) == "C" else 1), int(match.group(2))
        if size in (0, 25):
            return FedChange(meeting=meeting, bps=Range.exactly(sign * size)), "ticker: the decision of that meeting"
        if size == 26:
            return FedChange(meeting=meeting, bps=Range.below(-25) if sign < 0 else Range.above(25)), "ticker: a move of more than 25 bp at that meeting"
    if series == "KXFED" and meeting and " above " in f" {title} " and (match := re.search(r"-T(\d+(?:\.\d+)?)$", ticker)):
        return FedLevel(after_meeting=meeting, percent=Range.above(match.group(1))), "ticker and title: upper bound above the level after that meeting"
    if series == "KXRATECUTCOUNT" and (match := re.search(r"-(\d{2})DEC31-T(\d+)$", ticker)) and (contract.outcome_label or "").lower().startswith("exactly"):
        year = 2000 + int(match.group(1))
        return FedCount(what="cuts", unit="steps_25bp", start=date(year, 1, 1), end=date(year, 12, 31), count=Range.exactly(match.group(2))), "ticker and label: exactly that many cuts in the year, counted per 25 bp"
    if series == "KXRATECUT" and (match := re.search(r"-(\d{2})DEC31$", ticker)):
        start = _named_day(contract.rules) or _day(contract.listed_at)
        if start is not None:
            return FedCount(what="cuts", start=start, end=date(2000 + int(match.group(1)), 12, 31), count=Range.at_least(1)), f"ticker and rules: at least one cut from {start} to the end of the year"
    if series == "KXLARGECUT" and (match := re.search(r"-(\d{2})$", ticker)):
        year = 2000 + int(match.group(1))
        return FedCount(what="cuts", larger_than_bps=25, start=date(year, 1, 1), end=date(year, 12, 30), count=Range.at_least(1)), "ticker and rules: a single cut of more than 25 bp before December 31"
    if series == "KXEMERCUTS" and (match := re.search(r"-(\d{2})-T(\d+)$", ticker)):
        year = 2000 + int(match.group(1))
        return FedCount(what="cuts", unit="steps_25bp", meetings="unscheduled", start=date(year, 1, 1), end=date(year, 12, 31), count=Range.exactly(match.group(2))), "ticker and rules: cuts at emergency meetings in the year, per 25 bp"
    if series == "KXFEDCHGCOUNT" and (match := re.search(r"-(\d{2})JAN01-E(\d+)$", ticker)):
        year = 2000 + int(match.group(1)) - 1
        return FedCount(what="changes", start=date(year, 1, 1), end=date(year, 12, 31), count=Range.exactly(match.group(2))), "ticker and rules: decisions that change the range before the new year, each counted once"
    if series == "KXFEDHIKE" and (match := re.search(r"-(\d{2})([A-Z]{3})(\d{2})$", ticker)) and match.group(2) in _MONTHS and contract.listed_at is not None:
        end = date(2000 + int(match.group(1)), _MONTHS[match.group(2)], int(match.group(3)))
        return FedCount(what="hikes", start=contract.listed_at.date(), end=end, count=Range.at_least(1)), f"ticker: a hike by {end}, counted from the listing day"
    if series == "KXZERORATE" and (match := re.search(r"-(\d{4})$", ticker)):
        year = int(match.group(1))
        return FedTouch(direction="at_or_below", percent=D("0.25"), start=date(year, 1, 1), end=date(year, 12, 30)), "rules: the range is set to 0.00-0.25% or lower before December 31"
    if series == "KXFOMCDISSENTCOUNT" and meeting and (match := re.search(r"-(\d+)$", ticker)):
        return FedDissents(meeting=meeting, count=Range.exactly(match.group(1))), "ticker: exactly that many dissenting votes"
    if series == "KXFEDCOMBO" and meeting and (match := re.search(r"-(0|25C)-(0|T0)$", ticker)):
        change = Range.exactly(0) if match.group(1) == "0" else Range.exactly(-25)
        dissents = Range.exactly(0) if match.group(2) == "0" else Range.at_least(1)
        return AllOf(parts=(FedChange(meeting=meeting, bps=change), FedDissents(meeting=meeting, count=dissents))), "ticker: both parts have to come true"
    return None


_DECISION_BUCKETS = {
    "50+ bps decrease": Range.at_most(-50),
    "25 bps decrease": Range.exactly(-25),
    "no change": Range.exactly(0),
    "25 bps increase": Range.exactly(25),
    "50+ bps increase": Range.at_least(50),
}


def _polymarket(contract: Listed) -> tuple[Claim, str] | None:
    event, label, title, rules = contract.event_ref or "", (contract.outcome_label or "").strip(), contract.title, contract.rules
    closes = _day(contract.close_at)
    if event.startswith("fed-decision-in-"):
        meeting = _named_meeting(title, closes)
        if meeting and label.lower() in _DECISION_BUCKETS:
            return FedChange(meeting=meeting, bps=_DECISION_BUCKETS[label.lower()]), "bucket label: the change at that meeting"
    if event.startswith(("fed-rate-cut-by", "fed-rate-hike-by")):
        meeting = _named_meeting(title, closes)
        start = _named_day(rules.split(" and ")[0]) if "between" in rules else None
        if meeting and start:
            what = "cuts" if event.startswith("fed-rate-cut") else "hikes"
            return FedCount(what=what, start=start, end=_MEETING_DAY[meeting], count=Range.at_least(1)), f"rules: any such move from {start} to the end of that meeting, emergency moves included"
    if (match := re.match(r"fed-rate-hike-in-(\d{4})", event)) and f"{match.group(1)}-12" in _MEETING_DAY:
        year = int(match.group(1))
        return FedCount(what="hikes", start=date(year, 1, 1), end=_MEETING_DAY[f"{year}-12"], count=Range.at_least(1)), "rules: an increase between January 1 and the December meeting"
    if (match := re.match(r"how-many-fed-rate-cuts-in-(\d{4})", event)) and (bucket := re.match(r"(\d+)(\+)?", label)):
        year = int(match.group(1))
        count = Range.at_least(bucket.group(1)) if bucket.group(2) else Range.exactly(bucket.group(1))
        return FedCount(what="cuts", unit="steps_25bp", start=date(year, 1, 1), end=date(year, 12, 31), count=count), "bucket label and rules: cuts of 25 bp in the year, emergency cuts included"
    if (match := re.match(r"what-will-the-fed-rate-be-at-the-end-of-(\d{4})", event)) and f"{match.group(1)}-12" in _MEETING_DAY and (bucket := re.search(r"(≥|≤)?\s*(\d+(?:\.\d+)?)", label)):
        level = D(bucket.group(2))
        values = Range.at_least(level) if bucket.group(1) == "≥" else Range.at_most(level) if bucket.group(1) == "≤" else Range.exactly(level)
        return FedLevel(after_meeting=f"{match.group(1)}-12", percent=values), "bucket label and rules: the upper bound after the December meeting"
    if (match := re.match(r"what-will-fed-rate-hit-before-(\d{4})", event)) and (bucket := re.search(r"(↑|↓)\s*(\d+(?:\.\d+)?)", label)) and contract.listed_at is not None:
        end, level = date(int(match.group(1)) - 1, 12, 31), D(bucket.group(2))
        if bucket.group(1) == "↑":
            return FedTouch(direction="at_or_above", percent=level, start=contract.listed_at.date(), end=end), "title: the upper bound reaches the level or higher"
        return FedTouch(direction="at_or_below", percent=level + D("0.25"), start=contract.listed_at.date(), end=end), "title: the lower bound reaches the level or lower, which is the upper bound reaching it plus 0.25"
    if event.startswith("fed-decisions-"):
        if label == "Other":
            return OtherBucket(), "rules: any other combination"
        months = re.search(r"\((\w+)[–-](\w+)[–-](\w+)\)", title)
        moves = [part.strip().lower() for part in re.split(r"[–-]", label)]
        if months and closes and len(moves) == 3 and all(move in _MOVES for move in moves):
            keys = [_named_meeting(name, closes) for name in months.groups()]
            if all(keys):
                return FedSequence(decisions=tuple(Decision(meeting=key, move=_MOVES[move]) for key, move in zip(keys, moves))), "bucket label: the decision of each named scheduled meeting"
    if (match := re.match(r"fed-emergency-rate-cut-before-(\d{4})", event)):
        start = _named_day(rules.split(" and ")[0]) if "between" in rules else _day(contract.listed_at)
        if start is not None:
            return FedCount(what="cuts", meetings="unscheduled", start=start, end=date(int(match.group(1)) - 1, 12, 31), count=Range.at_least(1)), "rules: an emergency meeting after which the upper bound is lowered"
    if event.startswith("how-many-dissent-at-the-next-fed-meeting") and (bucket := re.match(r"(\d+)(\+)?", label)):
        meeting = _named_meeting(rules, closes)
        if meeting:
            return FedDissents(meeting=meeting, count=Range.at_least(bucket.group(1)) if bucket.group(2) else Range.exactly(bucket.group(1))), "bucket label: dissenting votes on the rate decision"
    return None


def claim_by_rule(contract: Listed) -> tuple[Claim, str] | None:
    """The claim of a contract from its name, and what it rests on; None when no rule recognises it."""
    venue = getattr(contract.venue, "value", contract.venue)
    try:
        return _kalshi(contract) if venue == "KALSHI" else _polymarket(contract)
    except (ValueError, KeyError):  # a name the rule half-recognised: treated as not recognised
        return None
