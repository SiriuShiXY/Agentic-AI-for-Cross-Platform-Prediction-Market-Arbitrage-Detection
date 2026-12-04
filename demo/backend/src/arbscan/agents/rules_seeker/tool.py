"""check_sets as a service: the agent in Langflow calls it, the scanner decides and keeps the record.

The agent runs in Langflow (an Agent node, LangChain underneath) and has one tool, the component
``demo/langflow/components/arbscan/check_sets.py``. That component only forwards the model's call to
``POST /api/seeker-agent/check``, which lands here. The verdict is computed by
``check.check_sets`` against the item the run stored, the call and its result are appended to the
run, and what the model may read goes back. So the verdict of an item is always read from the
calls stored here, never from what the model wrote afterwards.

The loop rules of the benchmark agent are kept: at most ``MAX_CALLS`` calls an item are run, and a
doubt raised in an earlier call of the same item still stands ("standing").

An item is stored with its run (``report["agent_items"][key]``): the benchmark-shaped item
(``bench``), the rules the model was shown (``texts``; null for a titles-only run), whether the
run is in relations mode (``rel``) and, for contracts of the scanner, the condition id behind each
candidate number (``polymarket_ids``). Who stored it - the live Fed run, the Fed folder or the
300-label benchmark - is the run's data source; the tool does the same for all of them.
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


def texts_from_json(stored: dict[str, Any] | None) -> dict[Any, dict[str, str]] | None:
    """Stored rule texts back to the keys ``check_sets`` uses: "kalshi" and the candidates' numbers.
    None stays None: the item was asked from its titles only."""
    if stored is None:
        return None
    return {key if key == "kalshi" else int(key): value for key, value in stored.items()}


def texts_to_json(texts: dict[Any, dict[str, str]] | None) -> dict[str, dict[str, str]] | None:
    return None if texts is None else {str(key): value for key, value in texts.items()}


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
    result = check_sets(arguments, stored["bench"], standing, texts_from_json(stored.get("texts")), bool(stored.get("rel")))
    calls.append({"arguments": arguments, "result": result})
    flag_modified(run, "report")
    shown = {name: value for name, value in result.items() if not name.startswith("_")}
    numbers = stored.get("polymarket_ids") or {}
    if numbers:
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
        "variable": calls[-1]["arguments"].get("variable") if isinstance(calls[-1]["arguments"], dict) else None,
        "relations": last.get("relations") or [],
    }


# --------------------------------------------------------------------------------------------
# Runs and their items, whatever the data source
# --------------------------------------------------------------------------------------------

EXPERIMENT = "SEEKER_EXPERIMENT"  # the agent name of runs made by experiment scripts: the desk never reads them


def open_run(session: Session, *, agent: str, name: str, source: dict[str, Any], rules: bool, rel: bool, model: str | None, extra: dict[str, Any] | None = None) -> UUID:
    """A RUNNING run with no items yet. ``agent`` is SEEKER for the scanner's own runs, EXPERIMENT otherwise."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from arbscan.agents import seeker
    from arbscan.agents.report import AgentStatus
    from arbscan.agents.rules_seeker.prompt import VERSION_REL, VERSION_RULES

    run_id, now = uuid4(), datetime.now(timezone.utc)
    report = {
        "version": seeker.REPORT_VERSION,
        "agent_version": VERSION_REL if rel else VERSION_RULES,
        "topic": name,
        "source": source,
        "started_at": now.isoformat(),
        "status": AgentStatus.RUNNING.value,
        "model": f"langflow:{model}" if model else "langflow",
        "agent_rules": rules,
        "agent_rel": rel,
        "agent_items": {},
        "agent_calls": {},
        "agent_results": {},
        "recommendations": [],
        "contract_records": {},
        **(extra or {}),
    }
    session.add(AgentRunRow(id=run_id, agent=agent, topic=name, status=AgentStatus.RUNNING.value, started_at=now, headline="running", report=report, llm_model=report["model"]))
    session.flush()
    return run_id


def add_item(session: Session, run_id: UUID, key: str, *, bench: dict[str, Any], texts: dict[Any, dict[str, str]] | None, rel: bool,
             polymarket_ids: dict[int, str] | None = None, scores: dict[str, float] | None = None) -> None:  # fmt: skip
    run = session.get(AgentRunRow, run_id, with_for_update=True)
    if run is None or "agent_items" not in (run.report or {}):
        raise UnknownRun(f"no rules-reading Seeker run {run_id}")
    run.report["agent_items"][key] = {
        "bench": bench,
        "texts": texts_to_json(texts),
        "rel": rel,
        "polymarket_ids": {str(number): ident for number, ident in (polymarket_ids or {}).items()},
        "scores": scores or {},
    }
    flag_modified(run, "report")


def item_calls(session: Session, run_id: UUID, key: str) -> dict[str, Any]:
    """Every call of one item, as stored, and the outcome they come to."""
    run = session.get(AgentRunRow, run_id)
    if run is None or key not in ((run.report or {}).get("agent_items") or {}):
        raise UnknownRun(f"no item {key!r} in run {run_id}")
    calls = (run.report.get("agent_calls") or {}).get(key) or []
    return {"calls": calls, "outcome": final(calls)}


def close_run(session: Session, run_id: UUID, *, headline: str, failed: bool = False) -> None:
    from datetime import datetime, timezone

    from arbscan.agents.report import AgentStatus

    run = session.get(AgentRunRow, run_id, with_for_update=True)
    if run is None:
        raise UnknownRun(f"no rules-reading Seeker run {run_id}")
    status = (AgentStatus.FAILED if failed else AgentStatus.OK).value
    now = datetime.now(timezone.utc)
    run.report.update({"status": status, "finished_at": now.isoformat(), "headline": headline})
    run.status, run.finished_at, run.headline = status, now, headline[:300]
    flag_modified(run, "report")
