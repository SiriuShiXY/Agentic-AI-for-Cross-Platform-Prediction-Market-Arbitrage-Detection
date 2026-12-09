"""Run the rules-reading Seeker over Fed contracts: one Langflow agent conversation per Kalshi contract.

    python -m arbscan.agents.rules_seeker --contracts /Volumes/T7/data/Fed/contracts.jsonl --as-of 2026-05-14
    make seeker-agent                      # the same, with the Fed folder piped in
    python -m arbscan.agents.rules_seeker --source live    # the open Fed markets the scanner collects now
    make seeker-live                       # the same

The data source is an input: a data folder's contracts (``--source folder``, the default) or the
scanner's own live markets (``--source live``). The 300-label benchmark is the third source; its
script (``backtest/baseline300/agent.py --langflow``) asks the same flow through the same API.

For each Kalshi contract the Polymarket candidates are found (``items``), and the item - titles
plus both sides' rule texts - goes to the Langflow flow ``seeker-agent``: an Agent node (LangChain's
tool-calling agent) with the Seeker's prompt and one tool, check_sets, in relations mode unless
``--no-relations`` is given.
The tool's verdicts are computed and stored by the scanner (``tool``); the verdict of an item is
the one of its last call. The finished run is stored as a Seeker run (``agent_runs``, agent
SEEKER, under ``--name``) whose recommendations have the shape the "Ask the Seeker" box reads, so
the box finds its pairs in it when ``SEEKER_DESK_SOURCE`` names it. Nothing is added to the
watchlist here; a pair is only ever a candidate that a person approves. With
``WATCHLIST_CANDIDATES=seeker`` the Watchlist lists a name-matched pair as a candidate only once
the newest live run has read it as paying in the same cases (``arbscan.agents.candidates``).

Without Langflow (``--dry-run``) the items are built and printed and nothing is stored.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from arbscan.agents import seeker, seeker_folder
from arbscan.agents.candidates import LAST_ITEM_AT
from arbscan.agents.report import AgentStatus
from arbscan.agents.rules_seeker import items as itemlib
from arbscan.agents.rules_seeker import prompt, tool
from arbscan.agents.rules_seeker.tool import final
from arbscan.db.models import AgentRunRow
from arbscan.db.session import session_scope

FLOW = "seeker-agent"
NODE = "Agent-seeker"  # the Agent node of that flow; its system prompt is sent with every item
TOOL_NODE = "Tool-sets"  # its Check Sets node; the run id is sent to it with every item
PATIENCE = 600.0  # seconds one item may take


class Agent:
    """The flow ``seeker-agent`` in Langflow, asked one item at a time in background mode."""

    def __init__(self, url: str, api_key: str, flow: str = FLOW, client: httpx.Client | None = None) -> None:
        self.flow = flow
        self._client = client or httpx.Client(base_url=url.rstrip("/"), timeout=30.0, headers={"x-api-key": api_key})
        self._flow_id: str | None = None
        self.model: str | None = None

    def connect(self) -> None:
        listed = self._client.get("/api/v1/flows/", params={"get_all": "true", "header_flows": "true"})
        if listed.status_code != 200:
            raise SystemExit(f"Langflow answered HTTP {listed.status_code} when asked for its flows. Run `make agent`.")
        found = next((item["id"] for item in listed.json() if item.get("endpoint_name") == self.flow), None)
        if found is None:
            raise SystemExit(f"Langflow has no flow named {self.flow!r}. Run `make agent`: it builds the flow.")
        self._flow_id = str(found)
        try:
            nodes = (self._client.get(f"/api/v1/flows/{found}").json().get("data") or {}).get("nodes") or []
            self.model = next(node["data"]["node"]["template"]["model"]["value"][0]["name"] for node in nodes if node.get("id") == NODE)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, StopIteration):
            self.model = None

    def ask(self, message: str, session: str, *, run_id: UUID | str, system_prompt: str = prompt.FLOW_PROMPT) -> dict[str, Any]:
        """One item: submitted, waited for. Returns the job's text, status and what Langflow logged.

        The prompt variant and the run - which says what data the item came from - are inputs of the
        flow: they are sent as tweaks of its Agent node and its Check Sets node."""
        from arbscan.agents.desk import DeskError, read_job

        tweaks = {NODE: {"system_prompt": system_prompt}, TOOL_NODE: {"run_id": str(run_id)}}
        body = {"flow_id": self._flow_id, "input_value": message, "session_id": session, "mode": "background", "tweaks": tweaks}
        submitted = self._client.post("/api/v2/workflows", json=body)
        if submitted.status_code not in (200, 201, 202):
            return {"status": "failed", "error": f"Langflow did not take the item (HTTP {submitted.status_code}): {submitted.text[:200]}"}
        job_id = (submitted.json() or {}).get("job_id")
        deadline = time.monotonic() + PATIENCE
        while True:
            asked = self._client.get("/api/v2/workflows", params={"job_id": job_id})
            try:
                payload = asked.json()
            except ValueError:
                payload = asked.text
            try:
                job = read_job(asked.status_code, payload)
            except DeskError as error:
                return {"status": "failed", "error": error.message}
            if job["status"] not in ("queued", "in_progress"):
                break
            if time.monotonic() > deadline:
                return {"status": "failed", "error": f"no answer within {PATIENCE:.0f}s"}
            time.sleep(1.0)
        usage: dict[str, Any] = {}
        try:
            messages = self._client.get("/api/v1/monitor/messages", params={"session_id": session, "sender": "Machine", "order": "DESC"}).json()
            usage = ((messages[0].get("properties") or {}).get("usage") or {}) if isinstance(messages, list) and messages else {}
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return {"status": job["status"], "text": (job.get("text") or "")[:500], "error": job.get("error"), "usage": usage}


# --------------------------------------------------------------------------------------------
# From verdicts to the recommendations the desk reads
# --------------------------------------------------------------------------------------------


def _member(contract: seeker_folder.FolderContract, claim: str) -> dict[str, Any]:
    return {
        "venue": contract.venue,
        "id": contract.external_id,
        "event": contract.event_title,
        "label": contract.outcome_label,
        "title": contract.title,
        "claim": claim,
        "claim_from": "rules-reading agent",
        "decided_by": contract.close_at.date().isoformat() if contract.close_at else None,
        "url": contract.url,
    }


def recommend(item: itemlib.Item, outcome: dict[str, Any]) -> dict[str, Any] | None:
    """A verdict that matched, as a Seeker recommendation. None for no match, a held-back or a failed item."""
    if outcome["verdict"] not in ("same", "complement") or not outcome["polymarket_ids"]:
        return None
    numbers = item.polymarket_ids
    chosen = [item.candidates[number - 1] for number in outcome["polymarket_ids"] if number in numbers]
    same, single = outcome["verdict"] == "same", len(chosen) == 1
    by_rules = outcome.get("basis") == "rules"
    claim = f"{outcome.get('variable') or 'outcome'}: {outcome.get('kalshi_set') or 'as its rules say'}"
    names = " + ".join(f"Polymarket {contract.outcome_label or contract.external_id}" for contract in chosen)
    if same:
        statement = f"Kalshi {item.kalshi.outcome_label or item.kalshi.external_id} pays YES in exactly the cases {names} {'pays' if single else 'together pay'} YES"
        must_hold = "Kalshi YES price = Polymarket YES price" if single else "Kalshi YES price = the sum of the Polymarket YES prices"
    else:
        statement = f"Kalshi {item.kalshi.outcome_label or item.kalshi.external_id} pays YES in exactly the cases {names} {'pays' if single else 'together pay'} NO"
        must_hold = "Kalshi YES price + Polymarket YES price = 1" if single else "Kalshi YES price + the sum of the Polymarket YES prices = 1"
    notes = [outcome.get("detail") or ""]
    notes.append("Read from both rule texts by the agent." if by_rules else "At least one side had no rule text: read from its title. Compare the rules before approving.")
    return {
        "key": f"agent:{item.kalshi.external_id}={'+'.join(contract.external_id for contract in chosen)}:{outcome['verdict']}",
        "type": "EQUIVALENT" if same else "COMPLEMENT",
        "shape": "SAME" if same and single else ("OPPOSITE" if single else "GROUP"),
        "strength": "STRICT" if by_rules else "TITLES_ONLY",
        "needs_move_cap": False,
        "cross_venue": True,
        "statement": statement,
        "must_hold": must_hold,
        "members": [_member(item.kalshi, claim)] + [_member(contract, "") for contract in chosen],
        "baskets": [],
        "notes": [note for note in notes if note],
        "on_watchlist": False,
    }


def _order(item: dict[str, Any]) -> tuple:
    return (item["shape"] != "SAME", item["type"] != "EQUIVALENT", item["strength"] != "STRICT", item["key"])


# --------------------------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------------------------


def start(items: list[itemlib.Item], *, name: str, source: dict[str, Any], as_of: date | None, model: str | None, rel: bool = True) -> UUID:
    with session_scope() as session:
        run_id = tool.open_run(session, agent=seeker.AGENT, name=name, source=source, rules=True, rel=rel, model=model,
                               extra={"topic_title": "Fed and interest rates", "as_of": as_of.isoformat() if as_of else None})  # fmt: skip
        for item in items:
            tool.add_item(session, run_id, item.key, bench=item.bench_item(), texts=item.texts(), rel=rel, polymarket_ids=item.polymarket_ids, scores=item.scores)
    return run_id


def record_outcome(run_id: UUID, key: str, answered: dict[str, Any]) -> dict[str, Any]:
    from sqlalchemy.orm.attributes import flag_modified

    with session_scope() as session:
        run = session.get(AgentRunRow, run_id, with_for_update=True)
        calls = (run.report.get("agent_calls") or {}).get(key) or []
        outcome = {**final(calls), "job": answered.get("status"), "error": answered.get("error"), "said": answered.get("text"), "usage": answered.get("usage")}
        run.report.setdefault("agent_results", {})[key] = outcome
        run.report[LAST_ITEM_AT] = datetime.now(timezone.utc).isoformat()  # how a reader tells a run that is going from one that stopped
        flag_modified(run, "report")
        return outcome


def finish(run_id: UUID, items: list[itemlib.Item]) -> dict[str, Any]:
    from sqlalchemy.orm.attributes import flag_modified

    with session_scope() as session:
        run = session.get(AgentRunRow, run_id, with_for_update=True)
        report = run.report
        results = report.get("agent_results") or {}
        recommendations, records = [], {}
        for item in items:
            made = recommend(item, results.get(item.key) or {"verdict": "no_call", "polymarket_ids": []})
            if made is None:
                continue
            recommendations.append(made)
            for contract in [item.kalshi, *item.candidates]:
                if any(member["id"] == contract.external_id for member in made["members"]):
                    records[f"{contract.venue}:{contract.external_id}"] = seeker_folder.market_record(contract)
        recommendations.sort(key=_order)
        verdicts = Counter(result.get("verdict") for result in results.values())
        tokens = Counter()
        for result in results.values():
            for name, value in (result.get("usage") or {}).items():
                if isinstance(value, int):
                    tokens[name] += value
        pairs = sum(1 for item in recommendations if item["shape"] == "SAME" and item["strength"] == "STRICT")
        now = datetime.now(timezone.utc)
        failed = sum(1 for result in results.values() if result.get("job") != "completed")
        report.update(
            {
                "recommendations": recommendations,
                "contract_records": records,
                "relations": len(recommendations),
                "by_type": dict(Counter(item["type"] for item in recommendations)),
                "contracts": len(items),
                "verdicts": dict(verdicts),
                "model_tokens": dict(tokens),
                "finished_at": now.isoformat(),
                "status": (AgentStatus.ATTENTION if recommendations else AgentStatus.OK).value,
            }
        )
        report["headline"] = (
            f"{len(items)} Kalshi contracts read with their Polymarket candidates and both rule texts: "
            + ", ".join(f"{count} {verdict}" for verdict, count in verdicts.most_common())
            + f"; {pairs} one-to-one pairs read as paying in the same cases from both rules"
            + (f"; {failed} items did not complete" if failed else "")
            + "."
        )
        run.status, run.finished_at, run.headline = report["status"], now, report["headline"][:300]
        flag_modified(run, "report")
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m arbscan.agents.rules_seeker", description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", choices=("folder", "live"), default="folder", help="where the contracts come from: a data folder (default) or the scanner's live markets")
    parser.add_argument("--contracts", help="with --source folder: a data folder's contracts.jsonl; - reads it from standard input")
    parser.add_argument("--folder", help="the data folder's own path, when the list is piped in")
    parser.add_argument("--as-of", type=date.fromisoformat, help="the day the contracts are read as of (the window's first day)")
    parser.add_argument("--window", default="2026-05-14 to 2026-05-22")
    parser.add_argument("--name", default=None, help="the name the run is stored under (default fed-agent, or fed-live with --source live); SEEKER_DESK_SOURCE=<name> points the desk at it")
    parser.add_argument("--series", action="append", default=[], help="only Kalshi contracts of this series (repeatable), e.g. KXFEDDECISION")
    parser.add_argument("--only", action="append", default=[], help="only this Kalshi ticker (repeatable)")
    parser.add_argument("--limit", type=int, default=0, help="at most this many items (0 = all)")
    parser.add_argument("--workers", type=int, default=2, help="items asked at the same time")
    parser.add_argument("--no-relations", action="store_true", help="ask for same and complement only, as the first benchmark run did")
    parser.add_argument("--dry-run", action="store_true", help="build the items and print them; no Langflow, nothing stored")
    args = parser.parse_args(argv)
    rel = not args.no_relations

    if args.source == "live":
        with session_scope() as session:
            listed = itemlib.live_contracts(session)
        name = args.name or "fed-live"
        source = {"kind": "live", "what": "the open Fed markets the scanner collects, with their newest rule texts", "contracts": len(listed)}
        where = "the scanner's live markets"
    else:
        if not args.contracts:
            parser.error("--source folder needs --contracts")
        listed = seeker_folder.read_lines(sys.stdin) if args.contracts == "-" else seeker_folder.read_contracts(Path(args.contracts))
        folder = Path(args.folder) if args.folder else Path(args.contracts).parent
        name = args.name or "fed-agent"
        source = {"kind": "folder", "what": f"the data folder {folder.name}/ ({args.window}), read by the rules-reading agent", "path": str(folder), "window": args.window,
                  "as_of": args.as_of.isoformat() if args.as_of else None, "contracts": len(listed)}  # fmt: skip
        where = str(folder)
    built = itemlib.build(listed, only=args.only)
    if args.series:
        built = [item for item in built if (item.kalshi.series_ref or "") in args.series]
    if args.limit:
        built = built[: args.limit]
    print(f"{len(built)} items from {len(listed)} contracts in {where}", flush=True)
    if args.dry_run:
        for item in built[:10]:
            print(json.dumps(item.message(rel), ensure_ascii=False)[:600])
        return 0
    if not built:
        return 1

    agent = Agent(os.environ.get("LANGFLOW_URL", "http://127.0.0.1:7862"), os.environ.get("LANGFLOW_API_KEY", ""))
    agent.connect()
    run_id = start(built, name=name, source=source, as_of=args.as_of, model=agent.model, rel=rel)
    system_prompt = prompt.for_langflow(*prompt.variant(True, rel))
    print(f"run {run_id} stored under {name!r}; asking {agent.model or 'the flow'} through Langflow", flush=True)

    def one(item: itemlib.Item) -> tuple[str, dict[str, Any]]:
        answered = agent.ask(json.dumps(item.message(rel), ensure_ascii=False), f"{run_id}:{item.key}", run_id=run_id, system_prompt=system_prompt)
        return item.key, record_outcome(run_id, item.key, answered)

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for key, outcome in pool.map(one, built):
            done += 1
            ids = ",".join(str(number) for number in outcome["polymarket_ids"])
            print(f"[{done}/{len(built)}] {key}: {outcome['verdict']}{' ' + ids if ids else ''} ({outcome['checks']} checks{', ' + str(outcome['error'])[:120] if outcome.get('error') else ''})", flush=True)
    report = finish(run_id, built)
    print(report["headline"])
    for item in report["recommendations"][:10]:
        print(f"  - [{item['type']}/{item['shape']}/{item['strength']}] {item['statement']}")
    return 0
