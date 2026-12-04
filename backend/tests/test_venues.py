"""Venue adapters against recorded API responses (tests/samples: real, trimmed, frozen)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from arbscan.contracts import DataOrigin, MarketStatus, Outcome, Venue, rule_text_hash
from arbscan.pairing import fed
from arbscan.venues import kalshi, polymarket

D = Decimal
SAMPLES = Path(__file__).parent / "samples"
NOW = datetime(2026, 12, 1, 16, 0, 0, tzinfo=timezone.utc)
STEP = D("0.0001")


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def kalshi_markets():
    data = sample("kalshi_fed_event.json")
    return [kalshi.normalize_market(m, data["event"], data["series"], captured_at=NOW, charge_step=STEP) for m in data["event"]["markets"]]


@pytest.fixture(scope="module")
def polymarket_markets():
    event = sample("polymarket_fed_event.json")["event"]
    return [polymarket.normalize_market(m, event, captured_at=NOW) for m in event["markets"]]


# ---- Kalshi --------------------------------------------------------------------------------------


def test_kalshi_market_is_normalised(kalshi_markets):
    hold = next(m for m in kalshi_markets if m.external_id == "KXFEDDECISION-27JAN-H0")

    assert (hold.venue, hold.status, hold.data_origin) == (Venue.KALSHI, MarketStatus.OPEN, DataOrigin.LIVE)
    assert hold.outcome_label == "Fed maintains rate"
    assert hold.event_ref == "KXFEDDECISION-27JAN"
    assert hold.quote_currency == "USD" and hold.payout_per_contract == D("1")
    assert hold.outcome_tokens == {Outcome.YES: "yes", Outcome.NO: "no"}
    assert hold.close_at.tzinfo is not None and hold.close_at.utcoffset().total_seconds() == 0
    # Primary and secondary rules are both part of the text a verdict is bound to.
    assert "January 27, 2027" in hold.rules.raw_rules and "mutually exclusive" in hold.rules.raw_rules
    assert hold.rules.rule_hash == rule_text_hash(hold.rules.raw_rules)
    assert hold.rules.source_links[0].endswith("FEDDECISION.pdf")
    assert "Federal Reserve" in hold.rules.resolution_source


def test_kalshi_fee_schedule_comes_from_the_series(kalshi_markets):
    schedule = kalshi_markets[0].fee_schedule

    assert schedule.model == "QUADRATIC"
    assert schedule.rate == D("0.07")  # 0.07 x fee_multiplier (1)
    assert (schedule.fill_fee_places, schedule.fill_fee_rounding, schedule.order_charge_step) == (6, "UP", STEP)


def test_kalshi_flat_fee_series_is_left_unknown():
    assert kalshi.fee_schedule({"fee_type": "flat", "fee_multiplier": 1}, charge_step=STEP) is None


def test_kalshi_fee_multiplier_scales_the_rate():
    schedule = kalshi.fee_schedule({"fee_type": "quadratic", "fee_multiplier": 0.5}, charge_step=STEP)

    assert schedule.rate == D("0.035")


def test_kalshi_asks_are_rebuilt_from_the_other_sides_bids():
    data = sample("kalshi_orderbook.json")

    yes, no = kalshi.book_snapshots(data["ticker"], data["orderbook_fp"], tick=D("0.01"), captured_at=NOW, depth=3)

    # Recorded book: best YES bid 0.42 x 0.65, best NO bid 0.57 x 1030.
    assert [(lv.price, lv.size) for lv in yes.bids] == [(D("0.42"), D("0.65")), (D("0.41"), D("855.91")), (D("0.40"), D("1179.74"))]
    assert [(lv.price, lv.size) for lv in no.bids] == [(D("0.57"), D("1030.00")), (D("0.56"), D("1782.63")), (D("0.55"), D("1077.76"))]
    # A NO bid at p is an offer to sell YES at 1 - p, for the same size - and the other way round.
    assert [(lv.price, lv.size) for lv in yes.asks] == [(D("0.43"), D("1030.00")), (D("0.44"), D("1782.63")), (D("0.45"), D("1077.76"))]
    assert [(lv.price, lv.size) for lv in no.asks] == [(D("0.58"), D("0.65")), (D("0.59"), D("855.91")), (D("0.60"), D("1179.74"))]
    assert (yes.outcome, no.outcome) == (Outcome.YES, Outcome.NO)
    assert yes.source_ts is None and yes.captured_at == NOW
    assert yes.snapshot_id != no.snapshot_id
    assert yes.data_origin is DataOrigin.LIVE


def test_kalshi_empty_side_gives_no_asks_on_the_other():
    yes, no = kalshi.book_snapshots("T", {"yes_dollars": [], "no_dollars": [["0.9900", "10.00"]]}, tick=D("0.01"), captured_at=NOW, depth=5)

    assert [(lv.price, lv.size) for lv in yes.asks] == [(D("0.01"), D("10.00"))]
    assert no.asks == () and yes.bids == ()


def test_kalshi_tick_is_the_finest_step():
    assert kalshi.tick_size({"price_ranges": [{"start": "0.0000", "end": "0.0100", "step": "0.0010"}, {"start": "0.0100", "end": "0.9900", "step": "0.0100"}]}) == D("0.001")
    assert kalshi.tick_size({}) == D("0.01")


# ---- Polymarket ----------------------------------------------------------------------------------


def test_polymarket_market_is_normalised(polymarket_markets):
    hold = next(m for m in polymarket_markets if m.outcome_label == "No change")
    recorded = sample("polymarket_books.json")

    assert (hold.venue, hold.status, hold.data_origin) == (Venue.POLYMARKET, MarketStatus.OPEN, DataOrigin.LIVE)
    assert hold.external_id == recorded["condition_id"]
    # Tokens are matched to outcomes by position: ["Yes", "No"] <-> clobTokenIds[0], [1].
    assert hold.outcome_tokens == {Outcome.YES: recorded["tokens"]["YES"], Outcome.NO: recorded["tokens"]["NO"]}
    assert hold.quote_currency == "USDC"
    assert "rounded up to the nearest 25" in hold.rules.raw_rules
    assert hold.rules.resolution_source.startswith("https://www.federalreserve.gov")
    assert hold.rules.source_links[0].startswith("https://polymarket.com/event/")


def test_polymarket_fee_schedule_comes_from_the_market(polymarket_markets):
    schedule = polymarket_markets[0].fee_schedule

    assert (schedule.model, schedule.rate) == ("QUADRATIC", D("0.01"))
    assert (schedule.fill_fee_places, schedule.fill_fee_rounding, schedule.order_charge_step) == (5, "HALF_UP", None)


@pytest.mark.parametrize(
    ("fields", "expected_rate"),
    [
        ({"feesEnabled": False}, D("0")),  # fees switched off: free
        ({"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}, D("0.05")),
    ],
)
def test_polymarket_fee_variants(fields, expected_rate):
    assert polymarket.fee_schedule(fields).rate == expected_rate


@pytest.mark.parametrize("fields", [{}, {"feesEnabled": True}, {"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 2}}])
def test_polymarket_fees_the_adapter_cannot_pin_down_are_unknown(fields):
    assert polymarket.fee_schedule(fields) is None


def test_polymarket_market_that_is_not_plain_yes_no_is_skipped():
    event = sample("polymarket_fed_event.json")["event"]
    market = {**event["markets"][0], "outcomes": '["Up", "Down"]'}

    assert polymarket.normalize_market(market, event, captured_at=NOW) is None


def test_polymarket_book_is_best_first_and_trimmed():
    recorded = sample("polymarket_books.json")
    by_token = {book["asset_id"]: book for book in recorded["books"]}

    yes = polymarket.book_snapshot(by_token[recorded["tokens"]["YES"]], market_external_id=recorded["condition_id"], outcome=Outcome.YES, captured_at=NOW, depth=2)
    no = polymarket.book_snapshot(by_token[recorded["tokens"]["NO"]], market_external_id=recorded["condition_id"], outcome=Outcome.NO, captured_at=NOW, depth=2)

    # The venue lists the best level last; the snapshot has it first.
    assert [(lv.price, lv.size) for lv in yes.bids] == [(D("0.41"), D("9166.43")), (D("0.4"), D("9357.02"))]
    assert [(lv.price, lv.size) for lv in yes.asks] == [(D("0.42"), D("1235.98")), (D("0.43"), D("16340.64"))]
    assert [(lv.price, lv.size) for lv in no.asks] == [(D("0.59"), D("9166.43")), (D("0.6"), D("9357.02"))]
    assert (yes.tick_size, yes.min_size) == (D("0.01"), D("5"))
    assert yes.source_ts == datetime.fromtimestamp(1796141647.070, tz=timezone.utc)
    # The two tokens of a market mirror each other: selling NO at 0.58 is buying YES at 0.42.
    assert [(1 - lv.price, lv.size) for lv in no.bids] == [(lv.price, lv.size) for lv in yes.asks]


# ---- Fed pairing ---------------------------------------------------------------------------------


def test_fed_buckets_are_read_from_names(kalshi_markets, polymarket_markets):
    kalshi_buckets = {m.outcome_label: fed.kalshi_bucket(m) for m in kalshi_markets}
    polymarket_buckets = {m.outcome_label: fed.polymarket_bucket(m) for m in polymarket_markets}

    assert kalshi_buckets["Cut >25bps"] == fed.FedBucket(2027, 1, "CUT", "OVER_25")
    assert kalshi_buckets["Cut 25bps"] == fed.FedBucket(2027, 1, "CUT", "25")
    assert kalshi_buckets["Fed maintains rate"] == fed.FedBucket(2027, 1, "HOLD", "NONE")
    assert kalshi_buckets["Hike 25bps"] == fed.FedBucket(2027, 1, "HIKE", "25")
    assert kalshi_buckets["Hike >25bps"] == fed.FedBucket(2027, 1, "HIKE", "OVER_25")
    assert polymarket_buckets["50+ bps decrease"] == kalshi_buckets["Cut >25bps"]
    assert polymarket_buckets["25 bps decrease"] == kalshi_buckets["Cut 25bps"]
    assert polymarket_buckets["No change"] == kalshi_buckets["Fed maintains rate"]
    assert polymarket_buckets["25 bps increase"] == kalshi_buckets["Hike 25bps"]
    assert polymarket_buckets["50+ bps increase"] == kalshi_buckets["Hike >25bps"]


def test_fed_matcher_pairs_same_meeting_and_bucket(kalshi_markets, polymarket_markets):
    suggestions = fed.suggest_pairs([*kalshi_markets, *polymarket_markets])

    assert sorted((s.kalshi.outcome_label, s.polymarket.outcome_label) for s in suggestions) == [
        ("Cut 25bps", "25 bps decrease"),
        ("Cut >25bps", "50+ bps decrease"),
        ("Fed maintains rate", "No change"),
        ("Hike 25bps", "25 bps increase"),
        ("Hike >25bps", "50+ bps increase"),
    ]
    over = next(s for s in suggestions if s.bucket.size == "OVER_25")
    assert over.details["meeting"] == "January 2027"
    assert any('">25bps"' in check and '"50+ bps"' in check for check in over.details["checks"])
    assert all("Matched by name only" in s.details["checks"][0] for s in suggestions)


def test_fed_matcher_does_not_pair_different_meetings(kalshi_markets, polymarket_markets):
    march = [m.model_copy(update={"title": m.title.replace("January 2027", "March 2027")}) for m in polymarket_markets]

    assert fed.suggest_pairs([*kalshi_markets, *march]) == []


def test_names_outside_the_theme_are_ignored(kalshi_markets):
    other = kalshi_markets[0].model_copy(update={"external_id": "KXFED-27JAN-T3.75"})

    assert fed.kalshi_bucket(other) is None
