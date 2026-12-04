"""The Verifier: once a day, are the fee rules still what the scanner assumes, and what is newly listed?

A run has three parts:

1. ``gather`` reads both venues, with no database open: every open contract of the topic, every
   place the venues state their fees, and the schedule the scanner's adapters build from them.
   The published examples and fee tables are recomputed with the scanner's own fee code.
2. ``conclude`` compares what was read with what is stored - the last version of each fee source
   and the contracts seen so far - stores what is new, and queues contracts for the Seeker.
3. If a model is configured, it reads the pages and the differences and says whether anything
   changes a fee the scanner charges (``arbscan.agents.llm``). What the program found is never
   overruled by the model; a changed page that the model finds harmless, with every published
   figure still reproduced, is reported as information instead of something to look at.

The Verifier changes no price and approves nothing. It reports, and it fills the Seeker's queue.
"""

from __future__ import annotations

import json
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from arbscan import ids
from arbscan.agents import fee_sources as fs
from arbscan.agents import listing, watch_rules
from arbscan.agents.report import (
    AgentStatus,
    AnchorCheck,
    ContractBrief,
    FeeModel,
    Finding,
    Handoff,
    ListingReport,
    LlmReview,
    Severity,
    SourceKind,
    SourceReport,
    SourceState,
    TaskReason,
    TaskStatus,
    VerifierReport,
)
from arbscan.agents.topics import Topic
from arbscan.contracts import DataOrigin, FeeSchedule, Venue
from arbscan.db.models import AgentRunRow, CandidatePairRow, FeeSourceVersionRow, MarketRow, SeekerTaskRow, TopicContractRow
from arbscan.db.session import session_scope
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import JsonHttp, VenueError

AGENT = "VERIFIER"
NEW_LISTED = 40  # new contracts named in a report, per venue; the count is always complete
RULES_FOR_REVIEW = 700  # characters of a new contract's rules shown to the reviewing model
RULES_SHOWN = 4000  # characters of a changed rule text kept in the report, before and after
CONTRACTS_FOR_REVIEW = 60
_LOCK_KEY = 0x56455249  # "VERI": one Verifier run at a time
_SCHEDULED = ("kalshi.api.series-fee-changes", "kalshi.api.event-fee-overrides")  # reported entry by entry, see _scheduled_findings


class VerifierBusy(RuntimeError):
    """Another Verifier run holds the lock; this one did nothing."""


# --------------------------------------------------------------------------------------------
# What a run reads
# --------------------------------------------------------------------------------------------


@dataclass
class Material:
    """Everything one run read from the venues."""

    topic: Topic
    started_at: datetime
    charge_step: Decimal
    kalshi: listing.Listing
    polymarket: listing.Listing
    readings: list[fs.Reading]
    fee_models: list[FeeModel]
    anchors: list[AnchorCheck]
    schedules: dict[Venue, FeeSchedule] = field(default_factory=dict)  # one modelled schedule per venue, for fee quotes

    def listing(self, venue: Venue) -> listing.Listing:
        return self.kalshi if venue is Venue.KALSHI else self.polymarket


def _api(spec: fs.SourceSpec, read: Callable[[], fs.Reading]) -> fs.Reading:
    try:
        return read()
    except VenueError as error:
        return fs.Reading(spec=spec, error=str(error))


def _fee_models(topic: Topic, kalshi: listing.Listing, polymarket: listing.Listing, charge_step: Decimal) -> tuple[list[FeeModel], dict[str, Any]]:
    """The schedule the scanner's adapters build for each family, and what the family's markets say about themselves."""
    models: list[FeeModel] = []
    polymarket_facts: dict[str, Any] = {}
    family_of = {contract.external_id: contract.family for contract in polymarket.contracts}
    for family in topic.families:
        for ticker in family.kalshi_series:
            series = next((item for item in kalshi.series if item["ticker"] == ticker), None)
            count = sum(1 for contract in kalshi.contracts if contract.series_ref == ticker)
            if series is None:
                models.append(
                    FeeModel(venue=Venue.KALSHI, family=family.key, applies_to=f"series {ticker}", schedule=None, formula="unknown", problem="The series could not be read from Kalshi.")
                )
                continue
            schedule = kalshi_venue.fee_schedule(series, charge_step=charge_step)
            reported = f"fee type {series.get('fee_type')!r}, multiplier {series.get('fee_multiplier')}"
            models.append(
                FeeModel(
                    venue=Venue.KALSHI,
                    family=family.key,
                    applies_to=f"series {ticker}, {count} open contracts ({reported})",
                    schedule=schedule,
                    formula=schedule.note if schedule and schedule.note else "not modelled",
                    problem=None if schedule else f"Kalshi reports {reported}, which is not a structure the scanner models, so these contracts cannot be priced.",
                )
            )

        markets = [market for market in polymarket.markets if family_of.get(market["conditionId"]) == family.key]
        groups: dict[str, tuple[FeeSchedule | None, list[dict[str, Any]]]] = {}
        for market in markets:
            schedule = polymarket_venue.fee_schedule(market)
            key = schedule.model_dump_json() if schedule else "none:" + json.dumps(fs.polymarket_fee_fields(market), sort_keys=True)
            groups.setdefault(key, (schedule, []))[1].append(market)
        for schedule, members in groups.values():
            fields = fs.polymarket_fee_fields(members[0])
            models.append(
                FeeModel(
                    venue=Venue.POLYMARKET,
                    family=family.key,
                    applies_to=f"{len(members)} open markets of the {family.title} events (fee type {fields['fee_type']!r}, rate {fields['rate']})",
                    schedule=schedule,
                    formula=schedule.note if schedule and schedule.note else "not modelled",
                    problem=None if schedule else f"Polymarket reports {fields} for these markets, which the scanner does not model, so they cannot be priced.",
                )
            )
        if markets:
            polymarket_facts[family.key] = {
                "fee_types": sorted({str(market.get("feeType")) for market in markets}),
                "taker_only": all((market.get("feeSchedule") or {}).get("takerOnly") is True for market in markets),
            }
    return models, polymarket_facts


