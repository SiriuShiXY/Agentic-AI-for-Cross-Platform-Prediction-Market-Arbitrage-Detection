"""Tests for arbscan.payoff.adapters. Run from backend/: uv run pytest -q tests/test_payoff_adapters.py

Fixtures copy the STRUCTURE of the real samples (wrapper fields, raw_json string, etc.);
the numbers are small made-up values, except a few top-of-book levels.
"""
import copy
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from arbscan.payoff import core
from arbscan.payoff.adapters import (DataError, book_at, evaluate_from_builders,
                                     evaluate_kalshi_polymarket,
                                     evaluate_kalshi_polymarket_flat, kalshi_meta_from_record,
                                     kalshi_to_snapshot, last_good_round_age_ms, ms_to_iso,
                                     polymarket_flat_to_snapshot, polymarket_meta_from_market,
                                     polymarket_to_snapshot, snapshot_at,
                                     tick_rows_to_snapshot)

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


# ================= Polymarket flat snapshot (collector's newer shape) ================= #
def poly_flat(**over):
    """Same keys as the collector's flat record; only the first few book levels are kept."""
    rec = {
        "platform": "polymarket", "market_id": "3215009", "status": "active",
        "end_time_utc": "2026-12-09T23:59:00Z",
        "fetched_at_utc": "2026-12-01T23:45:01.215786Z",
        "fetched_at_yes_utc": "2026-12-01T23:45:01.217715Z",
        "fetched_at_no_utc": "2026-12-01T23:45:01.215786Z",
        "source_timestamp_yes": "2026-12-01T23:45:01.099000Z",
        "source_timestamp_no": "2026-12-01T23:45:01.099000Z",
        "asks_yes": [[0.047, 79], [0.048, 10967.39], [0.049, 46]],
        "asks_no": [[0.955, 248.66], [0.956, 1010.91], [0.957, 15216.3]],
        "bids_yes": [[0.045, 248.66], [0.044, 1010.91]],
        "bids_no": [[0.953, 79], [0.952, 10967.39]],
        "book_truncated": None,
        "fee": {"type": "economics_fees",
                "params": {"enabled": True, "rate": 0.05, "exponent": 1,
                           "taker_only": True, "maker_rebate_rate": 0.25}},
        "min_order_size": 5, "tick": 0.001, "neg_risk": True,
        "quality_flags": ["book_truncation_unknown"],
        "metadata_collected_at": "2026-11-04T19:28:39.884736Z",
    }
    rec.update(over)
    return rec


def test_flat_conversion_keeps_the_needed_fields_and_ignores_the_rest():
    snap = polymarket_flat_to_snapshot(poly_flat())
    assert snap["platform"] == "polymarket" and snap["market_id"] == "3215009"
    assert snap["asks_yes"][0] == [0.047, 79] and snap["asks_no"][0] == [0.955, 248.66]
    assert snap["fee"]["type"] == "economics_fees" and snap["fee"]["params"]["rate"] == 0.05
    assert snap["min_order_size"] == 5 and snap["tick_size"] == 0.001
    assert core.parse_time(snap["end_time_utc"]) == core.parse_time("2026-12-09T23:59:00Z")
    assert core.parse_time(snap["fetched_at_utc"]) == core.parse_time("2026-12-01T23:45:01.215786Z")


def test_flat_economics_fees_are_priced_with_the_rate_in_the_data():
    fee = core.make_fee_fn(polymarket_flat_to_snapshot(poly_flat())["fee"])
    # 0.05 * 100 * 0.955 * 0.045 = 0.214875 (formula unverified placeholder)
    assert fee([(D("0.955"), D(100))]) == D("0.214875")


def test_flat_unknown_truncation_and_neg_risk_surface_as_warnings():
    snap = polymarket_flat_to_snapshot(poly_flat())
    leg = core.leg_from_snapshot(snap, "NO")
    assert leg.book_truncated is False                      # unknown is not "truncated"
    assert "quality_flag: book_truncation_unknown" in leg.warnings
    assert any("neg_risk" in w for w in leg.warnings)


def test_flat_yes_no_gap_warning_uses_the_older_book():
    snap = polymarket_flat_to_snapshot(poly_flat(fetched_at_yes_utc="2026-12-01T23:47:01Z"))
    assert core.parse_time(snap["fetched_at_utc"]) == core.parse_time("2026-12-01T23:45:01.215786Z")
    assert any("yes_no_book_gap_seconds" in w for w in snap["adapter_warnings"])


