"""Endpoints of the rules-reading Seeker: its tool, called by the agent in Langflow, and its latest run.

``POST /api/seeker-agent/check`` is what the Langflow component ``check_sets`` forwards the model's
call to. The call names its item by ``key``; the run it belongs to is the newest running
rules-reading Seeker run that holds that key, so the model never has to copy a run id.
"""

from __future__ import annotations

import json
from typing import Any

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


def _agent_runs(session: Db, *, running: bool, limit: int = 10) -> list[AgentRunRow]:
    query = select(AgentRunRow).where(AgentRunRow.agent == seeker.AGENT)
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
    run = next((row for row in _agent_runs(session, running=True) if key in row.report["agent_items"]), None)
    if run is None:
        return {"verdict": "invalid", "polymarket_ids": [], "detail": f"Fix this and call check_sets again: no running Seeker item has key {key!r}; copy the input's \"key\" exactly."}
    try:
        return tool.answer(session, run.id, call)
    except tool.UnknownRun as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/api/seeker-agent")
def latest(session: Db) -> dict[str, Any]:
    """The newest run of the rules-reading Seeker: its headline, and per Kalshi contract the verdict and what it matched."""
    runs = _agent_runs(session, running=False, limit=1)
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
            }
        )
    return {
        "run": {"id": str(run.id), "name": run.topic, "status": run.status, "started_at": run.started_at, "finished_at": run.finished_at, "headline": run.headline, "model": run.llm_model},
        "verdicts": report.get("verdicts"),
        "recommendations": len(report.get("recommendations") or []),
        "items": items,
    }