def gather(http: JsonHttp, kalshi: kalshi_venue.KalshiClient, polymarket: polymarket_venue.PolymarketClient, topic: Topic, *, charge_step: Decimal, pause: float, now: datetime) -> Material:
    """Read the topic's contracts and every fee source. Network only."""
    kalshi_listing = listing.read_kalshi(kalshi, topic, pause=pause)
    polymarket_listing = listing.read_polymarket(polymarket, topic)
    topic_series = {item["ticker"] for item in kalshi_listing.series} | {ticker for family in topic.families for ticker in family.kalshi_series}

    readings: list[fs.Reading] = []
    if kalshi_listing.series:
        readings.append(fs.kalshi_series_fees(kalshi_listing.series))
    else:
        readings.append(fs.Reading(spec=fs.KALSHI_SERIES_FEES, error="; ".join(kalshi_listing.errors) or "no series returned"))
    readings.append(_api(fs.KALSHI_SERIES_FEE_CHANGES, lambda: fs.kalshi_series_fee_changes(kalshi.series_fee_changes(), topic_series)))
    readings.append(_api(fs.KALSHI_EVENT_FEE_OVERRIDES, lambda: fs.kalshi_event_fee_overrides(kalshi.event_fee_changes(), topic_series)))
    documents = {spec.key: fs.read_document(http, spec) for spec in fs.DOCUMENTS}
    readings += [documents[spec.key] for spec in fs.DOCUMENTS if spec.venue is Venue.KALSHI]
    if polymarket_listing.failed:
        readings.append(fs.Reading(spec=fs.POLYMARKET_MARKET_FEES, error="; ".join(polymarket_listing.errors)))
    else:
        readings.append(fs.polymarket_market_fees(polymarket_listing.markets))
    readings += [documents[spec.key] for spec in fs.DOCUMENTS if spec.venue is Venue.POLYMARKET]

    models, polymarket_facts = _fee_models(topic, kalshi_listing, polymarket_listing, charge_step)
    schedules: dict[Venue, FeeSchedule] = {}
    for model in models:
        if model.schedule is not None:
            schedules.setdefault(model.venue, model.schedule)

    anchors: list[AnchorCheck] = []
    rounding, fees_page = documents[fs.KALSHI_FEE_ROUNDING.key], documents[fs.POLYMARKET_FEES.key]
    for family in topic.families:
        if rounding.content is not None:
            anchors += fs.kalshi_anchors(rounding.content, next((m.schedule for m in models if m.venue is Venue.KALSHI and m.family == family.key), None), charge_step=charge_step)
        facts = polymarket_facts.get(family.key)
        if fees_page.content is not None and facts is not None:
            for model in (m for m in models if m.venue is Venue.POLYMARKET and m.family == family.key):
                fee_type = facts["fee_types"][0] if len(facts["fee_types"]) == 1 else None
                anchors += fs.polymarket_anchors(fees_page.content, model.schedule, fee_type=fee_type, taker_only=facts["taker_only"])
    unique: dict[tuple[str, str | None, str | None], AnchorCheck] = {}
    for anchor in anchors:
        unique.setdefault((anchor.name, anchor.published, anchor.scanner), anchor)

    return Material(
        topic=topic,
        started_at=now,
        charge_step=charge_step,
        kalshi=kalshi_listing,
        polymarket=polymarket_listing,
        readings=readings,
        fee_models=models,
        anchors=list(unique.values()),
        schedules=schedules,
    )


# --------------------------------------------------------------------------------------------
# The reviewing model's side of the contract
# --------------------------------------------------------------------------------------------