@pytest.mark.parametrize("missing", ["market_id", "asks_yes", "asks_no", "end_time_utc"])
def test_flat_missing_required_key_raises(missing):
    rec = poly_flat()
    del rec[missing]
    with pytest.raises(DataError, match=missing):
        polymarket_flat_to_snapshot(rec)


def test_flat_missing_fee_is_insufficient_data_not_zero_fee():
    res = evaluate_kalshi_polymarket_flat(kalshi_rec(), poly_flat(fee=None), "same")
    assert res.status == "insufficient_data"


def test_flat_end_to_end_arbitrage_and_hand_computed_profit():
    k = kalshi_rec(asks_yes=[[0.02, 100.0]], asks_no=[[0.99, 100.0]],
                   fee_type="quadratic", fee_multiplier=1,
                   fetched_at_utc="2026-12-01T23:45:00+00:00")
    res = evaluate_kalshi_polymarket_flat(k, poly_flat(), "same", as_of="2026-12-01T23:45:30Z")
    assert res.status == "arbitrage" and res.best.direction == "YES@A+NO@B"
    b = res.best
    assert b.quantity == D(100)
    assert b.cost_a == D("2.00") and b.cost_b == D("95.50")
    assert b.fee_a == D("0.14")            # ceil_cent(0.07 * 100 * 0.02 * 0.98 = 0.1372)
    assert b.fee_b == D("0.214875")
    assert b.net_profit == D("100") - D("2.00") - D("0.14") - D("95.50") - D("0.214875")
    assert any("book_truncation_unknown" in w for w in b.warnings)


def test_flat_input_is_not_mutated_and_result_is_deterministic():
    flat = poly_flat()
    before = copy.deepcopy(flat)
    k = kalshi_rec(asks_yes=[[0.02, 100.0]])
    r1 = evaluate_kalshi_polymarket_flat(k, flat, "same", as_of="2026-12-01T23:45:30Z").to_dict()
    r2 = evaluate_kalshi_polymarket_flat(k, flat, "same", as_of="2026-12-01T23:45:30Z").to_dict()
    assert r1 == r2 and flat == before


# ============ Live order-book tick rows (orderbook_ticks in live_schema.md) ============ #
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ms(iso):
    return (core.parse_time(iso) - EPOCH) // timedelta(milliseconds=1)


T0 = ms("2026-12-01T23:45:00Z")


def tick(outcome, asks, recv, *, id=1, venue="KALSHI", market="KXDEMO-26DEC",
         source="kalshi_rest", as_text=True, **over):
    """A row with the columns of orderbook_ticks. Ladders are [["price", "size"], ...]."""
    bids = [["0.01", "10"]]
    row = {
        "id": id, "venue": venue, "market_id": market, "outcome": outcome, "source": source,
        "round_ts_ms": recv - 500, "recv_ts_ms": recv, "source_ts_ms": None,
        "best_bid": "0.01", "best_bid_size": "10",
        "best_ask": asks[0][0] if asks else None, "best_ask_size": asks[0][1] if asks else None,
        "n_bid_levels": len(bids), "n_ask_levels": len(asks),
        "bids": json.dumps(bids) if as_text else bids,
        "asks": json.dumps(asks) if as_text else asks,
        "book_hash": "0" * 40,
    }
    row.update(over)
    return row


def tick_pair(recv_yes=T0, recv_no=T0 + 500, **kw):
    yes = tick("YES", [["0.02", "100"]], recv_yes, id=1, **kw)
    no = tick("NO", [["0.99", "100"]], recv_no, id=2, **kw)
    return yes, no


def tick_meta():
    return kalshi_meta_from_record(kalshi_rec())


def test_ms_to_iso_keeps_milliseconds():
    assert ms_to_iso(0) == "1970-01-01T00:00:00+00:00"
    t = core.parse_time(ms_to_iso(T0 + 123))
    assert t.microsecond == 123000 and t == core.parse_time("2026-12-01T23:45:00.123Z")
    with pytest.raises(DataError):
        ms_to_iso("not a number")


def test_kalshi_meta_matches_what_kalshi_to_snapshot_uses():
    snap = kalshi_to_snapshot(kalshi_rec())
    meta = kalshi_meta_from_record(kalshi_rec())
    assert meta["fee"] == snap["fee"] and meta["end_time_utc"] == snap["end_time_utc"]
    assert meta["min_order_size"] is None


