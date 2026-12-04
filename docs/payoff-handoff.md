# Payoff, fee, depth and sizing models: handoff to Sirius

From: Bill Dai (Member 4) · Branch: `payoff-models` · Scope in the proposal: *implement deterministic payoff, fee, depth and position-sizing models, and test cases.*

This branch only **adds** files. It does not import or change `contracts.py`, `pricing.py`, the database layer, the API or the web app.

## 1. What is in the branch

| Path | What it is |
| --- | --- |
| `backend/src/arbscan/payoff/core.py` | Pure functions (Decimal, no I/O, no clock, no network, no LLM). Walks ask books level by level, applies venue fee models, evaluates both hedge directions, finds the best trade size, computes net and annualized return. |
| `backend/src/arbscan/payoff/adapters.py` | Turns the Kalshi record and the Polymarket data (the flat snapshot the collector emits, the raw order-book and market responses, or the live `orderbook_ticks` rows) into the one snapshot structure `core` expects. |
| `backend/tests/test_payoff_core.py` | 30 tests, expected values computed by hand. |
| `backend/tests/test_payoff_adapters.py` | 63 tests for the adapters and the end-to-end calls. One test reads a real Kalshi sample and is skipped unless `KALSHI_SAMPLE=/path/to/kalshi_sample1.json` is set. |
| `backend/payoff_demo/` | `run_demo.py` plus four made-up JSON files with the same structure as the Kalshi and Polymarket data. Ten scenarios, printed step by step. |

Run from `backend/`:

```bash
uv run pytest -q                          # whole suite; with this branch: 158 passed, 1 skipped
uv run python payoff_demo/run_demo.py     # the ten scenarios
```

## 2. Interface

One call for a Kalshi (A) by Polymarket (B) pair. With the flat Polymarket snapshot (one record with both books, fee, minimum order size and end time) use `evaluate_kalshi_polymarket_flat(kalshi_record, poly_flat, ...)`. With the three raw Polymarket responses use `evaluate_kalshi_polymarket`, shown here:

```python
from arbscan.payoff.adapters import evaluate_kalshi_polymarket

result = evaluate_kalshi_polymarket(
    kalshi_record, poly_yes_book_response, poly_no_book_response, poly_market_response,
    alignment="same",            # "same": Kalshi YES == Polymarket YES; "inverted": Kalshi YES == Polymarket NO
    as_of="2026-12-01T23:00:30Z",  # always passed in, never read from the clock
    max_qty=None, max_capital=None, depth_haircut=1,
    objective="net_profit",      # or "net_return"
    max_book_age_seconds=None,
)
result.to_dict()                 # JSON-friendly
```

`result` is a `PairResult`: `status` is `arbitrage`, `no_arbitrage` or `insufficient_data`; `best` is the better `DirectionResult`; `directions` holds both. A `DirectionResult` carries `direction` (for example `YES@A+NO@B`), `quantity`, `avg_price_a/b`, `cost_a/b`, `fee_a/b`, `outlay`, `net_profit`, `net_return`, `annualized_return`, `lockup_days`, `limiting_factor` (`depth_a`, `depth_b`, `max_qty`, `capital`, `edge_exhausted`, joined with `+`), a funnel (`stage0_edge_per_unit`, `stage1_*`) and `warnings`.

Bad or missing data never raises: the result is `insufficient_data` with a `reason`. A missing fee specification is never treated as zero.

The core works on this unified snapshot (the adapters build it; `core.evaluate_pair(snap_a, snap_b, alignment)` takes two of them directly):

```json
{
  "platform": "kalshi", "market_id": "...",
  "end_time_utc": "ISO 8601", "fetched_at_utc": "ISO 8601",
  "asks_yes": [[price, size], ...], "asks_no": [[price, size], ...],
  "book_truncated_yes": false, "book_truncated_no": false,
  "quality_flags": [],
  "fee": {"type": "quadratic", "params": {"multiplier": 1}},
  "min_order_size": null, "tick_size": null, "adapter_warnings": []
}
```

### Live order-book tick rows

