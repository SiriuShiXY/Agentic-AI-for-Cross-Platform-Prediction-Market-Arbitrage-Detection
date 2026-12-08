"""Kalshi's order books over its authenticated WebSocket, kept in memory for the Live page.

The public REST endpoint can only be asked for a snapshot; the WebSocket sends one
``orderbook_snapshot`` per market on subscribe and then one ``orderbook_delta`` per change. It
needs a Kalshi API key (key ID + private key). Only market data is read: this module never calls
an order endpoint.

Credentials come from the environment, never from the repository:

    KALSHI_API_KEY_ID        the key's ID
    KALSHI_PRIVATE_KEY_PATH  path to the private key file (PEM), or
    KALSHI_PRIVATE_KEY       the PEM itself, on one line with \\n for the line breaks

Without them nothing connects and the caller keeps reading REST. With them, ``KalshiStream``
holds one connection in a background thread, applies the deltas in ``seq`` order, and serves the
books in the same ``orderbook_fp`` shape as ``GET /markets/orderbooks``, so ``kalshi.book_snapshots``
reads both the same way. A missing ``seq`` means a lost message: the books are dropped and the
stream reconnects for fresh snapshots. While it is not connected, or before every requested market
has had its snapshot, ``books_for`` returns None and the caller falls back to REST.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
_SIGNED_PATH = "/trade-api/ws/v2"  # Kalshi signs timestamp + "GET" + this path


@dataclass(frozen=True)
class Credentials:
    key_id: str
    private_key: Any  # a cryptography private key (Ed25519 or RSA)

    def __repr__(self) -> str:  # never print the key
        return f"Credentials(key_id={self.key_id!r})"


def credentials_from_env(environ: Mapping[str, str] | None = None) -> tuple[Credentials | None, str | None]:
    """The key from the environment, or None and the reason why not (the reason never holds key material)."""
    env = os.environ if environ is None else environ
    key_id = (env.get("KALSHI_API_KEY_ID") or "").strip()
    pem_text = (env.get("KALSHI_PRIVATE_KEY") or "").strip()
    path = (env.get("KALSHI_PRIVATE_KEY_PATH") or "").strip()
    if not key_id:
        return None, "no Kalshi API key configured (KALSHI_API_KEY_ID)"
    if pem_text:
        pem = pem_text.replace("\\n", "\n").encode()
    elif path:
        try:
            pem = Path(path).read_bytes()
        except OSError as error:
            return None, f"Kalshi private key file could not be read ({type(error).__name__})"
    else:
        return None, "no Kalshi private key configured (KALSHI_PRIVATE_KEY_PATH or KALSHI_PRIVATE_KEY)"
    try:
        from cryptography.hazmat.primitives import serialization

        private_key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError) as error:
        return None, f"Kalshi private key could not be loaded ({type(error).__name__})"
    return Credentials(key_id, private_key), None


def auth_headers(credentials: Credentials, ts_ms: int | None = None) -> dict[str, str]:
    """Kalshi's signed headers. Ed25519 keys sign the text directly; RSA keys use RSA-PSS with
    SHA-256 and salt length = digest length (docs.kalshi.com, API keys)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

    ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
    text = (ts + "GET" + _SIGNED_PATH).encode()
    key = credentials.private_key
    if isinstance(key, ed25519.Ed25519PrivateKey):
        signature = key.sign(text)
    elif isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(text, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    else:
        raise TypeError(f"unsupported key type: {type(key).__name__}")
    return {
        "KALSHI-ACCESS-KEY": credentials.key_id,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
        "KALSHI-ACCESS-TIMESTAMP": ts,
    }


# ------------------------------------------------------------------------------------------
# Book state
# ------------------------------------------------------------------------------------------


class Resync(Exception):
    """The books in memory can no longer be trusted (a lost, out-of-order or malformed message)."""


class LiveBook:
    """Resting bids per side as {price: size}. Kalshi books are bids only: a NO bid at p is a YES ask at 1 - p."""

    def __init__(self, yes: dict[Decimal, Decimal] | None = None, no: dict[Decimal, Decimal] | None = None) -> None:
        self.sides = {"yes": dict(yes or {}), "no": dict(no or {})}

    @classmethod
    def from_snapshot(cls, msg: Mapping[str, Any]) -> LiveBook:
        def side(raw: Iterable[Iterable[str]] | None) -> dict[Decimal, Decimal]:
            levels = {}
            for price, size in raw or []:
                price, size = Decimal(price), Decimal(size)
                if size > 0:
                    levels[price] = size
            return levels

        # A side with no bids is left out of the snapshot.
        try:
            return cls(side(msg.get("yes_dollars_fp")), side(msg.get("no_dollars_fp")))
        except (InvalidOperation, ValueError, TypeError) as error:
            raise Resync(f"bad snapshot: {error}") from error

    def apply_delta(self, msg: Mapping[str, Any]) -> None:
        try:
            levels = self.sides[msg["side"]]
            price, change = Decimal(msg["price_dollars"]), Decimal(msg["delta_fp"])
        except (KeyError, InvalidOperation, TypeError) as error:
            raise Resync(f"bad delta: {error}") from error
        size = levels.get(price, Decimal(0)) + change
        if size > 0:
            levels[price] = size
        else:
            levels.pop(price, None)
            if size < 0:
                raise Resync(f"negative size {size} at {price} {msg['side']}")

    def as_orderbook(self) -> dict[str, list[list[str]]]:
        """The ``orderbook_fp`` shape of the REST endpoint: ``yes_dollars`` / ``no_dollars`` as [price, size] strings."""
        return {f"{side}_dollars": [[str(price), str(size)] for price, size in sorted(levels.items())] for side, levels in self.sides.items()}


class BookFeed:
    """Applies one connection's messages to its books. Returns the ticker a message changed, if any."""

    def __init__(self) -> None:
        self.books: dict[str, LiveBook] = {}
        self._last_seq: dict[Any, int] = {}

    def handle(self, raw: Mapping[str, Any]) -> str | None:
        kind = raw.get("type")
        if kind not in ("orderbook_snapshot", "orderbook_delta"):
            return None
        sid, seq = raw.get("sid"), raw.get("seq")
        if seq is not None:
            previous = self._last_seq.get(sid)
            if previous is not None and seq != previous + 1:
                raise Resync(f"seq gap on sid {sid}: expected {previous + 1}, got {seq}")
            self._last_seq[sid] = seq
        msg = raw.get("msg") or {}
        ticker = msg.get("market_ticker")
        if not ticker:
            raise Resync(f"{kind} without a market ticker")
        if kind == "orderbook_snapshot":
            self.books[ticker] = LiveBook.from_snapshot(msg)
        else:
            if ticker not in self.books:
                raise Resync(f"delta before snapshot: {ticker}")
            self.books[ticker].apply_delta(msg)
        return ticker


# ------------------------------------------------------------------------------------------
# The connection
# ------------------------------------------------------------------------------------------


class KalshiStream:
    """One WebSocket connection in a daemon thread, subscribed to the markets last asked for.

    ``books_for(tickers)`` is the whole interface: it records which markets are wanted (a change
    makes the thread reconnect with the new list, with fresh snapshots), starts the thread on the
    first call, and returns the current books only when every one of them can be trusted.
    """

    def __init__(
        self,
        credentials: Credentials,
        url: str = DEFAULT_WS_URL,
        *,
        connect: Callable[..., Any] | None = None,
        max_backoff_s: float = 30.0,
        log: Callable[[str], None] = print,
    ) -> None:
        self._credentials = credentials
        self._url = url
        self._connect = connect
        self._max_backoff_s = max_backoff_s
        self._log = log
        self._lock = threading.Lock()
        self._wanted: frozenset[str] = frozenset()
        self._wanted_changed = threading.Event()
        self._subscribed: frozenset[str] = frozenset()
        self._feed: BookFeed | None = None  # the live connection's books; None while not connected
        self._problem: str | None = "connecting"
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.stats = {"connects": 0, "messages": 0, "resyncs": 0, "errors": 0}

    # -- the caller's side ------------------------------------------------------------------

    def books_for(self, tickers: Iterable[str]) -> dict[str, dict[str, list[list[str]]]] | None:
        """Each ticker's book in ``orderbook_fp`` shape, or None while any of them cannot be trusted."""
        wanted = frozenset(tickers)
        with self._lock:
            if wanted != self._wanted:
                self._wanted = wanted
                self._wanted_changed.set()
            if self._thread is None:
                self._thread = threading.Thread(target=self._thread_main, name="kalshi-ws", daemon=True)
                self._thread.start()
            feed = self._feed
            if feed is None or self._subscribed != wanted or any(ticker not in feed.books for ticker in wanted):
                return None
            return {ticker: feed.books[ticker].as_orderbook() for ticker in wanted}

    def status(self) -> str:
        """Why ``books_for`` returned None, in a few words, or "streaming"."""
        with self._lock:
            if self._feed is not None:
                missing = sum(ticker not in self._feed.books for ticker in self._wanted)
                if self._subscribed != self._wanted:
                    return "websocket resubscribing"
                return f"websocket waiting for {missing} snapshot(s)" if missing else "streaming"
            return f"websocket {self._problem}" if self._problem else "websocket connecting"

    def stop(self) -> None:
        self._stop.set()
        self._wanted_changed.set()

    # -- the thread's side ------------------------------------------------------------------

    def _thread_main(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            with self._lock:
                wanted = self._wanted
                self._wanted_changed.clear()
            if not wanted:
                await asyncio.to_thread(self._wanted_changed.wait, 1.0)
                continue
            try:
                reason = await self._session(wanted)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # a refused handshake, a dropped connection, a timeout
                failures += 1
                self.stats["errors"] += 1
                reason = f"{type(error).__name__}: {error}"[:300]
            with self._lock:
                self._feed = None
                self._subscribed = frozenset()
                self._problem = f"reconnecting after {reason}" if failures else "reconnecting"
            self._log(f"kalshi websocket: session ended ({reason})")
            if failures:
                delay = min(2 ** (failures - 1), self._max_backoff_s) + random.random()
                await asyncio.to_thread(self._stop.wait, delay)

    async def _session(self, wanted: frozenset[str]) -> str:
        connect = self._connect
        if connect is None:
            import websockets

            connect = websockets.connect
        feed = BookFeed()
        async with connect(
            self._url, additional_headers=auth_headers(self._credentials), open_timeout=10, ping_interval=10, ping_timeout=10
        ) as ws:
            self.stats["connects"] += 1
            tickers = sorted(wanted)
            await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": tickers}}))
            with self._lock:
                self._feed, self._subscribed, self._problem = feed, wanted, None
            self._log(f"kalshi websocket: connected, {len(tickers)} markets")
            while not self._stop.is_set():
                if self._wanted_changed.is_set():
                    return "markets changed"
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                self.stats["messages"] += 1
                message = json.loads(raw)
                if message.get("type") == "error":
                    self.stats["errors"] += 1
                    self._log(f"kalshi websocket: server error {json.dumps(message)[:300]}")
                    continue
                with self._lock:
                    try:
                        feed.handle(message)
                    except Resync as error:
                        self.stats["resyncs"] += 1
                        return f"resync: {error}"
            return "stopped"
