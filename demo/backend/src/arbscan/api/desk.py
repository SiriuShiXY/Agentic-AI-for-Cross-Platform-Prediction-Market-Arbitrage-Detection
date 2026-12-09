"""Endpoints for the "Ask the Seeker" box: send the fixed question to the agent, read its answer.

    GET  /api/desk               what the box offers, and whether a question can be sent now
    POST /api/desk/ask           submit one question; returns the job that will answer it
    GET  /api/desk/jobs/{id}     where that job stands, and the answer once it has ended
    POST /api/desk/propose       put relations of the Seeker's run on the watchlist as candidates

The agent runs in Langflow (``arbscan.agents.desk``). The one thing it can change is the last
call, which its tool makes: a candidate pair in PENDING for each strict cross-venue equivalence
it names (``arbscan.agents.propose``). Approving one stays with a person.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from arbscan.agents.desk import RELATIONS, TEMPLATE, Desk, DeskError, build_prompt
from arbscan.agents.propose import MOST, Venues, desk_run, propose, source_words
from arbscan.api.deps import Db
from arbscan.settings import Settings
from arbscan.venues.http import JsonHttp

router = APIRouter()


@lru_cache(maxsize=1)
def desk() -> Desk:
    return Desk()


class RelationChoice(BaseModel):
    value: str
    words: str  # what the blank becomes in the sentence
    meaning: str


class DeskOut(BaseModel):
    template: str
    relations: list[RelationChoice]
    flow: str
    ready: bool
    problem: str | None
    source: str | None  # where the pairs come from: the contracts the Seeker's run worked on
    run_at: str | None  # when that run started


class AskIn(BaseModel):
    relation: str
    extra: str = Field(default="", max_length=200)
    session_id: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class AskOut(BaseModel):
    job_id: str
    session_id: str
    prompt: str


class JobOut(BaseModel):
    status: str  # queued, in_progress, completed, failed, cancelled, timed_out, suspended
    text: str | None
    error: str | None
    steps: list[dict[str, Any]]  # the tools the agent called: name, what it sent, seconds
    tokens: int | None  # what the answer cost the model, input and output together
    model: str | None


class ProposeIn(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=20, description="refs of relations, as GET /api/agents/seeker returns them")
    dry_run: bool = Field(default=False, description="read the venues and say what would be added, without adding it")


class ProposeOut(BaseModel):
    added: int
    already_listed: int
    not_added: int
    most_per_request: int
    results: list[dict[str, Any]]
    note: str


_venue_http = JsonHttp(timeout=15.0, attempts=2)


@router.post("/api/desk/propose", response_model=ProposeOut)
def propose_pairs(body: ProposeIn, session: Db) -> ProposeOut:
    """Put relations the Seeker found on the watchlist, each as a candidate that waits for a person."""
    settings = Settings.from_env()
    venues = Venues(_venue_http, kalshi_base=settings.kalshi_base_url, charge_step=settings.kalshi_charge_step)
    results = propose(session, venues, body.refs, dry_run=body.dry_run, charge_step=settings.kalshi_charge_step)
    added = sum(1 for item in results if item.status in ("added", "would_add"))
    listed = sum(1 for item in results if item.status == "already_listed")
    return ProposeOut(
        added=added,
        already_listed=listed,
        not_added=len(results) - added - listed,
        most_per_request=MOST,
        results=[item.as_json() for item in results],
        note="Nothing was written: this was a dry run." if body.dry_run else "Added pairs are candidates: each waits on the Watchlist page until a person approves or rejects it.",
    )


@router.get("/api/desk", response_model=DeskOut)
def get_desk(session: Db) -> DeskOut:
    """The sentence, the choices for its blank, where the pairs come from, and whether Langflow can be asked right now."""
    problem = desk().problem()
    run = desk_run(session)
    return DeskOut(
        template=TEMPLATE,
        relations=[RelationChoice(value=value, words=words, meaning=meaning) for value, (words, meaning) in RELATIONS.items()],
        flow=desk().settings.flow,
        ready=problem is None,
        problem=problem,
        source=source_words(run.report, run.started_at) if run is not None else None,
        run_at=run.started_at.isoformat() if run is not None else None,
    )


@router.post("/api/desk/ask", response_model=AskOut)
def ask(body: AskIn) -> AskOut:
    """Send "Give me some pairs of the contracts that are ..." to the agent. Returns at once."""
    try:
        prompt = build_prompt(body.relation, body.extra)
        session_id = body.session_id or f"desk-{uuid4().hex[:12]}"
        return AskOut(job_id=desk().ask(prompt, session_id), session_id=session_id, prompt=prompt)
    except DeskError as error:
        raise HTTPException(status_code=error.status, detail=error.message) from error


@router.get("/api/desk/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: str) -> JobOut:
    """Where a submitted question stands. The page asks until the status is no longer queued or in_progress."""
    try:
        return JobOut(**desk().job(job_id))
    except DeskError as error:
        raise HTTPException(status_code=error.status, detail=error.message) from error