The `orderbook_ticks` table in `live_schema.md` holds books only: one row per (market, outcome) each time the book changes, with times in epoch milliseconds and ladders as JSON text. It carries no fee, end time, minimum order size or tick size, so those come in through a `meta` dictionary (`end_time_utc` is required). For Kalshi, `kalshi_meta_from_record(market_record)` builds `meta` from the market record.

```python
from arbscan.payoff.adapters import (
    snapshot_at, kalshi_meta_from_record, polymarket_flat_to_snapshot, evaluate_from_builders)

meta = kalshi_meta_from_record(kalshi_market_record)
result = evaluate_from_builders(
    lambda: snapshot_at(tick_rows, "KXFEDDECISION-26DEC-H25", t_ms, meta, poll_rounds=rounds),
    lambda: polymarket_flat_to_snapshot(poly_flat),
    "same", as_of="2026-12-01T23:45:30Z")
```

* `book_at(rows, market_id, outcome, t_ms)` is the forward fill: the latest row with `recv_ts_ms <= t`, ties to the higher `id`.
* `snapshot_at` reads the YES and NO rows in force at `t`, merges them and uses the older `recv_ts_ms` as the fetch time. It warns when the two rows are more than 30 seconds apart, or when a row's `n_ask_levels` does not match its ladder.
* With `poll_rounds`, it warns when no successful round exists before `t` or the latest one is older than 60 seconds. This is my reading of "a successful round covers t" and needs confirming with the Kalshi side.
* The Polymarket recorder writes the same table (`venue` POLYMARKET, `source` `polymarket_ws`, `round_ts_ms` null, `market_id` the condition id). `polymarket_meta_from_market(market_record)` builds its `meta` and returns the `condition_id` from `raw_json`, which is how rows are matched to the market record. Rows with a null `round_ts_ms` skip the poll-round check, since a push feed has no poll rounds.
* `evaluate_from_builders` takes two zero-argument builders, so any mix of sources works, and a build error returns `insufficient_data` instead of raising.

## 3. What the models do

* **Payoff.** Buy one side on each venue so that exactly one leg pays 1. Net profit for quantity q is `q - (cost_A + fee_A + cost_B + fee_B)`. Alignment `same` gives the directions YES@A+NO@B and NO@A+YES@B; `inverted` gives YES@A+YES@B and NO@A+NO@B.
* **Depth.** Only existing asks are taken, level by level, so the average price is the real cost of the size, not the best ask.
* **Sizing.** Profit is piecewise linear in q, so the optimum is at a cumulative-depth breakpoint, at the edge where marginal profit turns non-positive, or at a limit (max quantity, capital, minimum order size). The capital limit is solved by bisection.
* **Return.** `net_return = net_profit / outlay`; `annualized_return = net_return * 365 / lockup_days`, where capital is locked until the **later** of the two end times.
* **Flags (warnings only, status is unchanged).** Stale books (`max_book_age_seconds`), truncated books when all displayed depth is used, end times more than one day apart, and the gap between the Polymarket YES and NO books.

## 4. How this relates to `arbscan.pricing`

Both evaluate two directions with a depth walk and fees. They are different layers, and I have not touched yours.

| | `arbscan.pricing` (yours) | `arbscan.payoff` (this branch) |
| --- | --- | --- |
| Trade size | Fixed `target_qty` | Searches for the best size under depth, capital, max size, minimum order |
| Fees | Flat `PER_CONTRACT` | Kalshi quadratic and Polymarket price-dependent models (formulas still unverified, see section 6) |
| Gates | Books, gross spread, match verdict, depth and fees; persisted contracts | No verdict gate, no persistence |
| Output | `EvaluationResult` (pydantic, stored in the database) | `PairResult` (dataclasses, `to_dict()`) |
| Input | Your contracts (`OrderBookSnapshot`, `FeeSchedule`) | Raw venue JSON through the adapters, or the unified snapshot |

Possible ways to wire it, your call: (a) keep it separate and call it from the stress tests; (b) add price-dependent values to `FeeSchedule.model` backed by `payoff.core.make_fee_fn`, which is the extension point your `contracts.py` already describes; (c) use the sizing search to choose `target_qty`.

## 5. Things to know before wiring

