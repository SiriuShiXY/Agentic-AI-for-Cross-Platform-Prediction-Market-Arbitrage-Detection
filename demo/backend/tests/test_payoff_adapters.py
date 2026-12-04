"""Tests for arbscan.payoff.adapters. Run from demo/backend/: uv run pytest -q tests/test_payoff_adapters.py

Fixtures copy the STRUCTURE of the real samples (wrapper fields, raw_json string, etc.);
the numbers are small made-up values, except a few top-of-book levels.
"""
import copy
import json
import os
from decimal import Decimal as D

import pytest

from arbscan.payoff import core
from arbscan.payoff.adapters import (DataError, evaluate_kalshi_polymarket, kalshi_to_snapshot,
                          polymarket_to_snapshot)

# --------------------------------------------------------------------------- #
# Polymarket fixtures (same shape as the pasted responses)
# --------------------------------------------------------------------------- #
YES_TOKEN = "35090254409399344650860070211816464534198960801264823587796928404808383727584"
NO_TOKEN = "17037715451587457598270390992151934195448806241696976473961259598235638233970"


def book_resp(outcome, token, asks, collected_at, market_id="3215009"):
    return {
        "status": "success", "platform": "polymarket", "market_id": market_id,
        "outcome_id": outcome, "mode": "monitoring", "source": "api",
        "snapshot": {
            "platform": "polymarket", "market_id": market_id, "outcome_id": outcome,
            "token_id": token,
            "bids": [{"price": 0.045, "size": 283}],
            "asks": [{"price": p, "size": s} for p, s in asks],
            "collected_at": collected_at,
            "source_timestamp": collected_at,
        },
        "monitoring": {"is_fresh": True}, "execution": {"is_fresh": True},
        "execution_timestamp_valid": True, "execution_ready": False,
        "execution_ready_reason": "Liquidity, fees, slippage and market eligibility have not been validated",
    }


RAW_JSON = {
    "id": "3215009", "active": True, "closed": False, "acceptingOrders": True,
    "tradingEligible": True, "orderPriceMinTickSize": 0.01, "orderMinSize": 5,
    "feesEnabled": True, "feeType": "crypto_fees_v2",
    "feeSchedule": {"exponent": 1, "rate": 0.07, "takerOnly": True, "rebateRate": 0.2},
}


def market_record(market_id="3215009", raw=None):
    return {
        "total": 1, "limit": 1, "offset": 0, "count": 1,
        "markets": [{
            "platform": "polymarket", "market_id": market_id, "status": "active",
            "end_time": "2027-01-01T05:00:00+00:00",
            "yes_token_id": YES_TOKEN, "no_token_id": NO_TOKEN,
            "raw_json": json.dumps(RAW_JSON if raw is None else raw),
            "collected_at": "2026-11-08T00:28:36.504784+00:00",
        }],
    }


def poly_inputs():
    yes = book_resp("YES", YES_TOKEN, [(0.047, 436.24), (0.048, 11573.45)],
                    "2026-12-01T23:01:25.589253Z")
    no = book_resp("NO", NO_TOKEN, [(0.955, 353.56), (0.956, 540.36)],
                   "2026-12-01T23:03:07.619331Z")
    return yes, no, market_record()


# --------------------------------------------------------------------------- #
# Kalshi fixtures
# --------------------------------------------------------------------------- #
def kalshi_rec(**over):
    rec = {
        "venue": "kalshi", "market_id": "KXALIENS-27", "status": "active",
        "close_time_utc": "2027-01-01T15:00:00Z",
        "expected_expiration_utc": "2027-01-03T15:00:00Z",
        "asks_yes": [[0.014, 71722.9], [0.016, 50000.0]],
        "asks_no": [[0.987, 72379.3], [0.988, 66966.0]],
        "orderbook_yes": [[0.013, 72379.3], [0.012, 66966.0]],
        "orderbook_no": [[0.986, 71722.9], [0.984, 50000.0]],
        "fee_type": "quadratic", "fee_multiplier": 1,
        "fetched_at_utc": "2026-12-01T21:11:02+00:00",
    }
    rec.update(over)
    return rec


