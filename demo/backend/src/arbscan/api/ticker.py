"""Endpoints behind the Live page: which pairs to show, and Kalshi's order books as they are this second.

Everything else in the API reads what the worker stored. These two exist so that a browser can
watch the books move. Polymarket streams its books to the browser directly over its public
WebSocket. Kalshi's WebSocket needs an API key, which must not reach a browser, so the API holds
that connection and serves its books from memory (``arbscan.venues.kalshi_ws``): with
``KALSHI_API_KEY_ID`` and a private key in the environment, every change is applied as it comes.
Without a key, while the stream is connecting, or whenever it cannot be trusted, the public REST
endpoint is read instead - at most once a second, however many pages are open, in one batched
call. The answer says which source it came from.

Nothing read here is stored, and nothing is priced: the Live page shows what the venues show.

Which pairs: every pair of two open markets that nobody rejected, the ones the worker scans. With
``LIVE_PAIRS=approved`` only the pairs a person approved on the Watchlist, so the page starts
empty and a pair appears once it is approved. Nothing but this page changes: the worker scans the
same pairs either way.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from arbscan.api.deps import Db
from arbscan.api.schemas import KalshiBooksOut, LiveBookOut, LivePairOut, LiveViewOut
from arbscan.contracts import DataOrigin, MarketStatus, Outcome, ReviewStatus
from arbscan.db.models import CandidatePairRow, MarketRow
from arbscan.db.queries import verdict_for_rule_versions
from arbscan.review import review_status
from arbscan.settings import Settings
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import kalshi_ws
from arbscan.venues.http import JsonHttp, VenueError

router = APIRouter()

DEPTH = 12  # price levels per side sent to the page
MIN_INTERVAL = 0.9  # seconds between two reads of Kalshi

MARKETS_TTL = 5.0  # seconds the list of Live markets is reused while the stream serves the books

_lock = threading.Lock()
_http = JsonHttp(timeout=5.0, attempts=1)  # no retry: the page asks again a second later
_cached: tuple[float, KalshiBooksOut] | None = None

_stream_lock = threading.Lock()
_stream: kalshi_ws.KalshiStream | None = None
_stream_problem: str | None = None
_stream_ready = False
_markets_lock = threading.Lock()
_markets_cache: tuple[float, dict[str, Decimal]] | None = None

ALL, APPROVED = "all", "approved"  # the values of LIVE_PAIRS


def pairs_mode() -> str:
    """Which pairs the Live page shows. Anything but ``approved`` is ``all``, so a typing mistake changes nothing."""
    return APPROVED if (os.environ.get("LIVE_PAIRS") or "").strip().lower() == APPROVED else ALL


def _open_pairs(session: Session) -> list[tuple[CandidatePairRow, ReviewStatus]]:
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


def _approved_but_closed(session: Session) -> int:
    """Approved pairs with a market that has closed or settled. Nothing streams for them, so the Live page cannot show them."""
    now = datetime.now(timezone.utc)
    count = 0
    for pair in session.scalars(select(CandidatePairRow)):
        markets = (pair.kalshi_market, pair.polymarket_market)
        if all(market.data_origin == DataOrigin.LIVE.value for market in markets) and any(market.status != MarketStatus.OPEN.value for market in markets):
            count += review_status(verdict_for_rule_versions(session, pair, now)) is ReviewStatus.APPROVED
    return count


def _live_pairs(session: Session) -> list[tuple[CandidatePairRow, ReviewStatus]]:
    """The pairs the Live page shows, and so the Kalshi books that are read for it."""
    pairs = _open_pairs(session)
    if pairs_mode() == APPROVED:
        return [(pair, status) for pair, status in pairs if status is ReviewStatus.APPROVED]
    return pairs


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


@router.get("/api/live/view", response_model=LiveViewOut)
def live_view(session: Db) -> LiveViewOut:
    """Which pairs the Live page shows (LIVE_PAIRS), how many open pairs wait for a person's approval before it shows them, and how many approved pairs have closed."""
    mode = pairs_mode()
    statuses = [status for _, status in _open_pairs(session)]
    approved = statuses.count(ReviewStatus.APPROVED)
    closed = _approved_but_closed(session)
    if mode == APPROVED:
        return LiveViewOut(pairs=mode, shown=approved, held_back=len(statuses) - approved, closed=closed)
    return LiveViewOut(pairs=mode, shown=len(statuses), held_back=0, closed=closed)


def _books_out(raw: dict[str, dict], ticks: dict[str, Decimal], read_at: datetime) -> dict[str, LiveBookOut]:
    books = {}
    for ticker, orderbook in raw.items():
        # The YES book: its bids as Kalshi lists them, its asks rebuilt from the NO side's bids at 1 - price.
        yes, _ = kalshi_venue.book_snapshots(ticker, orderbook, tick=ticks[ticker], captured_at=read_at, depth=DEPTH)
        books[ticker] = LiveBookOut(bids=[(level.price, level.size) for level in yes.bids], asks=[(level.price, level.size) for level in yes.asks])
    return books


def _live_ticks(session: Session) -> dict[str, Decimal]:
    """The Kalshi market of every Live pair, with its price step."""
    return {
        pair.kalshi_market.external_id: kalshi_venue.tick_size(pair.kalshi_market.raw_payload or {}) for pair, _ in _live_pairs(session)
    }


def _read_kalshi(session: Session) -> KalshiBooksOut:
    ticks = _live_ticks(session)
    client = kalshi_venue.KalshiClient(_http, Settings.from_env().kalshi_base_url)
    read_at, began = datetime.now(timezone.utc), time.monotonic()
    raw = client.orderbooks(list(ticks), DEPTH) if ticks else {}
    took_ms = round((time.monotonic() - began) * 1000)
    return KalshiBooksOut(read_at=read_at, took_ms=took_ms, source="rest", books=_books_out(raw, ticks, read_at))


def _get_stream() -> kalshi_ws.KalshiStream | None:
    """The API's one Kalshi WebSocket, made on first use when a key is configured; None without one."""
    global _stream, _stream_problem, _stream_ready
    with _stream_lock:
        if not _stream_ready:
            credentials, _stream_problem = kalshi_ws.credentials_from_env()
            if credentials is not None:
                _stream = kalshi_ws.KalshiStream(credentials, os.environ.get("KALSHI_WS_URL") or kalshi_ws.DEFAULT_WS_URL)
            _stream_ready = True
        return _stream


def _cached_ticks(session: Session) -> dict[str, Decimal]:
    """``_live_ticks``, reused for a few seconds: the stream path is asked several times a second."""
    global _markets_cache
    with _markets_lock:
        if _markets_cache is None or time.monotonic() - _markets_cache[0] >= MARKETS_TTL:
            _markets_cache = (time.monotonic(), _live_ticks(session))
        return _markets_cache[1]


def _read_rest(session: Session) -> KalshiBooksOut:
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


@router.get("/api/live/kalshi-books", response_model=KalshiBooksOut)
def kalshi_books(session: Db) -> KalshiBooksOut:
    """Kalshi's YES book of every pair on the Live page: from the WebSocket when it streams, else read over REST now
    (or less than a second ago, if another page just asked)."""
    stream = _get_stream()
    if stream is None:
        return _read_rest(session).model_copy(update={"note": _stream_problem})
    ticks = _cached_ticks(session)
    raw = stream.books_for(ticks)
    if raw is not None:
        read_at = datetime.now(timezone.utc)
        return KalshiBooksOut(read_at=read_at, took_ms=0, source="websocket", books=_books_out(raw, ticks, read_at))
    return _read_rest(session).model_copy(update={"note": stream.status()})
