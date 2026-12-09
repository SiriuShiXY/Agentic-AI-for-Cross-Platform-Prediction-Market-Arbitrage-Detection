"""Endpoint over the Seeker: one of its runs and the relations it recommends.

Read-only. A run is started from the command line (``python -m arbscan.agents.seeker``), never
from here, and a recommendation is only ever a proposal for a person.

Without ``run_id`` or ``source`` it answers with the run the desk works on
(``arbscan.agents.propose.desk_run``): the Seeker's run over the recorded Fed data folder, unless
``SEEKER_DESK_SOURCE`` names another source.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select

from arbscan.agents import seeker
from arbscan.agents.propose import desk_run, listed_pairs, not_eligible, ref_of, source_words
from arbscan.api.deps import Db
from arbscan.db.models import AgentRunRow

router = APIRouter()


class SeekerRunOut(BaseModel):
    id: UUID
    status: str
    started_at: datetime
    finished_at: datetime | None
    headline: str | None
    llm_model: str | None


class SeekerOut(BaseModel):
    run: SeekerRunOut | None
    source: str | None  # where the run's contracts came from, in one phrase
    report: dict[str, Any] | None  # arbscan.agents.seeker.SeekerReport without its recommendations and contract records
    recommendations: list[dict[str, Any]]
    matching: int  # recommendations that pass the filters, before ``limit``
    stored: int  # recommendations kept with the run
    runs: list[SeekerRunOut]


def _run_out(run: AgentRunRow) -> SeekerRunOut:
    return SeekerRunOut(id=run.id, status=run.status, started_at=run.started_at, finished_at=run.finished_at, headline=run.headline, llm_model=run.llm_model)


@router.get("/api/agents/seeker", response_model=SeekerOut)
def get_seeker(
    session: Db,
    run_id: UUID | None = None,
    source: str | None = Query(default=None, max_length=60, description="which run: 'fed-folder' for the recorded Fed data folder, 'fed' for what the venues list today. Default: the desk's source"),
    type: str | None = Query(default=None, description="EQUIVALENT, COMPLEMENT, SUBSET, PARTITION or CROSS_HORIZON"),
    where: str | None = Query(default=None, description="'cross' for relations across the two venues, 'one' for one venue"),
    tier: str | None = Query(default=None, description="'strict', 'calm' (holds unless the Fed moves between meetings) or 'capped' (rests on a limit to the size of moves)"),
    q: str | None = Query(default=None, max_length=200, description="words every recommendation has to mention, in its statement or in one of its contracts"),
    limit: int = Query(default=100, ge=1, le=500),
) -> SeekerOut:
    """The run the desk works on (or the run asked for) and the relations it recommends, best first."""
    recent = session.scalars(select(AgentRunRow).where(AgentRunRow.agent == seeker.AGENT).order_by(AgentRunRow.started_at.desc()).limit(14)).all()
    if run_id is not None:
        run = session.get(AgentRunRow, run_id)
        if run is None or run.agent != seeker.AGENT:
            raise HTTPException(status_code=404, detail="run not found")
    else:
        run = desk_run(session, source) or (recent[0] if recent and source is None else None)
    if run is None:
        return SeekerOut(run=None, source=None, report=None, recommendations=[], matching=0, stored=0, runs=[_run_out(item) for item in recent])
    report = dict(run.report or {})
    items = list(report.pop("recommendations", []) or [])
    report.pop("contract_records", None)  # what `propose` stores a closed contract from; long, and of no use to a reader
    for name in ("agent_items", "agent_calls", "agent_results"):  # a rules-reading run's working record: read it at /api/seeker-agent
        report.pop(name, None)

    words = [word for word in (q or "").lower().split() if word]

    def mentions(item: dict[str, Any]) -> bool:
        haystack = " ".join(
            [str(item.get("statement") or "")]
            + [str(member.get(name) or "") for member in item.get("members") or [] for name in ("id", "event", "label", "title", "claim")]
        ).lower()
        return all(word in haystack for word in words)

    def keep(item: dict[str, Any]) -> bool:
        if type is not None and item.get("type") != type.upper():
            return False
        if words and not mentions(item):
            return False
        if where == "cross" and not item.get("cross_venue") or where == "one" and item.get("cross_venue"):
            return False
        strict, capped = item.get("strength") == "STRICT", bool(item.get("needs_move_cap"))
        if tier == "strict":
            return strict and not capped
        if tier == "calm":
            return not strict and not capped
        if tier == "capped":
            return capped
        return True

    matching = [item for item in items if keep(item)]
    # The stored flag is from the moment of the run; pairs are also added afterwards, through the desk.
    # A pair that is stored but held back from the Watchlist's candidates counts as not on it, so it can be asked for.
    listed = listed_pairs(session)
    shown = []
    for item in matching[:limit]:
        ids = {member.get("venue"): member.get("id") for member in item.get("members") or []}
        on_watchlist = item.get("shape") == "SAME" and (ids.get("KALSHI"), ids.get("POLYMARKET")) in listed
        shown.append({**item, "ref": ref_of(item["key"]), "on_watchlist": on_watchlist, "cannot_add_because": None if on_watchlist else not_eligible(item)})
    return SeekerOut(run=_run_out(run), source=source_words(report, run.started_at), report=report, recommendations=shown, matching=len(matching), stored=len(items), runs=[_run_out(item) for item in recent])
