import asyncio
import json
import time
from pathlib import Path

import websockets
from websockets.exceptions import ConnectionClosed

from processing.message_handler import MessageHandler
from processing.normalizer import normalize_orderbook
from processing.validator import validate_orderbook
from processing.deduplicator import BookDeduplicator
from storage.database import Database


WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


# ============================================================
# MARKET CONFIGURATION
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parents[1]

WATCHLIST_PATH = (
    PROJECT_ROOT / "data" / "fed_markets_discovered.json"
)


def load_markets():

    if not WATCHLIST_PATH.is_file():

        raise FileNotFoundError(
            f"Market list not found: {WATCHLIST_PATH}"
        )

    with open(
        WATCHLIST_PATH,
        "r",
        encoding="utf-8",
    ) as file:

        market_list = json.load(file)

    if not isinstance(market_list, list):

        raise ValueError("Invalid market list format")

    markets = {}
    seen_tokens = set()

    for market in market_list:

        condition_id = market["condition_id"]
        yes_token_id = market["yes_token_id"]
        no_token_id = market["no_token_id"]

        if (
            not isinstance(condition_id, str)
            or not condition_id
        ):

            raise ValueError("Invalid condition ID")

        for token_id in (yes_token_id, no_token_id):

            if (
                not isinstance(token_id, str)
                or not token_id.isdigit()
            ):

                raise ValueError(
                    f"Invalid token ID: {token_id}"
                )

            if token_id in seen_tokens:

                raise ValueError(
                    f"Duplicate token ID: {token_id}"
                )

            seen_tokens.add(token_id)

        if condition_id in markets:

            raise ValueError(
                f"Duplicate market ID: {condition_id}"
            )

        markets[condition_id] = {
            yes_token_id: "YES",
            no_token_id: "NO",
        }

    if not markets:

        raise ValueError("Market list is empty")

    return markets


MARKETS = load_markets()


# ============================================================
# CONNECTION CONFIGURATION
# ============================================================

INITIAL_RECONNECT_DELAY = 1
MAX_RECONNECT_DELAY = 30

HEARTBEAT_INTERVAL = 10
HEARTBEAT_TIMEOUT = 30
SNAPSHOT_TIMEOUT = 120


class FeedRecoveryError(Exception):
    pass


# ============================================================
# HEARTBEAT
# ============================================================

async def heartbeat(websocket, health):

    while True:

        await asyncio.sleep(HEARTBEAT_INTERVAL)

        if (
            time.monotonic() - health["last_received"]
            > HEARTBEAT_TIMEOUT
        ):

            await websocket.close(
                code=1011,
                reason="Heartbeat timeout",
            )

            return

        await websocket.send("PING")


# ============================================================
# DATA QUALITY CONTROL
# ============================================================

def validate_records(records):

    for record in records:

        errors = validate_orderbook(record)

        if errors:

            print("DATA QUALITY CHECK: FAILED")

            for error in errors:

                print(f"Error: {error}")

            raise FeedRecoveryError(
                f"Invalid order book: {errors}"
            )


# ============================================================
# MAIN WEBSOCKET COLLECTOR
# ============================================================

