"""The Seeker: which of a topic's contracts are tied to each other, and what to put before a person.

It takes what the Verifier leaves - every open contract of the topic (``topic_contracts``) and the
queue of contracts nobody has looked at (``seeker_tasks``) - and works in four steps:

1. **Claims.** What each contract pays on, as a structure (``arbscan.relations.claims``): from its
   name where a rule recognises the family (``seeker_rules``), otherwise from a model that reads
   the rules (``seeker_prompt``; only when a model is configured).
2. **The Fed so far.** Which meetings have settled and where the rate stands, from Kalshi's own
   settlements (``arbscan.relations.fed_history``).
3. **Relations.** Derived by code from the claims by going through every case that can still
   happen (``arbscan.relations.derive``): equivalent, complement, subset, partition, cross-horizon,
   each marked with what it rests on.
4. **Recommendations.** The relations in the order a person should look at them, stored with the
   run. A strict cross-venue equivalence is also added to the watchlist as a candidate pair, where
   it waits for a person like any other.

The Seeker approves nothing and changes no price. A relation it proposes is a reading of two rule
texts plus logic; the reading can be wrong, which is why a person decides.

    python -m arbscan.agents.seeker            one run, stored
    python -m arbscan.agents.seeker --dry-run  the same, printed and not stored

Given a data folder it works on a recorded window instead of today's listing
(``arbscan.agents.seeker_folder``): the contracts whose order books are in the folder, and the Fed
as it stood on the window's first day. Such a run is stored under its own name, handles no queue
and proposes no pair by itself - the desk does that when a person asks.

    python -m arbscan.agents.seeker --contracts /Volumes/T7/data/Fed/contracts.jsonl --as-of 2026-05-14
    make seeker-fed                            the same in the stack; the list is piped in, so Docker needs no access to the drive
"""

from __future__ import annotations

import argparse
import sys
import traceback
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arbscan.agents import seeker_folder, seeker_rules
from arbscan.agents.report import AgentStatus, Model, TaskStatus
from arbscan.agents.seeker_llm import Recorded, Transport, ask_all, transport_from_env
from arbscan.agents.seeker_prompt import ContractText, claims_request, read_claims
from arbscan.agents.topics import Topic, topic as topic_by_key
from arbscan.contracts import DataOrigin
from arbscan.db.models import AgentRunRow, MarketRow, SeekerTaskRow, TopicContractRow
from arbscan.db.session import session_scope
from arbscan.relations import fed_history
from arbscan.relations.claims import Claim, Unmodelled, describe
from arbscan.relations.derive import Contract, Relation, RelationType, Shape, Strength, derive, reduce_subsets
from arbscan.relations.world import FOMC_DECISION_DAYS, Frame
from arbscan.store import ensure_pair
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues.http import JsonHttp, VenueError

AGENT = "SEEKER"
REPORT_VERSION = "seeker-1"
LISTED = 150  # recommendations kept with a report, per kind of relation; the counts are always complete
HISTORY_SINCE = date(2025, 1, 1)
_TYPE_ORDER = [RelationType.EQUIVALENT, RelationType.COMPLEMENT, RelationType.PARTITION, RelationType.SUBSET, RelationType.CROSS_HORIZON]


class Member(Model):
    venue: str
    id: str
    event: str | None = None
    label: str | None = None
    title: str = ""
    claim: str = ""  # in words
    claim_from: str = ""  # "rule" or the model that read it
    decided_by: date | None = None
    url: str | None = None


class Recommendation(Model):
    key: str
    type: str
    shape: str
    strength: str
    needs_move_cap: bool = False
    cross_venue: bool
    statement: str
    must_hold: str
    members: list[Member]
    baskets: list[dict[str, Any]]
    notes: list[str] = Field(default_factory=list)
    on_watchlist: bool = False  # also proposed as a candidate pair


class SeekerReport(Model):
    version: str = REPORT_VERSION
    topic: str
    topic_title: str
    source: dict[str, Any] = Field(default_factory=dict)  # where the contracts came from: today's listing, or a data folder and its window
    started_at: datetime
    finished_at: datetime | None = None
    status: AgentStatus = AgentStatus.RUNNING
    headline: str = ""
    as_of: date | None = None
    upper_bound_percent: str | None = None
    settled_moves: list[dict[str, Any]] = Field(default_factory=list)
    contracts: int = 0
    claims_by_rule: int = 0
    claims_by_model: int = 0
    unmodelled: int = 0
    waiting_for_model: int = 0  # contracts no rule recognises, with no model configured to read them
    disagreements: list[dict[str, str]] = Field(default_factory=list)  # rule and model state different claims
    relations: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)
    recommendations: list[Recommendation] = Field(default_factory=list)
    pairs_proposed: int = 0
    pairs_already_listed: int = 0
    tasks_done: int = 0
    tasks_left: int = 0
    model: str | None = None
    model_tokens: dict[str, int] = Field(default_factory=dict)  # what the model step used on this run; empty when every answer came from the store
    notes: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    # A run over a data folder: what each contract of a pair that can go on the watchlist needs to be stored as a market.
    contract_records: dict[str, dict[str, Any]] = Field(default_factory=dict)


