"""What the desk's agent may put on the watchlist, decided without a database or a venue."""

from __future__ import annotations

from types import SimpleNamespace

from arbscan.agents.propose import REF_LENGTH, desk_run, not_eligible, pair_note, ref_of


def relation(**changes):
    item = {
        "key": "SAME:KALSHI:KXFED-26DEC-T4.25|POLYMARKET:0x3d20",
        "type": "EQUIVALENT", "shape": "SAME", "strength": "STRICT", "needs_move_cap": False, "cross_venue": True,
        "statement": "Kalshi KXFED-26DEC-T4.25 (Above 4.25%) pays exactly when Polymarket 0x3d20 (>= 4.5%) does",
        "members": [
            {"venue": "KALSHI", "id": "KXFED-26DEC-T4.25", "label": "Above 4.25%", "claim": "upper bound after the 2026-12 meeting > 4.25 %", "event": "KXFED-26DEC"},
            {"venue": "POLYMARKET", "id": "0x3d20", "label": ">= 4.5%", "claim": "upper bound after the 2026-12 meeting >= 4.5 %", "event": "what-will-the-fed-rate-be-at-the-end-of-2026"},
        ],
    }  # fmt: skip
    item.update(changes)
    return item


def test_a_ref_is_short_stable_and_differs_between_relations():
    first = ref_of("SAME:KALSHI:A|POLYMARKET:B")
    assert len(first) == REF_LENGTH and first == ref_of("SAME:KALSHI:A|POLYMARKET:B") and first != ref_of("SAME:KALSHI:A|POLYMARKET:C")


def test_only_a_strict_equivalence_across_the_venues_can_be_a_watchlist_pair():
    assert not_eligible(relation()) is None
    assert "complement" in not_eligible(relation(type="COMPLEMENT", shape="OPPOSITE"))
    assert "subset" in not_eligible(relation(type="SUBSET", shape="IMPLIES"))
    assert "cross-horizon" in not_eligible(relation(type="CROSS_HORIZON", shape="IMPLIES"))
    assert "no move between meetings" in not_eligible(relation(strength="NO_UNSCHEDULED_MOVE"))
    assert "size of a rate move" in not_eligible(relation(needs_move_cap=True))
    both_on_kalshi = relation(members=[{"venue": "KALSHI", "id": "A"}, {"venue": "KALSHI", "id": "B"}])
    assert "one venue" in not_eligible(both_on_kalshi)
    three = relation(members=relation()["members"] + [{"venue": "POLYMARKET", "id": "C"}])
    assert not_eligible(three) is not None


def test_the_pair_carries_what_the_reviewer_needs():
    note, suggestion = pair_note(relation())
    assert note == "Seeker: upper bound after the 2026-12 meeting > 4.25 %"
    assert suggestion["relation"].startswith("SAME:") and suggestion["asked_through"] == "desk"
    assert suggestion["kalshi_label"] == "Above 4.25%" and suggestion["polymarket_label"] == ">= 4.5%"
    assert any("rule texts" in check for check in suggestion["checks"])


class _Runs:
    """A session that keeps the run queries it is asked and answers them in turn."""

    def __init__(self, *answers):
        self.asked, self._answers = [], list(answers)

    def scalars(self, query):
        self.asked.append(str(query.compile(compile_kwargs={"literal_binds": True})).split("WHERE")[1])
        answer = self._answers.pop(0)
        return SimpleNamespace(first=lambda: answer)


def test_the_desk_reads_its_own_source_and_the_newest_run_stands_in(monkeypatch):
    monkeypatch.delenv("SEEKER_DESK_SOURCE", raising=False)
    monkeypatch.delenv("WATCHLIST_CANDIDATES", raising=False)
    session = _Runs("own")
    assert desk_run(session) == "own" and "topic = 'fed-agent'" in session.asked[0] and len(session.asked) == 1
    session = _Runs(None, "newest")
    assert desk_run(session) == "newest" and "topic" not in session.asked[1]  # any source stands in
    session = _Runs(None)
    assert desk_run(session, "fed-live") is None and "topic = 'fed-live'" in session.asked[0]  # a named source never falls back


def test_the_run_that_feeds_the_candidates_is_the_last_to_stand_in_for_the_desk(monkeypatch):
    monkeypatch.delenv("SEEKER_DESK_SOURCE", raising=False)
    monkeypatch.setenv("WATCHLIST_CANDIDATES", "seeker")
    session = _Runs(None, "folder")
    assert desk_run(session) == "folder" and "topic != 'fed-live'" in session.asked[1] and len(session.asked) == 2
    session = _Runs(None, None, "live")  # nothing but the live run: it stands in after all
    assert desk_run(session) == "live" and "topic" not in session.asked[2]
    monkeypatch.setenv("SEEKER_DESK_SOURCE", "fed-live")  # named: the box reads it
    session = _Runs("live")
    assert desk_run(session) == "live" and "topic = 'fed-live'" in session.asked[0] and len(session.asked) == 1