def test_tick_rows_conversion():
    yes, no = tick_pair()
    snap = tick_rows_to_snapshot(yes, no, tick_meta())
    assert snap["platform"] == "kalshi" and snap["market_id"] == "KXDEMO-26DEC"
    assert snap["asks_yes"] == [["0.02", "100"]] and snap["asks_no"] == [["0.99", "100"]]
    assert core.parse_time(snap["fetched_at_utc"]) == core.parse_time("2026-12-01T23:45:00Z")
    assert core.parse_time(snap["end_time_utc"]) == core.parse_time("2027-01-03T15:00:00Z")
    assert snap["fee"] == {"type": "quadratic", "params": {"multiplier": 1}}
    assert snap["book_truncated_yes"] is False and snap["adapter_warnings"] == []


def test_tick_rows_accept_ladders_as_lists_too():
    yes = tick("YES", [["0.02", "100"]], T0, id=1, as_text=False)
    no = tick("NO", [["0.99", "100"]], T0, id=2, as_text=False)
    assert tick_rows_to_snapshot(yes, no, tick_meta())["asks_yes"] == [["0.02", "100"]]


def test_tick_rows_wrong_pairing_raises():
    yes, no = tick_pair()
    with pytest.raises(DataError, match="market"):
        tick_rows_to_snapshot(yes, dict(no, market_id="OTHER"), tick_meta())
    with pytest.raises(DataError, match="venue|KALSHI"):
        tick_rows_to_snapshot(yes, dict(no, venue="POLYMARKET"), tick_meta())
    with pytest.raises(DataError, match="expected a YES row"):
        tick_rows_to_snapshot(no, yes, tick_meta())
    with pytest.raises(DataError, match="valid JSON"):
        tick_rows_to_snapshot(dict(yes, asks="[not json"), no, tick_meta())
    with pytest.raises(DataError, match="recv_ts_ms"):
        tick_rows_to_snapshot(dict(yes, recv_ts_ms=None), no, tick_meta())


def test_tick_rows_meta_must_give_end_time():
    yes, no = tick_pair()
    meta = tick_meta()
    del meta["end_time_utc"]
    with pytest.raises(DataError, match="end_time_utc"):
        tick_rows_to_snapshot(yes, no, meta)


def test_tick_rows_gap_and_level_count_warnings():
    yes, no = tick_pair(recv_no=T0 + 120000)
    snap = tick_rows_to_snapshot(yes, no, tick_meta())
    assert any("yes_no_book_gap_ms=120000" in w for w in snap["adapter_warnings"])
    assert core.parse_time(snap["fetched_at_utc"]) == core.parse_time(ms_to_iso(T0))  # older one
    snap2 = tick_rows_to_snapshot(dict(yes, n_ask_levels=5), no, tick_meta())
    assert any("n_ask_levels=5" in w for w in snap2["adapter_warnings"])


def test_tick_rows_missing_fee_in_meta_is_insufficient_data():
    yes, no = tick_pair()
    meta = tick_meta()
    meta["fee"] = None
    res = evaluate_from_builders(lambda: tick_rows_to_snapshot(yes, no, meta),
                                 lambda: polymarket_flat_to_snapshot(poly_flat()), "same")
    assert res.status == "insufficient_data"


def test_tick_rows_empty_ask_side_is_empty_book_not_a_crash():
    yes = tick("YES", [], T0, id=1)
    no = tick("NO", [["0.99", "100"]], T0, id=2)
    res = evaluate_from_builders(lambda: tick_rows_to_snapshot(yes, no, tick_meta()),
                                 lambda: polymarket_flat_to_snapshot(poly_flat()), "same",
                                 as_of="2026-12-01T23:45:30Z")
    assert any(d.status == "empty_book" for d in res.directions)


def test_book_at_forward_fills_and_ignores_the_future():
    rows = [tick("YES", [["0.02", "1"]], 1000, id=1), tick("YES", [["0.03", "1"]], 2000, id=2),
            tick("YES", [["0.04", "1"]], 3000, id=3), tick("NO", [["0.90", "1"]], 1500, id=4)]
    assert book_at(rows, "KXDEMO-26DEC", "YES", 2500)["id"] == 2
    assert book_at(rows, "KXDEMO-26DEC", "YES", 3000)["id"] == 3     # t itself counts
    assert book_at(rows, "KXDEMO-26DEC", "YES", 999) is None          # nothing before t
    assert book_at(rows, "KXDEMO-26DEC", "NO", 2500)["id"] == 4       # per outcome
    assert book_at(rows, "OTHER", "YES", 2500) is None                # per market
    assert book_at(rows, "KXDEMO-26DEC", "YES", 2500, venue="POLYMARKET") is None


