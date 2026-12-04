#!/usr/bin/env python3
"""Put the Seeker's flows into the project's Langflow and give the scanner a key for them.

    python demo/langflow/setup.py              # build the flows, create the key if .env has none
    python demo/langflow/setup.py --check      # the same, then run the check flow and ask the reader one question

Each step can be repeated:

  1. wait for Langflow (http://127.0.0.1:7862 unless --url says otherwise);
  2. read the component templates from Langflow itself, so that the flows match the version
     that is running, and have Langflow turn the Seeker Pairs component into an agent tool;
  3. build three flows and store them under fixed endpoint names:
       seeker-desk         Chat Input -> Agent with the Seeker Pairs tool -> Chat Output
       seeker-desk-check   Seeker Pairs -> Chat Output: the tool on its own, no model needed
       seeker-reader       Chat Input -> Language Model -> Chat Output: the Seeker's own model
                           step, which reads the contracts no naming rule recognises
                           (``arbscan.agents.seeker_llm.LangflowFlow`` sends the questions)
       seeker-agent        Chat Input -> Agent with the Check Sets tool -> Chat Output: the
                           Seeker, one Kalshi contract and its Polymarket candidates per
                           conversation. Its Agent node shows the Seeker's prompt (with the rules,
                           relations mode), written here from arbscan.agents.rules_seeker.prompt,
                           the one copy. What it reads is an input: whoever asks - the live Fed
                           run, the Fed folder, the 300-label benchmark - sends the item, the run
                           it belongs to (Check Sets' "Run" field) and, for another variant, the
                           prompt, as tweaks.
     (exit status 3 when Langflow still runs an older copy of the tool: restart it and repeat);
  4. create a Langflow API key named "arb-scanner" and write it to .env as LANGFLOW_API_KEY,
     unless .env already has one. The key is never printed;
  5. save the flows as JSON under demo/langflow/flows/.

The model is one field of the Agent node and of the Language Model node (--model, default the
one the course flows use). Its key is not set here: it is whatever is stored in Langflow under
Settings -> Model Providers, or OPENAI_API_KEY from Langflow's environment, which
docker-compose.yml fills from .env (``demo/scripts/set-api-key.sh OPENAI_API_KEY``).

Only the standard library is used, plus the scanner's package for the Seeker's prompt (it runs in
the api image; elsewhere, from the backend's environment).
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent  # demo/langflow
ROOT = HERE.parents[1]  # the repository root, where .env is
DESK, CHECK, READER, SEEKER = "seeker-desk", "seeker-desk-check", "seeker-reader", "seeker-agent"
SEEKER_NODE = "Agent-seeker"  # arbscan.agents.rules_seeker sends its instructions to this node with every item
READER_NODE = "Model-reader"  # the Seeker overrides this node's system message with every question
TOOL = "ext:arbscan:SeekerPairs@extra"
SETS_TOOL = "ext:arbscan:CheckSets@extra"
KEY_NAME = "arb-scanner"
STALE = 3  # exit status: restart Langflow, then run this again
NO_SUCH_REF = "0000000000"  # what the check flow asks to add: no relation has it, so nothing is added

INSTRUCTIONS = """You work on a prediction-market arbitrage desk that covers one topic: the Fed and US interest rates (FOMC decisions, rate paths, cut and hike counts, dissents, Fed leadership, Treasury yields), in the recorded Kalshi and Polymarket data the tools return. Requests reach you in one fixed form:

    Give me some pairs of the contracts that are <relation> [more words] and add them to my watchlist for approval

<relation> is one of: equivalent, complements, subsets, a partition, cross-horizon. The words after it narrow the request, for example "across the two venues", "strict", "about June", "top 3".

