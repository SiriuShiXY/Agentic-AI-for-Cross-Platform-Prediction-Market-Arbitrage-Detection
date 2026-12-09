"""Putting relations the Seeker found on the watchlist, for a person to approve.

The desk's agent may ask for this ("... and add them to my watchlist for approval"). It can only
name relations the run the desk works on already holds, by the short ``ref`` the API gives each
one, so it cannot invent a pair; and all that is added is a candidate in PENDING. Approving stays
with a person on the Watchlist page.

Which run that is (``desk_run``): the newest one of the source named by ``SEEKER_DESK_SOURCE`` -
``fed-agent``, the rules-reading agent's run over the recorded Fed data folder, unless set
otherwise (``arbscan.agents.rules_seeker``); ``fed-folder`` is the relations Seeker's run over the
same folder, ``fed`` the run over what the venues list today.

The watchlist holds pairs of one Kalshi and one Polymarket market whose YES sides pay in the same
cases: that is what a scan round prices. So only strict cross-venue equivalences can go on it.
Everything else the Seeker finds - complements, subsets, partitions, ties across horizons, ties
that hold only without an emergency move - is turned away with the reason.

Adding a pair reads both markets from their venues once, stores them like discovery does, and
creates the candidate. From then on the worker reads their books every round and keeps their
history, which is why one request adds at most ``MOST`` pairs.

A pair from a data folder may tie contracts that have closed since the window. Such a contract
is stored from the record the run kept of it (``arbscan.agents.seeker_folder``), as CLOSED or
SETTLED: the pair can be reviewed and its recorded books replayed, and nothing is collected live
for it. A contract its venue still lists as open is stored from the venue, like any other.

With ``WATCHLIST_CANDIDATES=seeker`` a pair can be stored and still not be on the Watchlist's
list of candidates (``arbscan.agents.candidates``). Asking for such a pair here puts it on that
list: nothing new is stored, the pair is stamped with the moment, and the answer says "added".
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbscan.agents import candidates, seeker, seeker_folder
from arbscan.contracts import MarketStatus, NormalizedMarket, ReviewStatus
from arbscan.db.models import AgentRunRow, CandidatePairRow, MarketRow, TopicContractRow
from arbscan.review import current_status
from arbscan.store import ensure_pair, upsert_market
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import JsonHttp, VenueError

MOST = 5  # pairs one request may add
REF_LENGTH = 10
DEFAULT_SOURCE = "fed-agent"  # the run the desk works on, unless SEEKER_DESK_SOURCE names another


def ref_of(key: str) -> str:
    """A short handle for a relation: easy for a model to copy without dropping a character."""
    return hashlib.sha256(key.encode()).hexdigest()[:REF_LENGTH]


@dataclass
class Proposed:
    ref: str
    status: str  # added | already_listed | not_eligible | unknown | failed | would_add (a dry run)
    relation: str | None = None  # the relation in words
    reason: str | None = None
    pair_id: str | None = None
    review_status: str | None = None  # PENDING, APPROVED or REJECTED, for a pair that is on the watchlist
    page: str | None = None  # where a person reviews it, as a path of the web app
    markets: str | None = None  # for a pair from a data folder: how its two contracts stand today

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def desk_source() -> str:
    return (os.environ.get("SEEKER_DESK_SOURCE") or "").strip() or DEFAULT_SOURCE


def _newest_run(session: Session, *, named: str | None = None, other_than: str | None = None) -> AgentRunRow | None:
    query = select(AgentRunRow).where(AgentRunRow.agent == seeker.AGENT, AgentRunRow.status != "FAILED")
    if named:
        query = query.where(AgentRunRow.topic == named)
    if other_than:
        query = query.where(AgentRunRow.topic != other_than)
    return session.scalars(query.order_by(AgentRunRow.started_at.desc()).limit(1)).first()


def desk_run(session: Session, source: str | None = None) -> AgentRunRow | None:
    """The run the desk works on: the newest one of its source that did not fail.

    With ``source`` named, only that source counts. Without, the configured one is tried first and
    the newest run of any source stands in while it has none (a fresh install has no folder run).

    With ``WATCHLIST_CANDIDATES=seeker`` the run over the live markets feeds the Watchlist's
    candidates and is started again and again, so there it stands in only when no other run can:
    starting it does not change what the box answers from. Naming it in ``SEEKER_DESK_SOURCE``
    points the box at it all the same.
    """
    if source:
        return _newest_run(session, named=source)
    run = _newest_run(session, named=desk_source())
    if run is None and candidates.mode() == candidates.SEEKER:
        run = _newest_run(session, other_than=candidates.RUN_NAME)
    return run or _newest_run(session)


def source_words(report: dict[str, Any] | None, started_at: datetime | None = None, today: date | None = None) -> str:
    """Where a run's contracts came from, in one phrase. A listing is "today's" only on the day the run read it."""
    source = (report or {}).get("source") or {}
    if source.get("kind") == "folder":
        return f"{source.get('what') or 'a data folder'}, contracts and the Fed as of {source.get('as_of') or (report or {}).get('as_of')}"
    read_on = started_at.astimezone(timezone.utc).date().isoformat() if started_at is not None else str((report or {}).get("as_of") or "")[:10]
    if read_on and read_on != (today or datetime.now(timezone.utc).date()).isoformat():
        return f"the contracts both venues listed as open on {read_on}"
    return "the contracts both venues list as open today"


