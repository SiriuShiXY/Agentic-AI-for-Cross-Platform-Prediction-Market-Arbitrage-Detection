"""Polymarket adapter: public market data, no authentication.

Markets, rules and CLOB token ids come from the Gamma API; order books come from the CLOB API,
one book per outcome token, with bids and asks both present.

Fees: a market's ``feeSchedule`` gives the rate; takers pay ``shares x rate x price x (1 - price)``,
rounded to five decimals of USDC, and makers pay nothing (docs.polymarket.com/trading/fees).

History comes from the Data API. Polymarket serves no past order books and no past bid or ask:
``prices-history`` is one price per token per interval - the midpoint of its book, which is why
the YES and NO series always add up to 1 - at 1-minute steps for about the last week and 5-minute
steps for about two months. ``trades`` lists every fill with the side its taker was on.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from arbscan.contracts import DataOrigin, FeeSchedule, MarketRules, MarketStatus, NormalizedMarket, OrderBookSnapshot, Outcome, Venue
from arbscan.history import Fill, Mid
from arbscan.venues.http import JsonHttp

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
DATA_BASE = "https://data-api.polymarket.com/v2"
FED_SERIES_SLUG = "fomc"

FILL_FEE_PLACES = 5
_FED_DECISION_TITLE = re.compile(r"^fed decision in \w+\?$", re.IGNORECASE)
_BOOK_BATCH = 100
_EVENTS_PAGE = 50  # larger pages are only served compressed
_HISTORY_WINDOW = timedelta(days=14)  # an explicit price-history window may span at most 15 days
_TRADES_PAGE = 1000


class PolymarketClient:
    def __init__(self, http: JsonHttp, gamma_url: str = GAMMA_BASE, clob_url: str = CLOB_BASE, data_url: str = DATA_BASE) -> None:
        self._http = http
        self.gamma_url = gamma_url.rstrip("/")
        self.clob_url = clob_url.rstrip("/")
        self.data_url = data_url.rstrip("/")

    def fed_decision_events(self) -> list[dict[str, Any]]:
        """Open "Fed decision in <month>?" events, each with its markets nested."""
        events = self._http.get(f"{self.gamma_url}/events", {"series_slug": FED_SERIES_SLUG, "closed": "false", "limit": 100})
        return [event for event in events if _FED_DECISION_TITLE.match(event.get("title") or "")]

    def open_events(self, *, tag_slug: str) -> list[dict[str, Any]]:
        """Every open event that carries a tag, each with its markets nested."""
        events: list[dict[str, Any]] = []
        while True:
            page = self._http.get(f"{self.gamma_url}/events", {"tag_slug": tag_slug, "closed": "false", "limit": _EVENTS_PAGE, "offset": len(events)})
            events.extend(page)
            if len(page) < _EVENTS_PAGE:
                return events

    def books(self, token_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Current books of several outcome tokens: ``{token id: book}``."""
        books: dict[str, dict[str, Any]] = {}
        for start in range(0, len(token_ids), _BOOK_BATCH):
            batch = token_ids[start : start + _BOOK_BATCH]
            for book in self._http.post(f"{self.clob_url}/books", [{"token_id": token} for token in batch]):
                books[book["asset_id"]] = book
        return books

    def price_history(self, token_id: str, start: datetime, end: datetime, bucket_seconds: int) -> list[dict[str, Any]]:
        """A token's price points over ``[start, end)`` at one bucket width, oldest first, as the venue returns them.

        A width whose data has expired for the window gives an empty list, not coarser data.
        """
        points: list[dict[str, Any]] = []
        cursor = start
        while cursor < end:
            chunk_end = min(end, cursor + _HISTORY_WINDOW)
            params: dict[str, Any] = {"token_id": token_id, "start": int(cursor.timestamp()), "end": int(chunk_end.timestamp()), "bucket_seconds": bucket_seconds}
            while True:
                page = self._http.get(f"{self.data_url}/prices-history", params)
                points.extend(page.get("data") or [])
                next_cursor = (page.get("pagination") or {}).get("next_cursor")
                if not next_cursor:
                    break
                params = {**params, "cursor": next_cursor}
            cursor = chunk_end
        return points

    def trades(self, condition_id: str, since: datetime) -> list[dict[str, Any]]:
        """Every taker fill of a market at or after ``since``, newest first, as the venue returns them.

        The feed has no time filter for a market, so it is paged back from the newest fill.
        """
        floor = int(since.timestamp())
        fills: list[dict[str, Any]] = []
        params: dict[str, Any] = {"condition": condition_id, "limit": _TRADES_PAGE}
        while True:
            page = self._http.get(f"{self.data_url}/trades", params)
            rows = page.get("data") or []
            fills.extend(row for row in rows if int(row["timestamp"]) >= floor)
            next_cursor = (page.get("pagination") or {}).get("next_cursor")
            if not rows or not next_cursor or int(rows[-1]["timestamp"]) < floor:
                return fills
            params = {"condition": condition_id, "cursor": next_cursor}


def fee_schedule(market: dict[str, Any]) -> FeeSchedule | None:
    """The taker schedule of a market, or None when the venue's data does not pin it down."""
    enabled, schedule = market.get("feesEnabled"), market.get("feeSchedule")
    source = "Polymarket Gamma market.feesEnabled / market.feeSchedule; formula per docs.polymarket.com/trading/fees"
    if enabled is False:
        return FeeSchedule(model="PER_CONTRACT", rate="0", version="polymarket-no-fees", source=source, note="Fees are not enabled on this market.")
    if not enabled or not schedule or schedule.get("exponent") != 1:
        return None  # only the published exponent-1 curve is modelled
    rate = Decimal(str(schedule["rate"]))
    return FeeSchedule(
        model="QUADRATIC",
        rate=rate,
        fill_fee_places=FILL_FEE_PLACES,
        fill_fee_rounding="HALF_UP",
        version=f"polymarket-{market.get('feeType') or 'fees'}-{rate}",
        source=source,
        note=f"Taker fee {rate} x shares x price x (1 - price), rounded to 5 decimals; makers pay nothing.",
    )


