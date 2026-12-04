"""check_sets as a service: the agent in Langflow calls it, the scanner decides and keeps the record.

The agent runs in Langflow (an Agent node, LangChain underneath) and has one tool, the component
``demo/langflow/components/arbscan/check_sets.py``. That component only forwards the model's call to
``POST /api/seeker-agent/check``, which lands here. The verdict is computed by
``check.check_sets`` against the item the run stored, the call and its result are appended to the
run, and what the model may read goes back. So the verdict of an item is always read from the
calls stored here, never from what the model wrote afterwards.

The loop rules of the benchmark agent are kept: at most ``MAX_CALLS`` calls an item are run, and a
doubt raised in an earlier call of the same item still stands ("standing").
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from arbscan.agents.rules_seeker.check import MAX_CALLS, check_sets
from arbscan.db.models import AgentRunRow


class UnknownRun(LookupError):
    pass


def texts_from_json(stored: dict[str, Any] | None) -> dict[Any, dict[str, str]]:
    """Stored rule texts back to the keys ``check_sets`` uses: "kalshi" and the candidates' numbers."""
    return {key if key == "kalshi" else int(key): value for key, value in (stored or {}).items()}


def _doubts(result: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {int(i): d for i, d in ((result.get("_log") or {}).get("doubts") or {}).items()}


def _invalid(text: str) -> dict[str, Any]:
    return {"verdict": "invalid", "polymarket_ids": [], "detail": f"Fix this and call check_sets again: {text}."}


def answer(session: Session, run_id: UUID, call_text: str) -> dict[str, Any]:
    """Run one call of the agent's tool for the run ``run_id``. Returns what the model is shown."""
    run = session.get(AgentRunRow, run_id, with_for_update=True)  # calls of one run are written one at a time
    if run is None or "agent_items" not in (run.report or {}):
        raise UnknownRun(f"no rules-reading Seeker run {run_id}")
    report = run.report
    try:
        call = json.loads(call_text) if isinstance(call_text, str) else call_text
    except ValueError:
        return _invalid("`call` is not valid JSON; write the arguments as one JSON object")
    if not isinstance(call, dict):
        return _invalid("`call` must be one JSON object")
    key = str(call.get("key") or "")
    stored = report["agent_items"].get(key)
    if stored is None:
        return _invalid(f"there is no item with key {key!r}; copy the \"key\" of the input exactly")

    calls = report.setdefault("agent_calls", {}).setdefault(key, [])
    if len(calls) >= MAX_CALLS:
        return {"error": f"Not run: check_sets may be called at most {MAX_CALLS} times. The verdict of call {MAX_CALLS} stands."}
    standing: dict[int, dict[str, Any]] = {}
    for earlier in calls:
        standing = {**standing, **_doubts(earlier["result"])}
    arguments = {name: value for name, value in call.items() if name != "key"}
    result = check_sets(arguments, stored["bench"], standing, texts_from_json(stored.get("texts")))
    calls.append({"arguments": arguments, "result": result})
    flag_modified(run, "report")
    shown = {name: value for name, value in result.items() if not name.startswith("_")}
    numbers = stored.get("polymarket_ids") or {}
    shown["polymarket_contracts"] = [numbers.get(str(number)) for number in shown.get("polymarket_ids") or []]
    return shown


def final(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """An item's outcome: the verdict of its last call, as the benchmark agent scored it."""
    if not calls:
        return {"verdict": "no_call", "polymarket_ids": [], "checks": 0}
    last = calls[-1]["result"]
    matched = last["verdict"] in ("same", "complement")
    return {
        "verdict": last["verdict"],
        "polymarket_ids": last["polymarket_ids"] if matched else [],
        "checks": len(calls),
        "detail": last.get("detail"),
        "basis": (last.get("_log") or {}).get("basis") if matched else None,
        "kalshi_set": (last.get("_log") or {}).get("kalshi"),
        "variable": calls[-1]["arguments"].get("variable"),
    }
