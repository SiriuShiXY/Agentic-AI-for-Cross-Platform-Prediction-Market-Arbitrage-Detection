"""The rules-reading Seeker: its tool equals the benchmark agent's, items are built from a folder, calls are kept."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from arbscan.agents.rules_seeker import check, items, prompt, run, tool
from arbscan.agents.seeker_folder import read_lines
from arbscan.db.models import AgentRunRow

EXPERIMENT = Path(__file__).resolve().parents[2] / "experiments" / "baseline300" / "agent.py"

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


@pytest.mark.skipif(not EXPERIMENT.exists(), reason="the experiments folder is not in this image")
def test_equals_the_benchmark_agents_tool():
    sys.path.insert(0, str(EXPERIMENT.parent))
    spec = importlib.util.spec_from_file_location("baseline300_agent", EXPERIMENT)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    for texts in (None, TEXTS):
        for call in CALLS:
            assert check.check_sets(call, ITEM, {}, texts) == agent.check_sets(call, ITEM, {}, texts)
    assert prompt.SYSTEM_RULES == agent.SYSTEM_RULES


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
