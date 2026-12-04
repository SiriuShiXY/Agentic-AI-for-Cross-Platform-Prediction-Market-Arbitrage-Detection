"""Arbitrage episodes: consecutive passing rounds become one arbitrage with a start, an end and a worth."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from arbscan.api.live import stopped_at
from arbscan.contracts import ReviewStatus, Stage
from arbscan.episodes import SCAN_GAP, Observation, advance, fold
from arbscan.review import review_status

D = Decimal
T0 = datetime(2026, 12, 1, 16, 0, 0, tzinfo=timezone.utc)
GAP = timedelta(seconds=90)  # three 30-second rounds


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def obs(seconds: int, profit: str | None = None, *, qty: str = "100", status: str | None = None) -> Observation:
    """A round at T0 + seconds: passing with ``profit``, or failing with ``status``."""
    passed = profit is not None
    return Observation(
        at=at(seconds),
        evaluation_id=UUID(int=seconds + 1),
        status="PASS" if passed else (status or "NO_POSITIVE_GROSS_SPREAD"),
        passed=passed,
        net_profit=D(profit) if passed else None,
        position_qty=D(qty) if passed else None,
    )


def test_no_passing_round_no_episode():
    assert fold([obs(0), obs(30), obs(60)], max_gap=GAP) == []


def test_consecutive_passes_are_one_episode():
    [episode] = fold([obs(0), obs(30, "1.20"), obs(60, "1.50"), obs(90, "0.80"), obs(120)], max_gap=GAP)

    assert (episode.started_at, episode.last_seen_at, episode.ended_at) == (at(30), at(90), at(120))
    assert episode.end_reason == "NO_POSITIVE_GROSS_SPREAD"
    assert episode.rounds == 3
    assert episode.duration == timedelta(seconds=90)  # first pass to the round that found it gone
    assert not episode.is_open


def test_worth_at_detection_and_at_peak():
    [episode] = fold([obs(0, "1.20", qty="80"), obs(30, "1.50", qty="120"), obs(60, "0.80", qty="60")], max_gap=GAP)

    assert (episode.first_net_profit, episode.first_position_qty, episode.first_evaluation_id) == (D("1.20"), D("80"), UUID(int=1))
    assert (episode.peak_net_profit, episode.peak_position_qty, episode.peak_at, episode.peak_evaluation_id) == (D("1.50"), D("120"), at(30), UUID(int=31))
    assert (episode.last_net_profit, episode.last_evaluation_id) == (D("0.80"), UUID(int=61))


def test_last_episode_stays_open():
    [episode] = fold([obs(0, "1.00"), obs(30, "1.10")], max_gap=GAP)

    assert episode.is_open and episode.ended_at is None and episode.end_reason is None
    assert episode.duration == timedelta(seconds=30)  # so far: first pass to the latest sighting


def test_single_round_episode_lasts_one_interval():
    [episode] = fold([obs(0, "1.00"), obs(30)], max_gap=GAP)

    assert episode.rounds == 1 and episode.duration == timedelta(seconds=30)


def test_an_interruption_makes_two_episodes():
    first, second = fold([obs(0, "1.00"), obs(30, status="NO_NET_PROFIT_AFTER_FEES"), obs(60, "2.00"), obs(90, "2.50")], max_gap=GAP)

    assert (first.started_at, first.ended_at, first.end_reason) == (at(0), at(30), "NO_NET_PROFIT_AFTER_FEES")
    assert (second.started_at, second.is_open, second.peak_net_profit) == (at(60), True, D("2.50"))


def test_unapproving_the_pair_closes_the_episode():
    [episode] = fold([obs(0, "1.00"), obs(30, status="NEEDS_REVIEW")], max_gap=GAP)

    assert episode.end_reason == "NEEDS_REVIEW"


def test_a_scan_gap_ends_the_episode_at_its_last_sighting():
    # Nothing ran between 30 s and 600 s: the arbitrage may or may not have lasted, so it is not stretched.
    first, second = fold([obs(0, "1.00"), obs(30, "1.00"), obs(600, "1.00")], max_gap=GAP)

    assert (first.ended_at, first.end_reason, first.duration) == (at(30), SCAN_GAP, timedelta(seconds=30))
    assert (second.started_at, second.rounds, second.is_open) == (at(600), 1, True)


def test_a_gap_followed_by_a_failing_round_closes_at_the_last_sighting():
    [episode] = fold([obs(0, "1.00"), obs(600)], max_gap=GAP)

    assert (episode.ended_at, episode.end_reason) == (at(0), SCAN_GAP)


def test_order_of_input_does_not_matter():
    rounds = [obs(0, "1.00"), obs(30, "3.00"), obs(60)]

    assert fold(list(reversed(rounds)), max_gap=GAP) == fold(rounds, max_gap=GAP)


def test_round_by_round_matches_all_at_once():
    """The worker applies one round at a time; a rebuild folds the whole history. Same result."""
    rounds = [obs(0), obs(30, "1.0"), obs(60, "2.0"), obs(90), obs(120, "0.5"), obs(900, "0.7"), obs(930, "0.9")]

    episodes, current = [], None
    for observation in rounds:
        closed, current = advance(current, observation, max_gap=GAP)
        if closed is not None:
            episodes.append(closed)
    if current is not None:
        episodes.append(current)

    assert episodes == fold(rounds, max_gap=GAP)
    assert [(e.started_at, e.end_reason) for e in episodes] == [(at(30), "NO_POSITIVE_GROSS_SPREAD"), (at(120), SCAN_GAP), (at(900), None)]


# ---- funnel and review vocabulary ----------------------------------------------------------------


def test_final_status_says_which_gate_stopped_an_evaluation():
    assert stopped_at("PASS", []) is None
    assert stopped_at("INSUFFICIENT_DATA", ["NO_ASKS_KALSHI"]) is Stage.BOOKS
    assert stopped_at("INSUFFICIENT_DATA", ["STALE_BOOK_POLYMARKET"]) is Stage.BOOKS
    assert stopped_at("NO_POSITIVE_GROSS_SPREAD", ["GROSS_SPREAD_NOT_POSITIVE"]) is Stage.GROSS_SPREAD
    assert stopped_at("NEEDS_REVIEW", ["NO_VERDICT_FOR_RULE_VERSIONS"]) is Stage.MATCH_VERDICT
    assert stopped_at("NOT_EQUIVALENT", ["VERDICT_NON_EQUIVALENT"]) is Stage.MATCH_VERDICT
    assert stopped_at("INSUFFICIENT_DATA", ["FEE_SCHEDULE_UNKNOWN_KALSHI"]) is Stage.DEPTH_AND_FEES
    assert stopped_at("INSUFFICIENT_DEPTH", ["BELOW_MIN_ORDER_SIZE"]) is Stage.DEPTH_AND_FEES
    assert stopped_at("NO_NET_PROFIT_AFTER_FEES", ["NET_PROFIT_NOT_POSITIVE"]) is Stage.DEPTH_AND_FEES


def test_a_pair_nobody_reviewed_is_pending():
    assert review_status(None) is ReviewStatus.PENDING
