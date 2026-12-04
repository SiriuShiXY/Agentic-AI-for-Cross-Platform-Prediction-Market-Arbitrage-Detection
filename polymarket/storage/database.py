import os
import time
from pathlib import Path

from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    create_engine,
    insert,
    select,
    func,
    event
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DB_PATH = (
    PROJECT_ROOT / "data" / "polymarket_live_v2.sqlite"
)


metadata = MetaData()

PRICE = Numeric(10, 4)
SIZE = Numeric(20, 2)


# ==========================================================
# Table 1: Orderbook ticks
# ==========================================================

orderbook_ticks = Table(

    "orderbook_ticks",
    metadata,

    Column("id", Integer,
           primary_key=True, autoincrement=True),

    Column("venue", String(16), nullable=False),
    Column("market_id", String(128), nullable=False),
    Column("outcome", String(8), nullable=False),
    Column("source", String(32), nullable=False),

    Column("round_ts_ms", BigInteger),
    Column("recv_ts_ms", BigInteger, nullable=False),
    Column("source_ts_ms", BigInteger),

    Column("best_bid", PRICE),
    Column("best_bid_size", SIZE),
    Column("best_ask", PRICE),
    Column("best_ask_size", SIZE),

    Column("n_bid_levels", Integer, nullable=False),
    Column("n_ask_levels", Integer, nullable=False),

    Column("bids", Text, nullable=False),
    Column("asks", Text, nullable=False),

    Column("book_hash", String(40), nullable=False)

)


Index(

    "ix_ticks_market_time",

    orderbook_ticks.c.market_id,
    orderbook_ticks.c.outcome,
    orderbook_ticks.c.recv_ts_ms

)


# ==========================================================
# Table 2: Poll rounds
# ==========================================================

poll_rounds = Table(

    "poll_rounds",
    metadata,

    Column("id", Integer,
           primary_key=True, autoincrement=True),

    Column("source", String(32), nullable=False),

    Column("round_ts_ms", BigInteger, nullable=False),
    Column("started_ms", BigInteger, nullable=False),
    Column("finished_ms", BigInteger, nullable=False),

    Column("n_markets", Integer, nullable=False),
    Column("n_books", Integer, nullable=False),
    Column("n_changed_rows", Integer, nullable=False),
    Column("n_requests", Integer, nullable=False),

    Column("skipped_ticks", Integer,
           nullable=False, default=0),

    Column("error", Text)

)


Index(

    "ix_rounds_time",

    poll_rounds.c.source,
    poll_rounds.c.round_ts_ms

)


# ==========================================================
# Table 3: Feed events
# ==========================================================

feed_events = Table(

    "feed_events",
    metadata,

    Column("id", Integer,
           primary_key=True, autoincrement=True),

    Column("ts_ms", BigInteger, nullable=False),
    Column("source", String(32), nullable=False),
    Column("event", String(32), nullable=False),
    Column("detail", Text)

)


# ==========================================================
# Database interface
# ==========================================================

class Database:

    def __init__(self, db_path=DEFAULT_DB_PATH, url=None):

        self.db_path = Path(db_path).resolve()

        self.db_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self.url = (
            url
            or os.getenv("DATABASE_URL")
            or f"sqlite:///{self.db_path}"
        )

        self.engine = create_engine(
            self.url,
            future=True
        )

        # SQLite-specific configuration

        if self.engine.dialect.name == "sqlite":

            @event.listens_for(self.engine, "connect")
            def configure_sqlite(
                dbapi_connection,
                connection_record
            ):

                cursor = dbapi_connection.cursor()

                try:

                    cursor.execute(
                        "PRAGMA busy_timeout=30000"
                    )

                    cursor.execute(
                        "PRAGMA journal_mode=WAL"
                    )

                    cursor.execute(
                        "PRAGMA synchronous=FULL"
                    )

                finally:

                    cursor.close()

        metadata.create_all(self.engine)

    def insert_orderbooks(self, records):

        if not records:
            return 0

        with self.engine.begin() as conn:

            conn.execute(
                insert(orderbook_ticks),
                records
            )

        return len(records)

    def log_event(self, event, detail=None):

        ts_ms = time.time_ns() // 1_000_000

        with self.engine.begin() as conn:

            conn.execute(

                insert(feed_events),

                [{
                    "ts_ms": ts_ms,
                    "source": "polymarket_ws",
                    "event": event,
                    "detail": detail
                }]

            )

    def get_stats(self):

        stats = {}

        with self.engine.connect() as conn:

            for table in (
                orderbook_ticks,
                feed_events,
                poll_rounds
            ):

                count = conn.execute(

                    select(func.count())
                    .select_from(table)

                ).scalar_one()

                stats[table.name] = count

        return stats

    def close(self):

        self.engine.dispose()