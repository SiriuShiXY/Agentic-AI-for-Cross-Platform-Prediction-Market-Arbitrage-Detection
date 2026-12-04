"""Kalshi order book -> one row per outcome, with exact Decimal prices.

Kalshi lists bids only. Selling NO at p is buying YES at 1 - p, same size, so
  YES book: bids = YES bids, asks = (1 - p, q) for each NO bid
  NO  book: bids = NO bids,  asks = (1 - p, q) for each YES bid
Both are best-first. This is the same rule as kalshi_agent/normalize.py, kept in Decimal here
because prices go into the database and the team's contracts reject floats.
"""
import hashlib
import json
from decimal import Decimal, InvalidOperation

ONE = Decimal("1")


def parse_levels(raw) -> list:
    """Raw [[price_str, size_str], ...] (any order) -> [(Decimal price, Decimal size)] best (highest) bid first.

    Malformed levels are dropped; the caller counts them via the returned length vs the raw length.
    """
    out = []
    for lvl in raw or []:
        try:
            p, q = Decimal(str(lvl[0])), Decimal(str(lvl[1]))
        except (InvalidOperation, IndexError, TypeError):
            continue
        if p.is_finite() and q.is_finite():
            out.append((p, q))
    out.sort(key=lambda l: -l[0])
    return out


def asks_from_opposite(bids_other_side: list) -> list:
    """Best-first bids on one side -> best-first (lowest) asks on the other side."""
    return [(ONE - p, q) for p, q in bids_other_side]


def _levels_json(levels) -> str:
    return json.dumps([[str(p), str(q)] for p, q in levels], separators=(",", ":"))


def outcome_rows(market_id: str, orderbook: dict, *, venue="KALSHI", source="kalshi_rest",
                 round_ts_ms=None, recv_ts_ms: int, source_ts_ms=None) -> list:
    """One Kalshi orderbook_fp ({"yes_dollars": [...], "no_dollars": [...]}) -> [YES row, NO row]."""
    ob = orderbook or {}
    yes_bids = parse_levels(ob.get("yes_dollars"))
    no_bids = parse_levels(ob.get("no_dollars"))
    rows = []
    for outcome, bids, asks in (("YES", yes_bids, asks_from_opposite(no_bids)),
                                ("NO", no_bids, asks_from_opposite(yes_bids))):
        bids_j, asks_j = _levels_json(bids), _levels_json(asks)
        rows.append({
            "venue": venue,
            "market_id": market_id,
            "outcome": outcome,
            "source": source,
            "round_ts_ms": round_ts_ms,
            "recv_ts_ms": recv_ts_ms,
            "source_ts_ms": source_ts_ms,
            "best_bid": bids[0][0] if bids else None,
            "best_bid_size": bids[0][1] if bids else None,
            "best_ask": asks[0][0] if asks else None,
            "best_ask_size": asks[0][1] if asks else None,
            "n_bid_levels": len(bids),
            "n_ask_levels": len(asks),
            "bids": bids_j,
            "asks": asks_j,
            "book_hash": hashlib.sha1((bids_j + "|" + asks_j).encode()).hexdigest(),
        })
    return rows
