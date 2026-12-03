import json
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select

from kalshi_live.book import outcome_rows, parse_levels
from kalshi_live.db import Store, orderbook_ticks, poll_rounds
from kalshi_live.report import summarize
from kalshi_live.rest_source import poll_once

FIX = Path(__file__).parent / "fixtures"


def real_book():
    # Saved from the live API on 2026-12-01: KXELONMARS-99, NO best bid 0.88 x 26.41.
    ob = json.loads((FIX / "orderbooks_batch.json").read_text())["orderbooks"][0]
    return ob["ticker"], ob["orderbook_fp"]


def test_parse_levels_exact_decimal_best_first_and_skips_bad():
    lv = parse_levels([["0.0100", "5.00"], ["x", "1"], ["0.0900", "21.00"], ["0.5"]])
    assert lv == [(Decimal("0.0900"), Decimal("21.00")), (Decimal("0.0100"), Decimal("5.00"))]


def test_outcome_rows_yes_and_no_from_real_fixture():
    ticker, ob = real_book()
    yes, no = outcome_rows(ticker, ob, recv_ts_ms=1, round_ts_ms=0)
    assert (yes["outcome"], no["outcome"]) == ("YES", "NO")
    # YES ask = 1 - best NO bid, same size; exact, no float noise.
    assert yes["best_ask"] == Decimal("0.1200") and yes["best_ask_size"] == Decimal("26.41")
    assert yes["best_bid"] == Decimal("0.1000") and no["best_ask"] == Decimal("0.9000")
    assert json.loads(yes["asks"])[0] == ["0.1200", "26.41"]
    assert yes["venue"] == "KALSHI" and yes["source_ts_ms"] is None  # Kalshi REST books carry no timestamp


def test_empty_book_gives_empty_sides_not_errors():
    yes, no = outcome_rows("NOPE", {"yes_dollars": [], "no_dollars": []}, recv_ts_ms=1)
    assert yes["best_bid"] is None and yes["bids"] == "[]" and yes["n_ask_levels"] == 0


class FakeApi:
    def __init__(self, books):
        self.books, self.calls = books, []

    def get(self, path, params):
        self.calls.append(params)
        tickers = [v for k, v in params if k == "tickers"]
        return {"orderbooks": [{"ticker": t, "orderbook_fp": self.books.get(t, {})} for t in tickers]}


def test_poll_writes_only_changed_books_and_uses_repeated_params():
    ticker, ob = real_book()
    api, last = FakeApi({ticker: ob}), {}
    rows1, r1 = poll_once(api.get, [ticker], last, 1000, clock=lambda: 1234)
    assert len(rows1) == 2 and r1["n_changed_rows"] == 2 and r1["error"] is None
    assert api.calls[0] == [("tickers", ticker)]
    rows2, r2 = poll_once(api.get, [ticker], last, 2000, clock=lambda: 2234)
    assert rows2 == [] and r2["n_books"] == 1          # unchanged -> nothing written, round still logged
    changed = dict(ob, yes_dollars=ob["yes_dollars"] + [["0.1100", "7.00"]])  # new best YES bid
    api.books[ticker] = changed
    rows3, _ = poll_once(api.get, [ticker], last, 3000, clock=lambda: 3234)
    assert {r["outcome"] for r in rows3} == {"YES", "NO"}  # YES bids and NO asks both moved


def test_poll_batches_by_100():
    api = FakeApi({})
    poll_once(api.get, [f"T{i}" for i in range(250)], {}, 0, clock=lambda: 0)
    assert [len(c) for c in api.calls] == [100, 100, 50]


def test_poll_error_is_recorded_and_hashes_kept():
    def boom(path, params):
        raise RuntimeError("giving up")
    last = {("A", "YES"): "h"}
    rows, rnd = poll_once(boom, ["A"], last, 0, clock=lambda: 0)
    assert rows == [] and "giving up" in rnd["error"] and last == {("A", "YES"): "h"}


def test_recorder_loop_logs_late_round():
    import time as _time
    from kalshi_live.db import feed_events
    from kalshi_live.rest_source import RestRecorder

    ticker, ob = real_book()

    class SlowOnce(FakeApi):
        n = 0

        def get(self, path, params):
            self.n += 1
            if self.n == 2:
                _time.sleep(0.35)  # like a stalled request: misses >= 5 ticks of 50 ms
            return super().get(path, params)

    api = SlowOnce({ticker: ob})
    store = Store("sqlite://")
    out = RestRecorder(api, store, [ticker], interval_s=0.05, log=lambda *_: None).run(duration_s=0.8)
    with store.engine.connect() as c:
        events = c.execute(select(feed_events.c.event)).scalars().all()
        skipped = c.execute(select(func.sum(poll_rounds.c.skipped_ticks))).scalar()
    assert out["errors"] == 0 and out["rounds"] >= 3
    assert events[0] == "start" and events[-1] == "stop" and "late_round" in events
    assert skipped >= 5


def test_store_and_report_find_gap():
    ticker, ob = real_book()
    store = Store("sqlite://")
    api, last = FakeApi({ticker: ob}), {}
    for k in [0, 1, 2, 5, 6]:  # rounds at seconds 3 and 4 missing
        if k == 6:
            api.books[ticker] = dict(ob, no_dollars=ob["no_dollars"][:-1])  # best NO bid removed
        rows, rnd = poll_once(api.get, [ticker], last, k * 1000, clock=lambda k=k: k * 1000 + 200)
        store.write_round(rows, rnd)
    with store.engine.connect() as c:
        assert c.execute(select(func.count()).select_from(poll_rounds)).scalar() == 5
        assert c.execute(select(func.count()).select_from(orderbook_ticks)).scalar() == 4  # 2 initial + 2 changed
    rep = summarize(store.engine)
    assert rep["interval_ms_median"] == 1000
    assert rep["n_gaps"] == 1 and rep["gaps"][0]["missing_rounds"] == 2
    assert rep["rows"] == {"total": 4, "initial_snapshot": 2, "changes": 2}
    assert rep["yes_book_changes"]["top_of_book_moved"] == 1  # YES best ask moved when the NO bid went
    assert rep["book_lag_after_tick_ms"]["p50"] == 200
