"""Summarise a recording from the database. Every number here is computed from stored rows."""
import json
from collections import Counter
from statistics import median

from sqlalchemy import select

from .db import feed_events, orderbook_ticks, poll_rounds


def _pct(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def summarize(engine, source="kalshi_rest", top_n=10) -> dict:
    with engine.connect() as conn:
        rounds = conn.execute(select(poll_rounds).where(poll_rounds.c.source == source)
                              .order_by(poll_rounds.c.round_ts_ms)).mappings().all()
        ticks = conn.execute(select(orderbook_ticks.c.market_id, orderbook_ticks.c.outcome,
                                    orderbook_ticks.c.round_ts_ms, orderbook_ticks.c.recv_ts_ms,
                                    orderbook_ticks.c.best_bid, orderbook_ticks.c.best_ask,
                                    orderbook_ticks.c.best_bid_size, orderbook_ticks.c.best_ask_size)
                             .where(orderbook_ticks.c.source == source)
                             .order_by(orderbook_ticks.c.recv_ts_ms)).all()
        events = conn.execute(select(feed_events.c.event).where(feed_events.c.source == source)).scalars().all()
    if not rounds:
        if ticks:  # push feed (websocket): no polling rounds
            return summarize_push(engine, source, top_n)
        return {"error": f"nothing recorded for source {source}"}

    ok = [r for r in rounds if not r["error"]]
    ts = [r["round_ts_ms"] for r in ok]
    diffs = [b - a for a, b in zip(ts, ts[1:])]
    interval = median(diffs) if diffs else None
    gaps = [{"from_ms": a, "to_ms": b, "missing_rounds": int(round((b - a) / interval)) - 1}
            for a, b in zip(ts, ts[1:]) if interval and b - a > 1.5 * interval]
    span_ms = rounds[-1]["round_ts_ms"] - rounds[0]["round_ts_ms"]
    expected = int(span_ms / interval) + 1 if interval else len(rounds)

    # Rows written in the first round are the initial snapshot, not changes.
    first_round = rounds[0]["round_ts_ms"]
    changes = [t for t in ticks if t.round_ts_ms != first_round]
    yes_changes = [t for t in changes if t.outcome == "YES"]
    per_market = Counter(t.market_id for t in yes_changes)

    # Did the change move the top of book, or only deeper levels?
    last_top = {}
    top_moved = depth_only = 0
    for t in ticks:
        if t.outcome != "YES":
            continue
        top = (t.best_bid, t.best_bid_size, t.best_ask, t.best_ask_size)
        if t.round_ts_ms != first_round:
            if last_top.get(t.market_id) == top:
                depth_only += 1
            else:
                top_moved += 1
        last_top[t.market_id] = top

    n_ok = max(len(ok) - 1, 1)  # rounds after the initial snapshot
    n_markets = len({t.market_id for t in ticks})
    minutes = span_ms / 60000 if span_ms else None
    lag = [t.recv_ts_ms - t.round_ts_ms for t in ticks if t.round_ts_ms is not None]
    durations = [r["finished_ms"] - r["started_ms"] for r in rounds]

    return {
        "source": source,
        "first_round_ms": rounds[0]["round_ts_ms"],
        "last_round_ms": rounds[-1]["round_ts_ms"],
        "span_minutes": round(minutes, 2) if minutes else 0,
        "interval_ms_median": interval,
        "rounds": {"total": len(rounds), "ok": len(ok), "errors": len(rounds) - len(ok),
                   "expected": expected, "coverage": round(len(ok) / expected, 4) if expected else None,
                   "skipped_ticks": sum(r["skipped_ticks"] for r in rounds)},
        "gaps": gaps[:50],
        "n_gaps": len(gaps),
        "round_duration_ms": {"p50": _pct(durations, 0.5), "p95": _pct(durations, 0.95), "max": max(durations)},
        "book_lag_after_tick_ms": {"p50": _pct(lag, 0.5), "p95": _pct(lag, 0.95), "max": max(lag) if lag else None},
        "markets_recorded": n_markets,
        "rows": {"total": len(ticks), "initial_snapshot": len(ticks) - len(changes), "changes": len(changes)},
        "yes_book_changes": {
            "total": len(yes_changes),
            "per_minute": round(len(yes_changes) / minutes, 2) if minutes else None,
            "top_of_book_moved": top_moved,
            "depth_only": depth_only,
            "markets_that_changed": len(per_market),
            # Share of (market, round) pairs with a change. Near 1 for a market means it changes almost
            # every round, so several changes per interval are likely being merged into one snapshot.
            "share_of_market_rounds_changed": round(len(yes_changes) / (n_markets * n_ok), 4) if n_markets else None,
        },
        "most_active_markets": [
            {"market_id": m, "changes": c, "share_of_rounds_changed": round(c / n_ok, 4)}
            for m, c in per_market.most_common(top_n)],
        "feed_events": dict(Counter(events)),
    }


def summarize_push(engine, source="kalshi_ws", top_n=10) -> dict:
    """Summary for a push feed (one row per change, no polling grid)."""
    with engine.connect() as conn:
        ticks = conn.execute(select(orderbook_ticks.c.market_id, orderbook_ticks.c.outcome,
                                    orderbook_ticks.c.recv_ts_ms, orderbook_ticks.c.source_ts_ms,
                                    orderbook_ticks.c.best_bid, orderbook_ticks.c.best_ask,
                                    orderbook_ticks.c.best_bid_size, orderbook_ticks.c.best_ask_size)
                             .where(orderbook_ticks.c.source == source)
                             .order_by(orderbook_ticks.c.id)).all()
        events = conn.execute(select(feed_events.c.ts_ms, feed_events.c.event)
                              .where(feed_events.c.source == source).order_by(feed_events.c.id)).all()
    if not ticks:
        return {"error": f"nothing recorded for source {source}"}
    starts = [e.ts_ms for e in events if e.event == "start"]
    stops = [e.ts_ms for e in events if e.event == "stop"]
    first_ms = starts[0] if starts else ticks[0].recv_ts_ms
    last_ms = stops[-1] if stops else max(t.recv_ts_ms for t in ticks)
    minutes = (last_ms - first_ms) / 60000 or None

    # The first row of each book is its initial snapshot; every later row is a change.
    seen, changes = set(), []
    for t in ticks:
        key = (t.market_id, t.outcome)
        if key in seen:
            changes.append(t)
        seen.add(key)
    yes_changes = [t for t in changes if t.outcome == "YES"]
    per_market = Counter(t.market_id for t in yes_changes)

    last_top, last_recv = {}, {}
    top_moved = depth_only = same_second = within_1s = 0
    for t in ticks:
        if t.outcome != "YES":
            continue
        top = (t.best_bid, t.best_bid_size, t.best_ask, t.best_ask_size)
        if t.market_id in last_top:
            if last_top[t.market_id] == top:
                depth_only += 1
            else:
                top_moved += 1
            prev = last_recv[t.market_id]
            # A 1-second REST poll sees at most one state per wall-clock second, so a change in the
            # same second as the previous one would have been merged into it.
            same_second += t.recv_ts_ms // 1000 == prev // 1000
            within_1s += t.recv_ts_ms - prev < 1000
        last_top[t.market_id], last_recv[t.market_id] = top, t.recv_ts_ms

    lag = [t.recv_ts_ms - t.source_ts_ms for t in changes if t.source_ts_ms is not None]
    # Time without a connection: from each disconnect to the next connect (or to the stop).
    offline, down_since = [], None
    for e in events:
        if e.event == "disconnect":
            down_since = e.ts_ms
        elif e.event in ("connect", "stop") and down_since is not None:
            if e.event == "connect":
                offline.append({"from_ms": down_since, "to_ms": e.ts_ms, "seconds": round((e.ts_ms - down_since) / 1000, 3)})
            down_since = None
    return {
        "source": source,
        "first_round_ms": first_ms,   # recording start (name kept for the report script)
        "last_round_ms": last_ms,
        "span_minutes": round(minutes, 2) if minutes else 0,
        "markets_recorded": len({t.market_id for t in ticks}),
        "rows": {"total": len(ticks), "initial_snapshot": len(ticks) - len(changes), "changes": len(changes)},
        "yes_book_changes": {
            "total": len(yes_changes),
            "per_minute": round(len(yes_changes) / minutes, 2) if minutes else None,
            "top_of_book_moved": top_moved,
            "depth_only": depth_only,
            "markets_that_changed": len(per_market),
            "same_wall_clock_second_as_previous": same_second,
            "within_1s_of_previous": within_1s,
        },
        "exchange_to_receive_lag_ms": {"p50": _pct(lag, 0.5), "p95": _pct(lag, 0.95), "max": max(lag) if lag else None},
        "offline_periods": offline,
        "most_active_markets": [{"market_id": m, "changes": c} for m, c in per_market.most_common(top_n)],
        "feed_events": dict(Counter(e.event for e in events)),
    }


def sources_in(engine) -> list:
    with engine.connect() as conn:
        return sorted(conn.execute(select(orderbook_ticks.c.source).distinct()).scalars().all())


def latest_book(engine, market_id, outcome="YES", source="kalshi_rest", levels=5):
    with engine.connect() as conn:
        row = conn.execute(select(orderbook_ticks).where(
            (orderbook_ticks.c.market_id == market_id) & (orderbook_ticks.c.outcome == outcome)
            & (orderbook_ticks.c.source == source)).order_by(orderbook_ticks.c.recv_ts_ms.desc()).limit(1)
        ).mappings().first()
    if not row:
        return None
    out = {k: (str(v) if v is not None and k.startswith("best_") else v) for k, v in row.items()}
    out["bids"] = json.loads(row["bids"])[:levels]
    out["asks"] = json.loads(row["asks"])[:levels]
    return out