def not_eligible(item: dict[str, Any]) -> str | None:
    """Why a relation cannot be a watchlist pair, or None when it can."""
    venues = sorted(member.get("venue") for member in item.get("members") or [])
    if item.get("shape") != "SAME" or len(venues) != 2:
        return f"the watchlist tracks pairs that pay in exactly the same cases; this is a {str(item.get('type', 'relation')).lower().replace('_', '-')} relation"
    if venues != ["KALSHI", "POLYMARKET"]:
        return "the watchlist tracks pairs of one Kalshi and one Polymarket contract; both of these are on one venue"
    if item.get("needs_move_cap"):
        return "the relation rests on a limit to the size of a rate move, so the pair is not risk-free"
    if item.get("strength") != "STRICT":
        return "the relation holds only if the Fed makes no move between meetings, so the pair is not risk-free"
    return None


def pair_note(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The note and the reviewer's checklist stored with a pair the Seeker proposed."""
    by_venue = {member["venue"]: member for member in item["members"]}
    kalshi, polymarket = by_venue["KALSHI"], by_venue["POLYMARKET"]
    return f"Seeker: {kalshi.get('claim')}", {
        "matcher": seeker.REPORT_VERSION,
        "relation": item["key"],
        "asked_through": "desk",
        "kalshi_claim": kalshi.get("claim"),
        "polymarket_claim": polymarket.get("claim"),
        "kalshi_label": kalshi.get("label"),
        "polymarket_label": polymarket.get("label"),
        "checks": [
            "Derived from the two contracts' stated claims: they pay in exactly the same cases. Compare the two rule texts before approving.",
            "Check how each venue treats a move that is not a multiple of 25 bp, and a meeting that is cancelled or postponed.",
        ],
    }


class Venues:
    """Reads one market from its venue in the shape the scanner stores."""

    def __init__(self, http: JsonHttp, *, kalshi_base: str = kalshi_venue.DEFAULT_BASE, gamma_base: str = polymarket_venue.GAMMA_BASE, charge_step: Decimal = Decimal("0.0001")) -> None:
        self._http, self._gamma, self._charge_step = http, gamma_base.rstrip("/"), charge_step
        self._kalshi = kalshi_venue.KalshiClient(http, kalshi_base)
        self._series: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}

    def kalshi(self, ticker: str, series_ref: str, now: datetime) -> NormalizedMarket | None:
        if series_ref not in self._series:  # several pairs of one request often share a series
            self._series[series_ref] = (self._kalshi.series(series_ref), self._kalshi.open_events(series_ref))
        series, events = self._series[series_ref]
        for event in events:
            for market in event.get("markets") or []:
                if market.get("ticker") == ticker:
                    return kalshi_venue.normalize_market(market, event, series, captured_at=now, charge_step=self._charge_step, base_url=self._kalshi.base_url)
        return None

    def polymarket(self, condition_id: str, event_slug: str, now: datetime) -> NormalizedMarket | None:
        for event in self._http.get(f"{self._gamma}/events", {"slug": event_slug}) or []:
            for market in event.get("markets") or []:
                if market.get("conditionId") == condition_id:
                    return polymarket_venue.normalize_market(market, event, captured_at=now, gamma_url=self._gamma)
        return None


def _folder_market(venues: Venues, record: dict[str, Any], now: datetime, *, charge_step: Decimal, source: str) -> NormalizedMarket:
    """A contract of a recorded window as a market: the venue's own answer while it lists it as open, the run's record otherwise."""
    if seeker_folder.listed_open(record):  # open when the folder was written: ask what it is today
        if record["venue"] == "KALSHI":
            found = venues.kalshi(record["id"], record.get("series_ref") or "", now) if record.get("series_ref") else None
        else:
            found = venues.polymarket(record["id"], record.get("event_ref") or "", now) if record.get("event_ref") else None
        if found is not None and found.status is MarketStatus.OPEN:
            return found
    return seeker_folder.market_from_record(record, now=now, charge_step=charge_step, source=source)


