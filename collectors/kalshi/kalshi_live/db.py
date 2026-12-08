"""SQL storage for the live recorders (REST polling and websocket). SQLite by default, any SQLAlchemy URL (e.g. Postgres) works.

Three tables (see docs/live_schema.md):
  orderbook_ticks  one row per (market, outcome) each time its book changes
  poll_rounds      one row per polling round (REST only), so "no row" can be told apart from "not polled"
  feed_events      start / stop / error / watchlist changes, for gap and failure analysis
"""
from sqlalchemy import (BigInteger, Column, Index, Integer, MetaData, Numeric, String, Table, Text,
                        create_engine, insert)

metadata = MetaData()

# Prices have 4 decimals, sizes 2. Numeric is exact on Postgres; SQLite stores it as REAL,
# so the exact values are also kept as strings inside the bids/asks JSON.
PRICE = Numeric(10, 4)
SIZE = Numeric(20, 2)

orderbook_ticks = Table(
    "orderbook_ticks", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("venue", String(16), nullable=False),          # KALSHI / POLYMARKET
    Column("market_id", String(128), nullable=False),     # Kalshi ticker
    Column("outcome", String(8), nullable=False),         # YES / NO
    Column("source", String(32), nullable=False),         # kalshi_rest / kalshi_ws (Polymarket: polymarket_ws)
    Column("round_ts_ms", BigInteger),                    # scheduled polling tick (UTC ms); joins poll_rounds
    Column("recv_ts_ms", BigInteger, nullable=False),     # when our server received this book (UTC ms)
    Column("source_ts_ms", BigInteger),                   # timestamp from the data source; Kalshi REST gives none
    Column("best_bid", PRICE),
    Column("best_bid_size", SIZE),
    Column("best_ask", PRICE),
    Column("best_ask_size", SIZE),
    Column("n_bid_levels", Integer, nullable=False),
    Column("n_ask_levels", Integer, nullable=False),
    Column("bids", Text, nullable=False),                 # JSON [["price","size"], ...] best first, exact strings
    Column("asks", Text, nullable=False),
    Column("book_hash", String(40), nullable=False),
)
Index("ix_ticks_market_time", orderbook_ticks.c.market_id, orderbook_ticks.c.outcome, orderbook_ticks.c.recv_ts_ms)

poll_rounds = Table(
    "poll_rounds", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("source", String(32), nullable=False),
    Column("round_ts_ms", BigInteger, nullable=False),    # scheduled tick
    Column("started_ms", BigInteger, nullable=False),
    Column("finished_ms", BigInteger, nullable=False),
    Column("n_markets", Integer, nullable=False),         # tickers requested
    Column("n_books", Integer, nullable=False),           # books returned
    Column("n_changed_rows", Integer, nullable=False),    # rows written to orderbook_ticks
    Column("n_requests", Integer, nullable=False),
    Column("skipped_ticks", Integer, nullable=False, default=0),  # ticks missed because the previous round ran late
    Column("error", Text),
)
Index("ix_rounds_time", poll_rounds.c.source, poll_rounds.c.round_ts_ms)

feed_events = Table(
    "feed_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts_ms", BigInteger, nullable=False),
    Column("source", String(32), nullable=False),
    Column("event", String(32), nullable=False),          # start / stop / error / watchlist_update; ws: connect / subscribed / disconnect / seq_gap
    Column("detail", Text),
)


class Store:
    def __init__(self, url: str):
        self.engine = create_engine(url, future=True)
        metadata.create_all(self.engine)

    def write_round(self, ticks: list, round_row: dict):
        """Ticks and their round in one transaction, so a crash never leaves half a round."""
        with self.engine.begin() as conn:
            if ticks:
                conn.execute(insert(orderbook_ticks), ticks)
            conn.execute(insert(poll_rounds), [round_row])

    def write_ticks(self, ticks: list):
        """Rows from a push feed (no polling round)."""
        if ticks:
            with self.engine.begin() as conn:
                conn.execute(insert(orderbook_ticks), ticks)

    def event(self, ts_ms: int, source: str, event: str, detail: str | None = None):
        with self.engine.begin() as conn:
            conn.execute(insert(feed_events), [{"ts_ms": ts_ms, "source": source, "event": event, "detail": detail}])