@dataclass
class CaseSource:
    key: str
    venue: Venue
    kind: SourceKind
    title: str
    url: str
    why: str
    state: SourceState
    shown: str  # exactly what the model is given for this source; quotes are checked against it
    diff: str | None = None
    error: str | None = None


@dataclass
class CaseContract:
    venue: Venue
    external_id: str
    title: str
    event_title: str | None
    family: str | None
    rules: str


@dataclass
class Case:
    """What the reviewing model is given, and the one thing it can ask the scanner to compute."""

    topic_title: str
    baseline: bool
    sources: list[CaseSource]
    fee_models: list[FeeModel]
    anchors: list[AnchorCheck]
    listings: list[ListingReport]
    new_contracts: list[CaseContract]
    new_contracts_left_out: int
    schedules: dict[Venue, FeeSchedule]
    charge_step: Decimal

    def quote(self, venue: Venue, price: Decimal, quantity: Decimal, balance_precision: Decimal | None = None) -> dict[str, str]:
        schedule = self.schedules.get(venue)
        if schedule is None:
            raise ValueError(f"the scanner has no fee schedule for {venue.value} contracts of this topic")
        if venue is Venue.KALSHI and balance_precision is not None:
            schedule = schedule.model_copy(update={"order_charge_step": balance_precision})
        return fs.fee_quote(schedule, price=price, quantity=quantity)


class Reviewer(Protocol):
    def review(self, case: Case) -> LlmReview: ...


# --------------------------------------------------------------------------------------------
# Comparing with what is stored
# --------------------------------------------------------------------------------------------


def _latest_version(session: Session, key: str) -> FeeSourceVersionRow | None:
    return session.scalars(
        select(FeeSourceVersionRow).where(FeeSourceVersionRow.source_key == key).order_by(FeeSourceVersionRow.first_seen_at.desc(), FeeSourceVersionRow.created_at.desc()).limit(1)
    ).first()


def _source_report(session: Session, run_id: UUID, reading: fs.Reading, now: datetime) -> SourceReport:
    """One source against its stored version; a new version is stored when it says something new."""
    spec = reading.spec
    latest = _latest_version(session, spec.key)
    report = SourceReport(
        key=spec.key, venue=spec.venue, kind=spec.kind, title=spec.title, url=spec.url, why=spec.why, state=SourceState.UNREADABLE, summary=reading.summary
    )
    if reading.error is not None:
        report.error = reading.error
        report.standing = spec.refuses_robots and latest is None
        if latest is not None:
            report.content_hash, report.version_since = latest.content_hash, latest.first_seen_at
        return report

    digest = reading.content_hash
    assert digest is not None
    report.content_hash = digest
    if latest is not None and latest.content_hash == digest:
        latest.last_seen_at, latest.last_seen_run_id = now, run_id
        report.state, report.version_since = SourceState.UNCHANGED, latest.first_seen_at
        return report

    session.add(
        FeeSourceVersionRow(
            id=uuid4(),
            source_key=spec.key,
            venue=spec.venue.value,
            kind=spec.kind.value,
            url=spec.fetch_url or spec.url,
            content_hash=digest,
            content=reading.content,
            first_seen_at=now,
            first_seen_run_id=run_id,
            last_seen_at=now,
            last_seen_run_id=run_id,
        )
    )
    report.version_since = now
    if latest is None:
        report.state = SourceState.FIRST_READ
        return report
    report.state, report.previous_hash = SourceState.CHANGED, latest.content_hash
    if reading.entries is not None and latest.content is not None:
        changes = fs.entry_changes(json.loads(latest.content), reading.entries)
        report.changes, report.changes_total = changes[: fs.CHANGES_KEPT], len(changes)
    elif reading.content is not None and latest.content is not None:
        report.diff = fs.text_diff(latest.content, reading.content)
    return report


def _brief(contract: listing.Listed, paired: bool) -> ContractBrief:
    return ContractBrief(
        venue=contract.venue,
        external_id=contract.external_id,
        title=contract.title,
        event_title=contract.event_title,
        event_ref=contract.event_ref,
        series_ref=contract.series_ref,
        family=contract.family,
        listed_at=contract.listed_at,
        close_at=contract.close_at,
        url=contract.url,
        paired=paired,
    )


@dataclass
class _ListingOutcome:
    report: ListingReport
    new: list[listing.Listed] = field(default_factory=list)  # appeared since the last run (never on a baseline)
    queued: dict[str, int] = field(default_factory=dict)


