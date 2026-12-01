"""The frozen FOMC sample: labelled honestly, internally consistent, and reproducing the design
document's 100-contract example."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from arbscan.contracts import DataOrigin, Direction, EvaluationStatus, Outcome, RunMode, Venue, Verdict, VerdictSource
from arbscan.fixtures import Fixture, expectation_mismatches, load_fixture

D = Decimal
FIXTURE_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "fomc_synthetic_v1.json"


@pytest.fixture(scope="module")
def fomc() -> Fixture:
    return load_fixture(FIXTURE_PATH).fixture


def tampered(**changes) -> dict:
    """The fixture file as a dict, with top-level keys replaced."""
    return {**json.loads(FIXTURE_PATH.read_text(encoding="utf-8")), **changes}


def test_sample_is_marked_synthetic_and_verdict_manual(fomc):
    assert fomc.data_origin is DataOrigin.SYNTHETIC
    assert {market.data_origin for market in fomc.markets} == {DataOrigin.SYNTHETIC}
    assert {market.rules.data_origin for market in fomc.markets} == {DataOrigin.SYNTHETIC}
    assert {snapshot.data_origin for snapshot in fomc.book_snapshots} == {DataOrigin.SYNTHETIC}
    assert fomc.run.mode is RunMode.REPLAY

    assert fomc.verdict.source is VerdictSource.MANUAL
    assert fomc.verdict.model is None
    assert fomc.verdict.verdict is Verdict.EQUIVALENT
    assert fomc.pair.source == "MANUAL"


def test_sample_reproduces_the_design_doc_example(fomc):
    by_direction = {result.direction: result for result in fomc.evaluate()}
    a = by_direction[Direction.KALSHI_YES_POLYMARKET_NO]
    b = by_direction[Direction.KALSHI_NO_POLYMARKET_YES]

    # Section 03 of the design document, restated here so the file cannot quietly redefine it.
    assert a.status is EvaluationStatus.PASS
    assert a.position_qty == D("100")
    assert a.kalshi_cost == D("45.20")
    assert a.polymarket_cost == D("50.00")
    assert a.total_fees == D("2.60")
    assert a.net_profit == D("2.20")
    assert [(fill.qty, fill.price) for fill in a.details.kalshi_leg.fills] == [(D("60"), D("0.44")), (D("40"), D("0.47"))]
    assert [(fill.qty, fill.price) for fill in a.details.polymarket_leg.fills] == [(D("100"), D("0.50"))]

    assert b.status is EvaluationStatus.NO_POSITIVE_GROSS_SPREAD
    assert b.gross_spread == D("-0.10")


def test_sample_matches_its_own_expected_block(fomc):
    assert set(fomc.expected) == set(Direction)
    for result in fomc.evaluate():
        assert expectation_mismatches(fomc.expected[result.direction], result) == []


def test_results_keep_the_snapshot_ids_of_the_books_they_used(fomc):
    books = fomc.books()
    for result in fomc.evaluate():
        kalshi_outcome, polymarket_outcome = (
            (Outcome.YES, Outcome.NO) if result.direction is Direction.KALSHI_YES_POLYMARKET_NO else (Outcome.NO, Outcome.YES)
        )
        assert result.kalshi_book_snapshot_id == books[(Venue.KALSHI, kalshi_outcome)].snapshot_id
        assert result.polymarket_book_snapshot_id == books[(Venue.POLYMARKET, polymarket_outcome)].snapshot_id


@pytest.mark.parametrize("venue", list(Venue))
def test_each_venue_book_is_internally_consistent(fomc, venue):
    """Buying YES at the ask is selling NO at the bid: asks of one outcome mirror bids of the other."""
    books = fomc.books()
    yes, no = books[(venue, Outcome.YES)], books[(venue, Outcome.NO)]

    assert [(1 - level.price, level.size) for level in yes.asks] == [(level.price, level.size) for level in no.bids]
    assert [(1 - level.price, level.size) for level in no.asks] == [(level.price, level.size) for level in yes.bids]
    assert yes.best_ask.price + no.best_ask.price > 1  # no arbitrage inside a single venue


def test_verdict_stops_applying_when_a_rule_text_changes():
    data = tampered()
    data["markets"][0]["rules"]["raw_rules"] += " (amended)"
    del data["markets"][0]["rules"]["rule_hash"]

    with pytest.raises(ValidationError, match="different Kalshi rule version"):
        Fixture.model_validate(data)


def test_citations_must_be_verbatim():
    data = tampered()
    data["verdict"]["evidence"][0]["quote"] = "cuts the upper bound"

    with pytest.raises(ValidationError, match="not a verbatim quote"):
        Fixture.model_validate(data)


def test_live_records_cannot_hide_in_a_synthetic_sample():
    data = tampered()
    data["book_snapshots"][0]["data_origin"] = "LIVE"

    with pytest.raises(ValidationError, match="fixture is SYNTHETIC but contains"):
        Fixture.model_validate(data)