# --------------------------------------------------------------------------------------------
# Claims
# --------------------------------------------------------------------------------------------


def state_claims(rows: Sequence[Any], transport: Transport | None, today: date | None = None) -> tuple[dict[tuple[str, str], tuple[Claim, str]], int, list[dict[str, str]]]:
    """A claim for every contract that has one, with where it came from; how many wait for a model; rule/model disagreements."""
    claims: dict[tuple[str, str], tuple[Claim, str]] = {}
    unread: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        ruled = seeker_rules.claim_by_rule(row)
        if ruled is not None:
            claims[(row.venue, row.external_id)] = (ruled[0], "rule")
        else:
            unread.setdefault((row.venue, row.event_ref or row.external_id), []).append(row)
    waiting, disagreements = 0, []
    if not unread:
        return claims, waiting, disagreements
    if transport is None:
        return claims, sum(len(members) for members in unread.values()), disagreements
    # An event is read whole: the model sees every sibling, and what it says about the ones a rule covers is compared.
    by_event: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        key = (row.venue, row.event_ref or row.external_id)
        if key in unread:
            by_event.setdefault(key, []).append(row)
    meetings = [day for day in FOMC_DECISION_DAYS if day.year >= (today or datetime.now(timezone.utc).date()).year - 1]
    tasks = []
    for (venue, event), members in sorted(by_event.items()):
        texts = [
            ContractText(venue=venue, id=row.external_id, title=row.title, label=row.outcome_label, rules=row.rules, listed=row.listed_at.date().isoformat() if row.listed_at else None,
                         closes=row.close_at.date().isoformat() if row.close_at else None, event_title=row.event_title, strike=(getattr(row, "line", None) or {}).get("strike") or {})
            for row in members
        ]  # fmt: skip
        context = f"These are all the contracts of one event on {venue.title()}: {members[0].event_title or event!r}. State the claim of each."
        tasks.append((members, texts, claims_request(texts, context=context, meetings=meetings, today=today)))
    answers = ask_all(transport, [task[2] for task in tasks])
    for (members, texts, _), answer in zip(tasks, answers):
        if answer is None:
            waiting += sum(1 for row in members if (row.venue, row.external_id) not in claims)
            continue
        for row, item in zip(members, read_claims(answer, texts)):
            ref = (row.venue, row.external_id)
            if ref in claims:
                if not isinstance(item.claim, Unmodelled) and item.claim != claims[ref][0]:
                    disagreements.append({"venue": row.venue, "id": row.external_id, "rule": describe(claims[ref][0]), "model": describe(item.claim)})
            else:
                claims[ref] = (item.claim, transport.label)
    return claims, waiting, disagreements


# --------------------------------------------------------------------------------------------
# Recommendations
# --------------------------------------------------------------------------------------------


def _rank(relation: Relation) -> tuple:
    return (relation.needs_move_cap, relation.strength is not Strength.STRICT, not relation.cross_venue, _TYPE_ORDER.index(relation.type), relation.key)


def recommend(relations: Sequence[Relation], sources: dict[tuple[str, str], str], urls: dict[tuple[str, str], str | None]) -> list[Recommendation]:
    out = []
    for relation in sorted(relations, key=_rank):
        out.append(
            Recommendation(
                key=relation.key,
                type=relation.type.value,
                shape=relation.shape.value,
                strength=relation.strength.value,
                needs_move_cap=relation.needs_move_cap,
                cross_venue=relation.cross_venue,
                statement=relation.statement,
                must_hold=relation.must_hold,
                members=[
                    Member(venue=member.venue, id=member.id, event=member.event, label=member.label, title=member.title, claim=describe(member.claim), claim_from=sources.get(member.ref, ""),
                           decided_by=day, url=urls.get(member.ref))
                    for member, day in zip(relation.members, relation.horizons or [None] * len(relation.members))
                ],  # fmt: skip
                baskets=[{"name": basket.name, "floor": basket.floor, "exact": basket.exact, "when": basket.when, "legs": [{"venue": leg.venue, "id": leg.id, "side": leg.side} for leg in basket.legs]} for basket in relation.baskets],
                notes=list(relation.notes),
            )
        )
    return out