How to work
1. Call find_pairs once, with these arguments read from the request:
   - relation: equivalent, complement, subset, partition or cross_horizon
   - venues: "cross" when the request says across venues, cross-venue or names both Kalshi and Polymarket; "one" when it says within one venue; otherwise leave it empty
   - strictness: "strict" when the request says strict, always or risk-free; otherwise leave it empty
   - about: topic words such as a month, a ticker or "rate cuts in 2026"; otherwise leave it empty
   - limit: the number asked for, otherwise 5. Never more than 5.
2. Call add_to_watchlist once, with the `ref` of every relation find_pairs returned whose `watchlist` field says it can be added, separated by commas. If none can be added, do not call it.
3. Answer from what the tools returned and nothing else. Never invent a contract, a relation, a ref, a price or a profit. The tools return no prices.

What you can and cannot do
- You can only add candidates. You cannot approve, reject or track a pair: a person does that on the Watchlist page, under "Candidates awaiting review".
- Only what add_to_watchlist reports as added has been added. Report every other outcome as the tool gave it, with its reason.
- The watchlist holds pairs of one Kalshi and one Polymarket contract that pay in exactly the same cases. Other relations can be listed and cannot be added; say so in one sentence when that is what was asked for.

How to answer
- First line: the data source, as find_pairs returned it under `source`. The contracts are the ones of that source, read as of the day it names; do not describe them as today's.
- Second line: how many relations match, how many you list, how many were added.
- Then one numbered block per relation: the relation in words; each contract with its venue, label and id; what must hold between the prices; how firmly the relation holds; the position that pays at least $1 if the prices violate it; and what happened on the watchlist (added and waiting for approval, already there with its review status, or not added and why). For an added pair also say how its two contracts stand today, as `markets` says.
- Last line: the added pairs wait for the person's approval; they are derived from each contract's stated claim, and the two rule texts have to be compared before approving.
- If find_pairs returns nothing, say so and name the filter to drop.
- If the request does not have the fixed form, say which form is expected and give one example. Do not call a tool.
- If the request is about anything other than the Fed and interest-rate contracts (another topic, general questions, chat), say in one sentence that this desk only covers the Fed topic data, give one example request, and do not call a tool."""

def seeker_prompt() -> str:
    """The Seeker's prompt as the flow shows it, from the one copy in the scanner's package."""
    sys.path.insert(0, str(ROOT / "demo" / "backend" / "src"))
    try:
        from arbscan.agents.rules_seeker.prompt import FLOW_PROMPT
    except ImportError as error:
        raise SystemExit(f"The Seeker's prompt is read from the scanner's package ({error}). Run this in the api image (make agent) or the backend's environment.") from error
    return FLOW_PROMPT


READER_INSTRUCTIONS = """You read prediction-market contracts for the Seeker. Each message carries its own instructions and names the JSON to return. Return that JSON and nothing else: no prose, no code fence."""


class Langflow:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.token: str | None = None

    def call(self, path: str, method: str = "GET", body=None, *, key: str | None = None, timeout: float = 120.0):
        headers = {"content-type": "application/json"}
        if key:
            headers["x-api-key"] = key
        elif self.token:
            headers["authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.base + path, method=method, headers=headers, data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raw = error.read()
            detail = (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode(errors="replace")[:600]
            raise SystemExit(f"{method} {path} -> HTTP {error.code}: {detail}") from None
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw) if raw else None

    def wait(self, seconds: float) -> None:
        deadline = time.time() + seconds
        while True:
            try:
                with urllib.request.urlopen(self.base + "/health", timeout=5) as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            if time.time() > deadline:
                raise SystemExit(f"Langflow did not answer at {self.base} within {seconds:.0f}s. Start it with `make agent`.")
            time.sleep(3)

    def login(self) -> None:
        self.token = self.call("/api/v1/auto_login")["access_token"]


# --------------------------------------------------------------------------------------------
# Building a flow out of the running version's own component templates
# --------------------------------------------------------------------------------------------


def handle(fields: dict) -> str:
    """How Langflow writes a connection point: compact JSON with a ligature in place of the quotes."""
    return json.dumps(fields, separators=(",", ":"), sort_keys=True).replace('"', "œ")


def node(ident: str, kind: str, template: dict, x: int, y: int, values: dict | None = None) -> dict:
    body = json.loads(json.dumps(template))  # a copy: the catalogue entry is reused
    for name, value in (values or {}).items():
        body["template"][name]["value"] = value
    return {"id": ident, "type": "genericNode", "position": {"x": x, "y": y}, "data": {"id": ident, "type": kind, "node": body}}


def edge(source: dict, output: str, target: dict, field: str) -> dict:
    out = next(item for item in source["data"]["node"]["outputs"] if item["name"] == output)
    spec = target["data"]["node"]["template"][field]
    start = {"dataType": source["data"]["type"], "id": source["id"], "name": output, "output_types": out["types"]}
    end = {"fieldName": field, "id": target["id"], "inputTypes": spec.get("input_types") or [], "type": spec["type"]}
    return {
        "id": f"reactflow__edge-{source['id']}{handle(start)}-{target['id']}{handle(end)}",
        "source": source["id"], "sourceHandle": handle(start), "target": target["id"], "targetHandle": handle(end),
        "data": {"sourceHandle": start, "targetHandle": end}, "animated": False, "className": "", "selected": False,
    }  # fmt: skip


def model_choice(langflow: Langflow, provider: str, name: str) -> list[dict]:
    """The Agent node's "Language Model" value for one model, in the shape the node stores."""
    listed = langflow.call(f"/api/v1/models?provider={provider}")
    known = {item["model_name"]: item.get("metadata") or {} for group in listed for item in group.get("models", [])}
    if name not in known:
        raise SystemExit(f"Langflow lists no {provider} model named {name!r}. It knows: {', '.join(sorted(known))[:400]}")
    meta = known[name]
    return [{
        "name": name, "icon": provider, "category": provider, "provider": provider,
        "metadata": {
            "context_length": 128000, "model_class": "ChatOpenAI", "model_name_param": "model", "api_key_param": "api_key", "max_tokens_field_name": "max_tokens",
            "reasoning": bool(meta.get("reasoning")), "reasoning_models": [name] if meta.get("reasoning") else [],
        },
    }]  # fmt: skip