def _apply_listing(
    session: Session, run_id: UUID, topic: Topic, read: listing.Listing, *, paired: set[tuple[str, str]], pending: dict[UUID, SeekerTaskRow], now: datetime
) -> _ListingOutcome:
    """Store one venue's listing: new contracts, changed rules, contracts no longer listed, and the Seeker's tasks."""
    venue = read.venue
    report = ListingReport(venue=venue, ok=not read.failed, error="; ".join(read.errors) or None, series=read.groups, events=read.events, open_contracts=len(read.contracts))
    outcome = _ListingOutcome(report=report)
    if read.failed:
        return outcome
    existing = {
        row.external_id: row for row in session.scalars(select(TopicContractRow).where(TopicContractRow.topic == topic.key, TopicContractRow.venue == venue.value))
    }
    report.baseline = not existing

    def queue(row: TopicContractRow, reason: TaskReason) -> None:
        if row.id in pending:
            return
        task = SeekerTaskRow(id=uuid4(), contract_id=row.id, topic=topic.key, reason=reason.value, status=TaskStatus.PENDING.value, created_run_id=run_id)
        session.add(task)
        pending[row.id] = task
        outcome.queued[reason.value] = outcome.queued.get(reason.value, 0) + 1

    rules_changed: list[listing.Listed] = []
    rules_before: dict[str, str] = {}
    for contract in read.contracts:
        is_paired = (venue.value, contract.external_id) in paired
        report.by_family[contract.family or "other"] = report.by_family.get(contract.family or "other", 0) + 1
        report.paired += is_paired
        row = existing.get(contract.external_id)
        if row is None:
            row = TopicContractRow(
                id=ids.topic_contract_id(topic.key, venue.value, contract.external_id),
                topic=topic.key,
                venue=venue.value,
                external_id=contract.external_id,
                rules=contract.rules,
                rules_hash=contract.rules_hash,
                baseline=report.baseline,
                first_seen_at=now,
                first_seen_run_id=run_id,
            )
            session.add(row)
            if not report.baseline:
                outcome.new.append(contract)
            if not is_paired:
                queue(row, TaskReason.BASELINE if report.baseline else TaskReason.NEW_CONTRACT)
        elif row.rules_hash != contract.rules_hash:
            rules_before[contract.external_id] = row.rules
            row.rules, row.rules_hash = contract.rules, contract.rules_hash
            rules_changed.append(contract)
            queue(row, TaskReason.RULES_CHANGED)
        row.title = contract.title
        row.event_ref, row.event_title, row.series_ref = contract.event_ref, contract.event_title, contract.series_ref
        row.family, row.outcome_label, row.url = contract.family, contract.outcome_label, contract.url
        row.listed_at, row.close_at, row.fee = contract.listed_at, contract.close_at, contract.fee
        row.last_seen_at, row.last_seen_run_id, row.gone_at = now, run_id, None

    listed = {contract.external_id for contract in read.contracts}
    for external_id, row in existing.items():
        if external_id in listed or row.gone_at is not None or not read.covers(row.series_ref):
            continue
        row.gone_at = now
        report.gone_total += 1
        task = pending.pop(row.id, None)
        if task is not None:
            task.status, task.handled_at, task.handled_run_id = TaskStatus.DISMISSED.value, now, run_id
            task.result = {"why": "the contract was no longer listed when the Verifier next looked"}

    def order(contract: listing.Listed) -> tuple[bool, float]:
        return (contract.family is None, -(contract.listed_at.timestamp() if contract.listed_at else 0.0))

    report.new_total = len(outcome.new)
    report.new = [_brief(contract, (venue.value, contract.external_id) in paired) for contract in sorted(outcome.new, key=order)[:NEW_LISTED]]
    report.rules_changed_total = len(rules_changed)
    report.rules_changed = [
        _brief(contract, (venue.value, contract.external_id) in paired).model_copy(
            update={"rules_before": rules_before.get(contract.external_id, "")[:RULES_SHOWN], "rules_after": contract.rules[:RULES_SHOWN]}
        )
        for contract in sorted(rules_changed, key=order)[:NEW_LISTED]
    ]
    session.flush()
    return outcome


def _paired(session: Session) -> set[tuple[str, str]]:
    """Venue and id of every live market that is already in a candidate pair."""
    in_pair = or_(MarketRow.id.in_(select(CandidatePairRow.kalshi_market_id)), MarketRow.id.in_(select(CandidatePairRow.polymarket_market_id)))
    return {(venue, external_id) for venue, external_id in session.execute(select(MarketRow.venue, MarketRow.external_id).where(MarketRow.data_origin == DataOrigin.LIVE.value, in_pair))}


def _last_review(session: Session, topic: Topic) -> tuple[datetime, dict[str, str]] | None:
    """When a model last reviewed this topic, and which version of each source it read."""
    row = session.scalars(
        select(AgentRunRow).where(AgentRunRow.agent == AGENT, AgentRunRow.topic == topic.key, AgentRunRow.llm_model.is_not(None)).order_by(AgentRunRow.started_at.desc()).limit(1)
    ).first()
    if row is None:
        return None
    return row.started_at, dict((row.report.get("llm") or {}).get("covered") or {})


# --------------------------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------------------------


def _money_words(value: Any) -> str:
    return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)


