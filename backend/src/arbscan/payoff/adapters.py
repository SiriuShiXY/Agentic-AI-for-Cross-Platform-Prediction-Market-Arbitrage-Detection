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

Live order-book tick rows (orderbook_ticks table, live_schema.md): see tick_rows_to_snapshot,
  book_at and snapshot_at. Fee, end time and minimum size must come in through `meta`.

Polymarket input, flat form (one record with both books, fee, min size, end time):
  see polymarket_flat_to_snapshot.

Polymarket input, raw form (three pieces):
  yes_resp, no_resp : the two order-book responses (one per outcome token), each with
                      a "snapshot" holding asks [{price,size}], collected_at, ...
  market            : the market-level record (the {"markets":[...]} response or a
                      single market dict) holding end_time, token ids and a raw_json
                      STRING with feesEnabled / feeType / feeSchedule / orderMinSize.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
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
def _kalshi_fee_and_end(rec: dict, end_time_policy: str, warns: list):
    if rec.get("fee_type") is None:
        raise DataError("kalshi fee_type missing")
    mult = rec.get("fee_multiplier", 1)
    if core.to_dec(mult, "fee_multiplier") == 0:
        warns.append("fee_multiplier=0: fee treated as ZERO, meaning not verified")
    fee = {"type": rec["fee_type"], "params": {"multiplier": mult}}
    end = _end_time({"close": rec.get("close_time_utc"),
                     "expected_expiration": rec.get("expected_expiration_utc")},
                    end_time_policy)
    return fee, end


def kalshi_meta_from_record(rec: dict, *, end_time_policy: str = "later",
                            min_order_size=None) -> dict:
    """The market-level facts (fee, end time, minimum order size) of a Kalshi market record,
    in the `meta` shape that tick_rows_to_snapshot expects. The live order-book tables carry
    books only, so these facts come from the market record."""
    if not isinstance(rec, dict):
        raise DataError("kalshi record must be a dict")
    warns: list = []
    fee, end = _kalshi_fee_and_end(rec, end_time_policy, warns)
    status = rec.get("status")
    if status is not None and status not in ("active", "open"):
        warns.append(f"market status is {status!r}")
    return {"end_time_utc": _iso(end), "fee": fee, "min_order_size": min_order_size,
            "tick_size": None, "adapter_warnings": warns}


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

    # --- fee and end time (shared with kalshi_meta_from_record) -------------
    fee, end = _kalshi_fee_and_end(rec, end_time_policy, warns)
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


def _polymarket_fee(raw: dict):
    """Fee spec from a Polymarket raw_json. None when the flag is absent: core then
    reports insufficient_data instead of assuming zero fees."""
    enabled = raw.get("feesEnabled")
    if enabled is False:
        return {"type": "none"}
    if enabled is True:
        sched = raw.get("feeSchedule") or {}
        return {"type": raw.get("feeType"),
                "params": {"enabled": True, "rate": sched.get("rate"),
                           "exponent": sched.get("exponent", 1),
                           "taker_only": sched.get("takerOnly"),
                           "rebate_rate": sched.get("rebateRate")}}
    return None


def polymarket_meta_from_market(market: dict, market_id=None) -> dict:
    """The market-level facts (fee, end time, minimum order size, tick size) of a Polymarket
    market record, in the `meta` shape that tick_rows_to_snapshot expects.

    The live order-book tables identify a Polymarket market by its condition id; the market
    record's own market_id is a different number. The condition id (from raw_json) is returned
    as meta["condition_id"] so rows and meta can be matched. market is the {"markets": [...]}
    response or a single market dict; market_id picks one when the response holds several.
    """
    if isinstance(market, dict) and "markets" in market:
        items = market["markets"]
        if market_id is None and len(items) == 1:
            market_id = items[0].get("market_id")
        if market_id is None:
            raise DataError("market response holds several markets: pass market_id")
        m = _pick_market(market, str(market_id))
    elif isinstance(market, dict):
        m = market
    else:
        raise DataError("market record must be a dict")
    raw = _parse_raw(m)
    end_raw = m.get("end_time") or m.get("market_end_at") or raw.get("endDate")
    if not end_raw:
        raise DataError("market record has no end_time")
    warns: list = []
    if m.get("status") not in (None, "active"):
        warns.append(f"market status is {m.get('status')!r}")
    if raw.get("closed") is True:
        warns.append("market is closed")
    if raw.get("acceptingOrders") is False:
        warns.append("market is not accepting orders")
    if raw.get("tradingEligible") is False:
        warns.append("market is not trading eligible")
    if raw.get("negRisk") is True:
        warns.append("neg_risk=true: the market is part of a multi-outcome event, "
                     "check the pair match")
    return {
        "end_time_utc": _iso(parse_time(end_raw)),
        "fee": _polymarket_fee(raw),
        "min_order_size": raw.get("orderMinSize"),
        "tick_size": raw.get("orderPriceMinTickSize"),
        "adapter_warnings": warns,
        "condition_id": raw.get("conditionId"),
        "yes_token_id": m.get("yes_token_id"),
        "no_token_id": m.get("no_token_id"),
    }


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
    fee = _polymarket_fee(raw)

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