def _propose_pairs(session: Session, recommendations: Sequence[Recommendation]) -> tuple[int, int]:
    """Strict cross-venue equivalences as candidate pairs on the watchlist, where both markets are already stored.

    Returns ``(new pairs, pairs that were listed already)``. A pair is a proposal: it waits in
    PENDING until a person approves or rejects it.
    """
    markets = {(row.venue, row.external_id): row for row in session.scalars(select(MarketRow).where(MarketRow.data_origin == DataOrigin.LIVE.value))}
    new = listed = 0
    for item in recommendations:
        if item.shape != Shape.SAME.value or item.strength != Strength.STRICT.value or item.needs_move_cap or not item.cross_venue:
            continue
        by_venue = {member.venue: member for member in item.members}
        kalshi, polymarket = markets.get(("KALSHI", by_venue["KALSHI"].id)), markets.get(("POLYMARKET", by_venue["POLYMARKET"].id))
        if kalshi is None or polymarket is None:
            continue
        _, created = ensure_pair(
            session,
            kalshi,
            polymarket,
            source="SEEKER",
            note=f"Seeker: {by_venue['KALSHI'].claim}",
            suggestion={
                "matcher": REPORT_VERSION,
                "relation": item.key,
                "kalshi_claim": by_venue["KALSHI"].claim,
                "polymarket_claim": by_venue["POLYMARKET"].claim,
                "kalshi_label": by_venue["KALSHI"].label,
                "polymarket_label": by_venue["POLYMARKET"].label,
                "checks": [
                    "Derived from the two contracts' stated claims: they pay in exactly the same cases. Compare the two rule texts before approving.",
                    "Check how each venue treats a move that is not a multiple of 25 bp, and a meeting that is cancelled or postponed.",
                ],
            },
        )
        item.on_watchlist = True
        new += created
        listed += not created
    return new, listed


# --------------------------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------------------------


