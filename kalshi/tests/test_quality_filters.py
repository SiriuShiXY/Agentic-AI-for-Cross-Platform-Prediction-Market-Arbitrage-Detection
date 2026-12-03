from datetime import datetime, timezone

from kalshi_agent.config import Config
from kalshi_agent.filters import apply_filters
from kalshi_agent.quality import integrity_report

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def rec(mid, yes_bids, no_bids, market_yes_ask=None, sources=None):
    asks_yes = [[round(1 - p, 4), q] for p, q in no_bids]
    asks_no = [[round(1 - p, 4), q] for p, q in yes_bids]
    return {"market_id": mid, "rules_primary": "r", "rules_secondary": "", "close_time_utc": "x", "fee_type": "q",
            "resolution_source": sources or [{"name": "AP", "url": ""}],
            "orderbook_yes": yes_bids, "orderbook_no": no_bids, "asks_yes": asks_yes, "asks_no": asks_no,
            "yes_bid": yes_bids[0][0] if yes_bids else None, "yes_ask": asks_yes[0][0] if asks_yes else None,
            "market_yes_ask": market_yes_ask}


def test_integrity_counts():
    records = [
        rec("ok", [[0.4, 1]], [[0.5, 1]], market_yes_ask=0.5),
        rec("crossed", [[0.6, 1]], [[0.5, 1]]),                    # yes_bid 0.6 > yes_ask 0.5
        rec("moved", [[0.4, 1]], [[0.5, 1]], market_yes_ask=0.51),
        rec("one_sided", [[0.4, 1]], []),
        rec("empty", [], [], sources=[{"name": "official government sources of ", "url": ""}]),
    ]
    rep = integrity_report(records)
    assert rep["book_shape"] == {"two_sided": 3, "one_sided": 1, "empty": 1}
    assert rep["crossed_book_bid_gt_ask"]["examples"] == ["crossed"]
    assert rep["orderbook_vs_market_object_yes_ask_mismatch"]["count"] == 1
    assert rep["settlement_source_unfilled_template"]["examples"] == ["empty"]
    assert rep["missing_rate"]["rules_secondary"] == 1.0
    assert rep["price_out_of_0_1"]["count"] == 0


def row(status="active", cat="Politics", close="2026-12-20T00:00:00Z", vol="500.00"):
    return ({"ticker": "T", "status": status, "close_time": close, "volume_fp": vol}, {}, {"category": cat})


def test_filter_funnel():
    rows = [row(), row(status="closed"), row(cat="Sports"), row(close="2030-01-01T00:00:00Z"),
            row(close="2026-11-01T00:00:00Z"), row(vol="5.00")]
    kept, funnel = apply_filters(rows, Config(max_days_to_close=180, min_volume=100), now=NOW)
    assert len(kept) == 1
    assert [s["remaining"] for s in funnel] == [6, 5, 4, 2, 1]


def test_config_rejects_unknown_keys():
    try:
        Config.from_dict({"min_volum": 1})
    except ValueError as e:
        assert "min_volum" in str(e)
    else:
        raise AssertionError("expected ValueError")