def polymarket_flat_to_snapshot(flat: dict, *, max_book_gap_seconds: float = 30.0) -> dict:
    """Check and normalize a Polymarket snapshot that is already flat (one record holding both
    books, the fee, the minimum order size and the end time), as the collector now emits it.

    Expected keys: market_id, end_time_utc, asks_yes, asks_no, fee, min_order_size, and
    fetched_at_utc (or fetched_at_yes_utc and fetched_at_no_utc). Optional: tick, status,
    book_truncated (null means unknown), quality_flags, neg_risk. Other keys (bids, source
    timestamps, metadata times) are ignored.
    """
    if not isinstance(flat, dict):
        raise DataError("flat polymarket snapshot must be a dict")
    for k in ("market_id", "asks_yes", "asks_no", "end_time_utc"):
        if flat.get(k) is None:
            raise DataError(f"flat polymarket snapshot missing {k!r}")
    warns: list = []

    ty = parse_time(flat.get("fetched_at_yes_utc"))
    tn = parse_time(flat.get("fetched_at_no_utc"))
    if ty is not None and tn is not None:
        fetched = min(ty, tn)  # the older book decides how stale the pair is
        gap = abs((ty - tn).total_seconds())
        if gap > max_book_gap_seconds:
            warns.append(f"yes_no_book_gap_seconds={gap:.0f}: the two books were fetched "
                         f"at different times, prices may have moved")
    else:
        fetched = parse_time(flat.get("fetched_at_utc"))
        if fetched is None:
            warns.append("no fetch time found: staleness cannot be checked")

    if flat.get("status") not in (None, "active"):
        warns.append(f"market status is {flat.get('status')!r}")
    if flat.get("neg_risk") is True:
        warns.append("neg_risk=true: the market is part of a multi-outcome event, "
                     "check the pair match")

    return {
        "platform": "polymarket",
        "market_id": str(flat["market_id"]),
        "end_time_utc": _iso(parse_time(flat["end_time_utc"])),
        "fetched_at_utc": None if fetched is None else _iso(fetched),
        "asks_yes": _levels(flat["asks_yes"], "asks_yes"),
        "asks_no": _levels(flat["asks_no"], "asks_no"),
        # null means unknown; the quality_flags entry below says so in the result
        "book_truncated_yes": bool(flat.get("book_truncated")),
        "book_truncated_no": bool(flat.get("book_truncated")),
        "quality_flags": list(flat.get("quality_flags") or []),
        "fee": flat.get("fee"),
        "min_order_size": flat.get("min_order_size"),
        "tick_size": flat.get("tick"),
        "adapter_warnings": warns,
    }