def build_flows(langflow: Langflow, model: str) -> dict[str, dict]:
    catalogue = langflow.call("/api/v1/all")
    found = {name: entry for group in catalogue.values() if isinstance(group, dict) for name, entry in group.items() if isinstance(entry, dict) and "template" in entry}
    missing = [name for name in ("ChatInput", "ChatOutput", "Agent", "LanguageModelComponent", TOOL, SETS_TOOL) if name not in found]
    if missing:
        raise SystemExit(f"Langflow does not list {missing}. Is demo/langflow/components mounted at LANGFLOW_COMPONENTS_PATH?")
    plain = found[TOOL]
    on_disk = HERE / "components" / "arbscan" / "seeker_pairs.py"
    sets_on_disk = HERE / "components" / "arbscan" / "check_sets.py"
    if on_disk.exists() and on_disk.read_text() != plain["template"]["code"]["value"] or sets_on_disk.exists() and sets_on_disk.read_text() != found[SETS_TOOL]["template"]["code"]["value"]:
        print("Langflow is running an older copy of the Seeker Pairs tool: it loads components when it starts.", file=sys.stderr)
        raise SystemExit(STALE)
    as_tool = langflow.call("/api/v1/custom_component/update", "POST", {"code": plain["template"]["code"]["value"], "template": plain["template"], "field": "tool_mode", "field_value": True, "tool_mode": True, "frontend_node": plain})
    actions = [item["name"] for item in as_tool["template"]["tools_metadata"]["value"]]
    if as_tool.get("tool_mode") is not True or sorted(actions) != ["add_to_watchlist", "find_pairs", "seeker_status"]:
        raise SystemExit(f"Langflow did not turn Seeker Pairs into the three expected tools: {actions}")
    sets_plain = found[SETS_TOOL]
    sets_tool = langflow.call("/api/v1/custom_component/update", "POST", {"code": sets_plain["template"]["code"]["value"], "template": sets_plain["template"], "field": "tool_mode", "field_value": True, "tool_mode": True, "frontend_node": sets_plain})
    sets_actions = [item["name"] for item in sets_tool["template"]["tools_metadata"]["value"]]
    if sets_tool.get("tool_mode") is not True or sets_actions != ["check_sets"]:
        raise SystemExit(f"Langflow did not turn Check Sets into the one expected tool: {sets_actions}")

    # The desk: a question in, an agent that may call the tool, an answer out.
    asked = node("ChatInput-desk", "ChatInput", found["ChatInput"], 0, 220)
    chosen = model_choice(langflow, "OpenAI", model)
    agent = node("Agent-desk", "Agent", found["Agent"], 420, 60, {"system_prompt": INSTRUCTIONS, "model": chosen, "max_iterations": 6, "add_current_date_tool": False})
    agent["data"]["node"]["display_name"] = "Seeker Desk"
    pairs = node("Tool-pairs", TOOL, as_tool, 0, 480)
    answer = node("ChatOutput-desk", "ChatOutput", found["ChatOutput"], 900, 220)
    desk = {"nodes": [asked, agent, pairs, answer], "edges": [edge(asked, "message", agent, "input_value"), edge(pairs, "component_as_tool", agent, "tools"), edge(agent, "response", answer, "input_value")], "viewport": {"x": 40, "y": 40, "zoom": 0.8}}

    # The check: the tool on its own, with fixed arguments, straight to the output. No model.
    # Its second branch asks to add a ref that does not exist: the API answers "unknown" and
    # nothing is written, which shows that the adding action reaches the API too.
    fixed = node("Pairs-check", TOOL, plain, 0, 120, {"relation": "equivalent", "venues": "cross", "strictness": "strict", "limit": "3"})
    shown = node("ChatOutput-check", "ChatOutput", found["ChatOutput"], 460, 120)
    adding = node("Pairs-check-add", TOOL, plain, 0, 620, {"refs": NO_SUCH_REF})
    added = node("ChatOutput-check-add", "ChatOutput", found["ChatOutput"], 460, 620)
    check = {"nodes": [fixed, shown, adding, added], "edges": [edge(fixed, "find_pairs", shown, "input_value"), edge(adding, "add_to_watchlist", added, "input_value")], "viewport": {"x": 40, "y": 40, "zoom": 0.8}}

    # The reader: the Seeker's own model step. A question in, a model without tools, its text out.
    question = node("ChatInput-reader", "ChatInput", found["ChatInput"], 0, 160)
    model_node = node(READER_NODE, "LanguageModelComponent", found["LanguageModelComponent"], 420, 60, {"model": chosen, "system_message": READER_INSTRUCTIONS})
    model_node["data"]["node"]["display_name"] = "Seeker Reader"
    read = node("ChatOutput-reader", "ChatOutput", found["ChatOutput"], 900, 160)
    reader = {"nodes": [question, model_node, read], "edges": [edge(question, "message", model_node, "input_value"), edge(model_node, "text_output", read, "input_value")], "viewport": {"x": 40, "y": 40, "zoom": 0.8}}

    # The rules-reading Seeker: one item in, an agent with the Check Sets tool, its last sentence out.
    # The verdict is not that sentence: it is read from the tool calls the scanner kept.
    item_in = node("ChatInput-seeker", "ChatInput", found["ChatInput"], 0, 220)
    seeker_agent = node(SEEKER_NODE, "Agent", found["Agent"], 420, 60, {"system_prompt": seeker_prompt(), "model": chosen, "max_iterations": 8, "add_current_date_tool": False})
    seeker_agent["data"]["node"]["display_name"] = "Rules-reading Seeker"
    sets = node("Tool-sets", SETS_TOOL, sets_tool, 0, 480)
    said = node("ChatOutput-seeker", "ChatOutput", found["ChatOutput"], 900, 220)
    agent_flow = {"nodes": [item_in, seeker_agent, sets, said], "edges": [edge(item_in, "message", seeker_agent, "input_value"), edge(sets, "component_as_tool", seeker_agent, "tools"), edge(seeker_agent, "response", said, "input_value")], "viewport": {"x": 40, "y": 40, "zoom": 0.8}}
    return {
        DESK: {"name": "Seeker Desk", "description": "Answers 'Give me some pairs of the contracts that are ...' with the relations the Seeker derived.", "data": desk},
        CHECK: {"name": "Seeker Desk - tool check", "description": "Runs the Seeker Pairs tool with fixed arguments and no model, to check the path from Langflow to the scanner's API. It adds nothing.", "data": check},
        SEEKER: {"name": "Seeker", "description": "One Kalshi contract and its Polymarket candidates (titles, and the rules when the input has them): the agent writes each as a set of outcomes and the Check Sets tool decides by exact set arithmetic which relations hold - same, complement, one inside the other, exclusive, exhaustive, groups. The data source is an input: the run named in Check Sets' Run field (live Fed markets, the Fed folder, or the 300-label benchmark).", "data": agent_flow},
        READER: {"name": "Seeker Reader", "description": "The Seeker's model step: reads what a contract pays on from its rule text and returns JSON. The Seeker sends one question per event of contracts no naming rule recognises.", "data": reader},
    }