def _source_findings(source: SourceReport, llm_cleared: set[Venue], anchors_pass: dict[Venue, bool]) -> list[Finding]:
    """What one source's state means for a reader."""
    fees = dict(area="FEES", venue=source.venue, source_key=source.key)
    if source.state is SourceState.UNREADABLE:
        if source.standing:
            return [
                Finding(
                    severity=Severity.INFO,
                    title=f"{source.title} cannot be read automatically",
                    detail=f"{source.error}. It has never been readable here, so it is not checked; open it by hand when the fee figures matter. {source.why}",
                    **{**fees, "area": "SOURCES"},
                )
            ]
        since = f" It was last read on {source.version_since:%Y-%m-%d}." if source.version_since else ""
        return [Finding(severity=Severity.REVIEW, title=f"{source.title} could not be read", detail=f"{source.error}.{since} {source.why}", **{**fees, "area": "SOURCES"})]
    if source.state is SourceState.FIRST_READ or source.key in _SCHEDULED:
        return []
    findings: list[Finding] = []
    if source.kind is SourceKind.API:
        changed = [change for change in source.changes if change.change == "CHANGED"]
        added = sum(1 for change in source.changes if change.change == "ADDED")
        removed = sum(1 for change in source.changes if change.change == "REMOVED")
        for change in changed:
            findings.append(
                Finding(
                    severity=Severity.REVIEW,
                    title=f"{source.venue.value.title()} changed the fee of {change.key}",
                    detail=f"Before: {_money_words(change.before)}. Now: {_money_words(change.after)}. {source.why}",
                    **fees,
                )
            )
        if source.state is SourceState.CHANGED and (added or removed):
            more = f" ({source.changes_total} entries differ in all)" if source.changes_total > len(source.changes) else ""
            findings.append(
                Finding(severity=Severity.INFO, title=f"{source.title}: {added} entries added, {removed} removed{more}", detail="Newly listed or delisted; no existing entry's fee differs unless listed above.", **fees)
            )
        return findings
    if source.state is SourceState.CHANGED:
        harmless = source.venue in llm_cleared and anchors_pass.get(source.venue, False)
        findings.append(
            Finding(
                severity=Severity.INFO if harmless else Severity.REVIEW,
                title=f"{source.title} changed",
                detail=(
                    "The reviewing model read the change and found nothing that alters a fee the scanner charges, and every published figure is still reproduced. "
                    if harmless
                    else "Read the difference below before relying on the fee figures. "
                )
                + source.why,
                **fees,
            )
        )
    return findings


def _scheduled_findings(source: SourceReport, entries: dict[str, Any] | None) -> list[Finding]:
    """Scheduled fee changes and event overrides are reported for as long as they exist, not only when they appear."""
    if not entries:
        return []
    new_keys = {change.key for change in source.changes if change.change == "ADDED"} if source.state is SourceState.CHANGED else set(entries if source.state is SourceState.FIRST_READ else ())
    findings = []
    for key, entry in sorted(entries.items()):
        if source.key == fs.KALSHI_EVENT_FEE_OVERRIDES.key:
            findings.append(
                Finding(
                    severity=Severity.REVIEW,
                    area="FEES",
                    venue=Venue.KALSHI,
                    source_key=source.key,
                    title=f"Kalshi event {entry.get('event_ticker')} has its own fees",
                    detail=f"Override: type {entry.get('fee_type_override')}, multiplier {entry.get('fee_multiplier_override')}, from {entry.get('scheduled_ts')}. "
                    "The scanner prices with the series' fees, so its Kalshi fee is wrong for this event until overrides are modelled.",
                )
            )
        else:
            findings.append(
                Finding(
                    severity=Severity.REVIEW if key in new_keys else Severity.INFO,
                    area="FEES",
                    venue=Venue.KALSHI,
                    source_key=source.key,
                    title=f"Kalshi will change the fee of series {entry.get('series_ticker')} on {str(entry.get('scheduled_ts'))[:10]}",
                    detail=f"To type {entry.get('fee_type')}, multiplier {entry.get('fee_multiplier')}. The scanner picks the new values up from the API when they take effect; "
                    "any result computed for a later date with today's fees would be wrong.",
                )
            )
    return findings


