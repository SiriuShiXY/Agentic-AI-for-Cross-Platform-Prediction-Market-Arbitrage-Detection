"""Which pending pairs the Watchlist lists as candidates, decided without a database."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from arbscan.agents import candidates
from arbscan.agents.candidates import CLEARED, CLEARED_AT, FINISHED, LAST_ITEM_AT, NONE, RUNNING, STOPPED, Feed
from arbscan.agents.propose import not_eligible
from arbscan.agents.rules_seeker import items, run, tool
from arbscan.agents.seeker_folder import read_lines
from arbscan.db.models import AgentRunRow

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)
KALSHI = "KXFEDDECISION-26JUN-H0"
UNIVERSE = {"values": ["hold", "cut 25", "other"]}


def _line(venue, ident, title, label, rules, event="e", event_title="Fed decision in June?"):
    return json.dumps({"venue": venue, "id": ident, "title": title, "outcome_label": label, "rules": rules, "event_ref": event, "event_title": event_title,
                       "series_ref": "KXFEDDECISION" if venue == "KALSHI" else None, "close_at": "2026-06-17T18:00:00Z"})  # fmt: skip


def _folder(polymarket_rules: str = "Resolves Yes if there is no change in the target range after the June 2026 meeting."):
    return [
        _line("KALSHI", KALSHI, "Fed decision in Jun 2026?", "Fed maintains rate", "If the Fed holds the target range at its June 2026 meeting, resolves Yes.", "KXFEDDECISION-26JUN"),
        _line("POLYMARKET", "0xa", "Will there be no change in Fed interest rates after the June 2026 meeting?", "No change", polymarket_rules),
        _line("POLYMARKET", "0xb", "Will the Fed decrease interest rates by 25 bps after the June 2026 meeting?", "25 bps decrease", "Resolves Yes if the range is cut by 25 bps."),
    ]


class _Session:
    def __init__(self, row):
        self.row = row

    def get(self, _model, _ident, with_for_update=False):
        return self.row

    def scalars(self, _query):
        return self

    def first(self):
        return None if self.row is None else self.row.id


def _run(lines=None, *, status="RUNNING", started=NOW - timedelta(minutes=1)):
    """A stored run with one item, as `rules_seeker.run.start` leaves it."""
    built = items.build(read_lines(lines or _folder()), top_k=1)[0]
    row = AgentRunRow(id=uuid4(), agent="SEEKER", topic=candidates.RUN_NAME, status=status, started_at=started, report={"agent_items": {}, "agent_calls": {}, "agent_results": {}})
    tool.add_item(_Session(row), row.id, built.key, bench=built.bench_item(), texts=built.texts(), rel=True, polymarket_ids=built.polymarket_ids)
    return built, row


def _answer(built, row, sets: dict[str, list[str] | None], *, job: str = "completed", error: str | None = None):
    """One call of the agent's tool with these YES sets, then the item's outcome kept as `record_outcome` keeps it."""
    numbers = {ident: number for number, ident in built.polymarket_ids.items()}
    call = {"key": built.key, "variable": "June decision", "domain": "categorical", "universe": UNIVERSE, "step": None, "kalshi": {"values": ["hold"]},
            "candidates": [{"id": numbers[ident], "set": None if values is None else {"values": values}, "fit": "exact", "doubt": None} for ident, values in sets.items()],
            "revision": None}  # fmt: skip
    tool.answer(_Session(row), row.id, json.dumps(call))
    outcome = {**tool.final(row.report["agent_calls"][built.key]), "job": job, "error": error}
    row.report["agent_results"][built.key] = outcome
    return outcome


def test_the_switch_is_off_unless_it_says_seeker(monkeypatch):
    monkeypatch.delenv("WATCHLIST_CANDIDATES", raising=False)
    assert candidates.mode() == "matcher"
    for value, expected in (("seeker", "seeker"), (" Seeker ", "seeker"), ("matcher", "matcher"), ("yes", "matcher"), ("", "matcher")):
        monkeypatch.setenv("WATCHLIST_CANDIDATES", value)
        assert candidates.mode() == expected


def test_a_pair_read_as_the_same_from_both_rules_is_the_one_the_run_recommends():
    built, row = _run()
    outcome = _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    assert candidates.read_as_same(row.report) == {(KALSHI, "0xa")}
    made = run.recommend(built, outcome)  # what the run stores when it ends
    assert not_eligible(made) is None and [member["id"] for member in made["members"]] == [KALSHI, "0xa"]


def test_what_is_not_a_strict_one_to_one_equivalence_is_not_a_candidate():
    built, row = _run()
    _answer(built, row, {"0xa": ["cut 25", "other"], "0xb": None})  # the complement
    assert candidates.read_as_same(row.report) == set()
    built, row = _run()
    outcome = _answer(built, row, {"0xa": ["hold"], "0xb": ["hold"]})  # two contracts carry it: a group, not a pair
    assert outcome["verdict"] == "same" and len(outcome["polymarket_ids"]) == 2
    assert candidates.read_as_same(row.report) == set() and not_eligible(run.recommend(built, outcome)) is not None
    built, row = _run()
    _answer(built, row, {"0xa": ["cut 25"], "0xb": ["other"]})
    assert candidates.read_as_same(row.report) == set()
    built, row = _run(_folder(polymarket_rules=""))  # the Polymarket side has no rule text: read from its title
    outcome = _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    assert outcome["verdict"] == "same" and outcome["basis"] != "rules"
    assert candidates.read_as_same(row.report) == set() and not_eligible(run.recommend(built, outcome)) is not None
    assert candidates.read_as_same(None) == set() and candidates.read_as_same({"agent_results": {"K": {"verdict": "same", "polymarket_ids": [1], "basis": "rules"}}}) == set()


def test_the_list_follows_the_newest_run():
    assert candidates.of_run(None, NOW).state == NONE
    built, row = _run()
    reading = candidates.of_run(row, NOW)
    assert (reading.state, reading.contracts, reading.read, reading.same) == (RUNNING, 1, 0, set())
    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    reading = candidates.of_run(row, NOW)
    assert (reading.state, reading.read, reading.failed, reading.same) == (RUNNING, 1, 0, {(KALSHI, "0xa")})  # listed while the run is going
    row.status = "ATTENTION"
    assert candidates.of_run(row, NOW).state == FINISHED and candidates.of_run(row, NOW).same == {(KALSHI, "0xa")}


def test_a_run_that_kept_nothing_for_a_while_has_stopped():
    _, row = _run(started=NOW - timedelta(hours=2))
    assert candidates.of_run(row, NOW).state == STOPPED
    row.report[LAST_ITEM_AT] = (NOW - timedelta(minutes=3)).isoformat()
    assert candidates.of_run(row, NOW).state == RUNNING
    row.report[LAST_ITEM_AT] = (NOW - candidates.STALE - timedelta(seconds=1)).isoformat()
    assert candidates.of_run(row, NOW).state == STOPPED


def test_items_the_model_did_not_answer_are_counted_and_the_reason_drops_the_key():
    built, row = _run(status="OK")
    row.report["agent_results"][built.key] = {"verdict": "no_call", "polymarket_ids": [], "job": "failed", "error": "Incorrect API key provided: sk-abc***xyz. You can find your API key at ..."}
    found = candidates.of_run(row, NOW)
    assert (found.state, found.read, found.failed, found.problem, found.same) == (FINISHED, 1, 1, "Incorrect API key provided", set())
    assert "sk-" not in candidates._words(found)


def test_which_pending_pairs_are_listed():
    everything = Feed(mode="matcher", state="all")
    assert everything.shows("RULE_BASED", KALSHI, "0xa") and everything.shows("SEEKER", KALSHI, "0xb")

    built, row = _run()
    nothing_read = candidates.of_run(row, NOW)
    assert not nothing_read.shows("RULE_BASED", KALSHI, "0xa")
    assert nothing_read.shows("SEEKER", KALSHI, "0xa") and nothing_read.shows("MANUAL", KALSHI, "0xa")  # only name-matched pairs are held back
    assert not Feed(mode="seeker", state=NONE).shows("RULE_BASED", KALSHI, "0xa")

    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    read = candidates.of_run(row, NOW)
    assert read.shows("RULE_BASED", KALSHI, "0xa") and not read.shows("RULE_BASED", KALSHI, "0xb") and not read.shows("RULE_BASED", "KXFEDDECISION-26JUL-H0", "0xa")


def test_clearing_takes_the_run_off_the_list_and_keeps_it():
    built, row = _run(status="ATTENTION")
    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    kept = json.dumps(row.report, sort_keys=True)

    before = candidates.clear(_Session(row), NOW)
    assert before.state == FINISHED and before.same == {(KALSHI, "0xa")}
    after = candidates.of_run(row, NOW + timedelta(minutes=1))
    assert (after.state, after.cleared_at) == (CLEARED, NOW) and not after.shows("RULE_BASED", KALSHI, "0xa")
    assert after.same == {(KALSHI, "0xa")} and row.status == "ATTENTION"  # the run is as it was, apart from the mark
    assert json.dumps({name: value for name, value in row.report.items() if name != CLEARED_AT}, sort_keys=True) == kept

    again = candidates.clear(_Session(row), NOW + timedelta(hours=1))
    assert again.state == CLEARED and row.report[CLEARED_AT] == NOW.isoformat()  # the first mark stands
    assert candidates.clear(_Session(None), NOW).state == NONE


def test_a_new_run_starts_the_list_empty_again():
    built, old = _run(status="ATTENTION", started=NOW - timedelta(hours=1))
    _answer(built, old, {"0xa": ["hold"], "0xb": ["cut 25"]})
    assert candidates.of_run(old, NOW).shows("RULE_BASED", KALSHI, "0xa")
    _, new = _run()  # the next run, nothing answered yet: the feed is the newest run only
    assert not candidates.of_run(new, NOW).shows("RULE_BASED", KALSHI, "0xa")


def test_the_feed_reads_the_environment(monkeypatch):
    built, row = _run()
    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    monkeypatch.setenv("WATCHLIST_CANDIDATES", "matcher")
    assert candidates.feed(_Session(row), NOW).state == "all"
    monkeypatch.setenv("WATCHLIST_CANDIDATES", "seeker")
    assert candidates.feed(_Session(row), NOW).same == {(KALSHI, "0xa")}
    assert candidates.feed(_Session(None), NOW).state == NONE


def test_an_answered_item_is_stamped(monkeypatch):
    built, row = _run()

    @contextmanager
    def scope():
        yield _Session(row)

    monkeypatch.setattr(run, "session_scope", scope)
    run.record_outcome(row.id, built.key, {"status": "completed"})
    stamped = datetime.fromisoformat(row.report[LAST_ITEM_AT])
    assert abs((datetime.now(timezone.utc) - stamped).total_seconds()) < 60
    assert row.report["agent_results"][built.key]["job"] == "completed"
