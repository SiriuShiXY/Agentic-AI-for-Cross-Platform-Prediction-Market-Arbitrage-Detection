import asyncio
import base64
import json
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from sqlalchemy import select

from kalshi_live.book import outcome_rows
from kalshi_live.db import Store, feed_events, orderbook_ticks
from kalshi_live.report import summarize
from kalshi_live.ws_source import WS_PATH, FeedState, LiveBook, Resync, WsRecorder, auth_headers

FIX = Path(__file__).parent / "fixtures"


def real_messages():
    # Saved from the live websocket on 2026-12-04 12:29 ET: 3 snapshots then deltas (seq 1-12).
    return json.loads((FIX / "ws_messages.json").read_text())


def test_auth_headers_ed25519_and_rsa_verify():
    k = ed25519.Ed25519PrivateKey.generate()
    h = auth_headers("key-id", k, ts_ms=1700000000000)
    assert h["KALSHI-ACCESS-KEY"] == "key-id" and h["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"
    k.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), b"1700000000000GET" + WS_PATH.encode())
    r = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    h = auth_headers("key-id", r, ts_ms=1)
    r.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), b"1GET" + WS_PATH.encode(),
                          padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                          hashes.SHA256())


def test_snapshot_rows_match_rest_format_exactly():
    snap = next(m for m in real_messages() if m["msg"].get("market_ticker") == "KXFEDDECISION-26DEC-H25")
    book = LiveBook.from_snapshot(snap["msg"])
    rest_shape = {"yes_dollars": snap["msg"]["yes_dollars_fp"], "no_dollars": snap["msg"]["no_dollars_fp"]}
    ws_rows = outcome_rows("X", book.as_orderbook(), recv_ts_ms=1)
    rest_rows = outcome_rows("X", rest_shape, recv_ts_ms=1)
    assert [r["book_hash"] for r in ws_rows] == [r["book_hash"] for r in rest_rows]
    yes = ws_rows[0]
    assert yes["best_bid"] == Decimal("0.9600") and yes["best_ask"] == Decimal("0.9700")  # 1 - best NO bid 0.03
    assert json.loads(yes["asks"])[0] == ["0.9700", "615281.97"]


def test_feed_state_applies_deltas_and_sets_source_fields():
    state, msgs = FeedState({}), real_messages()
    out = [state.handle(m, recv_ts_ms=1000 + i) for i, m in enumerate(msgs)]
    assert out[0] == []                                   # "subscribed" is not a book
    assert all(len(rows) == 2 for rows in out[1:4])       # each snapshot: YES + NO rows
    first_delta = out[4]                                  # T4.00: +600 YES bids at 0.83
    assert {r["outcome"] for r in first_delta} == {"YES", "NO"}
    yes = next(r for r in first_delta if r["outcome"] == "YES")
    assert ["0.8300", "600.00"] in json.loads(yes["bids"])
    assert yes["source"] == "kalshi_ws" and yes["round_ts_ms"] is None
    assert yes["source_ts_ms"] == msgs[4]["msg"]["ts_ms"]
    # seq 8 removes that 600 again: the level disappears.
    yes8 = next(r for r in out[8] if r["outcome"] == "YES")
    assert not any(p == "0.8300" for p, _ in json.loads(yes8["bids"]))


def test_seq_gap_and_delta_before_snapshot_force_resync():
    msgs = real_messages()
    state = FeedState({})
    for m in msgs[:5]:
        state.handle(m, 0)
    with pytest.raises(Resync, match="expected"):
        state.handle(msgs[6], 0)                          # seq 5 skipped
    with pytest.raises(Resync, match="before snapshot"):
        FeedState({}).handle(dict(msgs[4], seq=None), 0)


def test_unchanged_book_after_resubscribe_is_not_rewritten():
    hashes, msgs = {}, real_messages()
    assert FeedState(hashes).handle(msgs[1], 0)
    assert FeedState(hashes).handle(msgs[1], 5) == []    # same snapshot again after a reconnect


class FakeWs:
    def __init__(self, messages):
        self.messages, self.sent = list(messages), []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        if self.messages:
            return json.dumps(self.messages.pop(0))
        await asyncio.sleep(3600)


def test_recorder_reconnects_after_gap_and_logs_events():
    msgs = real_messages()
    sessions = [FakeWs(msgs[:5] + msgs[6:7]),            # gap: seq 5 missing -> resync
                FakeWs(msgs)]                             # clean second session
    calls = []

    def connect(url, **kw):
        calls.append(kw["additional_headers"]["KALSHI-ACCESS-KEY"])
        return sessions[len(calls) - 1]

    store = Store("sqlite://")
    rec = WsRecorder(store, ["KXFEDDECISION-26DEC-H25"], "kid", ed25519.Ed25519PrivateKey.generate(),
                     connect=connect, log=lambda *_: None)
    stats = rec.run(duration_s=1.5)
    with store.engine.connect() as c:
        events = c.execute(select(feed_events.c.event).order_by(feed_events.c.id)).scalars().all()
        n_rows = len(c.execute(select(orderbook_ticks.c.id)).all())
    assert calls == ["kid", "kid"] and stats["seq_gaps"] == 1 and stats["connects"] == 2
    assert events[:5] == ["start", "connect", "subscribed", "seq_gap", "disconnect"]
    assert events[-2:] == ["disconnect", "stop"]
    assert sessions[0].sent[0]["params"] == {"channels": ["orderbook_delta"], "market_tickers": ["KXFEDDECISION-26DEC-H25"]}
    assert n_rows == stats["rows"] > 0


def test_push_report_counts_changes_and_same_second_merges():
    store = Store("sqlite://")
    state, msgs = FeedState({}), real_messages()
    for m in msgs:
        recv = m.get("msg", {}).get("ts_ms") or m.get("sending_ts_ms") or 0
        store.write_ticks(state.handle(m, recv + 50))
    rep = summarize(store.engine, "kalshi_ws")
    assert rep["markets_recorded"] == 3
    assert rep["rows"]["initial_snapshot"] == 6
    assert rep["rows"]["changes"] == rep["rows"]["total"] - 6
    yc = rep["yes_book_changes"]
    assert yc["total"] == yc["top_of_book_moved"] + yc["depth_only"]
    assert yc["same_wall_clock_second_as_previous"] >= 1   # seq 5 and 6 arrived 24 ms apart
    assert rep["exchange_to_receive_lag_ms"]["p50"] == 50


def test_watchlist_refresh_runs_off_loop_and_resubscribes():
    msgs = real_messages()
    sessions = [FakeWs(msgs[:4]), FakeWs(msgs[:4])]
    n_refresh = []
    calls = []

    def connect(url, **kw):
        calls.append(1)
        return sessions[min(len(calls), 2) - 1]

    def slow_watchlist():
        import time as _t
        _t.sleep(0.2)            # a blocking REST listing; must not block the event loop
        n_refresh.append(1)
        return ["A", "B"] if len(n_refresh) == 1 else ["A", "B", "C"]

    store = Store("sqlite://")
    rec = WsRecorder(store, ["A", "B"], "kid", ed25519.Ed25519PrivateKey.generate(), connect=connect,
                     watchlist_fn=slow_watchlist, refresh_s=0.3, log=lambda *_: None)
    rec.run(duration_s=3.0)  # the loop checks for a refresh about once a second
    with store.engine.connect() as c:
        events = c.execute(select(feed_events.c.event).order_by(feed_events.c.id)).scalars().all()
    assert "watchlist_update" in events and len(calls) == 2
    assert sessions[1].sent[0]["params"]["market_tickers"] == ["A", "B", "C"]