def _program_findings(report: VerifierReport, material: Material, new_contracts: list[listing.Listed], *, cleared: set[Venue]) -> list[Finding]:
    """What the program itself found. ``cleared`` names the venues whose page changes a reviewing model found harmless."""
    anchors_pass = {venue: all(anchor.state == "PASS" for anchor in material.anchors if anchor.venue is venue) for venue in Venue}
    entries = {reading.spec.key: reading.entries for reading in material.readings}
    findings: list[Finding] = []
    for source in report.sources:
        findings += _source_findings(source, cleared, anchors_pass)
        if source.key in (fs.KALSHI_SERIES_FEE_CHANGES.key, fs.KALSHI_EVENT_FEE_OVERRIDES.key):
            findings += _scheduled_findings(source, entries.get(source.key))
    for model in material.fee_models:
        if model.problem:
            findings.append(Finding(severity=Severity.REVIEW, area="FEES", venue=model.venue, title=f"The scanner cannot price {model.venue.value.title()} fees for {model.applies_to}", detail=model.problem))
    for anchor in material.anchors:
        if anchor.state != "PASS":
            findings.append(
                Finding(
                    severity=Severity.REVIEW,
                    area="FEES",
                    venue=anchor.venue,
                    source_key=anchor.source_key,
                    title=f"{anchor.venue.value.title()} fee check {'failed' if anchor.state == 'FAIL' else 'could not be made'}: {anchor.what}",
                    detail=anchor.detail or f"The page says {anchor.published}; the scanner computes {anchor.scanner}.",
                )
            )
    expected = {Venue.KALSHI: fs.KALSHI_FEE_ROUNDING.key, Venue.POLYMARKET: fs.POLYMARKET_FEES.key}
    for venue, key in expected.items():
        if not any(anchor.venue is venue for anchor in material.anchors):
            findings.append(
                Finding(severity=Severity.REVIEW, area="FEES", venue=venue, source_key=key, title=f"{venue.value.title()}'s published fee figures were not checked", detail="The page they are on, or the venue's contracts, could not be read in this run.")
            )
    for item in report.listings:
        if item.error:
            findings.append(
                Finding(
                    severity=Severity.REVIEW,
                    area="CONTRACTS",
                    venue=item.venue,
                    title=f"{item.venue.value.title()}'s listing {'could not be read' if not item.ok else 'is incomplete'}",
                    detail=f"{item.error}. Contracts there are neither reported as new nor as gone until it reads again.",
                )
            )
        if item.new_total:
            in_family = sum(1 for contract in new_contracts if contract.venue is item.venue and contract.family)
            findings.append(
                Finding(
                    severity=Severity.INFO,
                    area="CONTRACTS",
                    venue=item.venue,
                    title=f"{item.new_total} new contract{'s' if item.new_total != 1 else ''} on {item.venue.value.title()}",
                    detail=f"{in_family} in a family the scanner can pair by name, {item.new_total - in_family} outside. All are in the Seeker's queue.",
                )
            )
        if item.rules_changed_total:
            findings.append(
                Finding(
                    severity=Severity.INFO,
                    area="CONTRACTS",
                    venue=item.venue,
                    title=f"{item.rules_changed_total} contract{'s' if item.rules_changed_total != 1 else ''} on {item.venue.value.title()} changed rule text",
                    detail="A pair that was approved for the old text goes back to awaiting review; the contracts are queued for the Seeker again.",
                )
            )
    watch = report.watchlist_rules
    if watch is not None and watch.changes:
        approved = sum(1 for change in watch.changes if change.was_approved)
        findings.append(
            Finding(
                severity=Severity.REVIEW,
                area="RULES",
                title=f"{len(watch.changes)} watchlist contract{'s' if len(watch.changes) != 1 else ''} changed rule text since {watch.since:%Y-%m-%d %H:%M} UTC",
                detail=(f"{approved} of them belonged to an approved pair, which is back to awaiting review. " if approved else "")
                + "Compare the two texts on the Watchlist page before approving again.",
            )
        )
    if watch is not None and watch.errors:
        findings.append(Finding(severity=Severity.INFO, area="RULES", title=f"{len(watch.errors)} watchlist contract{'s' if len(watch.errors) != 1 else ''} could not be read again", detail="; ".join(watch.errors[:5])))
    return findings


def _fee_changed(source: SourceReport) -> bool:
    """Whether a source's change is one of wording or of an existing entry, as opposed to entries coming and going."""
    if source.state is not SourceState.CHANGED:
        return False
    return source.kind is not SourceKind.API or any(change.change == "CHANGED" for change in source.changes)


def _headline(report: VerifierReport, review: int) -> str:
    parts: list[str] = []
    readable = [source for source in report.sources if source.state is not SourceState.UNREADABLE]
    changed = [source for source in readable if _fee_changed(source)]
    if report.baseline:
        contracts = sum(item.open_contracts for item in report.listings)
        parts.append(f"First run: {len(readable)} fee sources and {contracts} contracts recorded as the baseline")
    elif changed:
        parts.append(f"{len(changed)} fee source{'s' if len(changed) != 1 else ''} changed")
    else:
        parts.append("No fee source changed")
    if report.anchors:
        passed = sum(1 for anchor in report.anchors if anchor.state == "PASS")
        parts.append(f"{passed} of {len(report.anchors)} published fee figures reproduced by the scanner's code")
    new = sum(item.new_total for item in report.listings)
    if not report.baseline:
        parts.append(f"{new} new contract{'s' if new != 1 else ''}" if new else "no new contracts")
    if report.watchlist_rules is not None:
        changed_rules = len(report.watchlist_rules.changes)
        parts.append(f"{changed_rules} watchlist rule change{'s' if changed_rules != 1 else ''}" if changed_rules else f"watchlist rules unchanged ({report.watchlist_rules.read} contracts read)")
    if report.handoff.queued:
        parts.append(f"{report.handoff.queued} handed to the Seeker")
    text_ = "; ".join(parts) + "."
    return text_ + (f" {review} finding{'s' if review != 1 else ''} to look at." if review else "")


