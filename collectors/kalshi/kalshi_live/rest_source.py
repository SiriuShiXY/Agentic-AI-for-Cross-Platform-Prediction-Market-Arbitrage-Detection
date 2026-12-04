"""Record Kalshi order books by polling the public REST API on a fixed wall-clock grid.

No API key needed. Every `interval_s` (aligned to the clock, e.g. every whole second) it fetches
the full book of every watched market in batches of 100, and writes a row only for books that
changed since the last round. Every round is logged in poll_rounds, so a market with no new row
in a polled second provably did not change; a second with no round is a gap.

This is a snapshot feed, not a tick feed: changes that appear and disappear between two polls
are not seen. See docs/live_schema.md.
"""
import json
import signal
import threading
import time

from kalshi_agent.fetch import ORDERBOOK_BATCH

from .book import outcome_rows

SOURCE = "kalshi_rest"
LATE_EVENT_TICKS = 5  # log a late_round event when a round makes us skip at least this many ticks


def now_ms() -> int:
    return int(time.time() * 1000)


def poll_once(get, tickers, last_hashes: dict, round_ts_ms: int, clock=now_ms):
    """One polling round. `get(path, params)` is KalshiClient.get (or a fake in tests).

    Returns (changed_rows, round_row). `last_hashes` maps (market_id, outcome) -> book_hash and is
    updated in place only for books that were successfully fetched.
    """
    started = clock()
    ticks, n_books, n_requests, error = [], 0, 0, None
    tickers = list(tickers)
    try:
        for i in range(0, len(tickers), ORDERBOOK_BATCH):
            chunk = tickers[i:i + ORDERBOOK_BATCH]
            # Repeated params (tickers=A&tickers=B); a comma-joined string silently returns empty books.
            data = get("/markets/orderbooks", [("tickers", t) for t in chunk])
            n_requests += 1
            recv = clock()
            for ob in data.get("orderbooks") or []:
                n_books += 1
                for row in outcome_rows(ob["ticker"], ob.get("orderbook_fp") or {},
                                        source=SOURCE, round_ts_ms=round_ts_ms, recv_ts_ms=recv):
                    key = (row["market_id"], row["outcome"])
                    if last_hashes.get(key) != row["book_hash"]:
                        last_hashes[key] = row["book_hash"]
                        ticks.append(row)
    except Exception as e:  # keep recording; the round is logged with its error
        error = f"{type(e).__name__}: {e}"[:500]
    round_row = {
        "source": SOURCE, "round_ts_ms": round_ts_ms, "started_ms": started, "finished_ms": clock(),
        "n_markets": len(tickers), "n_books": n_books, "n_changed_rows": len(ticks),
        "n_requests": n_requests, "skipped_ticks": 0, "error": error,
    }
    return ticks, round_row


class RestRecorder:
    def __init__(self, client, store, tickers, interval_s=1.0, watchlist_fn=None, refresh_s=1800.0, log=print):
        self.client = client
        self.store = store
        self.tickers = sorted(set(tickers))
        self.interval_ms = int(interval_s * 1000)
        self.watchlist_fn = watchlist_fn      # optional callable -> fresh ticker list
        self.refresh_ms = int(refresh_s * 1000)
        self.log = log
        self.last_hashes = {}
        self.stop_flag = threading.Event()

    def _next_tick(self, after_ms: int) -> int:
        return (after_ms // self.interval_ms + 1) * self.interval_ms

    def _refresh_watchlist(self):
        try:
            fresh = sorted(set(self.watchlist_fn()))
        except Exception as e:
            self.store.event(now_ms(), SOURCE, "error", f"watchlist refresh failed: {type(e).__name__}: {e}"[:500])
            return
        added, removed = sorted(set(fresh) - set(self.tickers)), sorted(set(self.tickers) - set(fresh))
        if added or removed:
            self.tickers = fresh
            for t in removed:
                self.last_hashes.pop((t, "YES"), None)
                self.last_hashes.pop((t, "NO"), None)
            self.store.event(now_ms(), SOURCE, "watchlist_update",
                             json.dumps({"added": added, "removed": removed, "n": len(fresh)}))
            self.log(f"watchlist: +{len(added)} -{len(removed)} -> {len(fresh)} markets")

    def run(self, duration_s=None):
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: self.stop_flag.set())
            except ValueError:  # not in the main thread (e.g. tests)
                pass
        start = now_ms()
        end = start + int(duration_s * 1000) if duration_s else None
        self.store.event(start, SOURCE, "start", json.dumps(
            {"n_markets": len(self.tickers), "interval_ms": self.interval_ms, "duration_s": duration_s}))
        self.log(f"recording {len(self.tickers)} markets every {self.interval_ms} ms"
                 + (f" for {duration_s:g} s" if duration_s else " until stopped"))
        tick = self._next_tick(start)
        last_refresh = start
        n_rounds = n_rows = n_err = 0
        try:
            while not self.stop_flag.is_set() and (end is None or tick <= end):
                wait = (tick - now_ms()) / 1000
                if wait > 0 and self.stop_flag.wait(wait):
                    break
                ticks, rnd = poll_once(self.client.get, self.tickers, self.last_hashes, tick)
                # Ticks we could not start on time because this round ran past them.
                nxt = self._next_tick(rnd["finished_ms"])
                rnd["skipped_ticks"] = max(0, (nxt - tick) // self.interval_ms - 1)
                self.store.write_round(ticks, rnd)
                if rnd["skipped_ticks"] >= LATE_EVENT_TICKS:
                    # Usually the machine slept or the network stalled; make the gap easy to find.
                    detail = {"round_ts_ms": tick, "late_start_ms": rnd["started_ms"] - tick,
                              "duration_ms": rnd["finished_ms"] - rnd["started_ms"], "skipped_ticks": rnd["skipped_ticks"]}
                    self.store.event(rnd["finished_ms"], SOURCE, "late_round", json.dumps(detail))
                    self.log(f"late round: {detail}")
                n_rounds += 1
                n_rows += len(ticks)
                if rnd["error"]:
                    n_err += 1
                    self.store.event(rnd["finished_ms"], SOURCE, "error", rnd["error"])
                    self.log(f"round {tick}: {rnd['error']}")
                if n_rounds % 60 == 0:
                    self.log(f"{n_rounds} rounds, {n_rows} changed rows, {n_err} errors")
                if self.watchlist_fn and rnd["finished_ms"] - last_refresh >= self.refresh_ms:
                    self._refresh_watchlist()
                    last_refresh = now_ms()
                tick = nxt
        finally:
            self.store.event(now_ms(), SOURCE, "stop",
                             json.dumps({"rounds": n_rounds, "rows": n_rows, "errors": n_err}))
            self.log(f"stopped: {n_rounds} rounds, {n_rows} changed rows, {n_err} errors")
        return {"rounds": n_rounds, "rows": n_rows, "errors": n_err}
