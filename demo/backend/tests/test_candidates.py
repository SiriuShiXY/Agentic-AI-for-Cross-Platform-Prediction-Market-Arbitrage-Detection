"""Which pending pairs the Watchlist lists as candidates, decided without a database."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from arbscan.agents import candidates
from arbscan.agents.candidates import CLEARED, CLEARED_AT, FINISHED, LAST_ITEM_AT, NONE, RUNNING, STOPPED, Feed
from arbscan.agents.propose import not_eligible
from arbscan.agents.rules_seeker import items, run, tool
from arbscan.agents.seeker_folder import read_lines
from arbscan.contracts import ReviewDecision, ReviewStatus
from arbscan.db.models import AgentRunRow
from arbscan.review import ReviewError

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
    """The Seeker's newest live run (or none), and the stored pairs."""

    def __init__(self, row, pairs=()):
        self.row = row
        self.pairs = list(pairs)

    def get(self, _model, _ident, with_for_update=False):
        return self.row

    def scalars(self, _query):
        return self

    def first(self):
        return None if self.row is None else self.row.id

    def all(self):
        return self.pairs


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
    assert not nothing_read.shows("SEEKER", KALSHI, "0xa")  # a pair a listing run of the Seeker stored by itself: nobody asked for it either
    assert nothing_read.shows("MANUAL", KALSHI, "0xa")  # a pair proposed by hand is never held back
    assert not Feed(mode="seeker", state=NONE).shows("RULE_BASED", KALSHI, "0xa") and not Feed(mode="seeker", state=NONE).shows("SEEKER", KALSHI, "0xa")

    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    read = candidates.of_run(row, NOW)
    assert read.shows("RULE_BASED", KALSHI, "0xa") and not read.shows("RULE_BASED", KALSHI, "0xb") and not read.shows("RULE_BASED", "KXFEDDECISION-26JUL-H0", "0xa")


def test_clearing_takes_the_run_off_the_list_and_keeps_it():
    built, row = _run(status="ATTENTION")
    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    kept = json.dumps(row.report, sort_keys=True)

    before = candidates.clear(_Session(row), NOW).before
    assert before.state == FINISHED and before.same == {(KALSHI, "0xa")}
    after = candidates.of_run(row, NOW + timedelta(minutes=1))
    assert (after.state, after.cleared_at) == (CLEARED, NOW) and not after.shows("RULE_BASED", KALSHI, "0xa")
    assert after.same == {(KALSHI, "0xa")} and row.status == "ATTENTION"  # the run is as it was, apart from the mark
    assert json.dumps({name: value for name, value in row.report.items() if name != CLEARED_AT}, sort_keys=True) == kept

    again = candidates.clear(_Session(row), NOW + timedelta(hours=1)).before
    # Clearing again moves the mark: what the box added since the first time goes off the list too.
    assert again.state == CLEARED and again.cleared_at == NOW and row.report[CLEARED_AT] == (NOW + timedelta(hours=1)).isoformat()
    assert candidates.of_run(row, NOW + timedelta(hours=2)).emptied_at == NOW + timedelta(hours=1)
    nothing = candidates.clear(_Session(None), NOW)
    assert nothing.before.state == NONE and nothing.released == 0


def _stored_pair(status: ReviewStatus, *, origin: str = "LIVE", rules: bool = True):
    market = SimpleNamespace(data_origin=origin)
    return SimpleNamespace(id=uuid4(), status=status, rules=rules, kalshi_market=market, polymarket_market=SimpleNamespace(data_origin="LIVE"))


def test_clearing_takes_every_rejection_back(monkeypatch):
    rejected, also_rejected = _stored_pair(ReviewStatus.REJECTED), _stored_pair(ReviewStatus.REJECTED)
    approved, pending = _stored_pair(ReviewStatus.APPROVED), _stored_pair(ReviewStatus.PENDING)
    sample = _stored_pair(ReviewStatus.REJECTED, origin="SYNTHETIC")  # the offline sample's pair: not on the Watchlist
    no_rules = _stored_pair(ReviewStatus.REJECTED, rules=False)  # nothing a verdict could be recorded for
    pairs = [rejected, approved, pending, sample, no_rules, also_rejected]
    by_id = {pair.id: pair for pair in pairs}
    recorded = []

    def review(session, pair_id, decision, *, reviewer, note, now):
        if not by_id[pair_id].rules:
            raise ReviewError("the pair has no rule text on one side yet, so there is nothing to review")
        recorded.append((pair_id, decision, reviewer, note, now))

    monkeypatch.setattr(candidates, "current_status", lambda session, pair, now: pair.status)
    monkeypatch.setattr(candidates, "review_pair", review)

    built, row = _run(status="ATTENTION")
    done = candidates.clear(_Session(row, pairs), NOW)
    # Both rejected pairs wait for review again, under the name of the command; nothing else is touched.
    assert done.released == 2 and done.before.state == FINISHED and row.report[CLEARED_AT] == NOW.isoformat()
    assert recorded == [(pair.id, ReviewDecision.RESET, candidates.RELEASED_BY, candidates.RELEASE_NOTE, NOW) for pair in (rejected, also_rejected)]

    recorded.clear()
    without_run = candidates.clear(_Session(None, pairs), NOW)  # no live run to mark: the rejections are taken back all the same
    assert without_run.before.state == NONE and without_run.released == 2 and len(recorded) == 2

    recorded.clear()
    kept = candidates.clear(_Session(row, pairs), NOW + timedelta(minutes=5), release=False)
    assert kept.released == 0 and recorded == [] and row.report[CLEARED_AT] == (NOW + timedelta(minutes=5)).isoformat()


