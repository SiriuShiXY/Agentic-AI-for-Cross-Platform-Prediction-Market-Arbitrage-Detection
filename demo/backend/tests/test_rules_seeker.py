"""The Seeker: one copy of its prompt and tool for every way of running it, items built from a folder, calls kept."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from arbscan.agents.rules_seeker import check, items, prompt, relations, run, tool
from arbscan.agents.seeker_folder import read_lines
from arbscan.db.models import AgentRunRow

EXPERIMENT = Path(__file__).resolve().parents[3] / "backtest" / "baseline300" / "agent.py"

ITEM = {
    "ticker": "KXFEDDECISION-26JUN-H0",
    "series": "KXFEDDECISION",
    "title": "Fed decision in Jun 2026?",
    "sub": "Fed maintains rate",
    "candidates": [
        {"id": 1, "question": "Will there be no change in Fed interest rates after the June 2026 meeting?"},
        {"id": 2, "question": "Will the Fed decrease interest rates by 25 bps after the June 2026 meeting?"},
    ],
}
UNIVERSE = {"values": ["hold", "cut 25", "other"]}
CALLS = [
    {"variable": "June 2026 FOMC decision", "domain": "categorical", "universe": UNIVERSE, "kalshi": {"values": ["hold"]},
     "candidates": [{"id": 1, "set": {"values": ["hold"]}, "doubt": None}, {"id": 2, "set": {"values": ["cut 25"]}, "doubt": None}], "revision": None},
    {"variable": "June 2026 FOMC decision", "domain": "categorical", "universe": UNIVERSE, "kalshi": {"values": ["hold"]},
     "candidates": [{"id": 1, "set": {"values": ["cut 25", "other"]}, "doubt": None}, {"id": 2, "set": None, "doubt": None}], "revision": None},
    {"variable": "x", "domain": "categorical", "universe": UNIVERSE, "kalshi": {"values": ["hold"]},
     "candidates": [{"id": 1, "set": {"values": ["hold"]}, "doubt": {"kind": "deadline", "kalshi_words": "Jun 2026", "polymarket_words": "June 2026 meeting"}}, {"id": 2, "set": None, "doubt": None}], "revision": None},
    {"variable": "x", "domain": "integer", "universe": UNIVERSE, "kalshi": None, "candidates": [], "revision": None},
    {"kalshi": {"values": ["hold"]}},
]
TEXTS = {"kalshi": {"rules": "Resolves Yes if the Fed holds the target range at its June 2026 meeting."}, 1: {"rules": "Resolves Yes if there is no change after the June 2026 meeting."}}


def test_same_verdicts():
    first = check.check_sets(CALLS[0], ITEM, {}, TEXTS)
    assert first["verdict"] == "same" and first["polymarket_ids"] == [1]
    assert check.check_sets(CALLS[1], ITEM, {}, TEXTS)["verdict"] == "complement"
    held = check.check_sets(CALLS[2], ITEM, {}, TEXTS)
    assert held["verdict"] == "needs_review"  # both sides had rules, and the match rests on a doubt
    assert check.check_sets(CALLS[3], ITEM, {}, TEXTS)["verdict"] == "needs_review"
    assert check.check_sets(CALLS[4], ITEM, {}, TEXTS)["verdict"] == "invalid"


@pytest.mark.skipif(not EXPERIMENT.exists(), reason="the backtest folder is not in this image")
def test_the_benchmark_agent_uses_the_one_copy():
    sys.path.insert(0, str(EXPERIMENT.parent))
    spec = importlib.util.spec_from_file_location("baseline300_agent", EXPERIMENT)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    assert agent.check_sets is check.check_sets and agent._check is check._check
    for name in ("SYSTEM", "SYSTEM_RULES", "SYSTEM_REL", "SYSTEM_RULES_REL", "TOOLS", "TOOLS_RULES", "TOOLS_REL", "TOOLS_RULES_REL", "MAX_CALLS"):
        assert getattr(agent, name) is getattr(prompt, name), name
    import relations as experiment_relations  # the old name, now the package's module

    assert experiment_relations is relations


def test_the_flow_prompt_is_the_rules_relations_variant_with_the_key():
    assert prompt.FLOW_PROMPT.startswith(prompt.SYSTEM_RULES_REL)
    schema = prompt.call_schema(prompt.TOOLS_RULES_REL)
    assert schema["required"][0] == "key" and "step" in schema["properties"] and "fit" in schema["properties"]["candidates"]["items"]["properties"]
    assert json.dumps(schema, separators=(",", ":")) in prompt.FLOW_PROMPT
    assert prompt.variant(False, False) == (prompt.SYSTEM, prompt.TOOLS)


def _line(venue, ident, title, label, event, rules, series=None):
    return json.dumps({"venue": venue, "id": ident, "title": title, "outcome_label": label, "event_ref": event, "event_title": event, "series_ref": series, "rules": rules})


FOLDER = [
    _line("KALSHI", "KXFEDDECISION-26JUN-H0", "Fed decision in Jun 2026?", "Fed maintains rate", "KXFEDDECISION-26JUN", "If the Fed holds rates at its June 2026 meeting, Yes.", "KXFEDDECISION"),
    _line("POLYMARKET", "0xa", "Will there be no change in Fed interest rates after the June 2026 meeting?", "No change", "fed-decision-in-june", "No change in rates after the June 2026 meeting resolves Yes."),
    _line("POLYMARKET", "0xb", "Will the Fed decrease interest rates by 25 bps after the June 2026 meeting?", "25 bps decrease", "fed-decision-in-june", "A 25 bps cut after the June 2026 meeting resolves Yes."),
    _line("POLYMARKET", "0xc", "Kevin Warsh confirmed as Fed Chair?", "Yes", "warsh", "Senate confirmation."),
]


def test_items_bring_the_whole_event():
    built = items.build(read_lines(FOLDER), top_k=1)
    assert [item.key for item in built] == ["KXFEDDECISION-26JUN-H0"]
    assert {contract.external_id for contract in built[0].candidates} == {"0xa", "0xb"}
    message = built[0].message()
    assert message["key"] == "KXFEDDECISION-26JUN-H0" and message["rules.kalshi"]["rules"].startswith("If the Fed")
    assert [market["id.polym"] for market in message["markets.polym"]] == [1, 2]


class _Session:
    def __init__(self, row):
        self.row = row

    def get(self, _model, _ident, with_for_update=False):
        return self.row


def _stored_run():
    built = items.build(read_lines(FOLDER), top_k=1)[0]
    row = AgentRunRow(id=uuid4(), report={"agent_items": {built.key: {"bench": built.bench_item(), "texts": {str(k): v for k, v in built.texts().items()}, "polymarket_ids": {str(n): i for n, i in built.polymarket_ids.items()}}}})
    return built, row


def test_tool_keeps_calls_and_stops_after_three():
    built, row = _stored_run()
    numbers = {ident: number for number, ident in built.polymarket_ids.items()}
    hold = numbers["0xa"]
    call = {"key": built.key, "variable": "June decision", "domain": "categorical", "universe": UNIVERSE, "kalshi": {"values": ["hold"]},
            "candidates": [{"id": n, "set": {"values": ["hold"]} if n == hold else {"values": ["cut 25"]}, "doubt": None} for n in (1, 2)], "revision": None}
    shown = tool.answer(_Session(row), row.id, json.dumps(call))
    assert shown["verdict"] == "same" and shown["polymarket_contracts"] == ["0xa"]
    assert "_log" not in shown
    assert tool.answer(_Session(row), row.id, "not json")["verdict"] == "invalid"
    assert tool.answer(_Session(row), row.id, json.dumps({**call, "key": "nope"}))["verdict"] == "invalid"
    tool.answer(_Session(row), row.id, call)
    tool.answer(_Session(row), row.id, call)
    assert "error" in tool.answer(_Session(row), row.id, call)  # a fourth call is not run
    outcome = tool.final(row.report["agent_calls"][built.key])
    assert outcome["verdict"] == "same" and outcome["checks"] == 3 and outcome["basis"] == "rules"

    made = run.recommend(built, outcome)
    assert made["shape"] == "SAME" and made["strength"] == "STRICT" and made["type"] == "EQUIVALENT"
    assert [member["id"] for member in made["members"]] == [built.key, "0xa"]
    assert run.recommend(built, {"verdict": "no_match", "polymarket_ids": []}) is None


def test_relations_mode_through_the_tool():
    built = items.build(read_lines(FOLDER), top_k=1)[0]
    row = AgentRunRow(id=uuid4(), report={"agent_items": {}, "agent_calls": {}})
    session = _Session(row)
    tool.add_item(session, row.id, built.key, bench=built.bench_item(), texts=built.texts(), rel=True, polymarket_ids=built.polymarket_ids)
    numbers = {ident: number for number, ident in built.polymarket_ids.items()}
    call = {"key": built.key, "variable": "June decision", "domain": "categorical", "universe": UNIVERSE, "step": None, "kalshi": {"values": ["hold"]},
            "candidates": [{"id": numbers["0xa"], "set": {"values": ["hold"]}, "fit": "exact", "doubt": None},
                           {"id": numbers["0xb"], "set": {"values": ["cut 25"]}, "fit": "exact", "doubt": None}], "revision": None}
    shown = tool.answer(session, row.id, json.dumps(call))
    assert shown["verdict"] == "same" and shown["polymarket_contracts"] == ["0xa"]
    assert any(found["relation"] == "equivalent" for found in shown["relations"]), shown["relations"]
    kept = tool.item_calls(session, row.id, built.key)
    assert kept["outcome"]["verdict"] == "same" and kept["outcome"]["relations"] == shown["relations"]
    assert "event.polym" in built.message(True)["markets.polym"][0] and "event.polym" not in built.message(False)["markets.polym"][0]


def test_titles_only_items_keep_no_rules():
    row = AgentRunRow(id=uuid4(), report={"agent_items": {}, "agent_calls": {}})
    tool.add_item(_Session(row), row.id, "K", bench=ITEM, texts=None, rel=False)
    assert row.report["agent_items"]["K"]["texts"] is None and tool.texts_from_json(None) is None
    call = {**CALLS[0], "key": "K"}
    shown = tool.answer(_Session(row), row.id, call)
    assert shown["verdict"] == "same" and "polymarket_contracts" not in shown  # benchmark ids are not the scanner's contracts
