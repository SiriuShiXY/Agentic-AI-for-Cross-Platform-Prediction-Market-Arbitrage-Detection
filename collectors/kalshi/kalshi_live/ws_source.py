"""Record Kalshi order books tick by tick over the authenticated WebSocket.

Needs a Kalshi API key (key ID + private key); only market data is read, nothing is traded.
On connect Kalshi sends one `orderbook_snapshot` per market, then one `orderbook_delta` per change
(price level, side, signed size change, exchange timestamp `ts_ms`, and a per-subscription `seq`).
We keep each book in memory, apply the deltas in `seq` order, and after every message write the
changed book in exactly the same row format as the REST recorder (`book.outcome_rows`), with
source = "kalshi_ws", round_ts_ms = NULL and source_ts_ms = Kalshi's timestamp.

A missing `seq` means a lost message: the book can no longer be trusted, so we log `seq_gap`,
reconnect and start again from fresh snapshots. Disconnects and reconnects are logged in
feed_events; poll_rounds is not used by this source.
"""
import asyncio
import base64
import json
import random
import signal
import time
from decimal import Decimal, InvalidOperation

from .book import outcome_rows

SOURCE = "kalshi_ws"
WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------- authentication

def load_private_key(pem: bytes):
    from cryptography.hazmat.primitives import serialization
    return serialization.load_pem_private_key(pem, password=None)


