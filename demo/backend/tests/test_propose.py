"""What the desk's agent may put on the watchlist, decided without a database or a venue."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from arbscan.agents import candidates
from arbscan.agents import propose as desk
from arbscan.agents.candidates import Feed
from arbscan.agents.propose import REF_LENGTH, desk_run, listed_pairs, not_eligible, pair_note, propose, ref_of, source_words
from arbscan.contracts import ReviewStatus
from arbscan.db.models import MarketRow

NOW = datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)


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


def test_a_listing_is_todays_only_on_the_day_it_was_read():
    listing = {"source": {"kind": "listing"}, "as_of": "2026-12-02"}
    assert source_words(listing, today=date(2026, 12, 2)) == "the contracts both venues list as open today"
    assert source_words(listing, today=date(2026, 12, 9)) == "the contracts both venues listed as open on 2026-12-02"
    live = {"source": {"kind": "live"}}  # the rules-reading run keeps no day: the run's start says it
    assert source_words(live, datetime(2026, 12, 9, 3, 33, tzinfo=timezone.utc), today=date(2026, 12, 9)).endswith("open today")
    assert source_words(live, datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc), today=date(2026, 12, 9)).endswith("open on 2026-12-08")
    folder = {"source": {"kind": "folder", "what": "the data folder Fed/ (2026-05-14 to 2026-05-22)", "as_of": "2026-05-14"}}
    assert source_words(folder, NOW, today=date(2026, 12, 9)) == "the data folder Fed/ (2026-05-14 to 2026-05-22), contracts and the Fed as of 2026-05-14"


class _Stored:
    """A session that holds the two markets of ``relation()`` and their pair."""

    def __init__(self, *, source="RULE_BASED", suggestion=None, created=NOW - timedelta(days=3)):
        self.markets = [SimpleNamespace(id=uuid4(), venue="KALSHI", external_id="KXFED-26DEC-T4.25"), SimpleNamespace(id=uuid4(), venue="POLYMARKET", external_id="0x3d20")]
        self.pair = SimpleNamespace(id=uuid4(), source=source, suggestion=suggestion, created_at=created, kalshi_market_id=self.markets[0].id, polymarket_market_id=self.markets[1].id)

    def scalars(self, query):
        if query.column_descriptions[0]["entity"] is MarketRow:
            return list(self.markets)
        return SimpleNamespace(first=lambda: self.pair, all=lambda: [self.pair])


def _desk(monkeypatch, feed: Feed, status: ReviewStatus = ReviewStatus.PENDING):
    """The desk over a run that holds ``relation()``, with the Watchlist's list fed as ``feed`` says."""
    item = relation()
    monkeypatch.setattr(desk, "desk_run", lambda session: SimpleNamespace(report={"recommendations": [item]}))
    monkeypatch.setattr(desk, "current_status", lambda session, pair, now: status)
    monkeypatch.setattr(candidates, "feed", lambda session, now: feed)
    return ref_of(item["key"])


def test_asking_for_a_stored_pair_the_watchlist_holds_back_puts_it_on_the_list(monkeypatch):
    cleared = Feed(mode="seeker", state="cleared", emptied_at=NOW - timedelta(hours=1))
    ref = _desk(monkeypatch, cleared)
    session = _Stored(suggestion={"checks": ["Matched by name only."]})

    [would] = propose(session, None, [ref], dry_run=True, now=NOW)
    assert would.status == "would_add" and session.pair.suggestion == {"checks": ["Matched by name only."]}  # a dry run stamps nothing

    [result] = propose(session, None, [ref], now=NOW)
    assert (result.status, result.review_status, result.page) == ("added", "PENDING", f"/pairs/{session.pair.id}")
    assert "now listed" in result.reason
    # Nothing new is stored: the pair keeps its source and the matcher's checklist, and carries the moment it was asked for.
    assert session.pair.source == "RULE_BASED" and session.pair.suggestion == {"checks": ["Matched by name only."], candidates.ASKED_AT: NOW.isoformat()}
    assert cleared.shows("RULE_BASED", "KXFED-26DEC-T4.25", "0x3d20", candidates.put_forward_at("RULE_BASED", session.pair.suggestion, session.pair.created_at))

    [again] = propose(session, None, [ref], now=NOW + timedelta(minutes=1))  # it is listed now: asking again changes nothing
    assert again.status == "already_listed" and session.pair.suggestion[candidates.ASKED_AT] == NOW.isoformat()

    emptied_again = Feed(mode="seeker", state="cleared", emptied_at=NOW + timedelta(minutes=2))
    _desk(monkeypatch, emptied_again)
    [later] = propose(session, None, [ref], now=NOW + timedelta(minutes=3))  # the list was emptied since: the next ask lists the pair again
    assert later.status == "added" and session.pair.suggestion[candidates.ASKED_AT] == (NOW + timedelta(minutes=3)).isoformat()


def test_a_stored_pair_that_is_on_the_watchlist_is_left_as_it_is(monkeypatch):
    cleared = Feed(mode="seeker", state="cleared", emptied_at=NOW - timedelta(hours=1))
    for feed, status in (
        (Feed(mode="matcher", state="all"), ReviewStatus.PENDING),  # every pending pair is listed
        (cleared, ReviewStatus.APPROVED),  # tracked: never held back
        (cleared, ReviewStatus.REJECTED),
        (Feed(mode="seeker", state="finished", same={("KXFED-26DEC-T4.25", "0x3d20")}, emptied_at=NOW - timedelta(hours=1)), ReviewStatus.PENDING),  # the live run read it as the same
    ):
        ref = _desk(monkeypatch, feed, status)
        session = _Stored(suggestion={"checks": []})
        [result] = propose(session, None, [ref], now=NOW)
        assert (result.status, result.review_status, result.reason) == ("already_listed", status.value, None), (feed.state, status)
        assert session.pair.suggestion == {"checks": []}


def test_the_desk_offers_a_stored_pair_that_the_watchlist_does_not_list(monkeypatch):
    ids = ("KXFED-26DEC-T4.25", "0x3d20")
    cleared = Feed(mode="seeker", state="cleared", emptied_at=NOW - timedelta(hours=1))
    _desk(monkeypatch, cleared)
    assert listed_pairs(_Stored(), NOW) == set()  # stored and held back: find_pairs says it can be added
    assert listed_pairs(_Stored(suggestion={candidates.ASKED_AT: NOW.isoformat()}), NOW + timedelta(minutes=1)) == {ids}  # the box added it since
    through_box = {"asked_through": "desk"}
    assert listed_pairs(_Stored(source="SEEKER", suggestion=through_box, created=NOW - timedelta(hours=2)), NOW) == set()  # the box created it before the list was emptied
    assert listed_pairs(_Stored(source="SEEKER", suggestion=through_box, created=NOW - timedelta(minutes=30)), NOW) == {ids}  # and this one since
    assert listed_pairs(_Stored(source="SEEKER", created=NOW - timedelta(minutes=30)), NOW) == set()  # a listing run stored it by itself: not listed until asked for
    assert listed_pairs(_Stored(source="MANUAL"), NOW) == {ids}
    _desk(monkeypatch, cleared, ReviewStatus.APPROVED)
    assert listed_pairs(_Stored(), NOW) == {ids}  # tracked pairs are on the Watchlist whatever feeds the candidates
    _desk(monkeypatch, Feed(mode="matcher", state="all"))
    assert listed_pairs(_Stored(), NOW) == {ids}