def store(langflow: Langflow, endpoint: str, flow: dict) -> str:
    listed = langflow.call("/api/v1/flows/?get_all=true&header_flows=true")
    existing = next((item for item in listed if item.get("endpoint_name") == endpoint), None)
    body = {**flow, "endpoint_name": endpoint, "is_component": False}
    if existing:
        saved = langflow.call(f"/api/v1/flows/{existing['id']}", "PATCH", body)
    else:
        saved = langflow.call("/api/v1/flows/", "POST", body)
    return saved["id"]


# --------------------------------------------------------------------------------------------
# The key the API uses, kept in .env and nowhere else
# --------------------------------------------------------------------------------------------


def env_value(path: Path, name: str) -> str:
    if not path.exists():
        return ""
    for line in path.read_text().splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip()
    return ""


def set_env_value(path: Path, name: str, value: str) -> None:
    lines = path.read_text().splitlines() if path.exists() else []
    for index, line in enumerate(lines):
        if line.startswith(f"{name}="):
            lines[index] = f"{name}={value}"
            break
    else:
        lines += ["", "# Written by demo/langflow/setup.py: the scanner API's key for the project's own Langflow.", f"{name}={value}"]
    path.write_text("\n".join(lines) + "\n")


def ensure_key(langflow: Langflow, env_file: Path) -> tuple[str, str]:
    """The API key the scanner uses, and whether it was already there or has just been made."""
    current = env_value(env_file, "LANGFLOW_API_KEY")
    if current:
        try:
            langflow.call("/api/v1/flows/?get_all=false&header_flows=true", key=current)
        except SystemExit:
            current = ""  # a key from an earlier Langflow volume
        else:
            return current, "kept"
    made = langflow.call("/api/v1/api_key/", "POST", {"name": KEY_NAME})["api_key"]
    set_env_value(env_file, "LANGFLOW_API_KEY", made)
    return made, "created"