def run(
    http: JsonHttp,
    topic: Topic,
    *,
    transport: Transport | None,
    model_note: str | None = None,
    store: bool = True,
    kalshi_base: str = kalshi_venue.DEFAULT_BASE,
    today: date | None = None,
    contracts: Sequence[Any] | None = None,
    run_topic: str | None = None,
    source: dict[str, Any] | None = None,
) -> SeekerReport:
    """One run. With ``contracts`` it works on those (a data folder) as of ``today`` and is stored under ``run_topic``."""
    started = datetime.now(timezone.utc)
    from_folder = contracts is not None
    stored_as = run_topic or topic.key
    report = SeekerReport(topic=stored_as, topic_title=topic.title, started_at=started, source=source or {"kind": "listing", "what": "the contracts both venues list as open today"})
    run_id = uuid4()
    try:
        history = fed_history.read(http, kalshi_base, since=HISTORY_SINCE)
        report.errors += history.problems
        world = history.world(today or started.date())
        report.as_of, report.upper_bound_percent = world.as_of, f"{world.level_bps / 100:.2f}"
        report.settled_moves = [{"day": move.on.isoformat(), "bps": move.bps} for move in world.history]

        with session_scope() as session:
            if from_folder:
                rows = list(contracts)
            else:
                rows = list(session.scalars(select(TopicContractRow).where(TopicContractRow.topic == topic.key, TopicContractRow.gone_at.is_(None)).order_by(TopicContractRow.venue, TopicContractRow.external_id)))
            report.contracts = len(rows)
            claims, report.waiting_for_model, report.disagreements = state_claims(rows, transport, today if from_folder else None)
            sources = {ref: source for ref, (_, source) in claims.items()}
            report.claims_by_rule = sum(1 for source in sources.values() if source == "rule")
            report.claims_by_model = sum(1 for claim, source in claims.values() if source != "rule" and not isinstance(claim, Unmodelled))
            report.unmodelled = sum(1 for claim, _ in claims.values() if isinstance(claim, Unmodelled))
            report.model = next((source for source in sources.values() if source != "rule"), None)
            report.model_tokens = {name: count for name, count in (getattr(transport, "usage", None) or {}).items() if count}
            if model_note and report.waiting_for_model:
                report.notes.append(model_note)

            contracts = [Contract(venue=row.venue, id=row.external_id, claim=claims[(row.venue, row.external_id)][0], event=row.event_ref, title=row.title, label=row.outcome_label) for row in rows if (row.venue, row.external_id) in claims]
            derivation = derive(Frame(world), contracts)
            relations = reduce_subsets(derivation.relations)
            report.relations = len(relations)
            report.by_type = dict(Counter(f"{relation.type.value} / {relation.strength.value}{' + move cap' if relation.needs_move_cap else ''} / {'cross-venue' if relation.cross_venue else 'one venue'}" for relation in relations))
            if derivation.refused:
                report.notes.append(f"{derivation.refused} comparisons had more cases than the reasoner goes through; nothing is claimed for them.")
            urls = {(row.venue, row.external_id): row.url for row in rows}
            recommendations = recommend(relations, sources, urls)

            if from_folder:
                # Nothing is proposed by the run itself. What a pair needs to be stored later is kept instead.
                by_ref = {(row.venue, row.external_id): row for row in rows}
                for item in recommendations:
                    if item.shape == Shape.SAME.value and item.cross_venue and item.strength == Strength.STRICT.value and not item.needs_move_cap:
                        for member in item.members:
                            report.contract_records[f"{member.venue}:{member.id}"] = seeker_folder.market_record(by_ref[(member.venue, member.id)])
            if store:
                session.add(AgentRunRow(id=run_id, agent=AGENT, topic=stored_as, status=AgentStatus.RUNNING.value, started_at=started, report={}))
                session.flush()
            if store and not from_folder:
                report.pairs_proposed, report.pairs_already_listed = _propose_pairs(session, recommendations)
                involved = Counter(member.ref for relation in relations for member in relation.members)
                by_ref = {(row.venue, row.external_id): row for row in rows}
                pending = session.scalars(select(SeekerTaskRow).where(SeekerTaskRow.topic == topic.key, SeekerTaskRow.status == TaskStatus.PENDING.value)).all()
                ids = {row.id: ref for ref, row in by_ref.items()}
                for task in pending:
                    ref = ids.get(task.contract_id)
                    if ref is None or ref not in claims:
                        continue  # no claim yet: the task waits for a model
                    claim, source = claims[ref]
                    task.status, task.handled_at, task.handled_run_id = TaskStatus.DONE.value, datetime.now(timezone.utc), run_id
                    task.result = {"claim": describe(claim), "claim_from": source, "relations": involved.get(ref, 0)}
                    report.tasks_done += 1
                session.flush()
                report.tasks_left = session.scalar(select(func.count()).select_from(SeekerTaskRow).where(SeekerTaskRow.topic == topic.key, SeekerTaskRow.status == TaskStatus.PENDING.value)) or 0

            kept: Counter = Counter()
            for item in recommendations:  # already best first: every kind of relation keeps its best
                if kept[item.type] < LISTED:
                    kept[item.type] += 1
                    report.recommendations.append(item)
            strict_cross = sum(1 for item in recommendations if item.cross_venue and item.strength == Strength.STRICT.value and not item.needs_move_cap)
            report.status = AgentStatus.ATTENTION if recommendations or report.disagreements else AgentStatus.OK
            report.headline = (
                f"{report.contracts} {'contracts of ' + str(report.source.get('what')) if from_folder else 'open contracts'}: "
                f"{report.claims_by_rule + report.claims_by_model + report.unmodelled} read ({report.claims_by_rule} by name, {report.claims_by_model} by a model, "
                f"{report.unmodelled} that pay on something no claim can state), "
                f"{report.waiting_for_model} waiting for a model. {report.relations} relations, {strict_cross} of them strict ties across the two venues"
                + (f"; {report.pairs_proposed} new candidate pairs on the watchlist." if store and not from_folder else ".")
            )
            report.finished_at = datetime.now(timezone.utc)
            if store:
                row = session.get(AgentRunRow, run_id)
                row.status, row.headline, row.finished_at, row.llm_model, row.report = report.status.value, report.headline, report.finished_at, report.model, report.model_dump(mode="json")
        return report
    except Exception as error:  # noqa: BLE001 - recorded below and returned through the report
        report.status, report.finished_at = AgentStatus.FAILED, datetime.now(timezone.utc)
        report.headline = f"The run broke: {type(error).__name__}: {error}"[:300]
        report.errors.append(traceback.format_exc())
        if store:
            with session_scope() as session:
                session.add(AgentRunRow(id=uuid4(), agent=AGENT, topic=stored_as, status=AgentStatus.FAILED.value, started_at=started, finished_at=report.finished_at, headline=report.headline, report=report.model_dump(mode="json"), error=report.errors[-1]))
        return report