# --------------------------------------------------------------------------- #
# Live order-book tick rows (the `orderbook_ticks` table in live_schema.md)
# --------------------------------------------------------------------------- #
# One row per (market, outcome) each time its book changes. Times are integer
# milliseconds since the epoch. `bids` / `asks` are JSON text (or already lists) of
# [["price", "size"], ...], best price first. The table holds books only: fee, end time,
# minimum order size and tick size are NOT in it, so they come in through `meta`:
#   {"end_time_utc": ISO str (required), "fee": {...}, "min_order_size": ..., "tick_size": ...,
#    "book_truncated": bool, "quality_flags": [...], "adapter_warnings": [...]}
# For Kalshi, kalshi_meta_from_record() builds `meta` from the market record.
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ms_to_iso(ms) -> str:
    """Epoch milliseconds to an ISO 8601 UTC string (integer arithmetic, no float drift)."""
    try:
        n = int(ms)
    except (TypeError, ValueError):
        raise DataError(f"not an epoch-millisecond value: {ms!r}")
    return _iso(EPOCH + timedelta(milliseconds=n))


def _ladder(raw, name: str) -> list:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise DataError(f"{name} is not valid JSON: {exc}")
    return _levels(raw, name)


def _check_tick_row(row, outcome: str) -> None:
    if not isinstance(row, dict):
        raise DataError(f"{outcome} row must be a dict")
    for k in ("venue", "market_id", "outcome", "recv_ts_ms", "asks"):
        if row.get(k) is None:
            raise DataError(f"{outcome} row missing {k!r}")
    if str(row["outcome"]).upper() != outcome:
        raise DataError(f"expected a {outcome} row but got outcome {row['outcome']!r}")


def tick_rows_to_snapshot(yes_row: dict, no_row: dict, meta: dict, *,
                          max_book_gap_ms: int = 30000) -> dict:
    """Merge the YES row and the NO row of one market into the unified snapshot.

    The two rows must be the same venue and market. fetched_at is the OLDER recv_ts_ms, so
    staleness checks are conservative; a warning is added when the two rows are more than
    max_book_gap_ms apart. An empty ask ladder is allowed (the core reports empty_book).
    """
    _check_tick_row(yes_row, "YES")
    _check_tick_row(no_row, "NO")
    venue = str(yes_row["venue"]).upper()
    if str(no_row["venue"]).upper() != venue:
        raise DataError(f"YES row is {venue} but NO row is {no_row['venue']}")
    if str(yes_row["market_id"]) != str(no_row["market_id"]):
        raise DataError(f"YES row is market {yes_row['market_id']} but NO row is "
                        f"market {no_row['market_id']}")
    if not isinstance(meta, dict) or not meta.get("end_time_utc"):
        raise DataError("meta must give end_time_utc (the order-book tables do not carry it)")

    warns = [str(w) for w in (meta.get("adapter_warnings") or [])]
    asks_yes = _ladder(yes_row["asks"], "YES asks")
    asks_no = _ladder(no_row["asks"], "NO asks")
    for label, row, asks in (("YES", yes_row, asks_yes), ("NO", no_row, asks_no)):
        n = row.get("n_ask_levels")
        if n is not None and int(n) != len(asks):
            warns.append(f"{label} n_ask_levels={n} but the ladder has {len(asks)} levels")

    ry, rn = int(yes_row["recv_ts_ms"]), int(no_row["recv_ts_ms"])
    gap = abs(ry - rn)
    if gap > max_book_gap_ms:
        warns.append(f"yes_no_book_gap_ms={gap}: the two books were recorded at different "
                     f"times, prices may have moved")

    return {
        "platform": venue.lower(),
        "market_id": str(yes_row["market_id"]),
        "end_time_utc": _iso(parse_time(meta["end_time_utc"])),
        "fetched_at_utc": ms_to_iso(min(ry, rn)),
        "asks_yes": asks_yes,
        "asks_no": asks_no,
        "book_truncated_yes": bool(meta.get("book_truncated")),
        "book_truncated_no": bool(meta.get("book_truncated")),
        "quality_flags": list(meta.get("quality_flags") or []),
        "fee": meta.get("fee"),
        "min_order_size": meta.get("min_order_size"),
        "tick_size": meta.get("tick_size"),
        "adapter_warnings": warns,
    }


