"""What the Seeker asks a model, and how its answers are checked before anything is built on them.

The model does one kind of thing: it reads. It turns each contract's title and rules into a claim
(``arbscan.relations.claims``) - which outcomes of which quantity the contract pays on - and it
compares two rule texts and lists where they differ. It is never asked whether two contracts are
the same bet; that is derived from the claims by code (``arbscan.relations.derive``).

Two requests:

    claims     a group of contracts (one event, or one contract and its candidates on the other
               venue) -> one claim per contract
    rules      the contracts of one relation -> every difference in how they resolve

An answer is JSON. Each claim is validated against the claim models, and every quote the model
gives is looked up in the text it was shown; a claim that does not validate is dropped and
reported, never repaired by guessing.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import ValidationError

from arbscan.relations.claims import Claim, Unmodelled, parse_claim

PROMPT_VERSION = "seeker-claims-1"

CLAIMS_SYSTEM = """You read prediction-market contracts and state, for each one, exactly what it pays on. Your output feeds a program that compares contracts by logic, so it must be precise and literal: the program trusts the numbers and dates you write and nothing else. Do not judge whether contracts match; state each contract's own claim.

A contract is a yes/no question with rules. Its claim is the set of outcomes in which YES pays, written in one of the forms below. Read the rules first; the title, the bucket label and the venue's strike fields settle what the rules leave unclear (rule texts sometimes lose characters such as ">"). When you rely on something other than the rules, say so in "note".

FORMS

Ranges: {"min": x, "max": y, "min_inclusive": true, "max_inclusive": true}. Leave out "min" or "max" for no bound on that side. "exactly 25" is min 25, max 25. "more than 25" is min 25 with min_inclusive false. "50 or more" is min 50.

Fed rate path. The rate is the upper bound of the target federal funds range. Scheduled meetings are named by the year and month of the decision day ("2026-06"); the calendar is given with each request.
- {"kind": "fed_change", "meeting": "2026-06", "bps": RANGE}
  The change decided at that scheduled meeting, in basis points. A cut is negative: a 25 bp cut is exactly -25, "cut by more than 25 bp" is max -25 exclusive, "50+ bp decrease" is max -50, no change is exactly 0.
- {"kind": "fed_level", "after_meeting": "2026-06", "percent": RANGE}  or  {"kind": "fed_level", "on_date": "2026-12-31", "percent": RANGE}
  The upper bound right after a meeting, or at the end of a day. "Above 3.50%" is min 3.50 exclusive. If a contract speaks of the lower bound, convert: lower bound = upper bound - 0.25.
