"""Endpoints of the rules-reading Seeker: its tool, called by the agent in Langflow, its runs, and its latest run.

``POST /api/seeker-agent/check`` is what the Langflow component ``check_sets`` forwards the model's
call to. The call names its item by ``key``; the run comes from the component's ``run_id`` input
(sent as a tweak with every item), or else is the newest running Seeker run that holds that key,
so the model never has to copy a run id.

``/api/seeker-agent/runs`` is how a script outside the scanner (the 300-label benchmark, the Fed
experiments) gives the flow its data: it opens a run, adds each item before asking the flow about
it, and reads back the calls the tool kept. Those runs are stored as experiments, which the
"Ask the Seeker" desk never reads.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from arbscan.agents import seeker
from arbscan.agents.report import AgentStatus
from arbscan.agents.rules_seeker import tool
from arbscan.api.deps import Db
from arbscan.db.models import AgentRunRow

router = APIRouter()


class CheckIn(BaseModel):
    call: Any  # the model's arguments: a JSON text, or already an object
    run: str | None = None  # the run the item belongs to, when the caller knows it


class RunIn(BaseModel):
    name: str  # e.g. "baseline300" or "fed-history"
    source: dict[str, Any] = {}
    rules: bool = True
    rel: bool = True
    model: str | None = None


class ItemIn(BaseModel):
    key: str
    bench: dict[str, Any]  # one Kalshi market and its candidates, numbered 1..n
    texts: dict[str, dict[str, str]] | None = None  # the rules the model is shown; null for titles only
    rel: bool = True


class FinishIn(BaseModel):
    headline: str = ""
    failed: bool = False


def _agent_runs(session: Db, *, running: bool, limit: int = 10) -> list[AgentRunRow]:
    query = select(AgentRunRow).where(AgentRunRow.agent.in_((seeker.AGENT, tool.EXPERIMENT)))
    if running:
        query = query.where(AgentRunRow.status == AgentStatus.RUNNING.value)
    rows = session.scalars(query.order_by(AgentRunRow.started_at.desc()).limit(limit * 5)).all()
    return [row for row in rows if "agent_items" in (row.report or {})][:limit]


@router.post("/api/seeker-agent/check")
def check(body: CheckIn, session: Db) -> dict[str, Any]:
    """Run check_sets on one call of the agent and keep it with the run. Returns what the model reads."""
    call = body.call
    if isinstance(call, str):
        try:
            call = json.loads(call)
        except ValueError:
            return {"verdict": "invalid", "polymarket_ids": [], "detail": "Fix this and call check_sets again: `call` is not valid JSON; write the arguments as one JSON object."}
    key = str(call.get("key") or "") if isinstance(call, dict) else ""
    if body.run:
        try:
            row = session.get(AgentRunRow, UUID(body.run))
        except ValueError:
            row = None
        run = row if row is not None and key in ((row.report or {}).get("agent_items") or {}) else None
    else:
        run = next((row for row in _agent_runs(session, running=True) if key in row.report["agent_items"]), None)
    if run is None:
        return {"verdict": "invalid", "polymarket_ids": [], "detail": f"Fix this and call check_sets again: no running Seeker item has key {key!r}; copy the input's \"key\" exactly."}
    try:
        return tool.answer(session, run.id, call)
    except tool.UnknownRun as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/api/seeker-agent/runs")
def open_run(body: RunIn, session: Db) -> dict[str, Any]:
    """Open an experiment run: the items are added one by one, before the flow is asked about each."""
    run_id = tool.open_run(session, agent=tool.EXPERIMENT, name=body.name, source={"kind": "experiment", **body.source}, rules=body.rules, rel=body.rel, model=body.model)
    return {"run_id": str(run_id)}


@router.post("/api/seeker-agent/runs/{run_id}/items")
def add_item(run_id: UUID, body: ItemIn, session: Db) -> dict[str, Any]:
    try:
        tool.add_item(session, run_id, body.key, bench=body.bench, texts=tool.texts_from_json(body.texts), rel=body.rel)
    except tool.UnknownRun as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"run_id": str(run_id), "key": body.key}


@router.get("/api/seeker-agent/runs/{run_id}/items/{key}")
def item_calls(run_id: UUID, key: str, session: Db) -> dict[str, Any]:
    """Every check_sets call of one item, as the tool kept them, and the verdict they come to."""
    try:
        return tool.item_calls(session, run_id, key)
    except tool.UnknownRun as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/api/seeker-agent/runs/{run_id}/finish")
def finish_run(run_id: UUID, body: FinishIn, session: Db) -> dict[str, Any]:
    try:
        tool.close_run(session, run_id, headline=body.headline or "finished", failed=body.failed)
    except tool.UnknownRun as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"run_id": str(run_id)}


@router.get("/api/seeker-agent")
def latest(session: Db) -> dict[str, Any]:
    """The newest run of the rules-reading Seeker: its headline, and per Kalshi contract the verdict and what it matched."""
    runs = [row for row in _agent_runs(session, running=False, limit=10) if row.agent == seeker.AGENT][:1]
    if not runs:
        return {"run": None, "items": []}
    run = runs[0]
    report = run.report
    items = []
    for key, stored in report.get("agent_items", {}).items():
        outcome = (report.get("agent_results") or {}).get(key) or {}
        numbers = stored.get("polymarket_ids") or {}
        items.append(
            {
                "kalshi": key,
                "title": stored["bench"]["title"],
                "candidates": len(stored["bench"]["candidates"]),
                "verdict": outcome.get("verdict", "waiting"),
                "matched": [numbers.get(str(number)) for number in outcome.get("polymarket_ids") or []],
                "checks": outcome.get("checks", 0),
                "basis": outcome.get("basis"),
                "detail": outcome.get("detail"),
                "relations": outcome.get("relations") or [],
            }
        )
    return {
        "run": {"id": str(run.id), "name": run.topic, "status": run.status, "started_at": run.started_at, "finished_at": run.finished_at, "headline": run.headline, "model": run.llm_model},
        "verdicts": report.get("verdicts"),
        "recommendations": len(report.get("recommendations") or []),
        "items": items,
    }
