"""Endpoints behind the Live page: which pairs to show, and Kalshi's order books as they are this second.

Everything else in the API reads what the worker stored. These two exist so that a browser can
watch the books move. Polymarket streams its books to the browser directly over its public
WebSocket; Kalshi's stream needs an account, so its public REST endpoint is read here instead -
at most once a second, however many pages are open, in one batched call.

Nothing read here is stored, and nothing is priced: the Live page shows what the venues show.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from arbscan.api.deps import Db
from arbscan.api.schemas import KalshiBooksOut, LiveBookOut, LivePairOut
from arbscan.contracts import DataOrigin, MarketStatus, Outcome, ReviewStatus
from arbscan.db.models import CandidatePairRow, MarketRow
from arbscan.db.queries import verdict_for_rule_versions
from arbscan.review import review_status
from arbscan.settings import Settings
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues.http import JsonHttp, VenueError

router = APIRouter()

DEPTH = 12  # price levels per side sent to the page
MIN_INTERVAL = 0.9  # seconds between two reads of Kalshi

_lock = threading.Lock()
_http = JsonHttp(timeout=5.0, attempts=1)  # no retry: the page asks again a second later
_cached: tuple[float, KalshiBooksOut] | None = None


def _live_pairs(session: Session) -> list[tuple[CandidatePairRow, ReviewStatus]]:
    """Pairs of two open live markets that nobody has rejected - the ones the worker scans."""
    now = datetime.now(timezone.utc)
    pairs = []
    for pair in session.scalars(select(CandidatePairRow)):
        markets = (pair.kalshi_market, pair.polymarket_market)
        if any(market.data_origin != DataOrigin.LIVE.value or market.status != MarketStatus.OPEN.value for market in markets):
            continue
        status = review_status(verdict_for_rule_versions(session, pair, now))
        if status is not ReviewStatus.REJECTED:
            pairs.append((pair, status))
    return sorted(pairs, key=lambda item: (item[0].kalshi_market.close_at, item[0].kalshi_market.external_id))


def _fee(market: MarketRow) -> tuple[str | None, str | None]:
    schedule = market.fee_schedule or {}
    return schedule.get("model"), schedule.get("rate")


@router.get("/api/live/pairs", response_model=list[LivePairOut])
def live_pairs(session: Db) -> list[LivePairOut]:
    """The pairs the Live page shows, soonest meeting first, with what it needs to find each venue's book."""
    out = []
    for pair, status in _live_pairs(session):
        kalshi, polymarket = pair.kalshi_market, pair.polymarket_market
        kalshi_model, kalshi_rate = _fee(kalshi)
        polymarket_model, polymarket_rate = _fee(polymarket)
        event = (kalshi.event_title or "").rstrip("?")
        out.append(
            LivePairOut(
                id=pair.id,
                name=f"{event} · {kalshi.outcome_label}" if event and kalshi.outcome_label else kalshi.title,
                event_title=kalshi.event_title,
                kalshi_label=kalshi.outcome_label,
                polymarket_label=polymarket.outcome_label,
                review_status=status,
                close_at=kalshi.close_at,
                kalshi_ticker=kalshi.external_id,
                kalshi_fee_model=kalshi_model,
                kalshi_fee_rate=kalshi_rate,
                polymarket_condition_id=polymarket.external_id,
                polymarket_yes_token=polymarket.outcome_tokens[Outcome.YES.value],
                polymarket_no_token=polymarket.outcome_tokens[Outcome.NO.value],
                polymarket_fee_model=polymarket_model,
                polymarket_fee_rate=polymarket_rate,
            )
        )
    return out


def _read_kalshi(session: Session) -> KalshiBooksOut:
    markets = {pair.kalshi_market.external_id: pair.kalshi_market for pair, _ in _live_pairs(session)}
    client = kalshi_venue.KalshiClient(_http, Settings.from_env().kalshi_base_url)
    read_at, began = datetime.now(timezone.utc), time.monotonic()
    raw = client.orderbooks(list(markets), DEPTH) if markets else {}
    took_ms = round((time.monotonic() - began) * 1000)
    books = {}
    for ticker, orderbook in raw.items():
        # The YES book: its bids as Kalshi lists them, its asks rebuilt from the NO side's bids at 1 - price.
        yes, _ = kalshi_venue.book_snapshots(ticker, orderbook, tick=kalshi_venue.tick_size(markets[ticker].raw_payload), captured_at=read_at, depth=DEPTH)
        books[ticker] = LiveBookOut(bids=[(level.price, level.size) for level in yes.bids], asks=[(level.price, level.size) for level in yes.asks])
    return KalshiBooksOut(read_at=read_at, took_ms=took_ms, books=books)


@router.get("/api/live/kalshi-books", response_model=KalshiBooksOut)
def kalshi_books(session: Db) -> KalshiBooksOut:
    """Kalshi's YES book of every pair on the Live page, read now - or less than a second ago, if another page just asked."""
    global _cached
    with _lock:
        if _cached is not None and time.monotonic() - _cached[0] < MIN_INTERVAL:
            return _cached[1]
        try:
            books = _read_kalshi(session)
        except VenueError as error:
            raise HTTPException(status_code=502, detail=f"Kalshi could not be read: {error}") from error
        _cached = (time.monotonic(), books)
        return books
