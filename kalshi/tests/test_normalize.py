import json
from pathlib import Path

from kalshi_agent.normalize import asks_from_opposite_bids, parse_bids, rules_text, to_record

FIX = Path(__file__).parent / "fixtures"


def test_parse_bids_best_first_and_depth():
    raw = [["0.0100", "5.00"], ["0.0900", "21.00"], ["0.0300", "500.00"]]
    assert parse_bids(raw) == [[0.09, 21.0], [0.03, 500.0], [0.01, 5.0]]
    assert parse_bids(raw, depth_n=1) == [[0.09, 21.0]]


def test_parse_bids_skips_bad_levels_and_empty():
    assert parse_bids([["x", "1"], ["0.5", None]]) == []
    assert parse_bids(None) == []


def test_yes_ask_is_one_minus_best_no_bid():
    no_bids = [[0.88, 26.41], [0.87, 1437.74]]
    assert asks_from_opposite_bids(no_bids) == [[0.12, 26.41], [0.13, 1437.74]]


def test_rules_text_drops_blank_secondary():
    assert rules_text({"rules_primary": "A", "rules_secondary": " "}) == "A"
    assert rules_text({"rules_primary": "A", "rules_secondary": "B"}) == "A\n\nB"


def test_to_record_on_real_fixture_matches_market_object():
    # Saved from the live API on 2026-12-01: KXELONMARS-99, NO best bid 0.88 -> YES ask 0.12 (size 26.41),
    # which is what the market object itself reports.
    ev = json.loads((FIX / "events_page.json").read_text())["events"][0]
    m = ev["markets"][0]
    ob = json.loads((FIX / "orderbooks_batch.json").read_text())["orderbooks"][0]["orderbook_fp"]
    series = {"category": "Science and Technology", "tags": ["Space"], "fee_type": "quadratic", "fee_multiplier": 1,
              "settlement_sources": []}
    r = to_record(m, ev, series, ob, depth_n=5, fetched_at_utc="2026-12-01T00:00:00+00:00")
    assert r["market_id"] == "KXELONMARS-99"
    assert r["yes_bid"] == 0.10 and r["yes_ask"] == 0.12
    assert r["asks_yes"][0] == [0.12, 26.41]
    # L1 sizes from the book agree with the market object's own sizes.
    assert r["yes_bid_size"] == r["market_yes_bid_size"] == 1140.22
    assert r["yes_ask_size"] == r["market_yes_ask_size"] == 26.41
    assert r["no_bid_size"] == 26.41 and r["no_ask_size"] == 1140.22
    assert r["yes_ask"] == r["market_yes_ask"]
    assert len(r["orderbook_yes"]) == 5
    assert r["resolution_source"] == ev["settlement_sources"]  # event-level sources win over series
    assert r["fee_type"] == "quadratic"


def test_to_record_empty_book_unknown_ticker():
    # Unknown tickers come back as 200 with empty arrays, not 404.
    m = {"ticker": "NOPE", "yes_bid_dollars": "0.0000", "yes_ask_dollars": "1.0000"}
    r = to_record(m, {}, None, {"yes_dollars": [], "no_dollars": []}, 10, "t")
    assert r["yes_bid"] is r["yes_ask"] is None
    assert r["market_yes_bid"] is None and r["market_yes_ask"] is None  # 0 / 1 placeholders mean "no quote"
    assert r["yes_bid_size"] is r["yes_ask_size"] is r["market_yes_bid_size"] is None