def normalize_market(market: dict[str, Any], event: dict[str, Any], *, captured_at: datetime, gamma_url: str = GAMMA_BASE) -> NormalizedMarket | None:
    """A Gamma market as a NormalizedMarket, or None when it is not a plain Yes/No market."""
    try:
        outcomes = json.loads(market.get("outcomes") or "[]")
        tokens = json.loads(market.get("clobTokenIds") or "[]")
    except json.JSONDecodeError:
        return None
    # Tokens are matched to outcomes by position, and only the standard ["Yes", "No"] layout is accepted.
    if outcomes != ["Yes", "No"] or len(tokens) != 2 or not market.get("description"):
        return None
    slug = event.get("slug")
    links = [link for link in (f"https://polymarket.com/event/{slug}" if slug else None, f"{gamma_url.rstrip('/')}/markets/{market['id']}") if link]
    return NormalizedMarket(
        venue=Venue.POLYMARKET,
        external_id=market["conditionId"],
        title=market["question"],
        status=MarketStatus.CLOSED if market.get("closed") or not market.get("active") else MarketStatus.OPEN,
        close_at=market["endDate"],
        outcome_tokens={Outcome.YES: tokens[0], Outcome.NO: tokens[1]},
        event_ref=slug,
        event_title=event.get("title"),
        outcome_label=market.get("groupItemTitle"),
        quote_currency="USDC",
        payout_per_contract="1",
        fee_schedule=fee_schedule(market),
        data_origin=DataOrigin.LIVE,
        rules=MarketRules(
            captured_at=captured_at,
            raw_rules=market["description"].strip(),
            resolution_source=market.get("resolutionSource") or event.get("resolutionSource") or None,
            source_links=links,
            data_origin=DataOrigin.LIVE,
            raw_payload={"market_id": market.get("id"), "event_slug": slug},
        ),
        raw_payload=market,
    )


def _levels(levels: Sequence[dict[str, str]] | None, *, best_is_highest: bool, depth: int) -> list[dict[str, Decimal]]:
    parsed = [(Decimal(level["price"]), Decimal(level["size"])) for level in levels or []]
    usable = [(price, size) for price, size in parsed if 0 < price < 1 and size > 0]
    return [{"price": price, "size": size} for price, size in sorted(usable, reverse=best_is_highest)[:depth]]


def book_snapshot(book: dict[str, Any], *, market_external_id: str, outcome: Outcome, captured_at: datetime, depth: int) -> OrderBookSnapshot:
    """One outcome token's book from a CLOB ``/books`` entry."""
    timestamp = book.get("timestamp")
    return OrderBookSnapshot(
        snapshot_id=uuid4(),
        venue=Venue.POLYMARKET,
        market_external_id=market_external_id,
        outcome=outcome,
        source_ts=datetime.fromtimestamp(int(timestamp) / 1000, tz=timezone.utc) if timestamp else None,
        captured_at=captured_at,
        bids=_levels(book.get("bids"), best_is_highest=True, depth=depth),
        asks=_levels(book.get("asks"), best_is_highest=False, depth=depth),
        tick_size=str(book["tick_size"]),
        min_size=str(book["min_order_size"]),
        quote_currency="USDC",
        data_origin=DataOrigin.LIVE,
        raw_payload={"endpoint": "POST /books", "levels_kept": depth, "asset_id": book.get("asset_id"), "hash": book.get("hash")},
    )


def mids(points: Sequence[dict[str, Any]], bucket_seconds: int) -> list[Mid]:
    """Price-history points of the YES token as midpoints, oldest first.

    Only points on the requested grid are kept. The series also ends with the latest raw tick
    (``resolution_seconds`` 0), which belongs to no interval.
    """
    kept = {
        int(point["timestamp"]): Mid(
            at=datetime.fromtimestamp(int(point["timestamp"]), tz=timezone.utc), seconds=bucket_seconds, price=Decimal(str(point["price"]))
        )
        for point in points
        if int(point.get("resolution_seconds", -1)) == bucket_seconds
    }
    return [kept[timestamp] for timestamp in sorted(kept)]


def fills(trades: Sequence[dict[str, Any]], *, yes_token: str, no_token: str) -> list[Fill]:
    """Taker fills of both tokens of a market, expressed on the YES book, oldest first.

    Buying YES and selling NO both take the best YES ask (a NO bid at q is a YES ask at 1 - q);
    selling YES and buying NO both take the best YES bid.
    """
    converted: list[Fill] = []
    for trade in trades:
        token, side = str(trade.get("token_id")), trade.get("side")
        if token not in (yes_token, no_token) or side not in ("BUY", "SELL"):
            continue
        price, size = Decimal(str(trade["price"])), Decimal(str(trade["size"]))
        if not 0 < price < 1 or size <= 0:
            continue
        is_yes = token == yes_token
        converted.append(
            Fill(
                at=datetime.fromtimestamp(int(trade["timestamp"]), tz=timezone.utc),
                side="ASK" if (side == "BUY") == is_yes else "BID",
                yes_price=price if is_yes else 1 - price,
                size=size,
            )
        )
    return sorted(converted, key=lambda fill: fill.at)