def test_when_the_seeker_put_a_pair_forward_outside_its_live_run():
    created, asked = NOW - timedelta(days=3), NOW - timedelta(minutes=5)
    stamp = {candidates.ASKED_AT: asked.isoformat(), "checks": []}
    assert candidates.put_forward_at("RULE_BASED", stamp, created) == asked  # a stored pair the box was asked for
    assert candidates.put_forward_at("SEEKER", stamp, created) == asked  # the newest ask counts, not the day it was created
    assert candidates.put_forward_at("SEEKER", {"asked_through": "desk"}, created) == created  # the box created it before stamps were kept
    assert candidates.put_forward_at("SEEKER", {"matcher": "seeker-1"}, created) is None and candidates.put_forward_at("SEEKER", None, created) is None  # a listing run's own proposal: nobody asked
    assert candidates.put_forward_at("RULE_BASED", {"checks": []}, created) is None and candidates.put_forward_at("MANUAL", None, created) is None
    assert candidates.put_forward_at("RULE_BASED", {candidates.ASKED_AT: "yesterday"}, created) is None  # an unreadable stamp is no stamp


def test_a_pair_the_box_adds_is_listed_until_the_list_is_emptied_again():
    asked = NOW - timedelta(minutes=5)
    # Before the Seeker's first live run nothing can empty the list, so what the box adds stays.
    assert Feed(mode="seeker", state=NONE).shows("RULE_BASED", KALSHI, "0xb", asked) and Feed(mode="seeker", state=NONE).shows("SEEKER", KALSHI, "0xb", asked)
    assert Feed(mode="matcher", state="all").shows("RULE_BASED", KALSHI, "0xb", asked)

    built, row = _run(status="ATTENTION", started=NOW - timedelta(hours=1))
    _answer(built, row, {"0xa": ["hold"], "0xb": ["cut 25"]})
    finished = candidates.of_run(row, NOW)
    assert finished.emptied_at == NOW - timedelta(hours=1)
    assert finished.shows("RULE_BASED", KALSHI, "0xb", asked)  # not read as the same, but asked for after the run began
    assert not finished.shows("RULE_BASED", KALSHI, "0xb", NOW - timedelta(hours=2))  # asked for before it: the run started the list empty
    assert not finished.shows("SEEKER", KALSHI, "0xb", NOW - timedelta(hours=2)) and finished.shows("SEEKER", KALSHI, "0xb", asked)
    assert finished.shows("RULE_BASED", KALSHI, "0xa", NOW - timedelta(hours=2)) and finished.shows("SEEKER", KALSHI, "0xa", NOW - timedelta(days=2))  # read as the same: listed whatever else
    assert finished.shows("MANUAL", KALSHI, "0xb")  # a pair proposed by hand is never held back

    candidates.clear(_Session(row), NOW)
    cleared = candidates.of_run(row, NOW + timedelta(minutes=1))
    assert cleared.emptied_at == NOW
    assert not cleared.shows("RULE_BASED", KALSHI, "0xb", asked) and not cleared.shows("SEEKER", KALSHI, "0xb", asked)  # emptied: the box's pairs go too
    assert not cleared.shows("RULE_BASED", KALSHI, "0xa", asked)  # and so does what the run read
    assert cleared.shows("RULE_BASED", KALSHI, "0xb", NOW + timedelta(seconds=30)) and cleared.shows("SEEKER", KALSHI, "0xb", NOW + timedelta(seconds=30))  # asked for again afterwards

    _, new = _run()  # the next run starts the list empty, for the box's pairs as well
    assert not candidates.of_run(new, NOW).shows("RULE_BASED", KALSHI, "0xb", asked)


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