# --------------------------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------------------------


def conclude(
    session: Session, run_id: UUID, material: Material, *, reviewer: Reviewer | None, llm_off_reason: str | None, now: datetime, rules_reader: watch_rules.Reader | None = None
) -> VerifierReport:
    """Compare what was read with what is stored, store what is new, and write the report."""
    topic = material.topic
    if not session.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _LOCK_KEY}).scalar():
        raise VerifierBusy("another Verifier run is in progress")
    run = AgentRunRow(id=run_id, agent=AGENT, topic=topic.key, status=AgentStatus.RUNNING.value, started_at=material.started_at, report={})
    session.add(run)
    session.flush()

    report = VerifierReport(topic=topic.key, topic_title=topic.title, started_at=material.started_at, fee_models=material.fee_models, anchors=material.anchors)
    report.sources = [_source_report(session, run_id, reading, now) for reading in material.readings]
    session.flush()

    paired = _paired(session)
    pending = {
        task.contract_id: task for task in session.scalars(select(SeekerTaskRow).where(SeekerTaskRow.topic == topic.key, SeekerTaskRow.status == TaskStatus.PENDING.value))
    }
    outcomes = [_apply_listing(session, run_id, topic, read, paired=paired, pending=pending, now=now) for read in (material.kalshi, material.polymarket)]
    report.listings = [outcome.report for outcome in outcomes]
    since = watch_rules.previous_run_start(session, AGENT, material.started_at)
    try:
        report.watchlist_rules = watch_rules.check(session, rules_reader, now=now, since=since)
    except Exception as error:  # noqa: BLE001 - the rest of the run stands without it
        report.errors.append(f"watchlist rules check: {type(error).__name__}: {error}"[:300])
    readable_listings = [item for item in report.listings if item.ok]
    report.baseline = bool(readable_listings) and all(item.baseline for item in readable_listings)
    queued: dict[str, int] = {}
    for outcome in outcomes:
        for reason, count in outcome.queued.items():
            queued[reason] = queued.get(reason, 0) + count
    report.handoff = Handoff(
        queued=sum(queued.values()),
        queued_by_reason=queued,
        pending=session.scalar(select(func.count()).select_from(SeekerTaskRow).where(SeekerTaskRow.topic == topic.key, SeekerTaskRow.status == TaskStatus.PENDING.value)) or 0,
    )

    # The reviewing model, when there is one and something it has not read yet.
    new_contracts = [contract for outcome in outcomes for contract in outcome.new]
    documents = {
        source.key: source.content_hash for source in report.sources if source.kind is not SourceKind.API and source.state is not SourceState.UNREADABLE and source.content_hash
    }
    if reviewer is None:
        report.llm = LlmReview(state="NOT_CONFIGURED", reason=llm_off_reason)
    else:
        last = _last_review(session, topic)
        unread = [key for key, digest in documents.items() if last is None or last[1].get(key) != digest]
        fee_matter = any(finding.severity is Severity.REVIEW and finding.area == "FEES" for finding in _program_findings(report, material, new_contracts, cleared=set()))
        if last is not None and not unread and not new_contracts and not fee_matter:
            report.llm = LlmReview(
                state="SKIPPED", reason=f"Nothing new since the review of {last[0]:%Y-%m-%d %H:%M} UTC: every page reads the same, no fee entry changed and no contract was listed."
            )
        else:
            report.llm = _review(reviewer, material, report, new_contracts)
            if report.llm.state == "DONE":
                report.llm.covered = documents
                report.handoff.note = report.llm.handoff_note

    cleared = {verdict.venue for verdict in report.llm.fee_rules if verdict.verdict == "CONSISTENT" and not verdict.needs_person} if report.llm.state == "DONE" else set()
    findings = _program_findings(report, material, new_contracts, cleared=cleared)
    if report.llm.state == "FAILED":
        findings.append(Finding(severity=Severity.REVIEW, area="AGENT", title="The reviewing model could not complete its review", detail=report.llm.reason))
    for verdict in report.llm.fee_rules:
        if verdict.needs_person or verdict.verdict != "CONSISTENT":
            findings.append(
                Finding(severity=Severity.REVIEW, area="AGENT", venue=verdict.venue, title=f"Model review, {verdict.venue.value.title()} fees: {verdict.verdict.replace('_', ' ').lower()}", detail=verdict.action or verdict.summary)
            )
    findings += [Finding(severity=Severity.REVIEW, area="AGENT", title="The reviewing model asks for a look", detail=note) for note in report.llm.attention]
    report.findings = sorted(findings, key=lambda finding: finding.severity is not Severity.REVIEW)

    review = sum(1 for finding in report.findings if finding.severity is Severity.REVIEW)
    nothing_read = all(not item.ok for item in report.listings) and all(source.state is SourceState.UNREADABLE for source in report.sources)
    report.status = AgentStatus.FAILED if nothing_read else AgentStatus.ATTENTION if review else AgentStatus.OK
    report.errors = [error for read in (material.kalshi, material.polymarket) for error in read.errors] + report.errors
    report.headline = "Nothing could be read from either venue." if nothing_read else _headline(report, review)
    report.finished_at = datetime.now(timezone.utc)

    run.status, run.headline, run.finished_at = report.status.value, report.headline, report.finished_at
    run.llm_model = report.llm.model if report.llm.state == "DONE" else None
    run.report = report.model_dump(mode="json")
    return report