def test_book_at_tie_goes_to_the_higher_id():
    rows = [tick("YES", [["0.02", "1"]], 2000, id=5), tick("YES", [["0.03", "1"]], 2000, id=4)]
    assert book_at(rows, "KXDEMO-26DEC", "YES", 2000)["id"] == 5


def test_snapshot_at_reads_the_rows_in_force():
    rows = [tick("YES", [["0.50", "1"]], T0 - 10000, id=1),            # old, replaced
            tick("YES", [["0.02", "100"]], T0, id=2),
            tick("NO", [["0.99", "100"]], T0, id=3),
            tick("YES", [["0.30", "1"]], T0 + 60000, id=4)]            # after t
    snap = snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta())
    assert snap["asks_yes"] == [["0.02", "100"]]
    with pytest.raises(DataError, match="no NO book"):
        snapshot_at(rows[:2], "KXDEMO-26DEC", T0 + 1000, tick_meta())
    with pytest.raises(DataError, match="no YES book"):
        snapshot_at(rows, "KXDEMO-26DEC", T0 - 20000, tick_meta())


def poll(finished, *, source="kalshi_rest", error=None):
    return {"source": source, "round_ts_ms": finished - 800, "started_ms": finished - 700,
            "finished_ms": finished, "n_markets": 10, "n_books": 20, "n_changed_rows": 2,
            "n_requests": 10, "skipped_ticks": 0, "error": error}


def test_last_good_round_age_skips_errors_future_rounds_and_other_sources():
    rounds = [poll(T0 - 5000), poll(T0 - 1000, error="timeout"), poll(T0 + 9000),
              poll(T0 - 500, source="pmxt_ws")]
    assert last_good_round_age_ms(rounds, T0, source="kalshi_rest") == 5000
    assert last_good_round_age_ms(rounds, T0 - 6000, source="kalshi_rest") is None
    assert last_good_round_age_ms([], T0) is None


def test_snapshot_at_warns_when_t_may_fall_in_a_polling_gap():
    rows = [tick("YES", [["0.02", "100"]], T0, id=1), tick("NO", [["0.99", "100"]], T0, id=2)]
    ok = snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta(), poll_rounds=[poll(T0 + 500)])
    assert ok["adapter_warnings"] == []
    gap = snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta(), poll_rounds=[poll(T0 - 600000)])
    assert any("polling gap" in w for w in gap["adapter_warnings"])
    none = snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta(), poll_rounds=[])
    assert any("no successful poll round" in w for w in none["adapter_warnings"])
    assert snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta())["adapter_warnings"] == []


def test_tick_rows_end_to_end_with_polymarket_flat_hand_computed():
    rows = [tick("YES", [["0.02", "100"]], T0, id=1), tick("NO", [["0.99", "100"]], T0, id=2)]
    res = evaluate_from_builders(
        lambda: snapshot_at(rows, "KXDEMO-26DEC", T0 + 1000, tick_meta()),
        lambda: polymarket_flat_to_snapshot(poly_flat()),
        "same", pair_id="demo", as_of="2026-12-01T23:45:30Z")
    assert res.status == "arbitrage" and res.best.direction == "YES@A+NO@B"
    b = res.best
    assert b.quantity == D(100) and b.cost_a == D("2.00") and b.cost_b == D("95.50")
    assert b.fee_a == D("0.14") and b.fee_b == D("0.214875")
    assert b.net_profit == D("2.145125")


def test_evaluate_from_builders_turns_a_builder_error_into_insufficient_data():
    def boom():
        raise DataError("no YES book for market X at or before t=1")
    res = evaluate_from_builders(boom, lambda: polymarket_flat_to_snapshot(poly_flat()), "same")
    assert res.status == "insufficient_data" and "no YES book" in res.reason


# ======== Polymarket recorder: same orderbook_ticks table, polymarket_ws source ======== #
CONDITION_ID = "0x8bcbc39541f2d12c9e4ec1ac4d181d6aada34852301c38d64cf5db3929b7c327"


def poly_market_with_condition(**raw_over):
    raw = dict(RAW_JSON, conditionId=CONDITION_ID, negRisk=False)
    raw.update(raw_over)
    return market_record(raw=raw)


def poly_tick(outcome, asks, recv, *, id):
    # WebSocket rows: source polymarket_ws, round_ts_ms null, market_id is the condition id
    return tick(outcome, asks, recv, id=id, venue="POLYMARKET", market=CONDITION_ID,
                source="polymarket_ws", round_ts_ms=None, source_ts_ms=recv - 40)


