"""Endpoints over the agents: the Verifier's reports and the queue it leaves for the Seeker.

Read-only. A run is started by the worker's schedule or from the command line
(``python -m arbscan verifier``), never from here.
"""

from __future__ import annotations

import os
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arbscan.agents import verifier
from arbscan.agents.report import Severity, TaskStatus, VerifierReport
from arbscan.api.deps import Db
from arbscan.api.schemas import AgentRunOut, SeekerQueueOut, SeekerTaskOut, VerifierOut
from arbscan.db.models import AgentRunRow, SeekerTaskRow, TopicContractRow

router = APIRouter()


def _run_out(run: AgentRunRow) -> AgentRunOut:
    findings = run.report.get("findings") or []
    return AgentRunOut(
        id=run.id,
        agent=run.agent,
        topic=run.topic,
        status=run.status,
        started_at=run.started_at,
        finished_at=run.finished_at,
        headline=run.headline,
        llm_model=run.llm_model,
        review_findings=sum(1 for finding in findings if finding.get("severity") == Severity.REVIEW.value),
    )


def _task_out(task: SeekerTaskRow, contract: TopicContractRow) -> SeekerTaskOut:
    return SeekerTaskOut(
        id=task.id,
        reason=task.reason,
        status=task.status,
        created_at=task.created_at,
        venue=contract.venue,
        external_id=contract.external_id,
        title=contract.title,
        event_title=contract.event_title,
        family=contract.family,
        url=contract.url,
        listed_at=contract.listed_at,
        close_at=contract.close_at,
    )


def _queue(session: Session, limit: int) -> SeekerQueueOut:
    pending = SeekerTaskRow.status == TaskStatus.PENDING.value
    joined = select(SeekerTaskRow, TopicContractRow).join(TopicContractRow, TopicContractRow.id == SeekerTaskRow.contract_id).where(pending)
    by_reason = dict(session.execute(select(SeekerTaskRow.reason, func.count()).where(pending).group_by(SeekerTaskRow.reason)).all())
    by_venue = dict(
        session.execute(
            select(TopicContractRow.venue, func.count()).join(SeekerTaskRow, SeekerTaskRow.contract_id == TopicContractRow.id).where(pending).group_by(TopicContractRow.venue)
        ).all()
    )
    in_family = session.scalar(
        select(func.count()).select_from(SeekerTaskRow).join(TopicContractRow, TopicContractRow.id == SeekerTaskRow.contract_id).where(pending, TopicContractRow.family.is_not(None))
    )
    rows = session.execute(
        joined.order_by(TopicContractRow.family.is_(None), SeekerTaskRow.created_at.desc(), TopicContractRow.close_at, TopicContractRow.venue, TopicContractRow.external_id).limit(limit)
    ).all()
    return SeekerQueueOut(
        pending=sum(by_reason.values()),
        by_reason=by_reason,
        by_venue=by_venue,
        in_family=in_family or 0,
        oldest_at=session.scalar(select(func.min(SeekerTaskRow.created_at)).where(pending)),
        tasks=[_task_out(task, contract) for task, contract in rows],
    )


@router.get("/api/agents/verifier", response_model=VerifierOut)
def get_verifier(session: Db, run_id: UUID | None = None, runs: int = Query(default=14, ge=1, le=90), tasks: int = Query(default=30, ge=0, le=500)) -> VerifierOut:
    """The Verifier's latest run (or the run asked for) with its report, recent runs, and the Seeker's queue."""
    recent = session.scalars(select(AgentRunRow).where(AgentRunRow.agent == verifier.AGENT).order_by(AgentRunRow.started_at.desc()).limit(runs)).all()
    if run_id is not None:
        run = session.get(AgentRunRow, run_id)
        if run is None or run.agent != verifier.AGENT:
            raise HTTPException(status_code=404, detail="run not found")
    else:
        run = recent[0] if recent else None
    interval = os.environ.get("VERIFIER_INTERVAL_HOURS")
    return VerifierOut(
        run=_run_out(run) if run is not None else None,
        report=VerifierReport.model_validate(run.report) if run is not None and run.report else None,
        runs=[_run_out(item) for item in recent],
        queue=_queue(session, tasks),
        interval_hours=int(interval) if interval and interval.isdigit() else None,
    )


@router.get("/api/agents/seeker/tasks", response_model=list[SeekerTaskOut])
def list_seeker_tasks(
    session: Db, status: TaskStatus = TaskStatus.PENDING, venue: str | None = None, family: str | None = None, limit: int = Query(default=100, ge=1, le=1000)
) -> list[SeekerTaskOut]:
    """Contracts handed to the Seeker, newest first."""
    query = select(SeekerTaskRow, TopicContractRow).join(TopicContractRow, TopicContractRow.id == SeekerTaskRow.contract_id).where(SeekerTaskRow.status == status.value)
    if venue is not None:
        query = query.where(TopicContractRow.venue == venue.upper())
    if family is not None:
        query = query.where(TopicContractRow.family == family)
    rows = session.execute(query.order_by(SeekerTaskRow.created_at.desc(), TopicContractRow.venue, TopicContractRow.external_id).limit(limit)).all()
    return [_task_out(task, contract) for task, contract in rows]


@router.get("/api/agents/daily")
def daily_update(session: Db) -> dict:
    """The "Daily update" bar of the web app: what the Verifier's latest run found changed, rules first.

    Rules: every watchlist contract read again from its venue, and each rule text that changed since
    the run before, with both texts; and the topic's contracts whose rule text changed. Then new
    contracts, changed fee sources and the findings that ask for a person.
    """
    run = session.scalars(select(AgentRunRow).where(AgentRunRow.agent == verifier.AGENT).order_by(AgentRunRow.started_at.desc()).limit(1)).first()
    interval = os.environ.get("VERIFIER_INTERVAL_HOURS")
    hours = int(interval) if interval and interval.isdigit() else 24
    if run is None or not run.report:
        return {"run": None, "interval_hours": hours}
    report = VerifierReport.model_validate(run.report)
    watch = report.watchlist_rules
    topic_changes = [
        {**brief.model_dump(mode="json"), "venue": brief.venue.value}
        for listing in report.listings
        for brief in listing.rules_changed
    ]
    from datetime import timedelta

    return {
        "run": {"id": str(run.id), "status": run.status, "started_at": run.started_at, "finished_at": run.finished_at, "headline": run.headline},
        "interval_hours": hours,
        "next_due": (run.started_at + timedelta(hours=hours)) if run.started_at else None,
        "baseline": report.baseline,
        "watchlist": watch.model_dump(mode="json") if watch is not None else None,
        "topic_rules_changed": sum(listing.rules_changed_total for listing in report.listings),
        "topic_rule_changes": topic_changes,
        "new_contracts": sum(listing.new_total for listing in report.listings),
        "gone_contracts": sum(listing.gone_total for listing in report.listings),
        "fee_sources_changed": [source.title for source in report.sources if source.state.value == "CHANGED"],
        "review": [finding.model_dump(mode="json") for finding in report.findings if finding.severity is Severity.REVIEW],
    }
