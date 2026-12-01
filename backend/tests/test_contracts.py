"""The shared contracts reject what they promise to reject."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from arbscan.contracts import (
    Citation,
    DataOrigin,
    MarketRules,
    MatchVerdict,
    NormalizedMarket,
    Outcome,
    PriceLevel,
    Venue,
    Verdict,
    VerdictSource,
    citation_problems,
    rule_text_hash,
)

from conftest import T0, make_book

D = Decimal


def make_rules(text: str = "Resolves Yes if the upper bound is lowered.") -> MarketRules:
    return MarketRules(captured_at=T0, raw_rules=text, data_origin=DataOrigin.SYNTHETIC)


def market_fields(**overrides) -> dict:
    fields = dict(
        venue="KALSHI",
        external_id="TEST-KALSHI",
        title="Test market",
        status="OPEN",
        close_at="2026-12-09T19:00:00Z",
        outcome_tokens={"YES": "yes", "NO": "no"},
        quote_currency="USD",
        data_origin="SYNTHETIC",
        rules={"captured_at": "2026-12-01T15:00:00Z", "raw_rules": "Resolves Yes if the upper bound is lowered.", "data_origin": "SYNTHETIC"},
    )
    return {**fields, **overrides}


# ---- decimals and timestamps -------------------------------------------------------------------


@pytest.mark.parametrize("bad", [0.44, True, "NaN", "Infinity", "abc"])
def test_price_rejects_floats_and_non_numbers(bad):
    with pytest.raises(ValidationError):
        PriceLevel(price=bad, size="10")


@pytest.mark.parametrize("price", ["0", "1", "-0.1", "1.01"])
def test_price_must_lie_strictly_between_zero_and_one(price):
    with pytest.raises(ValidationError):
        PriceLevel(price=price, size="10")


def test_size_must_be_positive():
    with pytest.raises(ValidationError):
        PriceLevel(price="0.44", size="0")


def test_decimals_keep_their_digits_and_travel_as_strings():
    level = PriceLevel(price="0.440", size=60)

    assert level.price == D("0.44") and str(level.price) == "0.440"
    assert level.model_dump(mode="json") == {"price": "0.440", "size": "60"}


def test_naive_timestamps_are_rejected():
    with pytest.raises(ValidationError):
        MarketRules(captured_at=datetime(2026, 12, 1, 15, 0, 0), raw_rules="x", data_origin=DataOrigin.SYNTHETIC)


def test_timestamps_are_normalised_to_utc():
    market = NormalizedMarket.model_validate(market_fields(close_at="2026-12-09T14:00:00-05:00"))

    assert market.close_at == datetime(2026, 12, 9, 19, 0, 0, tzinfo=timezone.utc)
    assert market.close_at.utcoffset().total_seconds() == 0
    assert market.model_dump(mode="json")["close_at"] == "2026-12-09T19:00:00Z"


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError, match="extra"):
        NormalizedMarket.model_validate(market_fields(titel="typo"))


# ---- order books -------------------------------------------------------------------------------


def test_ladders_are_best_first_whatever_order_they_arrive_in():
    book = make_book(
        Venue.POLYMARKET,
        Outcome.NO,
        asks=[("0.52", "400"), ("0.50", "250")],
        bids=[("0.47", "500"), ("0.48", "300")],
    )

    assert [level.price for level in book.asks] == [D("0.50"), D("0.52")]
    assert [level.price for level in book.bids] == [D("0.48"), D("0.47")]
    assert book.best_ask.price == D("0.50")
    assert book.best_bid.price == D("0.48")
    assert book.ask_depth == D("650")


def test_duplicate_price_levels_are_rejected():
    with pytest.raises(ValidationError, match="same price"):
        make_book(Venue.KALSHI, Outcome.YES, asks=[("0.44", "60"), ("0.440", "10")])


def test_empty_book_has_no_best_prices():
    book = make_book(Venue.KALSHI, Outcome.YES, asks=[])

    assert book.best_ask is None and book.best_bid is None
    assert book.ask_depth == D("0")


# ---- markets and rules -------------------------------------------------------------------------


def test_rule_hash_is_derived_from_the_text():
    rules = make_rules("some rules")

    assert rules.rule_hash == rule_text_hash("some rules")
    assert MarketRules.model_validate(rules.model_dump(mode="json")) == rules  # round-trips


def test_rule_hash_that_does_not_match_the_text_is_rejected():
    with pytest.raises(ValidationError, match="SHA-256"):
        MarketRules(rule_hash="0" * 64, captured_at=T0, raw_rules="some rules", data_origin=DataOrigin.SYNTHETIC)


def test_market_needs_both_outcomes_mapped():
    with pytest.raises(ValidationError, match="both YES and NO"):
        NormalizedMarket.model_validate(market_fields(outcome_tokens={"YES": "yes"}))


# ---- verdicts ----------------------------------------------------------------------------------


def verdict_fields(kalshi: MarketRules, polymarket: MarketRules, **overrides) -> dict:
    fields = dict(
        kalshi_external_id="TEST-KALSHI",
        polymarket_external_id="TEST-POLYMARKET",
        kalshi_rule_hash=kalshi.rule_hash,
        polymarket_rule_hash=polymarket.rule_hash,
        verdict=Verdict.EQUIVALENT,
        source=VerdictSource.MANUAL,
        decided_by="reviewer",
        policy_version="p1",
        decided_at=T0,
    )
    return {**fields, **overrides}


def test_manual_verdict_cannot_name_a_model():
    kalshi, polymarket = make_rules("k rules"), make_rules("p rules")
    with pytest.raises(ValidationError, match="MANUAL"):
        MatchVerdict(**verdict_fields(kalshi, polymarket, model="some-model"))


def test_agent_verdict_must_name_its_model():
    kalshi, polymarket = make_rules("k rules"), make_rules("p rules")
    with pytest.raises(ValidationError, match="AGENT"):
        MatchVerdict(**verdict_fields(kalshi, polymarket, source=VerdictSource.AGENT))


def test_citation_must_quote_the_rule_version_the_verdict_is_about():
    kalshi, polymarket = make_rules("k rules"), make_rules("p rules")
    stale = Citation(venue=Venue.KALSHI, rule_hash=rule_text_hash("older k rules"), locator="s1", quote="k rules")
    with pytest.raises(ValidationError, match="other than the one"):
        MatchVerdict(**verdict_fields(kalshi, polymarket, evidence=[stale]))


def test_citation_problems_flags_quotes_that_are_not_verbatim():
    kalshi, polymarket = make_rules("Resolves Yes if the upper bound is lowered."), make_rules("Resolves Yes if the range is decreased.")
    verbatim = Citation(venue=Venue.KALSHI, rule_hash=kalshi.rule_hash, locator="s1", quote="upper bound is lowered")
    paraphrase = Citation(venue=Venue.POLYMARKET, rule_hash=polymarket.rule_hash, locator="s1", quote="range is lowered")
    verdict = MatchVerdict(**verdict_fields(kalshi, polymarket, evidence=[verbatim, paraphrase]))

    assert citation_problems(verdict, kalshi_rules=kalshi, polymarket_rules=polymarket) == [
        "citation 's1' is not a verbatim quote of the POLYMARKET rules"
    ]


def test_citation_problems_flags_a_verdict_for_other_rule_versions():
    kalshi, polymarket = make_rules("k rules"), make_rules("p rules")
    verdict = MatchVerdict(**verdict_fields(kalshi, polymarket))
    amended = make_rules("k rules, amended")

    assert citation_problems(verdict, kalshi_rules=amended, polymarket_rules=polymarket) == [
        "verdict targets a different Kalshi rule version"
    ]