def auth_headers(key_id: str, private_key, ts_ms: int | None = None) -> dict:
    """Kalshi signs timestamp + "GET" + path. Ed25519 keys sign the text directly; RSA keys use
    RSA-PSS with SHA-256 and salt length = digest length (docs.kalshi.com, API keys page)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

    ts = str(ts_ms if ts_ms is not None else now_ms())
    text = (ts + "GET" + WS_PATH).encode()
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        sig = private_key.sign(text)
    elif isinstance(private_key, rsa.RSAPrivateKey):
        sig = private_key.sign(text, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    else:
        raise TypeError(f"unsupported key type: {type(private_key).__name__}")
    return {"KALSHI-ACCESS-KEY": key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts}


# ---------------------------------------------------------------- order book state

class Resync(Exception):
    """The in-memory books can no longer be trusted (lost or out-of-order message)."""


class LiveBook:
    """Bids per side as {Decimal price: Decimal size}. Kalshi books are bids only (see book.py)."""

    def __init__(self, yes=None, no=None):
        self.sides = {"yes": dict(yes or {}), "no": dict(no or {})}

    @classmethod
    def from_snapshot(cls, msg: dict) -> "LiveBook":
        def side(raw):
            out = {}
            for p, q in raw or []:
                p, q = Decimal(p), Decimal(q)
                if q > 0:
                    out[p] = q
            return out
        # A side with no bids is absent from the snapshot.
        return cls(side(msg.get("yes_dollars_fp")), side(msg.get("no_dollars_fp")))

    def apply_delta(self, msg: dict):
        try:
            side = self.sides[msg["side"]]
            p, d = Decimal(msg["price_dollars"]), Decimal(msg["delta_fp"])
        except (KeyError, InvalidOperation) as e:
            raise Resync(f"bad delta: {e}") from e
        q = side.get(p, Decimal(0)) + d
        if q > 0:
            side[p] = q
        else:
            side.pop(p, None)  # level emptied (a negative result would also mean we drifted)
            if q < 0:
                raise Resync(f"negative size {q} at {p} {msg['side']}")

    def as_orderbook(self) -> dict:
        """Same shape as the REST orderbook_fp, so outcome_rows gives identical rows."""
        return {f"{s}_dollars": [[str(p), str(q)] for p, q in sorted(lv.items())] for s, lv in self.sides.items()}


class FeedState:
    """Turns WebSocket messages into changed rows. One instance per connection; `last_hashes` is
    shared across reconnects so an unchanged book is not written again after a resubscribe."""

    def __init__(self, last_hashes: dict):
        self.books = {}
        self.last_seq = {}           # sid -> last seq seen
        self.last_hashes = last_hashes

    def _check_seq(self, raw):
        sid, seq = raw.get("sid"), raw.get("seq")
        if seq is None:
            return
        prev = self.last_seq.get(sid)
        if prev is not None and seq != prev + 1:
            raise Resync(json.dumps({"sid": sid, "expected": prev + 1, "got": seq}))
        self.last_seq[sid] = seq

    def handle(self, raw: dict, recv_ts_ms: int) -> list:
        typ = raw.get("type")
        if typ not in ("orderbook_snapshot", "orderbook_delta"):
            return []
        self._check_seq(raw)
        msg = raw["msg"]
        ticker = msg["market_ticker"]
        if typ == "orderbook_snapshot":
            self.books[ticker] = LiveBook.from_snapshot(msg)
            source_ts = raw.get("sending_ts_ms")  # snapshots carry only the send time
        else:
            if ticker not in self.books:
                raise Resync(f"delta before snapshot: {ticker}")
            self.books[ticker].apply_delta(msg)
            source_ts = msg.get("ts_ms") or raw.get("sending_ts_ms")
        rows = []
        for row in outcome_rows(ticker, self.books[ticker].as_orderbook(), source=SOURCE,
                                round_ts_ms=None, recv_ts_ms=recv_ts_ms, source_ts_ms=source_ts):
            key = (row["market_id"], row["outcome"])
            if self.last_hashes.get(key) != row["book_hash"]:
                self.last_hashes[key] = row["book_hash"]
                rows.append(row)
        return rows


# ---------------------------------------------------------------- recorder

class WsRecorder:
    def __init__(self, store, tickers, key_id, private_key, url=WS_URL, connect=None,
                 watchlist_fn=None, refresh_s=1800.0, log=print, max_backoff_s=30.0):
        self.store = store
        self.tickers = sorted(set(tickers))
        self.key_id = key_id
        self.private_key = private_key
        self.url = url
        self.connect = connect
        self.watchlist_fn = watchlist_fn
        self.refresh_ms = int(refresh_s * 1000)
        self.log = log
        self.max_backoff_s = max_backoff_s
        self.last_hashes = {}
        self.stop_event = None
        self._connected = False
        self.stats = {"messages": 0, "rows": 0, "errors": 0, "connects": 0, "seq_gaps": 0}

    def _event(self, event, detail=None):
        if isinstance(detail, dict):
            detail = json.dumps(detail)
        self.store.event(now_ms(), SOURCE, event, detail)

    async def _refresh_watchlist(self) -> bool:
        """Returns True when the market list changed (the caller then resubscribes).

        The listing makes several REST calls; they run in a worker thread so the websocket keeps
        being read meanwhile (otherwise messages queue up and look late)."""
        try:
            fresh = sorted(set(await asyncio.to_thread(self.watchlist_fn)))
        except Exception as e:
            self.stats["errors"] += 1
            self._event("error", f"watchlist refresh failed: {type(e).__name__}: {e}"[:500])
            return False
        added, removed = sorted(set(fresh) - set(self.tickers)), sorted(set(self.tickers) - set(fresh))
        if not (added or removed) or not fresh:
            return False
        self.tickers = fresh
        self._event("watchlist_update", {"added": added, "removed": removed, "n": len(fresh)})
        self.log(f"watchlist: +{len(added)} -{len(removed)} -> {len(fresh)} markets")
        return True

    async def _session(self, end_ms):
        """One connection. Returns the reason it ended; raises on connection errors."""
        connect = self.connect
        if connect is None:
            import websockets
            connect = websockets.connect
        state = FeedState(self.last_hashes)
        async with connect(self.url, additional_headers=auth_headers(self.key_id, self.private_key),
                           open_timeout=10, ping_interval=10, ping_timeout=10) as ws:
            self.stats["connects"] += 1
            self._connected = True
            self._event("connect", {"n_markets": len(self.tickers)})
            self.log(f"connected, subscribing to {len(self.tickers)} markets")
            await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                "channels": ["orderbook_delta"], "market_tickers": self.tickers}}))
            last_refresh = now_ms()
            while not self.stop_event.is_set():
                left = None if end_ms is None else (end_ms - now_ms()) / 1000
                if left is not None and left <= 0:
                    return "duration reached"
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=min(1.0, left) if left else 1.0)
                except asyncio.TimeoutError:
                    raw = None
                if raw is not None:
                    recv = now_ms()
                    self.stats["messages"] += 1
                    msg = json.loads(raw)
                    typ = msg.get("type")
                    if typ == "subscribed":
                        self._event("subscribed", msg.get("msg"))
                    elif typ == "error":
                        self.stats["errors"] += 1
                        self._event("error", json.dumps(msg)[:500])
                        self.log(f"server error: {msg}")
                    else:
                        try:
                            rows = state.handle(msg, recv)
                        except Resync as e:
                            self.stats["seq_gaps"] += 1
                            self._event("seq_gap", str(e))
                            self.log(f"resync: {e}")
                            return "seq_gap"
                        if rows:
                            self.store.write_ticks(rows)
                            self.stats["rows"] += len(rows)
                if self.watchlist_fn and now_ms() - last_refresh >= self.refresh_ms:
                    last_refresh = now_ms()
                    if await self._refresh_watchlist():
                        return "watchlist changed"  # reconnect with the new list and fresh snapshots
            return "stopped"

    async def _run(self, duration_s):
        self.stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        start = now_ms()
        end = start + int(duration_s * 1000) if duration_s else None
        self._event("start", {"n_markets": len(self.tickers), "duration_s": duration_s})
        self.log(f"recording {len(self.tickers)} markets over the websocket"
                 + (f" for {duration_s:g} s" if duration_s else " until stopped"))
        failures = 0
        try:
            while not self.stop_event.is_set() and (end is None or now_ms() < end):
                reason, self._connected = None, False
                try:
                    reason = await self._session(end)
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    failures += 1
                    self.stats["errors"] += 1
                    reason = f"{type(e).__name__}: {e}"[:500]
                    self._event("error", reason)
                    self.log(f"connection error: {reason}")
                if self._connected:
                    self._event("disconnect", reason)
                if reason in ("duration reached", "stopped") or self.stop_event.is_set():
                    break
                if failures:
                    delay = min(2 ** (failures - 1), self.max_backoff_s) + random.random()
                    self.log(f"reconnecting in {delay:.1f} s")
                    try:
                        await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._event("stop", self.stats)
            self.log(f"stopped: {self.stats}")
        return dict(self.stats)

    def run(self, duration_s=None):
        return asyncio.run(self._run(duration_s))
