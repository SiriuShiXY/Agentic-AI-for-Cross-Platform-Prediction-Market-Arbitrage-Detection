# Replay: arbitrage episodes at executable prices

The Project 6 brief asks how many opportunities survive executable prices and fees, how long
they last, and how that compares with a scan on last-trade prices. `replay.py` answers this from
recorded order books. It needs only the standard library and `demo/backend/src/arbscan/payoff/core.py`
(the team's ladder walk and fee models).

```bash
python backtest/fed_replay/replay.py run \
    --db kalshi_live.sqlite --db polymarket_live.sqlite \
    --pairs pairs.json --fees fees.json --out out/ \
    --prices trades.csv --price-label "last trade"        # optional comparison run
python -m pytest backtest/fed_replay/test_replay.py    # 31 tests, synthetic books
```

## Definitions

* **Hedge.** A set of legs (venue, market, outcome), one contract each, that pays at least
  `payoff` dollars however the event settles.
* **In arbitrage.** Each time the recorded ask ladder of a leg changes, both ladders are walked
  level by level, venue fees are paid, and the size q with the highest
  `net profit = payoff * q - cost - fees` is taken. The hedge is in arbitrage when that profit is
  above `--min-profit` (default 0). Sizes are checked at every cumulative-depth breakpoint.
* **Episode.** A maximal stretch of time in which one hedge stays in arbitrage. Episodes of the
  same hedge less than `--merge-ms` (1000) apart are merged. An episode ends when a book change
  removes the profit (`book_change`), when the recording of one of its venues stops for more than
  `--max-gap-ms` (60000; `feed_gap`), or when the data ends (`data_end`).
* **Headline count.** Episodes that last at least `--min-ms` (1000). Shorter ones are counted in
  `n_shorter` and stay in the CSV.
* **Naive comparison.** The same episode rule on one price per outcome (last trade, or mid):
  `payoff - sum(prices) - fees on one contract`, fees not rounded up, no depth. A print on one
  outcome also sets the other outcome to `1 - price` (switch off with `--no-derive-opposite`).

What the numbers do not include: latency, partial fills, capital limits, settlement or
withdrawal costs. A book is carried forward until its next recorded change. A book that cannot
be read (bad JSON, a price outside 0 to 1, a negative size) is treated as empty and counted in
`unreadable_books`. Durations are lower bounds for episodes that end at a gap or at the end of
the data, and they cannot be finer than the recording interval (a 1-second poll sees nothing
shorter than a second).

## Inputs

**Books** (`--db`, repeatable): SQLite files in the team's `orderbook_ticks` layout
(`collectors/kalshi/docs/live_schema.md`): one row per (venue, market, outcome) each time its book changes,
`asks` as JSON `[["price","size"], ...]`. Time is `recv_ts_ms` unless `--ts-col` says otherwise.
If the file has `poll_rounds`, the venue counts as recorded between rounds that finished without
an error. A push feed has no rounds: it counts as recorded from one row of any of its markets to
the next, unless they are more than `--max-gap-ms` apart. A quiet feed and a dead feed look the
same in the rows, so the number of episodes that end with `feed_gap` is reported, and the count
should be read again with a looser gap (300 or 900 seconds) before it is quoted. Data in another layout: build the events in
Python and call `run()` directly, as the tests do:

```python
events = [(ts_ms, replay.ROW, (venue, market_id, outcome), [[price, size], ...]), ...]   # sorted by ts_ms
episodes = replay.merge(replay.run(events, hedges, replay.executable_quote(fee_fns)))
```

**Pairs** (`--pairs`): a list, or `{"pairs": [...]}`. `relation` describes the YES sets.

```json
[
  {"pair_id": "dec-hold", "relation": "equivalent",
   "a": {"venue": "KALSHI", "market_id": "KXFEDDECISION-26DEC-H0"},
   "b": {"venue": "POLYMARKET", "market_id": "<id as recorded>"}},
  {"pair_id": "above-4.25-in-above-4.00", "relation": "subset",
   "a": {"venue": "KALSHI", "market_id": "KXFED-26DEC-T4.25"},
   "b": {"venue": "POLYMARKET", "market_id": "<id>"}},
  {"pair_id": "one-against-buckets", "relation": "group",
   "hedges": [{"legs": [["KALSHI", "<k>", "NO"], ["POLYMARKET", "<p1>", "YES"], ["POLYMARKET", "<p2>", "YES"]], "payoff": 1}]}
]
```

| relation | meaning | hedges watched |
|---|---|---|
| `equivalent` | a = b | YES a + NO b, NO a + YES b |
| `complement` | a = not b | YES a + YES b, NO a + NO b |
| `subset` | a inside b | NO a + YES b (pays 1 or 2, never 0) |
| anything else | listed in `hedges` | as listed, with the least amount the legs pay together |

The replay trusts this file. A wrong relation produces a large fake profit, so the relation and
the settlement rules of every pair are reviewed by a person before the numbers are used.

**Fees** (`--fees`): one entry per venue, optional entries per market. A venue without an entry
is an error; unknown fees are never treated as zero. The types are those of
`arbscan.payoff.core.make_fee_fn`.

```json
{"KALSHI": {"type": "quadratic", "params": {"multiplier": 1, "rate": "0.07"}},
 "POLYMARKET": {"type": "none"},
 "markets": {"POLYMARKET:<id>": {"type": "polymarket", "params": {"rate": "0.02", "exponent": 1}}}}
```

The formulas in `core.py` are still marked unverified by their author. Check them against the
venues' current fee schedules and the markets' own fee fields before quoting a result.

**Prices** (`--prices`, optional): CSV with `ts_ms,venue,market_id,outcome,price`.

## Outputs

* `episodes_executable.csv`: one row per episode: pair, relation, hedge, start and end (UTC and
  ms), duration, why it ended, and two quotes, when it opened (`first_*`) and at its highest net
  profit (`best_*`): size, net profit, net cents per contract, outlay, average price and fee per
  leg, ladder levels used.
* `cases.json`: the `--top` (5) episodes with the highest net profit, each with the first five ask
  levels of every leg at that moment, the levels taken, and cost and fee per leg.
* `episodes_naive.csv`: the same as the first file for the naive run.
* `summary.json`: settings, recording windows per venue, hours recorded per venue and on all
  venues at once, the recorder's own event log counts when the file has `feed_events`, median
  time between changes of the watched books, and for each run: `n` (headline), `n_all`,
  `n_shorter`, counts by relation, pair, UTC day and end reason, duration quantiles, the duration
  histogram (1, 5, 15, 60, 300, 900, 3600 s edges) and medians of net cents per contract, size,
  outlay and net profit, both at the open and at the best moment.

## Checked so far

* Sizes and fees against hand calculations, against an exhaustive search on 900 random books, and
  against a second implementation that walks every size from the top of the book (two and three
  legs, with and without fees).
* The shortcut that looks at best asks in floats before any exact arithmetic gives the same answer
  as the exact path on books whose best asks add up to the payoff or miss it by 0.0001.
* Speed: a synthetic day of 750,000 rows (50 pairs, 40 to 80 levels per book) replays in under a
  minute in one process, about 14,000 rows per second, with less than 100 MB of memory.
* On the 5-minute Kalshi recording in `collectors/kalshi/samples/live/` (97 Fed markets, 1-second polling):
  no market ever sells YES and NO together for less than a dollar; the nested `KXFED` thresholds
  and the five-way `KXFEDDECISION` partitions show no episode either, with or without fees. That
  is what a sane single-venue book should give. It is a sanity check, not a result.

Not run yet: any cross-venue recording.