def _stands(venue: str, status: str) -> str:
    return f"{venue} still lists its contract as open" if status == MarketStatus.OPEN.value else f"{venue}'s contract has {'settled' if status == MarketStatus.SETTLED.value else 'closed'}"


def propose(session: Session, venues: Venues, refs: list[str], *, dry_run: bool = False, now: datetime | None = None, charge_step: Decimal = Decimal("0.0001")) -> list[Proposed]:
    """Put the named relations on the watchlist as candidates. One result per ref, in the order asked."""
    now = now or datetime.now(timezone.utc)
    run = desk_run(session)
    listing = candidates.feed(session, now)  # which pending pairs the Watchlist lists now
    report = (run.report or {}) if run is not None else {}
    folder = report.get("source") if (report.get("source") or {}).get("kind") == "folder" else None
    records = report.get("contract_records") or {}
    known = {item["ref"]: item for item in ({**entry, "ref": ref_of(entry["key"])} for entry in report.get("recommendations") or [])}
    by_key = {item["key"]: item for item in known.values()}
    asked: list[str] = []
    for ref in refs:
        ref = ref.strip()
        if ref and ref not in asked:
            asked.append(ref)

    out: list[Proposed] = []
    for ref in asked:
        item = known.get(ref.lower()) or by_key.get(ref)
        if item is None:
            out.append(Proposed(ref=ref, status="unknown", reason="no relation of the Seeker's run has this ref; call find_pairs and use the refs it returns"))
            continue
        result = Proposed(ref=item["ref"], status="failed", relation=item.get("statement"))
        out.append(result)
        reason = not_eligible(item)
        if reason:
            result.status, result.reason = "not_eligible", reason
            continue
        by_venue = {member["venue"]: member for member in item["members"]}
        kalshi_id, polymarket_id = by_venue["KALSHI"]["id"], by_venue["POLYMARKET"]["id"]

        rows = {(row.venue, row.external_id): row for row in session.scalars(select(MarketRow).where(MarketRow.external_id.in_([kalshi_id, polymarket_id])))}
        kalshi_row, polymarket_row = rows.get(("KALSHI", kalshi_id)), rows.get(("POLYMARKET", polymarket_id))
        if kalshi_row is not None and polymarket_row is not None:
            pair = session.scalars(select(CandidatePairRow).where(CandidatePairRow.kalshi_market_id == kalshi_row.id, CandidatePairRow.polymarket_market_id == polymarket_row.id)).first()
            if pair is not None:
                status = current_status(session, pair, now)
                result.pair_id, result.page, result.review_status = str(pair.id), f"/pairs/{pair.id}", status.value
                if status is not ReviewStatus.PENDING or listing.shows(pair.source, kalshi_id, polymarket_id, candidates.put_forward_at(pair.source, pair.suggestion, pair.created_at)):
                    result.status = "already_listed"
                    continue
                # Stored, but not among the candidates the Watchlist lists: being asked for puts it there.
                result.reason = "the pair was stored already and not listed; it is now listed under Candidates awaiting review"
                if dry_run:
                    result.status = "would_add"
                    continue
                pair.suggestion = {**(pair.suggestion or {}), candidates.ASKED_AT: now.isoformat()}
                result.status = "added"
                continue

        if folder is not None:
            # A pair of a recorded window. A market the scanner already holds is used as it is.
            kalshi_record, polymarket_record = records.get(f"KALSHI:{kalshi_id}"), records.get(f"POLYMARKET:{polymarket_id}")
            if (kalshi_row is None and kalshi_record is None) or (polymarket_row is None and polymarket_record is None):
                result.reason = "the Seeker's run kept no record of one of the two contracts; run it again"
                continue
            label = f"data folder {folder.get('path') or folder.get('what')}"
            try:
                kalshi_market = None if kalshi_row is not None else _folder_market(venues, kalshi_record, now, charge_step=charge_step, source=label)
                polymarket_market = None if polymarket_row is not None else _folder_market(venues, polymarket_record, now, charge_step=charge_step, source=label)
            except VenueError as error:
                result.reason = f"a venue could not be read: {error}"[:300]
                continue
            stands = [kalshi_row.status if kalshi_row is not None else kalshi_market.status.value, polymarket_row.status if polymarket_row is not None else polymarket_market.status.value]
            live = all(status == MarketStatus.OPEN.value for status in stands)
            result.markets = (
                f"{_stands('Kalshi', stands[0])}; {_stands('Polymarket', stands[1])}. "
                + ("Both are collected live once the pair is approved." if live else f"Nothing is collected live for this pair: its order books are the recorded ones of {folder.get('window') or 'the window'}.")
            )
            if len([entry for entry in out if entry.status in ("added", "would_add")]) >= MOST:
                result.status, result.reason = "not_eligible", f"one request adds at most {MOST} pairs; ask again for the rest"
                continue
            if dry_run:
                result.status = "would_add"
                continue
            if kalshi_row is None:
                kalshi_row, _, _ = upsert_market(session, kalshi_market, now=now)
            if polymarket_row is None:
                polymarket_row, _, _ = upsert_market(session, polymarket_market, now=now)
            note, suggestion = pair_note(item)
            suggestion["found_in"] = {name: folder.get(name) for name in ("what", "window", "as_of")}
            suggestion["checks"].append(f"Found in {source_words(report)}. Check that neither contract's rules changed after that day, and what each venue did when it settled.")
            suggestion[candidates.ASKED_AT] = now.isoformat()
            pair, created = ensure_pair(session, kalshi_row, polymarket_row, source="SEEKER", note=f"{note} (from {folder.get('what') or 'a data folder'})", suggestion=suggestion)
            result.status = "added" if created else "already_listed"
            result.pair_id, result.page, result.review_status = str(pair.id), f"/pairs/{pair.id}", current_status(session, pair, now).value
            continue

        contract = session.scalars(select(TopicContractRow).where(TopicContractRow.venue == "KALSHI", TopicContractRow.external_id == kalshi_id)).first()
        if contract is None or not contract.series_ref:
            result.reason = f"the Verifier's listing has no series for {kalshi_id}, so the market cannot be read from Kalshi"
            continue
        try:
            kalshi_market = venues.kalshi(kalshi_id, contract.series_ref, now)
            polymarket_market = venues.polymarket(polymarket_id, by_venue["POLYMARKET"].get("event") or "", now)
        except VenueError as error:
            result.reason = f"a venue could not be read: {error}"[:300]
            continue
        closed = [name for name, market in (("Kalshi", kalshi_market), ("Polymarket", polymarket_market)) if market is None or market.status is not MarketStatus.OPEN]
        if closed:
            result.reason = f"{' and '.join(closed)} no longer list{'s' if len(closed) == 1 else ''} the contract as an open Yes/No market"
            continue
        if len([entry for entry in out if entry.status in ("added", "would_add")]) >= MOST:
            result.status, result.reason = "not_eligible", f"one request adds at most {MOST} pairs; ask again for the rest"
            continue
        if dry_run:
            result.status = "would_add"
            continue
        kalshi_row, _, _ = upsert_market(session, kalshi_market, now=now)
        polymarket_row, _, _ = upsert_market(session, polymarket_market, now=now)
        note, suggestion = pair_note(item)
        suggestion[candidates.ASKED_AT] = now.isoformat()
        pair, created = ensure_pair(session, kalshi_row, polymarket_row, source="SEEKER", note=note, suggestion=suggestion)
        result.status = "added" if created else "already_listed"
        result.pair_id, result.page, result.review_status = str(pair.id), f"/pairs/{pair.id}", current_status(session, pair, now).value
    return out