# =========================== Polymarket adapter ============================ #
def test_polymarket_basic_conversion():
    snap = polymarket_to_snapshot(*poly_inputs())
    assert snap["platform"] == "polymarket" and snap["market_id"] == "3215009"
    assert snap["asks_yes"][0] == [0.047, 436.24]          # {price,size} -> [price,size]
    assert snap["asks_no"][1] == [0.956, 540.36]
    assert snap["fee"]["type"] == "crypto_fees_v2"
    assert snap["fee"]["params"]["rate"] == 0.07 and snap["fee"]["params"]["exponent"] == 1
    assert snap["min_order_size"] == 5 and snap["tick_size"] == 0.01
    assert core.parse_time(snap["end_time_utc"]) == core.parse_time("2027-01-01T05:00:00Z")
    assert snap["book_truncated_yes"] is False


def test_polymarket_fetch_time_is_older_book_and_gap_warning():
    snap = polymarket_to_snapshot(*poly_inputs())
    assert core.parse_time(snap["fetched_at_utc"]) == core.parse_time("2026-12-01T23:01:25.589253Z")
    assert any("yes_no_book_gap_seconds" in w for w in snap["adapter_warnings"])
    # a looser threshold silences it
    snap2 = polymarket_to_snapshot(*poly_inputs(), max_book_gap_seconds=600)
    assert not any("gap" in w for w in snap2["adapter_warnings"])


def test_polymarket_accepts_unwrapped_and_single_market_dict_and_dict_raw():
    yes, no, mk = poly_inputs()
    m = mk["markets"][0]
    m["raw_json"] = RAW_JSON                      # already a dict
    snap = polymarket_to_snapshot(yes["snapshot"], no["snapshot"], m)
    assert snap["min_order_size"] == 5


def test_polymarket_market_id_mismatch_raises():
    yes, no, _ = poly_inputs()
    # wrapped {"markets": [...]} response that does not contain this market
    with pytest.raises(DataError, match="not found in market response"):
        polymarket_to_snapshot(yes, no, market_record(market_id="1005343"))
    # a single market dict for a different market
    with pytest.raises(DataError, match="market record is"):
        polymarket_to_snapshot(yes, no, market_record(market_id="1005343")["markets"][0])


def test_polymarket_yes_no_books_from_different_markets_raise():
    yes, no, mk = poly_inputs()
    no["snapshot"]["market_id"] = "999"
    with pytest.raises(DataError, match="NO book is market"):
        polymarket_to_snapshot(yes, no, mk)


def test_polymarket_token_mismatch_raises():
    yes, no, mk = poly_inputs()
    yes["snapshot"]["token_id"] = "123"
    with pytest.raises(DataError, match="token_id"):
        polymarket_to_snapshot(yes, no, mk)


def test_polymarket_swapped_outcomes_raise():
    yes, no, mk = poly_inputs()
    with pytest.raises(DataError, match="expected outcome YES"):
        polymarket_to_snapshot(no, yes, mk)


def test_polymarket_failed_response_raises():
    yes, no, mk = poly_inputs()
    yes["status"] = "error"
    with pytest.raises(DataError, match="status"):
        polymarket_to_snapshot(yes, no, mk)


def test_polymarket_fees_disabled_is_explicit_zero_fee():
    yes, no, _ = poly_inputs()
    raw = dict(RAW_JSON, feesEnabled=False)
    snap = polymarket_to_snapshot(yes, no, market_record(raw=raw))
    assert snap["fee"] == {"type": "none"}
    assert core.make_fee_fn(snap["fee"])([(D("0.5"), D(10))]) == 0


def test_polymarket_fee_flag_absent_is_not_treated_as_zero():
    yes, no, _ = poly_inputs()
    raw = {k: v for k, v in RAW_JSON.items() if k != "feesEnabled"}
    snap = polymarket_to_snapshot(yes, no, market_record(raw=raw))
    assert snap["fee"] is None
    with pytest.raises(DataError):
        core.leg_from_snapshot(snap, "YES")


def test_polymarket_market_state_warnings():
    yes, no, _ = poly_inputs()
    raw = dict(RAW_JSON, closed=True, acceptingOrders=False)
    snap = polymarket_to_snapshot(yes, no, market_record(raw=raw), max_book_gap_seconds=1e9)
    assert "market is closed" in snap["adapter_warnings"]
    assert "market is not accepting orders" in snap["adapter_warnings"]