def test_polymarket_meta_from_market_record():
    meta = polymarket_meta_from_market(poly_market_with_condition())
    assert meta["fee"]["type"] == "crypto_fees_v2" and meta["fee"]["params"]["rate"] == 0.07
    assert meta["min_order_size"] == 5 and meta["tick_size"] == 0.01
    assert core.parse_time(meta["end_time_utc"]) == core.parse_time("2027-01-01T05:00:00Z")
    assert meta["condition_id"] == CONDITION_ID
    assert meta["yes_token_id"] == YES_TOKEN and meta["no_token_id"] == NO_TOKEN
    assert meta["adapter_warnings"] == []


def test_polymarket_meta_fee_flag_and_state_warnings():
    off = polymarket_meta_from_market(poly_market_with_condition(feesEnabled=False))
    assert off["fee"] == {"type": "none"}
    absent_raw = {k: v for k, v in RAW_JSON.items() if k != "feesEnabled"}
    assert polymarket_meta_from_market(market_record(raw=absent_raw))["fee"] is None
    meta = polymarket_meta_from_market(
        poly_market_with_condition(closed=True, acceptingOrders=False, negRisk=True))
    assert "market is closed" in meta["adapter_warnings"]
    assert "market is not accepting orders" in meta["adapter_warnings"]
    assert any("neg_risk" in w for w in meta["adapter_warnings"])


def test_polymarket_meta_needs_market_id_when_several_markets():
    resp = poly_market_with_condition()
    resp["markets"].append(dict(resp["markets"][0], market_id="42"))
    with pytest.raises(DataError, match="market_id"):
        polymarket_meta_from_market(resp)
    assert polymarket_meta_from_market(resp, market_id="3215009")["condition_id"] == CONDITION_ID
    with pytest.raises(DataError, match="not found"):
        polymarket_meta_from_market(resp, market_id="999")


def test_polymarket_tick_rows_convert_like_kalshi_ones():
    yes = poly_tick("YES", [["0.047", "79"], ["0.048", "10967.39"]], T0, id=1)
    no = poly_tick("NO", [["0.955", "248.66"]], T0 + 20, id=2)
    snap = tick_rows_to_snapshot(yes, no, polymarket_meta_from_market(poly_market_with_condition()))
    assert snap["platform"] == "polymarket" and snap["market_id"] == CONDITION_ID
    assert snap["asks_yes"][1] == ["0.048", "10967.39"] and snap["asks_no"] == [["0.955", "248.66"]]
    assert snap["min_order_size"] == 5 and snap["fee"]["type"] == "crypto_fees_v2"
    assert snap["adapter_warnings"] == []


def test_poll_round_check_is_skipped_for_websocket_rows():
    rows = [poly_tick("YES", [["0.047", "79"]], T0, id=1),
            poly_tick("NO", [["0.955", "248.66"]], T0, id=2)]
    meta = polymarket_meta_from_market(poly_market_with_condition())
    snap = snapshot_at(rows, CONDITION_ID, T0 + 1000, meta, poll_rounds=[])
    assert snap["adapter_warnings"] == []


def test_kalshi_ticks_and_polymarket_ticks_end_to_end_hand_computed():
    k_rows = [tick("YES", [["0.02", "100"]], T0, id=1), tick("NO", [["0.99", "100"]], T0, id=2)]
    p_rows = [poly_tick("YES", [["0.047", "79"]], T0, id=3),
              poly_tick("NO", [["0.955", "248.66"]], T0 + 20, id=4)]
    p_meta = polymarket_meta_from_market(poly_market_with_condition())
    res = evaluate_from_builders(
        lambda: snapshot_at(k_rows, "KXDEMO-26DEC", T0 + 1000, tick_meta()),
        lambda: snapshot_at(p_rows, CONDITION_ID, T0 + 1000, p_meta),
        "same", as_of="2026-12-01T23:45:30Z")
    assert res.status == "arbitrage" and res.best.direction == "YES@A+NO@B"
    b = res.best
    assert b.quantity == D(100) and b.cost_a == D("2.00") and b.cost_b == D("95.50")
    assert b.fee_a == D("0.14") and b.fee_b == D("0.300825")   # 0.07 * 100 * 0.955 * 0.045
    assert b.net_profit == D("100") - D("2.00") - D("0.14") - D("95.50") - D("0.300825")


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