def latest(session: Session, topic_key: str | None = None) -> AgentRunRow | None:
    query = select(AgentRunRow).where(AgentRunRow.agent == AGENT)
    if topic_key:
        query = query.where(AgentRunRow.topic == topic_key)
    return session.scalars(query.order_by(AgentRunRow.started_at.desc()).limit(1)).first()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m arbscan.agents.seeker", description=__doc__.split("\n\n")[0])
    parser.add_argument("--topic", default="fed")
    parser.add_argument("--dry-run", action="store_true", help="derive and print; store nothing")
    parser.add_argument("--answers", type=Path, default=Path("/data/seeker"), help="folder where the model's answers are kept, and open questions wait")
    parser.add_argument("--show", type=int, default=15)
    parser.add_argument("--contracts", help="work on a data folder's contracts.jsonl instead of today's listing; - reads the list from standard input")
    parser.add_argument("--as-of", type=date.fromisoformat, help="with --contracts: the day the Fed is taken as of, normally the window's first day")
    parser.add_argument("--name", default="fed-folder", help="with --contracts: the name the run is stored under")
    parser.add_argument("--window", default="2026-05-14 to 2026-05-22", help="with --contracts: the recorded span, for the report")
    parser.add_argument("--folder", help="with --contracts: the data folder's own path, when the list is piped in or mounted under another name")
    args = parser.parse_args(argv)
    folder_run: dict[str, Any] = {}
    if args.contracts:
        if args.as_of is None:
            parser.error("--contracts needs --as-of: the day the Fed is taken as of")
        if args.contracts == "-" and not args.folder:
            parser.error("--contracts - needs --folder: the data folder the list comes from")
        listed = seeker_folder.read_lines(sys.stdin) if args.contracts == "-" else seeker_folder.read_contracts(Path(args.contracts))
        folder = Path(args.folder) if args.folder else Path(args.contracts).parent
        what = f"the data folder {folder.name}/ ({args.window})"
        folder_run = {
            "contracts": listed, "run_topic": args.name, "today": args.as_of,
            "source": {"kind": "folder", "what": what, "path": str(folder), "window": args.window, "as_of": args.as_of.isoformat(), "contracts": len(listed)},
        }  # fmt: skip
    try:
        transport, note = transport_from_env(args.answers)
    except OSError:
        transport, note = None, "No folder for the model's answers; contracts no rule recognises are left unread."
    if isinstance(transport, Recorded) and note:
        transport.leave_requests = False  # nothing to send questions to: use the answers already recorded, and leave no question files behind on every run
    http = JsonHttp(timeout=30.0, attempts=4, backoff=1.5)
    try:
        report = run(http, topic_by_key(args.topic), transport=transport, model_note=note, store=not args.dry_run, **folder_run)
    except VenueError as error:
        print(f"Kalshi could not be read: {error}")
        return 1
    finally:
        http.close()
    print(f"Seeker, topic {report.topic}: {report.status.value}")
    print(f"  {report.headline}")
    if report.as_of:
        print(f"  the Fed as of {report.as_of}: upper bound {report.upper_bound_percent}%, settled moves {[(move['day'], move['bps']) for move in report.settled_moves]}")
    for kind, count in sorted(report.by_type.items()):
        print(f"  {count:>5}  {kind}")
    for item in report.recommendations[: args.show]:
        print(f"  - {item.type} ({item.strength}{' + move cap' if item.needs_move_cap else ''}{', cross-venue' if item.cross_venue else ''}): {item.statement}")
    for line in report.notes + report.errors[:3]:
        print(f"  note: {line[:300]}")
    if not args.dry_run and report.status is not AgentStatus.FAILED and not folder_run:
        print(f"  tasks handled {report.tasks_done}, still waiting {report.tasks_left}; candidate pairs new {report.pairs_proposed}, already listed {report.pairs_already_listed}")
    if folder_run and report.status is not AgentStatus.FAILED:
        could = sum(1 for item in report.recommendations if item.shape == Shape.SAME.value and item.cross_venue and item.strength == Strength.STRICT.value and not item.needs_move_cap)
        print(f"  stored as {report.topic!r}" if not args.dry_run else "  not stored (dry run)", f"| pairs that could go on the watchlist: {could}")
    if report.model:
        print(f"  model step: {report.model}" + (f", {report.model_tokens}" if report.model_tokens else ", every answer from the store"))
    return 1 if report.status is AgentStatus.FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