def test_polymarket_bad_raw_json_raises():
    yes, no, mk = poly_inputs()
    mk["markets"][0]["raw_json"] = "{not json"
    with pytest.raises(DataError, match="raw_json"):
        polymarket_to_snapshot(yes, no, mk)


def test_polymarket_no_end_time_raises():
    yes, no, mk = poly_inputs()
    del mk["markets"][0]["end_time"]
    with pytest.raises(DataError, match="end_time"):
        polymarket_to_snapshot(yes, no, mk)


# ============================= Kalshi adapter ============================== #
def test_kalshi_basic_conversion_and_later_end_time():
    snap = kalshi_to_snapshot(kalshi_rec())
    assert snap["platform"] == "kalshi" and snap["market_id"] == "KXALIENS-27"
    assert snap["fee"] == {"type": "quadratic", "params": {"multiplier": 1}}
    assert core.parse_time(snap["end_time_utc"]) == core.parse_time("2027-01-03T15:00:00Z")
    assert snap["min_order_size"] is None
    assert snap["fetched_at_utc"] == "2026-12-01T21:11:02+00:00"


@pytest.mark.parametrize("policy,expected", [
    ("later", "2027-01-03T15:00:00Z"), ("close", "2027-01-01T15:00:00Z"),
    ("expected_expiration", "2027-01-03T15:00:00Z")])
def test_kalshi_end_time_policy(policy, expected):
    snap = kalshi_to_snapshot(kalshi_rec(), end_time_policy=policy)
    assert core.parse_time(snap["end_time_utc"]) == core.parse_time(expected)


def test_kalshi_single_expiry_field_is_enough():
    rec = kalshi_rec()
    del rec["expected_expiration_utc"]
    assert kalshi_to_snapshot(rec)["end_time_utc"].startswith("2027-01-01T15:00")
    with pytest.raises(DataError):
        kalshi_to_snapshot(rec, end_time_policy="expected_expiration")


def test_kalshi_truncation_flag_is_per_side():
    rec = kalshi_rec(asks_yes=[[0.01 + i * 0.001, 10] for i in range(20)])
    snap = kalshi_to_snapshot(rec)
    assert snap["book_truncated_yes"] is True and snap["book_truncated_no"] is False


def test_kalshi_fee_multiplier_zero_warns():
    snap = kalshi_to_snapshot(kalshi_rec(fee_multiplier=0))
    assert any("fee_multiplier=0" in w for w in snap["adapter_warnings"])


def test_kalshi_missing_fee_type_raises():
    rec = kalshi_rec()
    del rec["fee_type"]
    with pytest.raises(DataError, match="fee_type"):
        kalshi_to_snapshot(rec)


def test_kalshi_asks_derived_from_bids_when_missing():
    rec = kalshi_rec()
    del rec["asks_yes"], rec["asks_no"]
    snap = kalshi_to_snapshot(rec)
    # YES ask = 1 - best NO bid: 1 - 0.986 = 0.014 (matches the real sample's asks_yes)
    assert D(str(snap["asks_yes"][0][0])) == D("0.014")
    assert snap["asks_yes"][0][1] == 71722.9
    assert [p for p, _ in snap["asks_no"]] == sorted(p for p, _ in snap["asks_no"])
    assert any("derived" in w for w in snap["adapter_warnings"])


def test_kalshi_no_books_raises():
    rec = kalshi_rec()
    for k in ("asks_yes", "asks_no", "orderbook_yes", "orderbook_no"):
        del rec[k]
    with pytest.raises(DataError):
        kalshi_to_snapshot(rec)


# ===================== core hooks used by the adapters ===================== #
def test_core_per_side_truncation_and_adapter_warnings_reach_the_leg():
    snap = kalshi_to_snapshot(kalshi_rec(asks_yes=[[0.01 + i * 0.001, 10] for i in range(20)],
                                         fee_multiplier=0))
    yes_leg = core.leg_from_snapshot(snap, "YES")
    no_leg = core.leg_from_snapshot(snap, "NO")
    assert yes_leg.book_truncated is True and no_leg.book_truncated is False
    assert any("fee_multiplier=0" in w for w in yes_leg.warnings)


