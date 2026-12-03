"""
arbscan.payoff.adapters: turn raw Kalshi / Polymarket JSON into the unified snapshot that
core.evaluate_pair() expects.

Owner: Bill Dai (IEOR E4011, Team 4).

Only the STRUCTURE of the raw data matters here. Field values are never hard-coded.
Everything is a pure function (no clock, no network). A problem with the input raises
DataError; evaluate_kalshi_polymarket() catches it and returns status
"insufficient_data" with a reason instead of crashing.

Unified snapshot produced (extra keys are ignored by core):
  {
    "platform": "kalshi" | "polymarket",
    "market_id": str,
    "end_time_utc": ISO str,          # when money is released (see end_time_policy)
    "fetched_at_utc": ISO str,        # the OLDER book time when two books are merged
    "asks_yes": [[price, size], ...], # ascending price
    "asks_no":  [[price, size], ...],
    "book_truncated_yes": bool,
    "book_truncated_no": bool,
    "fee": {"type": ..., "params": {...}},
    "min_order_size": number | None,
    "tick_size": number | None,       # informational only
    "adapter_warnings": [str, ...],
  }

Kalshi input  (one record, as in kalshi_sample1.json):
  needs asks_yes / asks_no (or orderbook_yes / orderbook_no bids, from which asks are
  derived: YES ask = 1 - NO bid), fee_type, fee_multiplier, close_time_utc and/or
  expected_expiration_utc, fetched_at_utc, market_id.

Polymarket input (three pieces):
  yes_resp, no_resp : the two order-book responses (one per outcome token), each with
                      a "snapshot" holding asks [{price,size}], collected_at, ...
  market            : the market-level record (the {"markets":[...]} response or a
                      single market dict) holding end_time, token ids and a raw_json
                      STRING with feesEnabled / feeType / feeSchedule / orderMinSize.
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Optional

from arbscan.payoff import core
from arbscan.payoff.core import DataError, parse_time

KALSHI_BOOK_LEVEL_CAP = 20  # the Kalshi sample truncates each side at 20 levels


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _levels(raw, name: str) -> list:
    """Accept [[p, s], ...] or [{"price": p, "size": s}, ...]; return [[p, s], ...]."""
    if raw is None:
        raise DataError(f"{name} missing")
    if not isinstance(raw, (list, tuple)):
        raise DataError(f"{name} must be a list")
    out = []
    for i, lv in enumerate(raw):
        if isinstance(lv, dict):
            if "price" not in lv or "size" not in lv:
                raise DataError(f"{name}[{i}] needs 'price' and 'size'")
            out.append([lv["price"], lv["size"]])
        elif isinstance(lv, (list, tuple)) and len(lv) == 2:
            out.append([lv[0], lv[1]])
        else:
            raise DataError(f"{name}[{i}] is neither [price, size] nor {{price, size}}")
    return out


def _end_time(candidates: dict, policy: str):
    """candidates: {"close": str|None, "expected_expiration": str|None}."""
    times = {k: parse_time(v) for k, v in candidates.items() if v}
    if not times:
        raise DataError("no end time found in record")
    if policy == "later":
        return max(times.values())
    if policy not in times:
        raise DataError(f"end_time_policy={policy!r} but that field is missing")
    return times[policy]


# --------------------------------------------------------------------------- #
# Kalshi
# --------------------------------------------------------------------------- #
def kalshi_to_snapshot(rec: dict, *, end_time_policy: str = "later",
                       truncation_levels: int = KALSHI_BOOK_LEVEL_CAP,
                       min_order_size=None) -> dict:
    """Convert one Kalshi market record into the unified snapshot.

    end_time_policy: "later" (default, conservative: capital is locked until the later
                     of close_time_utc and expected_expiration_utc), "close", or
                     "expected_expiration".
    min_order_size : Kalshi records carry no minimum order size; pass a value if you
                     know it, otherwise it stays None (no check).
    """
    if not isinstance(rec, dict):
        raise DataError("kalshi record must be a dict")
    warns: list = []
    if "market_id" not in rec:
        raise DataError("kalshi record has no market_id")

    # --- ask books ---------------------------------------------------------
    if rec.get("asks_yes") is not None and rec.get("asks_no") is not None:
        asks_yes = _levels(rec["asks_yes"], "asks_yes")
        asks_no = _levels(rec["asks_no"], "asks_no")
    elif rec.get("orderbook_yes") is not None and rec.get("orderbook_no") is not None:
        # Kalshi only shows bids. Buying YES at p is the same as selling NO at (1 - p).
        warns.append("asks derived from bids (YES ask = 1 - NO bid)")
        by = _levels(rec["orderbook_yes"], "orderbook_yes")
        bn = _levels(rec["orderbook_no"], "orderbook_no")
        asks_yes = sorted([[core.ONE - core.to_dec(p, "price"), s] for p, s in bn],
                          key=lambda x: x[0])
        asks_no = sorted([[core.ONE - core.to_dec(p, "price"), s] for p, s in by],
                         key=lambda x: x[0])
    else:
        raise DataError("kalshi record needs asks_yes/asks_no or orderbook_yes/orderbook_no")

    # --- fee ---------------------------------------------------------------
    if rec.get("fee_type") is None:
        raise DataError("kalshi fee_type missing")
    mult = rec.get("fee_multiplier", 1)
    if core.to_dec(mult, "fee_multiplier") == 0:
        warns.append("fee_multiplier=0: fee treated as ZERO, meaning not verified")
    fee = {"type": rec["fee_type"], "params": {"multiplier": mult}}

    # --- time --------------------------------------------------------------
    end = _end_time({"close": rec.get("close_time_utc"),
                     "expected_expiration": rec.get("expected_expiration_utc")},
                    end_time_policy)
    fetched = rec.get("fetched_at_utc")
    if fetched is None:
        warns.append("fetched_at_utc missing: staleness cannot be checked")

    status = rec.get("status")
    if status is not None and status not in ("active", "open"):
        warns.append(f"market status is {status!r}")

    return {
        "platform": "kalshi",
        "market_id": str(rec["market_id"]),
        "end_time_utc": _iso(end),
        "fetched_at_utc": fetched,
        "asks_yes": asks_yes,
        "asks_no": asks_no,
        "book_truncated_yes": len(asks_yes) >= truncation_levels,
        "book_truncated_no": len(asks_no) >= truncation_levels,
        "fee": fee,
        "min_order_size": min_order_size,
        "tick_size": None,
        "adapter_warnings": warns,
    }


# --------------------------------------------------------------------------- #
# Polymarket
# --------------------------------------------------------------------------- #
def _unwrap_book(resp: dict, expect_outcome: str) -> dict:
    """Return the inner snapshot of an order-book response; wrapper fields are ignored."""
    if not isinstance(resp, dict):
        raise DataError(f"{expect_outcome} order-book response must be a dict")
    if "snapshot" in resp:
        if resp.get("status", "success") != "success":
            raise DataError(f"{expect_outcome} order-book response status={resp.get('status')!r}")
        snap = resp["snapshot"]
    else:
        snap = resp  # already unwrapped
    if not isinstance(snap, dict):
        raise DataError(f"{expect_outcome} snapshot must be a dict")
    for k in ("market_id", "outcome_id", "asks"):
        if k not in snap:
            raise DataError(f"{expect_outcome} snapshot missing {k!r}")
    if str(snap["outcome_id"]).upper() != expect_outcome:
        raise DataError(f"expected outcome {expect_outcome} but got {snap['outcome_id']!r}")
    return snap


def _pick_market(market, market_id: str) -> dict:
    if isinstance(market, dict) and "markets" in market:
        items = market["markets"]
        if not items:
            raise DataError("market response contains no markets")
        hit = [m for m in items if str(m.get("market_id")) == market_id]
        if not hit:
            raise DataError(f"market_id {market_id} not found in market response "
                            f"(found {[m.get('market_id') for m in items]})")
        return hit[0]
    if isinstance(market, dict):
        return market
    raise DataError("market record must be a dict")


def _parse_raw(market: dict) -> dict:
    raw = market.get("raw_json")
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise DataError(f"raw_json is not valid JSON: {exc}")
    if not isinstance(out, dict):
        raise DataError("raw_json must decode to an object")
    return out


def polymarket_to_snapshot(yes_resp: dict, no_resp: dict, market: dict, *,
                           max_book_gap_seconds: float = 30.0) -> dict:
    """Merge the YES and NO order-book responses plus the market record into one snapshot.

    The YES and NO books are fetched separately (a few seconds to minutes apart).
    fetched_at_utc is the OLDER of the two so staleness checks are conservative, and a
    warning is added if the two books are more than max_book_gap_seconds apart.
    """
    ysnap = _unwrap_book(yes_resp, "YES")
    nsnap = _unwrap_book(no_resp, "NO")
    mid = str(ysnap["market_id"])
    if str(nsnap["market_id"]) != mid:
        raise DataError(f"YES book is market {mid} but NO book is market {nsnap['market_id']}")
    m = _pick_market(market, mid)
    if str(m.get("market_id")) != mid:
        raise DataError(f"order books are for market {mid} but market record is {m.get('market_id')}")
    raw = _parse_raw(m)
    warns: list = []

    # token ids must line up when both sides supply them
    for snap, key, label in ((ysnap, "yes_token_id", "YES"), (nsnap, "no_token_id", "NO")):
        if m.get(key) and snap.get("token_id") and str(m[key]) != str(snap["token_id"]):
            raise DataError(f"{label} order book token_id does not match market {key}")

    asks_yes = _levels(ysnap["asks"], "YES asks")
    asks_no = _levels(nsnap["asks"], "NO asks")

    # --- fee ---------------------------------------------------------------
    fee = None
    enabled = raw.get("feesEnabled")
    if enabled is False:
        fee = {"type": "none"}
    elif enabled is True:
        sched = raw.get("feeSchedule") or {}
        fee = {"type": raw.get("feeType"),
               "params": {"enabled": True, "rate": sched.get("rate"),
                          "exponent": sched.get("exponent", 1),
                          "taker_only": sched.get("takerOnly"),
                          "rebate_rate": sched.get("rebateRate")}}
    # enabled is None -> fee stays None -> core reports insufficient_data

    # --- sizes, tick -------------------------------------------------------
    min_size = raw.get("orderMinSize")
    tick = raw.get("orderPriceMinTickSize")

    # --- time --------------------------------------------------------------
    end_raw = m.get("end_time") or m.get("market_end_at") or raw.get("endDate")
    if not end_raw:
        raise DataError("market record has no end_time")
    end = parse_time(end_raw)

    ts = {}
    for label, snap in (("YES", ysnap), ("NO", nsnap)):
        t = parse_time(snap.get("collected_at") or snap.get("source_timestamp"))
        if t is None:
            warns.append(f"{label} book has no collected_at/source_timestamp")
        ts[label] = t
    known = [t for t in ts.values() if t is not None]
    fetched = min(known) if known else None
    if len(known) == 2:
        gap = abs((ts["YES"] - ts["NO"]).total_seconds())
        if gap > max_book_gap_seconds:
            warns.append(f"yes_no_book_gap_seconds={gap:.0f}: the two books were fetched "
                         f"at different times, prices may have moved")

    # --- market state ------------------------------------------------------
    if m.get("status") not in (None, "active"):
        warns.append(f"market status is {m.get('status')!r}")
    if raw.get("closed") is True:
        warns.append("market is closed")
    if raw.get("acceptingOrders") is False:
        warns.append("market is not accepting orders")
    if raw.get("tradingEligible") is False:
        warns.append("market is not trading eligible")

    return {
        "platform": "polymarket",
        "market_id": mid,
        "end_time_utc": _iso(end),
        "fetched_at_utc": None if fetched is None else _iso(fetched),
        "asks_yes": asks_yes,
        "asks_no": asks_no,
        "book_truncated_yes": False,  # Polymarket returns the full book
        "book_truncated_no": False,
        "fee": fee,
        "min_order_size": min_size,
        "tick_size": tick,
        "adapter_warnings": warns,
    }


# --------------------------------------------------------------------------- #
# One call for the Kalshi (A) x Polymarket (B) pair
# --------------------------------------------------------------------------- #
def evaluate_kalshi_polymarket(kalshi_rec: dict, poly_yes: dict, poly_no: dict,
                               poly_market: dict, alignment: str = "same", *,
                               pair_id: Optional[str] = None,
                               kalshi_kw: Optional[dict] = None,
                               poly_kw: Optional[dict] = None, **eval_kw):
    """Adapt both sides and call core.evaluate_pair (A = Kalshi, B = Polymarket).

    alignment is relative to A: "same" means Kalshi YES == Polymarket YES,
    "inverted" means Kalshi YES == Polymarket NO.
    Never raises on bad data: returns a PairResult with status "insufficient_data".
    eval_kw goes to evaluate_pair / evaluate_direction (as_of, max_qty, max_capital,
    objective, depth_haircut, max_book_age_seconds, ...).
    """
    try:
        snap_a = kalshi_to_snapshot(kalshi_rec, **(kalshi_kw or {}))
        snap_b = polymarket_to_snapshot(poly_yes, poly_no, poly_market, **(poly_kw or {}))
    except DataError as exc:
        return core.PairResult(pair_id, alignment, "insufficient_data",
                               reason=f"adapter: {exc}")
    return core.evaluate_pair(snap_a, snap_b, alignment, pair_id=pair_id, **eval_kw)