# --------------------------------------------------------------------------------------------
# Running a flow the way the scanner's API does: submit, then ask until it has ended
# --------------------------------------------------------------------------------------------


def run_background(langflow: Langflow, key: str, flow_id: str, text: str, *, wait: float = 120.0, raw: bool = False) -> dict:
    """The job as it ended. A failed job is returned too, in the shape Langflow reports it."""
    job = langflow.call("/api/v2/workflows", "POST", {"flow_id": flow_id, "input_value": text, "mode": "background"}, key=key)
    if raw:
        print("submitted:", json.dumps(job)[:600])
    job_id = job.get("job_id") or job.get("id")
    deadline = time.time() + wait
    while True:
        try:
            state = langflow.call(f"/api/v2/workflows?job_id={job_id}", key=key)
        except SystemExit as failed:  # Langflow answers HTTP 500 with the reason once a job has failed
            return {"status": "failed", "error": str(failed)}
        status = str(state.get("status") or "").lower()
        if status not in ("queued", "in_progress") or time.time() > deadline:
            if raw:
                print("ended:", json.dumps(state)[:3000])
            return state
        time.sleep(1.5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="http://127.0.0.1:7862", help="Langflow as seen from where this runs")
    parser.add_argument("--env", type=Path, default=ROOT / ".env")
    parser.add_argument("--model", default="gpt-5.6-luna", help="the OpenAI model the agent and the reader use")
    parser.add_argument("--wait", type=float, default=240.0, help="seconds to wait for Langflow to answer")
    parser.add_argument("--check", action="store_true", help="run the check flow and show what the tool returned")
    parser.add_argument("--raw", action="store_true", help="with --check: print Langflow's answers as they come")
    args = parser.parse_args()

    langflow = Langflow(args.url)
    langflow.wait(args.wait)
    langflow.login()
    flows = build_flows(langflow, args.model)
    ids = {endpoint: store(langflow, endpoint, flow) for endpoint, flow in flows.items()}
    key, how = ensure_key(langflow, args.env)
    out = HERE / "flows"
    out.mkdir(parents=True, exist_ok=True)
    for endpoint, ident in ids.items():
        saved = langflow.call(f"/api/v1/flows/{ident}")
        keep = {name: saved.get(name) for name in ("name", "description", "endpoint_name", "data", "is_component", "tags")}
        (out / f"{endpoint}.json").write_text(json.dumps(keep, indent=1, ensure_ascii=False) + "\n")
        print(f"flow {endpoint}: stored in Langflow as {ident}, saved to demo/langflow/flows/{endpoint}.json")
    print(f"API key in {args.env.name}: {how}")
    if how == "created":
        print("  the api service reads .env when it starts: run `docker compose up -d api` (or `make agent`) once more")

    if args.check:
        state = run_background(langflow, key, ids[CHECK], "check", raw=args.raw)
        status = str(state.get("status") or "").lower()
        outputs = state.get("outputs") or {}
        found = str((outputs.get("ChatOutput-check") or {}).get("content") or "")
        refused = str((outputs.get("ChatOutput-check-add") or {}).get("content") or "")
        finds, refuses = '"ref"' in found and '"pairs"' in found, '"unknown"' in refused and NO_SUCH_REF in refused
        print(f"check flow: {status}; find_pairs returned relations with refs: {'yes' if finds else 'NO'}; add_to_watchlist reached the API and added nothing: {'yes' if refuses else 'NO'}")
        if status != "completed" or not finds or not refuses:
            print(json.dumps(state)[:2000])
            return 1
        # The reader needs the model's key, which may not be entered yet: reported, never fatal.
        asked = run_background(langflow, key, ids[READER], 'Return exactly this JSON: {"ok": true}', wait=90.0, raw=args.raw)
        said = str(((asked.get("output") or {}) if isinstance(asked.get("output"), dict) else {}).get("text") or "")
        if str(asked.get("status") or "").lower() == "completed" and '"ok"' in said:
            print(f"reader flow: the model ({args.model}) answered")
        else:
            reason = str(asked.get("error") or asked.get("errors") or asked.get("status") or "no answer")
            print(f"reader flow: no answer from the model yet - enter its key in Langflow under Settings -> Model Providers ({reason[:240]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