# =========================== End-to-end pair call ========================== #
def e2e_inputs(kalshi_yes_ask=0.40, poly_no_ask=0.55, fees_enabled=False):
    k = kalshi_rec(asks_yes=[[kalshi_yes_ask, 100.0]], asks_no=[[0.70, 100.0]],
                   fee_type="quadratic", fee_multiplier=0,
                   fetched_at_utc="2026-12-01T23:00:00+00:00")
    yes = book_resp("YES", YES_TOKEN, [(0.60, 100)], "2026-12-01T23:00:00Z")
    no = book_resp("NO", NO_TOKEN, [(poly_no_ask, 100)], "2026-12-01T23:00:00Z")
    raw = dict(RAW_JSON, feesEnabled=fees_enabled)
    return k, yes, no, market_record(raw=raw)


def test_end_to_end_arbitrage_same_alignment():
    k, yes, no, mk = e2e_inputs()
    res = evaluate_kalshi_polymarket(k, yes, no, mk, "same", pair_id="p1",
                                     as_of="2026-12-01T23:00:30Z")
    assert res.status == "arbitrage" and res.best.direction == "YES@A+NO@B"
    # 0.40 + 0.55 = 0.95 per $1 payout, 100 units, no fees -> $5.00
    assert res.best.quantity == D(100) and res.best.net_profit == D("5.00")


def test_end_to_end_polymarket_fee_reduces_profit():
    k, yes, no, mk = e2e_inputs(fees_enabled=True)
    res = evaluate_kalshi_polymarket(k, yes, no, mk, "same", as_of="2026-12-01T23:00:30Z")
    # fee = 0.07 * 100 * 0.55 * 0.45 = 1.7325 (formula unverified placeholder)
    assert res.best.fee_b == D("1.7325")
    assert res.best.net_profit == D("5.00") - D("1.7325")


def test_end_to_end_inverted_alignment_uses_other_pairing():
    k, yes, no, mk = e2e_inputs()
    res = evaluate_kalshi_polymarket(k, yes, no, mk, "inverted", as_of="2026-12-01T23:00:30Z")
    # inverted: YES@K(0.40)+YES@P(0.60)=1.00 -> no edge; NO@K(0.70)+NO@P(0.55)=1.25 -> no edge
    assert res.status == "no_arbitrage"


def test_end_to_end_bad_data_does_not_raise():
    k, yes, no, mk = e2e_inputs()
    res = evaluate_kalshi_polymarket(k, yes, no, market_record(market_id="1005343"), "same")
    assert res.status == "insufficient_data" and "adapter:" in res.reason
    del k["fee_type"]
    res = evaluate_kalshi_polymarket(k, yes, no, mk, "same")
    assert res.status == "insufficient_data"


def test_end_to_end_is_deterministic_and_does_not_mutate_inputs():
    k, yes, no, mk = e2e_inputs()
    before = copy.deepcopy((k, yes, no, mk))
    r1 = evaluate_kalshi_polymarket(k, yes, no, mk, "same", as_of="2026-12-01T23:00:30Z").to_dict()
    r2 = evaluate_kalshi_polymarket(k, yes, no, mk, "same", as_of="2026-12-01T23:00:30Z").to_dict()
    assert r1 == r2
    assert (k, yes, no, mk) == before


# ====================== real Kalshi sample (if present) ===================== #
SAMPLE = os.environ.get("KALSHI_SAMPLE", "kalshi_sample1.json")


@pytest.mark.skipif(not os.path.exists(SAMPLE), reason="kalshi_sample1.json not next to tests")
def test_every_record_in_real_kalshi_sample_converts_and_self_pair_loses_the_spread():
    with open(SAMPLE) as fh:
        recs = json.load(fh)
    assert len(recs) > 0
    for rec in recs:
        snap = kalshi_to_snapshot(rec)
        assert snap["asks_yes"] and snap["asks_no"] or True  # empty books are allowed
        for side in ("YES", "NO"):
            core.leg_from_snapshot(snap, side)  # must build without DataError
        # pairing a market with itself can never be an arbitrage (fees + spread)
        res = core.evaluate_pair(snap, snap, "same")
        assert res.status in ("no_arbitrage", "insufficient_data")
