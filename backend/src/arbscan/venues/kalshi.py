"""Kalshi adapter: public market data, no authentication.

Order books come as resting bids on both sides (``orderbook_fp.yes_dollars`` / ``no_dollars``).
Kalshi returns no asks, because in a binary market a bid for NO at price p is an offer to sell
YES at 1 - p. The asks of each outcome are therefore rebuilt from the other side's bids, keeping
the size of the level they came from.

Fees: ``series.fee_type`` names the structure and ``series.fee_multiplier`` scales it. The
quadratic structures charge takers ``0.07 x contracts x price x (1 - price)``; each fill's fee is
rounded up to $0.000001, and the order as a whole - cost plus fees - is rounded up to the member's
balance precision (docs.kalshi.com, "Fee Rounding").

History: Kalshi serves no past order books, but its candlesticks carry the best YES bid and ask
(open, low, high, close) of every minute in which the market changed, back to the market's listing.
A minute without a bar means nothing changed: the last quote still stood.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from arbscan.contracts import DataOrigin, FeeSchedule, MarketRules, MarketStatus, NormalizedMarket, OrderBookSnapshot, Outcome, Venue
from arbscan.history import QuoteBar
from arbscan.venues.http import JsonHttp

DEFAULT_BASE = "https://api.elections.kalshi.com/trade-api/v2"
FED_DECISION_SERIES = "KXFEDDECISION"

TAKER_RATE = Decimal("0.07")
FILL_FEE_PLACES = 6
MIN_ORDER_SIZE = Decimal("0.01")  # contract counts are fixed-point with two decimals
_ORDERBOOK_BATCH = 100
_CANDLES_PER_CALL = 4500  # the venue refuses a time range of more than 5000 periods

_STATUS = {"active": MarketStatus.OPEN, "open": MarketStatus.OPEN}
_SETTLED = {"determined", "finalized", "settled"}


class KalshiClient:
    def __init__(self, http: JsonHttp, base_url: str = DEFAULT_BASE) -> None:
        self._http = http
        self.base_url = base_url.rstrip("/")

    def series(self, ticker: str) -> dict[str, Any]:
        return self._http.get(f"{self.base_url}/series/{ticker}")["series"]

    def open_events(self, series_ticker: str) -> list[dict[str, Any]]:
        """Open events of a series, each with its markets nested."""
        events: list[dict[str, Any]] = []
        cursor = ""
        while True:
            params = {"series_ticker": series_ticker, "status": "open", "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = self._http.get(f"{self.base_url}/events", params)
            events.extend(page.get("events", []))
            cursor = page.get("cursor") or ""
            if not cursor:
                return events

    def series_list(self, *, category: str, tag: str) -> list[dict[str, Any]]:
        """Every series of a category that carries a tag, each with its fee type and multiplier."""
        return self._http.get(f"{self.base_url}/series", {"category": category, "tags": tag}).get("series") or []

    def series_fee_changes(self, *, series_ticker: str | None = None, show_historical: bool = False) -> list[dict[str, Any]]:
        """Changes to series' fee type or multiplier: the scheduled ones, or with ``show_historical`` the past ones too."""
        params: dict[str, Any] = {}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if show_historical:
            params["show_historical"] = "true"
        return self._http.get(f"{self.base_url}/series/fee_changes", params or None).get("series_fee_change_arr") or []

    def event_fee_changes(self) -> list[dict[str, Any]]:
        """Fee overrides of single events, exchange-wide. An event's override replaces its series' fee structure."""
        changes: list[dict[str, Any]] = []
        cursor = ""
        while True:
            params: dict[str, Any] = {"limit": 1000}
            if cursor:
                params["cursor"] = cursor
            page = self._http.get(f"{self.base_url}/events/fee_changes", params)
            changes.extend(page.get("event_fee_changes") or [])
            cursor = page.get("cursor") or ""
            if not cursor:
                return changes

    def orderbooks(self, tickers: Sequence[str], depth: int) -> dict[str, dict[str, Any]]:
        """Current books of several markets in one call per 100 tickers: ``{ticker: orderbook_fp}``."""
        books: dict[str, dict[str, Any]] = {}
        for start in range(0, len(tickers), _ORDERBOOK_BATCH):
            batch = tickers[start : start + _ORDERBOOK_BATCH]
            params = [("tickers", ticker) for ticker in batch] + [("depth", depth)]
            page = self._http.get(f"{self.base_url}/markets/orderbooks", params)
            for entry in page.get("orderbooks", []):
                books[entry["ticker"]] = entry.get("orderbook_fp") or {}
        return books

    def candlesticks(self, series_ticker: str, ticker: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """One-minute candlesticks of a market over ``[start, end]``, oldest first, as the venue returns them."""
        candles: list[dict[str, Any]] = []
        cursor, stop = int(start.timestamp()), int(end.timestamp())
        while cursor < stop:
            chunk_end = min(stop, cursor + _CANDLES_PER_CALL * 60)
            page = self._http.get(
                f"{self.base_url}/series/{series_ticker}/markets/{ticker}/candlesticks",
                {"start_ts": cursor, "end_ts": chunk_end, "period_interval": 1},
            )
            candles.extend(page.get("candlesticks") or [])
            cursor = chunk_end
        return candles


def fee_schedule(series: dict[str, Any], *, charge_step: Decimal) -> FeeSchedule | None:
    """The taker schedule of a series, or None when its structure is not one this adapter models."""
    fee_type = series.get("fee_type") or ""
    if not fee_type.startswith("quadratic"):
        return None  # "flat" follows a per-market table that the API does not expose
    multiplier = Decimal(str(series.get("fee_multiplier", 1)))
    return FeeSchedule(
        model="QUADRATIC",
        rate=TAKER_RATE * multiplier,
        fill_fee_places=FILL_FEE_PLACES,
        fill_fee_rounding="UP",
        order_charge_step=charge_step,
        version=f"kalshi-{fee_type}-x{multiplier}",
        source="Kalshi API series.fee_type and series.fee_multiplier; rounding per docs.kalshi.com/getting_started/fee_rounding",
        note=f"Taker fee 0.07 x multiplier x contracts x price x (1 - price); order rounded up to ${charge_step}.",
    )


def normalize_market(
    market: dict[str, Any], event: dict[str, Any], series: dict[str, Any], *, captured_at: datetime, charge_step: Decimal, base_url: str = DEFAULT_BASE
) -> NormalizedMarket:
    status = market.get("status", "")
    rules_text = "\n\n".join(part.strip() for part in (market.get("rules_primary"), market.get("rules_secondary")) if part and part.strip())
    sources = [f"{source.get('name')} ({source.get('url')})" for source in series.get("settlement_sources") or event.get("settlement_sources") or []]
    links = [link for link in (series.get("contract_terms_url"), f"{base_url.rstrip('/')}/markets/{market['ticker']}") if link]
    return NormalizedMarket(
        venue=Venue.KALSHI,
        external_id=market["ticker"],
        title=market["title"],
        status=_STATUS.get(status, MarketStatus.SETTLED if status in _SETTLED else MarketStatus.CLOSED),
        close_at=market["close_time"],
        observation_at=event.get("strike_date"),
        expected_payout_at=market.get("expected_expiration_time"),
        outcome_tokens={Outcome.YES: "yes", Outcome.NO: "no"},
        event_ref=market.get("event_ticker") or event.get("event_ticker"),
        event_title=event.get("title"),
        outcome_label=market.get("yes_sub_title") or market.get("subtitle"),
        quote_currency="USD",
        payout_per_contract=market.get("notional_value_dollars") or "1",
        fee_schedule=fee_schedule(series, charge_step=charge_step),
        data_origin=DataOrigin.LIVE,
        rules=MarketRules(
            captured_at=captured_at,
            raw_rules=rules_text,
            resolution_source="; ".join(sources) or None,
            source_links=links,
            data_origin=DataOrigin.LIVE,
            raw_payload={
                "rules_primary": market.get("rules_primary"),
                "rules_secondary": market.get("rules_secondary"),
                "contract_terms_url": series.get("contract_terms_url"),
            },
        ),
        raw_payload=market,
    )


def tick_size(market_payload: dict[str, Any]) -> Decimal:
    """The finest price step of a market (``price_ranges`` is the venue's source of truth)."""
    steps = [Decimal(band["step"]) for band in market_payload.get("price_ranges") or [] if band.get("step")]
    return min(steps) if steps else Decimal("0.01")


def _bids(levels: Sequence[Sequence[str]] | None, depth: int) -> list[tuple[Decimal, Decimal]]:
    """Resting bids as (price, size), best first, at most ``depth`` levels."""
    parsed = [(Decimal(price), Decimal(size)) for price, size in levels or []]
    usable = [(price, size) for price, size in parsed if 0 < price < 1 and size > 0]
    return sorted(usable, reverse=True)[:depth]


def book_snapshots(
    ticker: str, orderbook: dict[str, Any], *, tick: Decimal, captured_at: datetime, depth: int
) -> tuple[OrderBookSnapshot, OrderBookSnapshot]:
    """The YES and NO books of one market from a Kalshi ``orderbook_fp`` object."""
    yes_bids = _bids(orderbook.get("yes_dollars"), depth)
    no_bids = _bids(orderbook.get("no_dollars"), depth)

    def snapshot(outcome: Outcome, bids: list[tuple[Decimal, Decimal]], opposite_bids: list[tuple[Decimal, Decimal]]) -> OrderBookSnapshot:
        return OrderBookSnapshot(
            snapshot_id=uuid4(),
            venue=Venue.KALSHI,
            market_external_id=ticker,
            outcome=outcome,
            source_ts=None,  # the endpoint carries no timestamp
            captured_at=captured_at,
            bids=[{"price": price, "size": size} for price, size in bids],
            asks=[{"price": 1 - price, "size": size} for price, size in opposite_bids],
            tick_size=tick,
            min_size=MIN_ORDER_SIZE,
            quote_currency="USD",
            data_origin=DataOrigin.LIVE,
            raw_payload={"endpoint": "GET /markets/orderbooks", "levels_kept": depth, "asks": "rebuilt from the other side's bids at 1 - price"},
        )

    return snapshot(Outcome.YES, yes_bids, no_bids), snapshot(Outcome.NO, no_bids, yes_bids)


def _quote(side: dict[str, Any] | None, field: str) -> Decimal | None:
    """A candlestick price, or None when that side of the book was empty (the venue then reports 0 or 1)."""
    value = (side or {}).get(field)
    if value is None:
        return None
    price = Decimal(str(value))
    return price if 0 < price < 1 else None


def quote_bars(candles: Sequence[dict[str, Any]]) -> list[QuoteBar]:
    """Candlesticks as best-bid / best-ask bars, oldest first, one per minute."""
    bars: dict[int, QuoteBar] = {}  # consecutive requests can both return the minute they share
    for candle in candles:
        end = int(candle["end_period_ts"])
        bid, ask = candle.get("yes_bid"), candle.get("yes_ask")
        bars[end] = QuoteBar(
            end=datetime.fromtimestamp(end, tz=timezone.utc),
            bid_low=_quote(bid, "low_dollars"),
            bid_close=_quote(bid, "close_dollars"),
            ask_high=_quote(ask, "high_dollars"),
            ask_close=_quote(ask, "close_dollars"),
        )
    return [bars[end] for end in sorted(bars)]