def _review(reviewer: Reviewer, material: Material, report: VerifierReport, new_contracts: list[listing.Listed]) -> LlmReview:
    """Hand the case to the model. A failure is reported, never raised: the rest of the run stands without it."""
    readings = {reading.spec.key: reading for reading in material.readings}
    sources = []
    for source in report.sources:
        reading = readings[source.key]
        if source.state is SourceState.UNREADABLE:
            shown = ""
        elif source.kind is SourceKind.DOCUMENT:
            shown = reading.content or ""
        else:
            changes = "\n".join(f"{change.change} {change.key}: {_money_words(change.before)} -> {_money_words(change.after)}" for change in source.changes)
            shown = (reading.summary or "") + (f"\nDifferences from the stored version ({source.changes_total}):\n{changes}" if changes else "")
        sources.append(
            CaseSource(key=source.key, venue=source.venue, kind=source.kind, title=source.title, url=source.url, why=source.why, state=source.state, shown=shown, diff=source.diff, error=source.error)
        )
    ordered = sorted(new_contracts, key=lambda contract: contract.family is None)
    case = Case(
        topic_title=material.topic.title,
        baseline=report.baseline,
        sources=sources,
        fee_models=material.fee_models,
        anchors=material.anchors,
        listings=report.listings,
        new_contracts=[
            CaseContract(venue=c.venue, external_id=c.external_id, title=c.title, event_title=c.event_title, family=c.family, rules=c.rules[:RULES_FOR_REVIEW])
            for c in ordered[:CONTRACTS_FOR_REVIEW]
        ],
        new_contracts_left_out=max(0, len(ordered) - CONTRACTS_FOR_REVIEW),
        schedules=material.schedules,
        charge_step=material.charge_step,
    )
    try:
        return reviewer.review(case)
    except Exception as error:  # noqa: BLE001 - whatever the model call raises must not lose the run
        return LlmReview(state="FAILED", reason=f"{type(error).__name__}: {error}"[:600])


def run(
    http: JsonHttp,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    topic: Topic,
    *,
    charge_step: Decimal,
    pause: float,
    reviewer: Reviewer | None = None,
    llm_off_reason: str | None = None,
) -> VerifierReport:
    """One Verifier run, stored. A run that breaks is stored as FAILED with what went wrong."""
    started = datetime.now(timezone.utc)
    run_id = uuid4()
    try:
        material = gather(http, kalshi, polymarket, topic, charge_step=charge_step, pause=pause, now=started)
        with session_scope() as session:
            from arbscan.agents.propose import Venues  # here, not at the top: propose imports the Seeker, which imports this package

            reader = Venues(http, kalshi_base=kalshi.base_url, charge_step=charge_step)
            return conclude(session, run_id, material, reviewer=reviewer, llm_off_reason=llm_off_reason, now=started, rules_reader=reader)
    except VerifierBusy:
        raise
    except Exception as error:  # noqa: BLE001 - recorded below, then reported to the caller through the report
        report = VerifierReport(
            topic=topic.key,
            topic_title=topic.title,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            status=AgentStatus.FAILED,
            headline=f"The run broke: {type(error).__name__}: {error}"[:300],
            errors=[traceback.format_exc()],
        )
        with session_scope() as session:
            session.add(
                AgentRunRow(
                    id=uuid4(),
                    agent=AGENT,
                    topic=topic.key,
                    status=AgentStatus.FAILED.value,
                    started_at=started,
                    finished_at=report.finished_at,
                    headline=report.headline,
                    report=report.model_dump(mode="json"),
                    error=report.errors[0],
                )
            )
        return report


def last_run_at(session: Session, topic: Topic, *, finished_only: bool) -> datetime | None:
    """When the Verifier last ran on a topic; with ``finished_only``, when it last ran to the end."""
    query = select(func.max(AgentRunRow.started_at)).where(AgentRunRow.agent == AGENT, AgentRunRow.topic == topic.key)
    if finished_only:
        query = query.where(AgentRunRow.status != AgentStatus.FAILED.value)
    return session.scalar(query)
