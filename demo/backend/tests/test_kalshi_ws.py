"""Kalshi's WebSocket books for the Live page: credentials, signing, book state, the stream, the fallback.

The messages in samples/kalshi_ws_messages.json were recorded from Kalshi's WebSocket on 2026-12-04
(three Fed markets: one subscribe answer, three snapshots, nine deltas). No test opens a connection.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from arbscan.api import ticker
from arbscan.api.schemas import KalshiBooksOut
from arbscan.venues import kalshi, kalshi_ws

MESSAGES = json.loads((Path(__file__).parent / "samples" / "kalshi_ws_messages.json").read_text(encoding="utf-8"))
TICKERS = sorted({m["msg"]["market_ticker"] for m in MESSAGES if m["type"] == "orderbook_snapshot"})
T4 = "KXFED-27MAR-T4.00"


def _pem(key: ed25519.Ed25519PrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _credentials() -> kalshi_ws.Credentials:
    return kalshi_ws.Credentials("test-key-id", ed25519.Ed25519PrivateKey.generate())


# -- credentials and signing ---------------------------------------------------------------


def test_no_key_id_means_no_stream():
    credentials, problem = kalshi_ws.credentials_from_env({})
    assert credentials is None and "KALSHI_API_KEY_ID" in problem


def test_key_from_a_one_line_pem_or_a_file(tmp_path):
    key = ed25519.Ed25519PrivateKey.generate()
    one_line = _pem(key).decode().strip().replace("\n", "\\n")
    credentials, problem = kalshi_ws.credentials_from_env({"KALSHI_API_KEY_ID": "id-1", "KALSHI_PRIVATE_KEY": one_line})
    assert problem is None and credentials.key_id == "id-1"

    path = tmp_path / "key.pem"
    path.write_bytes(_pem(key))
    credentials, problem = kalshi_ws.credentials_from_env({"KALSHI_API_KEY_ID": "id-1", "KALSHI_PRIVATE_KEY_PATH": str(path)})
    assert problem is None and credentials.private_key.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()
    assert "PRIVATE" not in repr(credentials)


def test_unreadable_or_broken_key_is_reported_without_its_content(tmp_path):
    _, problem = kalshi_ws.credentials_from_env({"KALSHI_API_KEY_ID": "id", "KALSHI_PRIVATE_KEY_PATH": str(tmp_path / "missing.pem")})
    assert "could not be read" in problem
    _, problem = kalshi_ws.credentials_from_env({"KALSHI_API_KEY_ID": "id", "KALSHI_PRIVATE_KEY": "not-a-secret-but-not-a-pem"})
    assert "could not be loaded" in problem and "not-a-secret" not in problem
    _, problem = kalshi_ws.credentials_from_env({"KALSHI_API_KEY_ID": "id"})
    assert "private key" in problem


def test_signature_verifies_over_timestamp_get_and_path():
    credentials = _credentials()
    headers = kalshi_ws.auth_headers(credentials, ts_ms=1_796_405_368_839)
    assert headers["KALSHI-ACCESS-KEY"] == "test-key-id" and headers["KALSHI-ACCESS-TIMESTAMP"] == "1796405368839"
    credentials.private_key.public_key().verify(base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]), b"1796405368839GET/trade-api/ws/v2")


# -- book state ----------------------------------------------------------------------------


def _replay(messages):
    feed = kalshi_ws.BookFeed()
    for message in messages:
        feed.handle(message)
    return feed


def test_recorded_messages_give_the_book_the_rest_adapter_reads():
    feed = _replay(MESSAGES)
    assert sorted(feed.books) == TICKERS
    yes_bids = dict(feed.books[T4].sides["yes"])
    # The nine deltas: 0.83 +600 -600, 0.89 -200, 0.90 +200 -200, 0.91 +200 -200, 0.85 +600.
    assert Decimal("0.83") not in yes_bids and Decimal("0.90") not in yes_bids and Decimal("0.91") not in yes_bids
    snapshot = next(m for m in MESSAGES if m["type"] == "orderbook_snapshot" and m["msg"]["market_ticker"] == T4)
    before = {Decimal(p): Decimal(q) for p, q in snapshot["msg"]["yes_dollars_fp"]}
    assert yes_bids[Decimal("0.85")] == before[Decimal("0.85")] + 600
    assert Decimal("0.89") not in yes_bids and before[Decimal("0.89")] == 200

    # The same shape as GET /markets/orderbooks, so the REST adapter turns it into the YES book unchanged.
    yes, _ = kalshi.book_snapshots(T4, feed.books[T4].as_orderbook(), tick=Decimal("0.01"), captured_at=ticker.datetime.now(ticker.timezone.utc), depth=12)
    assert yes.bids[0].price == max(yes_bids)
    no_best = max(Decimal(p) for p in feed.books[T4].sides["no"])
    assert yes.asks[0].price == 1 - no_best


def test_a_lost_message_or_a_delta_before_its_snapshot_forces_a_resync():
    with pytest.raises(kalshi_ws.Resync, match="seq gap"):
        _replay(MESSAGES[:4] + MESSAGES[5:])
    with pytest.raises(kalshi_ws.Resync, match="before snapshot"):
        _replay([MESSAGES[0], MESSAGES[4]])
    with pytest.raises(kalshi_ws.Resync, match="negative size"):
        _replay(MESSAGES[:4] + [{**MESSAGES[4], "msg": {**MESSAGES[4]["msg"], "delta_fp": "-999999999.00"}}])


# -- the stream ----------------------------------------------------------------------------


class FakeSocket:
    def __init__(self, messages):
        self.queue = list(messages)
        self.sent = []

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        while not self.queue:
            await asyncio.sleep(0.01)
        return json.dumps(self.queue.pop(0))


class FakeConnect:
    """Each connection gets the next list of messages; the headers it was given are kept."""

    def __init__(self, *sessions):
        self.sessions = list(sessions)
        self.sockets: list[FakeSocket] = []
        self.headers = []

    def __call__(self, url, **kwargs):
        self.headers.append(kwargs["additional_headers"])
        socket = FakeSocket(self.sessions.pop(0) if self.sessions else [])
        self.sockets.append(socket)

        @asynccontextmanager
        async def session():
            yield socket

        return session()


def _wait_for(stream, tickers, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        books = stream.books_for(tickers)
        if books is not None:
            return books
        time.sleep(0.02)
    raise AssertionError(f"no books after {seconds} s: {stream.status()}")


def test_stream_subscribes_signs_and_serves_books_once_every_snapshot_is_in():
    connect = FakeConnect(MESSAGES)
    stream = kalshi_ws.KalshiStream(_credentials(), connect=connect, log=lambda _: None)
    try:
        assert stream.books_for(TICKERS) is None  # the first call only starts the thread
        books = _wait_for(stream, TICKERS)
        assert sorted(books) == TICKERS
        time.sleep(0.2)  # let the deltas in
        assert books_equal(stream.books_for(TICKERS)[T4], _replay(MESSAGES).books[T4].as_orderbook())
        assert connect.sockets[0].sent == [{"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": TICKERS}}]
        assert connect.headers[0]["KALSHI-ACCESS-KEY"] == "test-key-id"
        assert stream.status() == "streaming"
    finally:
        stream.stop()


def books_equal(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_stream_reconnects_with_fresh_snapshots_after_a_gap():
    with_gap = MESSAGES[:4] + MESSAGES[5:]
    connect = FakeConnect(with_gap, MESSAGES)
    stream = kalshi_ws.KalshiStream(_credentials(), connect=connect, log=lambda _: None)
    try:
        stream.books_for(TICKERS)
        _wait_for(stream, TICKERS)
        time.sleep(0.2)
        assert len(connect.sockets) == 2 and stream.stats["resyncs"] == 1
        assert books_equal(stream.books_for(TICKERS)[T4], _replay(MESSAGES).books[T4].as_orderbook())
    finally:
        stream.stop()


def test_stream_resubscribes_when_the_markets_change():
    fewer = [T4]
    second = [MESSAGES[0]] + [m for m in MESSAGES[1:] if m["msg"]["market_ticker"] == T4]
    second = [{**m, "seq": i} if "seq" in m else m for i, m in enumerate(second)]
    connect = FakeConnect(MESSAGES, second)
    stream = kalshi_ws.KalshiStream(_credentials(), connect=connect, log=lambda _: None)
    try:
        stream.books_for(TICKERS)
        _wait_for(stream, TICKERS)
        assert stream.books_for(fewer) is None  # the old subscription does not answer for the new list
        books = _wait_for(stream, fewer)
        assert list(books) == fewer and connect.sockets[1].sent[0]["params"]["market_tickers"] == fewer
    finally:
        stream.stop()


# -- the endpoint --------------------------------------------------------------------------


class StubStream:
    def __init__(self, books):
        self.books = books

    def books_for(self, tickers):
        return self.books

    def status(self):
        return "websocket connecting"


def test_endpoint_serves_the_stream_and_falls_back_to_rest(monkeypatch):
    rest = KalshiBooksOut(read_at=ticker.datetime.now(ticker.timezone.utc), took_ms=80, source="rest", books={})
    monkeypatch.setattr(ticker, "_read_rest", lambda session: rest)
    monkeypatch.setattr(ticker, "_cached_ticks", lambda session: {T4: Decimal("0.01")})

    monkeypatch.setattr(ticker, "_get_stream", lambda: None)
    monkeypatch.setattr(ticker, "_stream_problem", "no Kalshi API key configured (KALSHI_API_KEY_ID)")
    out = ticker.kalshi_books(None)
    assert out.source == "rest" and "KALSHI_API_KEY_ID" in out.note

    monkeypatch.setattr(ticker, "_get_stream", lambda: StubStream(None))
    out = ticker.kalshi_books(None)
    assert out.source == "rest" and out.note == "websocket connecting"

    feed = _replay(MESSAGES)
    monkeypatch.setattr(ticker, "_get_stream", lambda: StubStream({T4: feed.books[T4].as_orderbook()}))
    out = ticker.kalshi_books(None)
    assert out.source == "websocket" and out.took_ms == 0 and out.note is None
    assert out.books[T4].bids[0][0] == max(feed.books[T4].sides["yes"])
    assert out.books[T4].asks[0][0] == 1 - max(feed.books[T4].sides["no"])