async def collect_orderbook():

    handler = MessageHandler(markets=MARKETS)

    deduplicator = BookDeduplicator()

    db = Database()

    total_inserted = 0
    connection_attempts = 0
    successful_connections = 0

    reconnect_delay = INITIAL_RECONNECT_DELAY

    asset_ids = list(handler.books.keys())

    subscription = {
        "assets_ids": asset_ids,
        "type": "market",
    }

    print("Database connected.")
    print("Database engine:", db.engine.dialect.name)

    print(
        "Database:",
        db.engine.url.render_as_string(
            hide_password=True
        ),
    )

    print("Markets configured:", len(MARKETS))
    print("Tokens configured:", len(asset_ids))

    try:

        db.log_event(
            "start",
            json.dumps({
                "n_markets": len(MARKETS),
                "n_tokens": len(asset_ids),
            }),
        )

        while True:

            handler.reset()
            deduplicator.reset()

            ready_markets = set()

            connection_attempts += 1

            heartbeat_task = None
            connected = False
            recovery_reason = None

            print("\n" + "=" * 60)

            print(
                f"Connection attempt: {connection_attempts}"
            )

            print("Connecting to Polymarket WebSocket...")

            try:

                async with websockets.connect(
                    WS_URL,
                    open_timeout=20,
                    max_size=10 * 1024 * 1024,
                ) as websocket:

                    connected = True
                    successful_connections += 1

                    connection_started = time.monotonic()

                    health = {
                        "last_received": time.monotonic(),
                    }

                    print("WebSocket connected.")

                    db.log_event(
                        "connect",
                        json.dumps({
                            "url": WS_URL,
                            "attempt": connection_attempts,
                            "n_markets": len(MARKETS),
                            "n_tokens": len(asset_ids),
                        }),
                    )

                    await websocket.send(
                        json.dumps(subscription)
                    )

                    subscription_started = time.monotonic()

                    print("Subscription sent.")
                    print("Subscribed markets:", len(MARKETS))
                    print("Subscribed tokens:", len(asset_ids))
                    print("Waiting for fresh snapshots...")

                    heartbeat_task = asyncio.create_task(
                        heartbeat(websocket, health)
                    )

                    try:

                        while True:

                            if heartbeat_task.done():

                                heartbeat_task.result()

                            # Wait for all initial snapshots.

                            if len(ready_markets) < len(MARKETS):

                                remaining = (
                                    SNAPSHOT_TIMEOUT
                                    - (
                                        time.monotonic()
                                        - subscription_started
                                    )
                                )

                                if remaining <= 0:

                                    missing = (
                                        set(MARKETS)
                                        - ready_markets
                                    )

                                    raise FeedRecoveryError(
                                        f"Snapshot timeout: {missing}"
                                    )

                                receive_timeout = min(
                                    HEARTBEAT_TIMEOUT,
                                    remaining,
                                )

                            else:

                                receive_timeout = (
                                    HEARTBEAT_TIMEOUT
                                )

                            # Receive WebSocket message.

                            message = await asyncio.wait_for(
                                websocket.recv(),
                                timeout=receive_timeout,
                            )

                            recv_ts_ms = (
                                time.time_ns() // 1_000_000
                            )

                            health["last_received"] = (
                                time.monotonic()
                            )

                            if message == "PONG":

                                continue

                            # Reconstruct orderbooks.

                            try:

                                payload = json.loads(message)

                                updated_books = (
                                    handler.handle_message(
                                        payload,
                                        recv_ts_ms,
                                    )
                                )

                                validate_records([
                                    normalize_orderbook(book)
                                    for book in updated_books
                                ])

                            except (
                                ValueError,
                                RuntimeError,
                                KeyError,
                                TypeError,
                                ArithmeticError,
                            ) as error:

                                raise FeedRecoveryError(
                                    f"Invalid feed message: {error}"
                                ) from error

                            current_ready = (
                                handler.get_ready_markets()
                            )

                            newly_ready = (
                                current_ready - ready_markets
                            )

                            records_by_asset = {}

                            # Process updates for markets that
                            # already have complete orderbooks.

                            for book in updated_books:

                                if book.market_id in ready_markets:

                                    records_by_asset[
                                        book.asset_id
                                    ] = normalize_orderbook(book)

                            # Store both initial orderbooks for
                            # each newly initialized market.

                            for market_id in newly_ready:

                                for book in handler.get_market_books(
                                    market_id
                                ):

                                    records_by_asset[
                                        book.asset_id
                                    ] = normalize_orderbook(book)

                            records = list(
                                records_by_asset.values()
                            )

                            # Validate normalized records.

                            validate_records(records)

                            # Deduplicate consecutive book states.

                            changed_records = []

                            for record in records:

                                processed_record = (
                                    deduplicator.process(record)
                                )

                                if processed_record is not None:

                                    changed_records.append(
                                        processed_record
                                    )

                            # Write changed orderbooks to SQL.

                            if changed_records:

                                try:

                                    inserted = db.insert_orderbooks(
                                        changed_records
                                    )

                                except Exception:

                                    deduplicator.reset()
                                    raise

                                total_inserted += inserted

                                for record in changed_records:

                                    print("=" * 60)

                                    print(
                                        "DATA QUALITY CHECK: PASSED"
                                    )

                                    print(
                                        "DEDUPLICATION: NEW BOOK STATE"
                                    )

                                    print(
                                        "DATABASE STORAGE: SUCCESS"
                                    )

                                    summary = {
                                        key: value
                                        for key, value in record.items()
                                        if key not in ("bids", "asks")
                                    }

                                    print(
                                        json.dumps(
                                            summary,
                                            indent=4,
                                            default=str,
                                        )
                                    )

                                    print(
                                        "Total rows inserted:",
                                        total_inserted,
                                    )

                            # Record initialization progress.

                            for market_id in newly_ready:

                                ready_markets.add(market_id)

                                db.log_event(
                                    "book_ready",
                                    json.dumps({
                                        "market_id": market_id,
                                        "n_ready_markets": len(
                                            ready_markets
                                        ),
                                        "n_total_markets": len(
                                            MARKETS
                                        ),
                                    }),
                                )

                                print(
                                    "MARKET ORDERBOOK READY:",
                                    market_id,
                                )

                                print(
                                    f"Markets ready: "
                                    f"{len(ready_markets)}/{len(MARKETS)}"
                                )

                                if len(ready_markets) == len(MARKETS):

                                    print(
                                        "ALL MARKET ORDERBOOKS READY"
                                    )

                                    db.log_event(
                                        "all_books_ready",
                                        json.dumps({
                                            "n_markets": len(MARKETS),
                                            "n_books": len(asset_ids),
                                        }),
                                    )

                            # Reset reconnect delay after
                            # a stable connection.

                            if (
                                len(ready_markets) == len(MARKETS)
                                and time.monotonic()
                                - connection_started >= 60
                            ):

                                reconnect_delay = (
                                    INITIAL_RECONNECT_DELAY
                                )

                    finally:

                        if heartbeat_task is not None:

                            heartbeat_task.cancel()

                            await asyncio.gather(
                                heartbeat_task,
                                return_exceptions=True,
                            )

            except asyncio.CancelledError:

                raise

            except (
                ConnectionClosed,
                OSError,
                TimeoutError,
                FeedRecoveryError,
            ) as error:

                recovery_reason = (
                    str(error) or type(error).__name__
                )

                print(
                    f"\nRECOVERABLE FEED ERROR: "
                    f"{recovery_reason}"
                )

                db.log_event(
                    "error",
                    recovery_reason,
                )

            finally:

                if connected:

                    db.log_event(
                        "disconnect",
                        recovery_reason
                        or "Collection session stopped",
                    )

                    print("WebSocket disconnected.")

                handler.reset()
                deduplicator.reset()

            # Automatic reconnection.

            print(
                f"Reconnecting in "
                f"{reconnect_delay} seconds..."
            )

            db.log_event(
                "reconnect",
                json.dumps({
                    "delay_seconds": reconnect_delay,
                    "reason": recovery_reason,
                    "next_attempt": connection_attempts + 1,
                }),
            )

            await asyncio.sleep(reconnect_delay)

            reconnect_delay = min(
                reconnect_delay * 2,
                MAX_RECONNECT_DELAY,
            )

    except asyncio.CancelledError:

        print("\nCollector stopping...")
        raise

    except Exception as error:

        print(f"\nFATAL COLLECTOR ERROR: {error}")

        try:

            db.log_event("error", str(error))

        except Exception as log_error:

            print(f"Unable to log error: {log_error}")

        raise

    finally:

        try:

            print("\nCOLLECTION STATISTICS")

            print(
                json.dumps({
                    "configured_markets": len(MARKETS),
                    "configured_tokens": len(asset_ids),
                    "connection_attempts": connection_attempts,
                    "successful_connections": successful_connections,
                    "total_inserted": total_inserted,
                }, indent=4)
            )

            print("\nDATABASE STATISTICS")

            print(
                json.dumps(
                    db.get_stats(),
                    indent=4,
                )
            )

            db.log_event(
                "stop",
                f"Collector stopped. Inserted "
                f"{total_inserted} rows.",
            )

        finally:

            handler.reset()
            deduplicator.reset()
            db.close()

            print("Database connection closed.")