def book_at(rows, market_id, outcome: str, t_ms, *, venue: Optional[str] = None):
    """The book row in force at time t: the latest row with recv_ts_ms <= t for this market
    and outcome (forward fill). Ties on recv_ts_ms go to the higher id. None if there is none."""
    t = int(t_ms)
    best = None
    for r in rows:
        if str(r.get("market_id")) != str(market_id):
            continue
        if str(r.get("outcome", "")).upper() != outcome.upper():
            continue
        if venue is not None and str(r.get("venue", "")).upper() != venue.upper():
            continue
        rt = r.get("recv_ts_ms")
        if rt is None or int(rt) > t:
            continue
        key = (int(rt), -1 if r.get("id") is None else int(r["id"]))
        if best is None or key > best[0]:
            best = (key, r)
    return None if best is None else best[1]


def last_good_round_age_ms(poll_rounds, t_ms, *, source: Optional[str] = None):
    """Milliseconds from the latest successful poll round (error empty, finished_ms <= t) to t.
    None when there is no such round. Whether a gap this long matters is the caller's call."""
    t = int(t_ms)
    best = None
    for p in poll_rounds:
        if source is not None and p.get("source") != source:
            continue
        if p.get("error"):
            continue
        fin = p.get("finished_ms")
        if fin is None or int(fin) > t:
            continue
        best = int(fin) if best is None else max(best, int(fin))
    return None if best is None else t - best


def snapshot_at(rows, market_id, t_ms, meta: dict, *, venue: Optional[str] = None,
                poll_rounds=None, max_round_age_ms: int = 60000, **kw) -> dict:
    """Unified snapshot of a market as of time t, read from tick rows by forward fill.

    With poll_rounds (polled sources only; rows with a null round_ts_ms are skipped), a
    warning is added when no successful poll round exists before t, or
    the latest one is older than max_round_age_ms (t may fall in a polling gap). That rule is
    my reading of "a successful round covers t" in live_schema.md and needs confirming.
    """
    yes = book_at(rows, market_id, "YES", t_ms, venue=venue)
    no = book_at(rows, market_id, "NO", t_ms, venue=venue)
    if yes is None:
        raise DataError(f"no YES book for market {market_id} at or before t={t_ms}")
    if no is None:
        raise DataError(f"no NO book for market {market_id} at or before t={t_ms}")
    snap = tick_rows_to_snapshot(yes, no, meta, **kw)
    # push feeds (WebSocket) have round_ts_ms null and no poll rounds: nothing to check
    if poll_rounds is not None and yes.get("round_ts_ms") is not None:
        age = last_good_round_age_ms(poll_rounds, t_ms, source=yes.get("source"))
        if age is None:
            snap["adapter_warnings"].append(
                "no successful poll round at or before t: the book may be outdated")
        elif age > max_round_age_ms:
            snap["adapter_warnings"].append(
                f"last_successful_poll_round_age_ms={age}: t may fall in a polling gap")
    return snap


def evaluate_from_builders(build_a, build_b, alignment: str = "same", *,
                           pair_id: Optional[str] = None, **eval_kw):
    """Evaluate a pair whose two snapshots are built by zero-argument callables, for example
    lambda: snapshot_at(rows, "KX...", t, meta) or lambda: polymarket_flat_to_snapshot(flat).
    A DataError while building returns status "insufficient_data" instead of raising."""
    try:
        snap_a = build_a()
        snap_b = build_b()
    except DataError as exc:
        return core.PairResult(pair_id, alignment, "insufficient_data",
                               reason=f"adapter: {exc}")
    return core.evaluate_pair(snap_a, snap_b, alignment, pair_id=pair_id, **eval_kw)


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


def evaluate_kalshi_polymarket_flat(kalshi_rec: dict, poly_flat: dict, alignment: str = "same", *,
                                    pair_id: Optional[str] = None,
                                    kalshi_kw: Optional[dict] = None,
                                    poly_kw: Optional[dict] = None, **eval_kw):
    """Same as evaluate_kalshi_polymarket, for the flat Polymarket snapshot."""
    try:
        snap_a = kalshi_to_snapshot(kalshi_rec, **(kalshi_kw or {}))
        snap_b = polymarket_flat_to_snapshot(poly_flat, **(poly_kw or {}))
    except DataError as exc:
        return core.PairResult(pair_id, alignment, "insufficient_data",
                               reason=f"adapter: {exc}")
    return core.evaluate_pair(snap_a, snap_b, alignment, pair_id=pair_id, **eval_kw)