1. **`exact_arithmetic()` conflict (checked).** Calling `payoff.core.evaluate_pair` inside `arbscan.pricing.exact_arithmetic()` raises `decimal.Inexact`, because the Kalshi fee model rounds up to the cent and the capital search divides. Call it outside that context, or the team decides how fee rounding should live next to "nothing is quantised".
2. **Alignment.** Your `Direction` enum assumes Kalshi YES equals Polymarket YES. `payoff` also supports `inverted`. Same data under the wrong alignment produces a large fake profit (demo scenario 6), so the match verdict must state alignment correctly. If inverted pairs are in scope, the verdict needs an alignment field.
3. **Warnings must be read.** Stale and truncated books still return `arbitrage`; the flag is in `warnings`. Rejecting stale quotes is left to risk validation.
4. **Collector formats versus your contracts.** The adapters read the formats Xiaowen and Michael produced. If their adapters emit your `OrderBookSnapshot`, a small bridge from those contracts to the unified snapshot is needed. It is not written.
5. **Floats.** Your contracts reject floats. The adapters accept JSON numbers and convert through their string form, so no binary noise enters `core`.

## 6. Unverified, please do not trust numbers until checked

* **Fee formulas are placeholders.** Kalshi `quadratic`: `fee = ceil_to_cent(multiplier * 0.07 * sum(q * p * (1 - p)))`. Polymarket: `fee = rate * sum(q * (p * (1 - p)) ** exponent)`, with `rate`, `exponent` and `enabled` read from `feeSchedule`. Both must be checked against the current Kalshi and Polymarket fee documents (proposal references [3] and [4]).
* **Kalshi `fee_multiplier = 0`** appears on 30 of 100 sample records. It is treated as zero fee with a warning; its real meaning is unknown.
* **Polymarket fee type `economics_fees`** (rate 0.05 in the flat snapshot) is priced with the same price-dependent form as the other Polymarket fee types. The form is an assumption; the rate is read from the data.
* **Polymarket `book_truncated` is null** in the flat snapshot, with the flag `book_truncation_unknown`. Unknown is not treated as truncated; the flag appears in the result warnings. Michael should say whether the collector truncates.
* **`neg_risk` is true** in the flat snapshot. The result carries a warning that the market belongs to a multi-outcome event, so the pair match should be checked with that in mind.
* **`orderbook_ticks` has no fee, end time, minimum order size or tick size.** They must come from the market record or a metadata table. The draft schema does not define that table yet.
* **`poll_rounds` coverage.** The schema says a polled book is valid at `t` only if a successful round "covers" `t`. The exact rule is not stated; the code uses the age of the latest successful round (60 seconds by default).
* **Truncation.** `orderbook_ticks` says the ladders are full (L2), but the earlier Kalshi sample had 96 of 100 YES books at exactly 20 levels. The tick adapter does not guess; set `book_truncated` in `meta` if the recorder truncates.
* **WebSocket books and gaps.** A forward-filled Polymarket book is only trustworthy while the feed was connected. The `feed_events` table (start, stop, error) records the gaps; the code does not read it yet. Also, several WebSocket updates in one message may be stored as one book state, so the stored sequence is not a complete event log.
* **Polymarket `makerBaseFee` / `takerBaseFee`** (1000 in the sample) are ignored; only `feeSchedule` is used. Which one is authoritative is unknown.
* **Kalshi books look truncated at 20 levels** (96 of 100 sample YES books have exactly 20 asks). They are flagged `book_truncated`. Xiaowen should confirm whether the collector truncates.
* **End time.** Kalshi has `close_time_utc` and `expected_expiration_utc`. The adapter uses the later one by default (`end_time_policy`, also `close` or `expected_expiration`). Which field is the settlement time is not confirmed.
* **Kalshi minimum order size** is absent from the record, so no minimum is enforced for Kalshi unless passed in.
* **Polymarket YES and NO books are fetched separately**, about 100 seconds apart in the sample. The older time is used and a warning is added above 30 seconds.

## 7. Assumptions inside the models

Only asks are taken (tick size is irrelevant to the math). Both legs fill completely at the displayed prices with no latency or slippage; stress tests should perturb the inputs and call the functions again. No settlement, withdrawal, gas or FX costs. No early exit. Capital is locked until the later end time.