def listed_pairs(session: Session, now: datetime | None = None) -> set[tuple[str, str]]:
    """(Kalshi ticker, Polymarket condition id) of every pair a person finds on the Watchlist page, whatever its review state.

    With ``WATCHLIST_CANDIDATES=seeker`` a pending pair can be stored without being listed
    (``arbscan.agents.candidates``). Such a pair is left out, so the desk still offers to add it.
    """
    now = now or datetime.now(timezone.utc)
    kalshi, polymarket = {}, {}
    pairs = session.scalars(select(CandidatePairRow)).all()
    wanted = {pair.kalshi_market_id for pair in pairs} | {pair.polymarket_market_id for pair in pairs}
    for row in session.scalars(select(MarketRow).where(MarketRow.id.in_(wanted))) if wanted else []:
        (kalshi if row.venue == "KALSHI" else polymarket)[row.id] = row.external_id
    listing = candidates.feed(session, now)
    found = set()
    for pair in pairs:
        if pair.kalshi_market_id not in kalshi or pair.polymarket_market_id not in polymarket:
            continue
        ids = (kalshi[pair.kalshi_market_id], polymarket[pair.polymarket_market_id])
        # Only a pending pair can be held back, so the review state is read for the ones the list does not show.
        if listing.shows(pair.source, *ids, candidates.put_forward_at(pair.source, pair.suggestion, pair.created_at)) or current_status(session, pair, now) is not ReviewStatus.PENDING:
            found.add(ids)
    return found
