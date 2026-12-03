"""Turn raw Kalshi objects into the team's unified market schema.

Kalshi order books list bids only. A YES ask is the other side of a NO bid:
selling NO at price p is the same as buying YES at 1 - p, with the same size.
So  asks_yes = [(1 - p, q) for each NO bid (p, q)], best (lowest) ask first.
"""


def _f(x):
    """Parse a Kalshi decimal string ("0.5600", "1234.00") to float; None if missing."""
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_bids(raw, depth_n=0):
    """Raw [[price_str, size_str], ...] (ascending) -> [[price, size], ...] best bid first."""
    levels = []
    for lvl in raw or []:
        p, q = _f(lvl[0]), _f(lvl[1])
        if p is not None and q is not None:
            levels.append([p, q])
    levels.sort(key=lambda l: -l[0])
    return levels[:depth_n] if depth_n else levels


def asks_from_opposite_bids(opposite_bids):
    """Best-first bids on one side -> best-first asks on the other side."""
    return [[round(1 - p, 4), q] for p, q in opposite_bids]


def _market_quote(m, key):
    """Top of book as reported on the market object. Kalshi shows a missing bid as 0 and a missing ask as 1."""
    v = _f(m.get(key))
    if v is None:
        return None
    if key.endswith("bid_dollars") and v == 0:
        return None
    if key.endswith("ask_dollars") and v == 1:
        return None
    return v


def rules_text(m):
    primary = (m.get("rules_primary") or "").strip()
    secondary = (m.get("rules_secondary") or "").strip()
    return primary + ("\n\n" + secondary if secondary else "")


def to_record(market, event, series, orderbook, depth_n, fetched_at_utc):
    series = series or {}
    ob = orderbook or {}
    yes_bids = parse_bids(ob.get("yes_dollars"), depth_n)
    no_bids = parse_bids(ob.get("no_dollars"), depth_n)
    asks_yes = asks_from_opposite_bids(no_bids)
    asks_no = asks_from_opposite_bids(yes_bids)
    return {
        "venue": "kalshi",
        "market_id": market["ticker"],
        "event_id": event.get("event_ticker"),
        "series_id": event.get("series_ticker"),
        "title": market.get("title"),
        "subtitle": market.get("yes_sub_title"),
        "event_title": event.get("title"),
        "rules_primary": market.get("rules_primary"),
        "rules_secondary": market.get("rules_secondary"),
        "rules_text": rules_text(market),
        # The event's sources are the more specific ones; fall back to the series'.
        "resolution_source": event.get("settlement_sources") or series.get("settlement_sources") or [],
        "category": series.get("category") or event.get("category"),
        "tags": series.get("tags") or [],
        "close_time_utc": market.get("close_time"),
        "expected_expiration_utc": market.get("expected_expiration_time"),
        "can_close_early": market.get("can_close_early"),
        "status": market.get("status"),
        "market_type": market.get("market_type"),
        "yes_bid": yes_bids[0][0] if yes_bids else None,
        "yes_ask": asks_yes[0][0] if asks_yes else None,
        "no_bid": no_bids[0][0] if no_bids else None,
        "no_ask": asks_no[0][0] if asks_no else None,
        # L1 sizes: contracts resting at the best price (first level of each ladder).
        "yes_bid_size": yes_bids[0][1] if yes_bids else None,
        "yes_ask_size": asks_yes[0][1] if asks_yes else None,
        "no_bid_size": no_bids[0][1] if no_bids else None,
        "no_ask_size": asks_no[0][1] if asks_no else None,
        "orderbook_yes": yes_bids,
        "orderbook_no": no_bids,
        "asks_yes": asks_yes,
        "asks_no": asks_no,
        # Top of book from the market object, fetched a little earlier; kept for cross-checking.
        "market_yes_bid": _market_quote(market, "yes_bid_dollars"),
        "market_yes_ask": _market_quote(market, "yes_ask_dollars"),
        "market_yes_bid_size": _f(market.get("yes_bid_size_fp")) if _market_quote(market, "yes_bid_dollars") is not None else None,
        "market_yes_ask_size": _f(market.get("yes_ask_size_fp")) if _market_quote(market, "yes_ask_dollars") is not None else None,
        "last_price": _f(market.get("last_price_dollars")),
        "volume": _f(market.get("volume_fp")),
        "volume_24h": _f(market.get("volume_24h_fp")),
        "open_interest": _f(market.get("open_interest_fp")),
        "fee_type": event.get("fee_type_override") or series.get("fee_type"),
        "fee_multiplier": event.get("fee_multiplier_override") or series.get("fee_multiplier"),
        "fetched_at_utc": fetched_at_utc,
    }