- {"kind": "fed_count", "what": "cuts" | "hikes" | "changes", "unit": "moves" | "steps_25bp", "meetings": "any" | "scheduled" | "unscheduled", "larger_than_bps": null, "start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "count": RANGE}
  How many rate moves fall in a period, both days included. "Will the Fed cut by the June meeting" is cuts with count min 1 and "end" the decision day of that meeting. "unit": "steps_25bp" only when the rules say a 50 bp cut counts as two; otherwise "moves". "meetings": "unscheduled" when only emergency moves count, "scheduled" when the rules exclude them, otherwise "any". "larger_than_bps": 25 counts only single moves bigger than 25 bp. "start" is the first day the rules name; when they name none, the day the contract was listed.
- {"kind": "fed_touch", "direction": "at_or_above" | "at_or_below", "percent": x, "start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}
  The upper bound is at or beyond a level at some moment of a period.
- {"kind": "fed_sequence", "decisions": [{"meeting": "2026-06", "move": "cut" | "hold" | "hike"}, ...]}
  One decision named for each of several scheduled meetings; all must come true.
- {"kind": "fed_dissents", "meeting": "2026-06", "count": RANGE}
  Votes against the rate decision at one scheduled meeting.

Any other quantity.
- {"kind": "numeric", "variable": "...", "values": RANGE, "integer": true | false}
  A number falls in a range. "integer": true when the number can only be whole (a count, a 0-100 score), false for a continuous one.
- {"kind": "category", "variable": "...", "values": ["..."]}
  A question with named answers comes out as one of the listed answers (lower case). For a plain yes/no proposition, write the proposition as the variable and use values ["yes"]; a contract that pays on the opposite of the same proposition gets values ["no"] with the SAME variable.
- {"kind": "deadline", "event": "...", "by": "YYYY-MM-DD"}
  An event happens on or before a day. "before January 2026" is by 2025-12-31.
"variable" and "event" name the quantity: what is measured, by which source where it matters, as of when. Two contracts in the same request that are about the same quantity MUST get the same string, letter for letter, and contracts about different quantities MUST get different strings. A different year, source, person or threshold being reached is a different quantity. Thresholds and buckets belong in the range, not in the name.

Combinations and the rest.
- {"kind": "all_of", "parts": [CLAIM, CLAIM, ...]}   every part must come true (a combination contract).
- {"kind": "other_bucket"}   the "any other outcome" contract of an event: it pays when none of its sibling contracts does.
- {"kind": "unmodelled", "reason": "..."}   the contract pays on something these forms cannot state. Prefer this to forcing a form that does not fit.

ANSWER

Return one JSON object and nothing else:
{"contracts": [{"id": "<the id given>", "claim": CLAIM, "quote": "<a short passage copied exactly from that contract's title or rules that fixes the claim, or null>", "note": "<what the rules leave open or what you took from the label or strike fields, or null>"}, ...]}
One entry per contract given, in the same order. Copy quotes exactly; a program checks that each one is in the text."""


RULES_SYSTEM = """You compare how prediction-market contracts resolve. A program has derived, from each contract's stated claim, that the contracts are tied by a logical relation, and someone may buy them against each other on that basis. The relation is only as good as the rules behind it: if the rules differ in a way the claims do not capture, a "risk-free" position is a naked bet. Find every such difference.

You are given the relation in words, what has already settled, and each contract's title, claim and full rule text. The relation was derived given what has settled: a case that contradicts those facts can no longer happen and is not a difference, while a case that can still happen is. Check, for each of the points below, whether the rules agree, and report every difference you find, however unlikely the case it concerns:
- what is measured, and by which source;
- the period or moment that counts, including time zone and cut-off time;
- what happens if the event is cancelled, postponed, or the source publishes nothing;
- sizes and steps the buckets do not name (a move that is not a multiple of 25 bp, a tie, a value exactly on a boundary);
- whether moves between scheduled meetings count;
- any clause under which a contract resolves early, or resolves No for a reason other than the outcome.
Also check each stated claim against its own rule text: if a claim misreads its rules, say so.

Return one JSON object and nothing else:
{"differences": [{"aspect": "<short name>", "case": "<the concrete case in which the contracts would resolve inconsistently with the relation>", "quotes": [{"id": "<contract id>", "text": "<copied exactly from that contract's rules>"}], "severity": "BREAKS" | "EDGE" | "COSMETIC"}],
 "claims_misread": [{"id": "<contract id>", "problem": "..."}],
 "verdict": "RULES_MATCH" | "EDGE_CASES_ONLY" | "RULES_DIFFER",
 "summary": "<two sentences for the person who decides whether to track this relation>"}
BREAKS: in a realistic case the relation fails. EDGE: it fails only in a case that has rarely or never happened (say which). COSMETIC: wording only. "RULES_DIFFER" when any difference is BREAKS; "EDGE_CASES_ONLY" when the worst is EDGE; otherwise "RULES_MATCH". Copy quotes exactly; a program checks that each one is in the text."""


@dataclass(frozen=True)
class ContractText:
    """A contract as shown to the model."""

    venue: str
    id: str
    title: str
    label: str | None = None
    rules: str = ""
    listed: str | None = None
    closes: str | None = None
    strike: dict[str, Any] = field(default_factory=dict)
    event_title: str | None = None


@dataclass(frozen=True)
class Request:
    """One question to a model. ``key`` identifies it by content, so an answer can be stored and found again."""

    kind: str  # "claims" or "rules"
    system: str
    user: str
    ids: tuple[str, ...]

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps([PROMPT_VERSION, self.kind, self.system, self.user]).encode()).hexdigest()[:24]


def _common_paragraphs(contracts: Sequence[ContractText]) -> list[str]:
    """Rule paragraphs every contract of the group carries, shown once instead of once per contract."""
    if len(contracts) < 3:
        return []
    split = [[part.strip() for part in contract.rules.split("\n\n") if part.strip()] for contract in contracts]
    shared = [part for part in split[0] if len(part) > 80 and all(part in parts for parts in split[1:])]
    return shared


def claims_request(contracts: Sequence[ContractText], *, context: str, meetings: Sequence[date] = (), today: date | None = None) -> Request:
    """Ask for the claim of each contract of a group."""
    shared = _common_paragraphs(contracts)
    parts = [context.strip()]
    if meetings:
        parts.append("Decision days of the scheduled FOMC meetings: " + ", ".join(day.isoformat() for day in meetings) + ".")
    if today is not None:
        parts.append(f"Today is {today.isoformat()}.")
    if shared:
        parts.append("<rules_shared_by_every_contract_below>\n" + "\n\n".join(shared) + "\n</rules_shared_by_every_contract_below>")
    for contract in contracts:
        own = "\n\n".join(part.strip() for part in contract.rules.split("\n\n") if part.strip() and part.strip() not in shared)
        lines = [f'<contract id="{contract.id}" venue="{contract.venue}">', f"Title: {contract.title}"]
        if contract.event_title:
            lines.append(f"Event: {contract.event_title}")
        if contract.label:
            lines.append(f"Bucket label: {contract.label}")
        if contract.strike:
            lines.append(f"Venue strike fields: {json.dumps(contract.strike, sort_keys=True)}")
        if contract.listed or contract.closes:
            lines.append(f"Listed {contract.listed or 'unknown'}; closes {contract.closes or 'unknown'}")
        if own:
            lines.append("Rules: " + own)
        elif not shared:
            lines.append("Rules: (not given; work from the title)")
        lines.append("</contract>")
        parts.append("\n".join(lines))
    return Request(kind="claims", system=CLAIMS_SYSTEM, user="\n\n".join(parts), ids=tuple(contract.id for contract in contracts))


def rules_request(statement: str, contracts: Sequence[tuple[ContractText, str]], settled: str | None = None) -> Request:
    """Ask how the rules of one relation's contracts differ. Each contract comes with its claim in words.

    ``settled`` says what is already decided on the day the relation was derived (past meetings,
    where the rate stands), so that the model does not report cases that can no longer happen.
    """
    parts = [f"Relation derived from the claims: {statement}"]
    if settled:
        parts.append(f"<already_settled>\n{settled}\n</already_settled>")
    for contract, claim in contracts:
        parts.append(
            f'<contract id="{contract.id}" venue="{contract.venue}">\nTitle: {contract.title}\n'
            + (f"Bucket label: {contract.label}\n" if contract.label else "")
            + f"Stated claim: {claim}\nRules:\n{contract.rules or '(none given)'}\n</contract>"
        )
    return Request(kind="rules", system=RULES_SYSTEM, user="\n\n".join(parts), ids=tuple(contract.id for contract, _ in contracts))


# --------------------------------------------------------------------------------------------
# Reading the answers
# --------------------------------------------------------------------------------------------

_SPACE = re.compile(r"\s+")


def _squash(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


@dataclass
class ExtractedClaim:
    id: str
    claim: Claim
    quote: str | None = None
    quote_found: bool | None = None  # None when no quote was given
    note: str | None = None
    problem: str | None = None  # why the model's claim was not usable; the claim is then ``unmodelled``


def read_json(text: str) -> Any:
    """The JSON object in a model's answer, tolerating a code fence around it."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", stripped).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find("{"), stripped.rfind("}")
        if start >= 0 and end > start:
            return json.loads(stripped[start : end + 1])
        raise


def read_claims(answer: Any, contracts: Sequence[ContractText]) -> list[ExtractedClaim]:
    """One claim per contract asked about. What the model left out or got wrong in form becomes ``unmodelled`` with the reason."""
    given = {}
    if isinstance(answer, dict):
        for item in answer.get("contracts") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                given.setdefault(item["id"], item)
    out = []
    for contract in contracts:
        item = given.get(contract.id)
        if item is None:
            out.append(ExtractedClaim(contract.id, Unmodelled(reason="the model gave no claim for this contract"), problem="missing from the answer"))
            continue
        try:
            claim = parse_claim(item.get("claim"))
        except ValidationError as error:
            first = error.errors()[0]
            problem = f"the claim does not fit the claim forms: {'.'.join(str(part) for part in first['loc'])}: {first['msg']}"
            out.append(ExtractedClaim(contract.id, Unmodelled(reason=problem), note=item.get("note"), problem=problem))
            continue
        quote = item.get("quote") if isinstance(item.get("quote"), str) and item.get("quote").strip() else None
        shown = _squash(" ".join([contract.title, contract.label or "", contract.rules]))
        out.append(ExtractedClaim(contract.id, claim, quote=quote, quote_found=(_squash(quote) in shown) if quote else None, note=item.get("note") if isinstance(item.get("note"), str) else None))
    return out


@dataclass
class RuleDifference:
    aspect: str
    case: str
    severity: str
    quotes: list[dict[str, Any]]  # {"id", "text", "found"}


@dataclass
class RuleComparison:
    verdict: str  # RULES_MATCH, EDGE_CASES_ONLY, RULES_DIFFER, or UNREADABLE when the answer was not usable
    summary: str
    differences: list[RuleDifference] = field(default_factory=list)
    claims_misread: list[dict[str, str]] = field(default_factory=list)


def read_rules(answer: Any, contracts: Sequence[ContractText]) -> RuleComparison:
    if not isinstance(answer, dict) or answer.get("verdict") not in ("RULES_MATCH", "EDGE_CASES_ONLY", "RULES_DIFFER"):
        return RuleComparison(verdict="UNREADABLE", summary="The model's answer was not in the agreed shape.")
    shown = {contract.id: _squash(contract.rules + " " + contract.title) for contract in contracts}
    differences = []
    for item in answer.get("differences") or []:
        if not isinstance(item, dict):
            continue
        quotes = [
            {"id": quote.get("id"), "text": quote.get("text"), "found": isinstance(quote.get("text"), str) and bool(quote["text"].strip()) and _squash(quote["text"]) in shown.get(quote.get("id"), "")}
            for quote in item.get("quotes") or []
            if isinstance(quote, dict)
        ]
        severity = item.get("severity") if item.get("severity") in ("BREAKS", "EDGE", "COSMETIC") else "EDGE"
        differences.append(RuleDifference(aspect=str(item.get("aspect") or ""), case=str(item.get("case") or ""), severity=severity, quotes=quotes))
    # The verdict is recomputed from the differences, so a model cannot call differing rules a match.
    worst = "RULES_DIFFER" if any(d.severity == "BREAKS" for d in differences) else "EDGE_CASES_ONLY" if any(d.severity == "EDGE" for d in differences) else "RULES_MATCH"
    misread = [{"id": str(item.get("id")), "problem": str(item.get("problem"))} for item in answer.get("claims_misread") or [] if isinstance(item, dict)]
    return RuleComparison(verdict=worst, summary=str(answer.get("summary") or ""), differences=differences, claims_misread=misread)
