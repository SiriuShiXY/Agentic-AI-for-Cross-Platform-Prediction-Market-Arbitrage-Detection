#!/usr/bin/env python3
"""Every contract of a topic that was listed on either venue during a past window.

The Seeker's backtest needs the contracts as they were then: titles, rule texts, listing and
closing times, and - for those that have resolved since - how they settled. Both venues still
serve all of that for closed markets:

  Kalshi      /series (the topic is a tag), /events and /markets per series; markets settled
              before the venue's historical cutoff come from /historical/markets instead
  Polymarket  Gamma /events by tag, closed and open

    demo/backend/.venv/bin/python -I backtest/seeker_eval/universe.py --out /Volumes/T7/data/seeker_eval/universe

Writes ``kalshi_raw.json`` and ``polymarket_raw.json`` (the venues' answers, unchanged) and
``contracts.jsonl``: one line per contract in a shape both venues share. Nothing is filtered by
what the Seeker can pair - every contract of the topic that overlapped the window is kept.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from arbscan.agents.topics import topic as topic_by_key
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import JsonHttp, VenueError

DEFAULT_START, DEFAULT_END = "2026-05-14T14:00:00+00:00", "2026-05-23T00:00:00+00:00"
KALSHI_PAGE = 1000
POLYMARKET_PAGE = 50  # larger pages are only served compressed
POLYMARKET_TAGS = ("fed", "fed-rates", "fomc")  # the topic's tag plus the tags its events also carry


def when(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def overlaps(opened: datetime | None, closed: datetime | None, start: datetime, end: datetime) -> bool:
    """Listed at some moment of [start, end). An unknown bound counts as open-ended."""
    return (opened is None or opened < end) and (closed is None or closed >= start)


# --------------------------------------------------------------------------------------------
# Kalshi
# --------------------------------------------------------------------------------------------


def kalshi_pages(http: JsonHttp, url: str, params: dict[str, Any], key: str, pause: float) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = http.get(url, {**params, **({"cursor": cursor} if cursor else {})})
        rows.extend(page.get(key) or [])
        cursor = page.get("cursor") or ""
        time.sleep(pause)
        if not cursor:
            return rows


def read_kalshi(http: JsonHttp, base: str, *, category: str, tag: str, start: datetime, end: datetime, pause: float) -> dict[str, Any]:
    series_list = http.get(f"{base}/series", {"category": category, "tags": tag}).get("series") or []
    time.sleep(pause)
    cutoff = http.get(f"{base}/historical/cutoff")
    time.sleep(pause)
    out: dict[str, Any] = {"read_at": datetime.now(timezone.utc).isoformat(), "historical_cutoff": cutoff, "series": series_list, "events": {}, "markets": [], "errors": []}
    for series in sorted(series_list, key=lambda item: item["ticker"]):
        ticker = series["ticker"]
        try:
            events = kalshi_pages(http, f"{base}/events", {"series_ticker": ticker, "limit": 200}, "events", pause)
            live = kalshi_pages(http, f"{base}/markets", {"series_ticker": ticker, "limit": KALSHI_PAGE}, "markets", pause)
            seen = {market["ticker"] for market in live}
            # Settled long enough ago, a market leaves /markets - one market at a time, so an event whose
            # other markets are still served has to be asked as well ("exactly 0 changes" settles on the
            # first change, months before its siblings). /historical/markets takes an event, not a series.
            candidates = [event for event in events if overlaps(None, when(event.get("strike_date")), start, end) or event.get("strike_date") is None]
            archived: list[dict[str, Any]] = []
            for event in candidates:
                archived += [
                    market
                    for market in kalshi_pages(http, f"{base}/historical/markets", {"event_ticker": event["event_ticker"], "limit": KALSHI_PAGE}, "markets", pause)
                    if market["ticker"] not in seen
                ]
        except VenueError as error:
            out["errors"].append(f"series {ticker}: {error}")
            print(f"  {ticker:<22} FAILED: {error}", flush=True)
            continue
        kept = [market for market in live + archived if overlaps(when(market.get("open_time")), when(market.get("close_time")), start, end)]
        for event in events:
            out["events"][event["event_ticker"]] = event
        for market in kept:
            market["_series_ticker"] = ticker
            market["_source"] = "historical" if market in archived else "live"
        out["markets"] += kept
        print(f"  {ticker:<22} events {len(events):>4}  markets {len(live):>5} live + {len(archived):>4} archived  in window {len(kept):>4}", flush=True)
    return out


def add_missed_kalshi(http: JsonHttp, base: str, raw: dict[str, Any], *, start: datetime, end: datetime, pause: float) -> list[dict[str, Any]]:
    """Add to a stored reading the markets it missed: those that had left /markets while their event stayed.

    An earlier version of ``read_kalshi`` asked /historical/markets only for events without a
    served market. This asks it for every event of the stored reading and appends what overlaps
    the window, so that the reading need not be taken again.
    """
    known = {market["ticker"] for market in raw["markets"]}
    added = []
    for event in sorted(raw["events"].values(), key=lambda item: item["event_ticker"]):
        if not (event.get("strike_date") is None or overlaps(None, when(event.get("strike_date")), start, end)):
            continue
        for market in kalshi_pages(http, f"{base}/historical/markets", {"event_ticker": event["event_ticker"], "limit": KALSHI_PAGE}, "markets", pause):
            if market["ticker"] in known or not overlaps(when(market.get("open_time")), when(market.get("close_time")), start, end):
                continue
            market["_series_ticker"] = event["series_ticker"]
            market["_source"] = "historical"
            known.add(market["ticker"])
            added.append(market)
            print(f"  missed before: {market['ticker']}  open {market.get('open_time')}  close {market.get('close_time')}  result {market.get('result')!r}", flush=True)
    raw["markets"] += added
    raw.setdefault("added_later", []).append({"read_at": datetime.now(timezone.utc).isoformat(), "tickers": [market["ticker"] for market in added]})
    return added


def kalshi_contract(market: dict[str, Any], event: dict[str, Any], series: dict[str, Any]) -> dict[str, Any]:
    rules = "\n\n".join(part.strip() for part in (market.get("rules_primary"), market.get("rules_secondary")) if isinstance(part, str) and part.strip())
    return {
        "venue": "KALSHI",
        "id": market["ticker"],
        "title": market.get("title") or market["ticker"],
        "outcome_label": market.get("yes_sub_title") or market.get("subtitle") or None,
        "event_ref": market.get("event_ticker"),
        "event_title": event.get("title"),
        "event_subtitle": event.get("sub_title"),
        "series_ref": market["_series_ticker"],
        "series_title": series.get("title"),
        "mutually_exclusive": event.get("mutually_exclusive"),
        "listed_at": market.get("open_time") or market.get("created_time"),
        "close_at": market.get("close_time"),
        "status": market.get("status"),
        "result": market.get("result") or None,  # "yes" / "no" once determined
        "settled_at": market.get("settlement_ts"),
        "settlement_value": market.get("settlement_value_dollars"),
        "resolved_to": market.get("expiration_value") or None,
        "strike": {key: market.get(key) for key in ("strike_type", "floor_strike", "cap_strike", "custom_strike", "functional_strike") if market.get(key) not in (None, "")},
        "rules": rules,
        "settlement_sources": [f"{source.get('name')} ({source.get('url')})" for source in series.get("settlement_sources") or event.get("settlement_sources") or []],
        "tokens": {"YES": "yes", "NO": "no"},
        "fee": {"fee_type": series.get("fee_type"), "fee_multiplier": series.get("fee_multiplier")},
        "tick": str(kalshi_venue.tick_size(market)),
        "volume": market.get("volume_fp"),
        "url": f"https://kalshi.com/markets/{market['_series_ticker'].lower()}",
    }


# --------------------------------------------------------------------------------------------
# Polymarket
# --------------------------------------------------------------------------------------------


def read_polymarket(http: JsonHttp, gamma: str, *, tags: tuple[str, ...], start: datetime, end: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {"read_at": datetime.now(timezone.utc).isoformat(), "events": {}, "errors": []}
    for tag in tags:
        for closed in ("false", "true"):
            offset = 0
            while True:
                try:
                    page = http.get(f"{gamma}/events", {"tag_slug": tag, "closed": closed, "limit": POLYMARKET_PAGE, "offset": offset})
                except VenueError as error:
                    out["errors"].append(f"tag {tag}, closed={closed}, offset {offset}: {error}")
                    break
                for event in page:
                    out["events"].setdefault(str(event["id"]), event)
                offset += len(page)
                if len(page) < POLYMARKET_PAGE:
                    break
            print(f"  tag {tag:<10} closed={closed:<5} events so far {len(out['events'])}", flush=True)
    return out


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def polymarket_contract(market: dict[str, Any], event: dict[str, Any]) -> dict[str, Any] | None:
    outcomes, tokens, prices = _json_list(market.get("outcomes")), _json_list(market.get("clobTokenIds")), _json_list(market.get("outcomePrices"))
    if outcomes != ["Yes", "No"] or len(tokens) != 2 or not market.get("conditionId"):
        return None
    result = None
    if market.get("closed") and len(prices) == 2:
        result = {("1", "0"): "yes", ("0", "1"): "no"}.get((str(prices[0]), str(prices[1])))  # anything else: split or not final
    slugs = [item.get("slug") for item in event.get("series") or [] if item.get("slug")]
    return {
        "venue": "POLYMARKET",
        "id": market["conditionId"],
        "market_id": market.get("id"),
        "title": market.get("question") or market["conditionId"],
        "outcome_label": market.get("groupItemTitle") or None,
        "event_ref": event.get("slug"),
        "event_id": event.get("id"),
        "event_title": event.get("title"),
        "series_ref": slugs[0] if slugs else None,
        "neg_risk": bool(market.get("negRisk")),
        "listed_at": market.get("startDate") or market.get("createdAt"),
        "created_at": market.get("createdAt"),
        "close_at": market.get("closedTime") or market.get("endDate"),
        "end_date": market.get("endDate"),
        "status": "closed" if market.get("closed") else "active" if market.get("active") else "inactive",
        "result": result,
        "settled_at": market.get("closedTime") if market.get("closed") else None,
        "final_prices": prices if market.get("closed") else None,
        "resolution_status": market.get("umaResolutionStatus"),
        "rules": (market.get("description") or "").strip(),
        "settlement_sources": [source for source in (market.get("resolutionSource"), event.get("resolutionSource")) if source],
        "tokens": {"YES": tokens[0], "NO": tokens[1]},
        "fee": {
            "enabled": market.get("feesEnabled"),
            "fee_type": market.get("feeType"),
            "rate": (market.get("feeSchedule") or {}).get("rate"),
            "exponent": (market.get("feeSchedule") or {}).get("exponent"),
        },
        "tick": str(market.get("orderPriceMinTickSize")) if market.get("orderPriceMinTickSize") is not None else None,
        "min_order": str(market.get("orderMinSize")) if market.get("orderMinSize") is not None else None,
        "volume": market.get("volume"),
        "url": f"https://polymarket.com/event/{event.get('slug')}" if event.get("slug") else None,
    }


# --------------------------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--topic", default="fed")
    parser.add_argument("--start", default=DEFAULT_START, help="start of the window (ISO, with offset)")
    parser.add_argument("--end", default=DEFAULT_END, help="end of the window, excluded")
    parser.add_argument("--pause", type=float, default=0.7, help="seconds between Kalshi calls; unauthenticated readers share a small budget")
    parser.add_argument("--venue", choices=["kalshi", "polymarket", "both"], default="both")
    parser.add_argument("--reuse", action="store_true", help="rebuild contracts.jsonl from the raw files already in --out")
    parser.add_argument("--add-missed", action="store_true", help="keep the raw files in --out, ask Kalshi's archive for the markets an earlier reading missed, then rebuild contracts.jsonl")
    args = parser.parse_args()

    topic = topic_by_key(args.topic)
    start, end = datetime.fromisoformat(args.start), datetime.fromisoformat(args.end)
    args.out.mkdir(parents=True, exist_ok=True)
    kalshi_file, polymarket_file = args.out / "kalshi_raw.json", args.out / "polymarket_raw.json"

    if args.add_missed:
        http = JsonHttp(timeout=30.0, attempts=5, backoff=2.0)
        try:
            kalshi = json.loads(kalshi_file.read_text())
            added = add_missed_kalshi(http, kalshi_venue.DEFAULT_BASE, kalshi, start=start, end=end, pause=args.pause)
            kalshi_file.write_text(json.dumps(kalshi))
            print(f"Kalshi: {len(added)} markets added to the stored reading", flush=True)
        finally:
            http.close()
    elif not args.reuse:
        http = JsonHttp(timeout=30.0, attempts=5, backoff=2.0)
        try:
            if args.venue in ("kalshi", "both"):
                print(f"Kalshi: series tagged {topic.kalshi_tag!r} in {topic.kalshi_category!r}", flush=True)
                kalshi = read_kalshi(http, kalshi_venue.DEFAULT_BASE, category=topic.kalshi_category, tag=topic.kalshi_tag, start=start, end=end, pause=args.pause)
                kalshi_file.write_text(json.dumps(kalshi))
            if args.venue in ("polymarket", "both"):
                print(f"Polymarket: events tagged {', '.join(POLYMARKET_TAGS)}", flush=True)
                polymarket = read_polymarket(http, polymarket_venue.GAMMA_BASE, tags=POLYMARKET_TAGS, start=start, end=end)
                polymarket_file.write_text(json.dumps(polymarket))
        finally:
            http.close()

    contracts: list[dict[str, Any]] = []
    if kalshi_file.exists():
        kalshi = json.loads(kalshi_file.read_text())
        series = {item["ticker"]: item for item in kalshi["series"]}
        for market in kalshi["markets"]:
            contracts.append(kalshi_contract(market, kalshi["events"].get(market.get("event_ticker"), {}), series[market["_series_ticker"]]))
    if polymarket_file.exists():
        polymarket = json.loads(polymarket_file.read_text())
        for event in polymarket["events"].values():
            for market in event.get("markets") or []:
                contract = polymarket_contract(market, event)
                if contract is not None and overlaps(when(contract["listed_at"]), when(contract["close_at"]), start, end):
                    contracts.append(contract)
    contracts.sort(key=lambda item: (item["venue"], item["series_ref"] or "", item["event_ref"] or "", item["id"]))
    with open(args.out / "contracts.jsonl", "w", encoding="utf-8") as handle:
        for contract in contracts:
            handle.write(json.dumps(contract, ensure_ascii=False) + "\n")

    by_venue: dict[str, int] = {}
    resolved: dict[str, int] = {}
    for contract in contracts:
        by_venue[contract["venue"]] = by_venue.get(contract["venue"], 0) + 1
        resolved[contract["venue"]] = resolved.get(contract["venue"], 0) + (contract["result"] is not None)
    (args.out / "summary.json").write_text(json.dumps({"topic": topic.key, "window": [args.start, args.end], "contracts": by_venue, "resolved": resolved}, indent=2))
    for venue, count in sorted(by_venue.items()):
        print(f"{venue:<11} {count:>5} contracts listed in the window, {resolved[venue]} resolved since")
    return 0


if __name__ == "__main__":
    sys.exit(main())
