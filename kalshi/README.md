# Kalshi data agent

The Kalshi entry point of the Team 4 arbitrage scanner. One run pulls every open Kalshi market, filters it down to markets worth matching, attaches the order book, converts it to one flat record per market, and checks the data before anyone downstream uses it.

[中文版说明](README.zh-CN.md)

```
Kalshi public API ─► fetch ─► filter funnel ─► order books ─► normalize ─► integrity checks ─► JSON
 (series / events /                                  (bids → asks)                          │
  orderbooks)                                                                                ▼
                                                     semantic matching (Jingwen) · pricing (Bill) · risk + Langflow (Sirius)
```

- **No account or API key needed.** Market data on Kalshi is public.
- **Read-only.** Nothing here places orders.
- **Owner:** David (Xiaowen) Zhu. The Polymarket side is a separate module.

## Quick start

Python 3.10+ (developed on 3.12.4 with requests 2.34, pandas 3.0, pytest 9.1). Run everything from this `kalshi/` folder.

```bash
cd kalshi
pip install -r requirements.txt
python scripts/fetch_kalshi.py          # one full pull, about 35 s and 230 requests
python -m pytest -q                     # 9 offline tests, no network
```

Options for `fetch_kalshi.py`:

| Flag | Default | Meaning |
|---|---|---|
| `--max-days` | 180 | keep markets whose trading closes within N days |
| `--min-volume` | 100 | keep markets with at least N contracts of lifetime volume |
| `--depth` | 20 | order-book levels kept per side; `0` keeps every level |
| `--include-sports` | off | keep the Sports category, which is excluded by default |
| `--out` | `data/` | output folder |

From Python (this is the function a Langflow custom component wraps):

```python
from kalshi_agent import run

result = run({"max_days_to_close": 90, "min_volume": 500})   # dict in
records, report = result["records"], result["report"]          # dict out, JSON-serialisable
```

Unknown config keys raise an error, so a typo cannot silently fall back to a default. All keys are in [`kalshi_agent/config.py`](kalshi_agent/config.py).

## What one run produces

| File | Contents |
|---|---|
| `data/kalshi_markets_<TS>.json` | **Main output.** One JSON array, one market per line (`json.load` reads it directly) |
| `data/kalshi_markets_<TS>.csv` | Same markets as a table, without the order-book ladders, for a quick look |
| `data/kalshi_report_<TS>.json` | Filter funnel, missing rates, integrity checks, HTTP stats |
| `data/watchlist.txt` | Tickers that passed the filters (input to the snapshot recorder) |
| `samples/kalshi_sample.json` | The 100 highest-volume records, pretty-printed |

`<TS>` is the UTC start time of the run, e.g. `20261201T211028`. `data/` is git-ignored because a full pull is about 41 MB. Two small samples are committed:

- [`samples/kalshi_one_market_sample.json`](samples/kalshi_one_market_sample.json): one full record (`KXFEDDECISION-26DEC-H25`, "Fed hikes by more than 25 bps in December 2026"). Start here to see the shape.
- [`samples/kalshi_sample.json`](samples/kalshi_sample.json): 100 records from the 2026-12-01 21:10 UTC pull.

## Record schema (41 fields per market)

| Group | Fields | Level |
|---|---|---|
| Identity | `venue` (`"kalshi"`), `market_id` (ticker), `event_id`, `series_id` | reference |
| Text and rules | `title`, `subtitle`, `event_title`, `rules_primary`, `rules_secondary`, `rules_text` (both joined, never truncated), `resolution_source` (`[{name, url}]`), `category`, `tags` | reference |
| Time and status | `close_time_utc` (trading stops), `expected_expiration_utc` (expected settlement), `can_close_early`, `status`, `market_type` | reference |
| Best prices | `yes_bid`, `yes_ask`, `no_bid`, `no_ask` | L1 |
| Size at best price | `yes_bid_size`, `yes_ask_size`, `no_bid_size`, `no_ask_size` | L1 |
| Depth | `orderbook_yes`, `orderbook_no` (bids), `asks_yes`, `asks_no` (derived asks), each `[[price, size], ...]` best price first | L2 |
| Cross-check | `market_yes_bid`, `market_yes_ask`, `market_yes_bid_size`, `market_yes_ask_size` (as reported on the market object, a few seconds before the book) | L1 |
| Activity | `last_price`, `volume` (lifetime), `volume_24h`, `open_interest` | L1 |
| Fees | `fee_type`, `fee_multiplier` (raw from Kalshi; the formula is applied in pricing) | reference |
| Timestamp | `fetched_at_utc` (when the order books were fetched) | metadata |

Conventions:

- Prices are decimals in 0–1 (a contract pays 1 dollar). Sizes are contracts and can be fractional.
- All times are UTC, ISO 8601.
- A missing quote is `null`, an empty book side is `[]`.
- **Use `asks_*` for arbitrage, never `last_price`.** Walk `asks_yes` / `asks_no` level by level to get the cost and the size you can fill.
- L2 means the total size per price level. Kalshi's public API has no per-order (L3) data and no historical depth.
- Rule text is kept exactly as Kalshi publishes it, including its typos.

### How asks are derived

Kalshi's order book lists **bids only**, for YES and for NO, in ascending price order. Selling NO at price `p` is the same trade as buying YES at `1 − p`, so:

```
asks_yes = [(1 − p, q) for each NO bid (p, q)]     # best (lowest) ask first
asks_no  = [(1 − p, q) for each YES bid (p, q)]
```

This conversion lives in one place, [`normalize.py`](kalshi_agent/normalize.py), and is checked against the market object's own `yes_ask` on every run.

## Filter funnel

Defaults, all configurable: `status = active` → drop the Sports category (taken from the series) → trading closes within 180 days → lifetime volume ≥ 100 contracts → keep 20 book levels per side.

The 2026-12-01 21:10 UTC run (4:10 PM ET):

| Stage | Markets left |
|---|---:|
| All markets in open events | 164,386 |
| Status active | 161,064 |
| Sports excluded | 76,096 |
| Closes within 180 days | 36,433 |
| Volume ≥ 100 | **12,727** |

Kept markets by category: Financials 3,158 · Entertainment 2,652 · Economics 2,009 · Politics 1,629 · Climate and Weather 810 · Mentions 641 · Crypto 579 · Science and Technology 496 · others.

## Integrity checks

Every run writes these to the report. Figures from the same run:

| Check | Result |
|---|---|
| Prices outside 0–1 | 0 |
| Crossed books (bid > ask) | 0 |
| Book shape | 9,240 two-sided · 3,386 one-sided · 101 empty |
| `rules_primary` / `resolution_source` missing | 0% / 0% |
| `rules_secondary` blank | 11.9% |
| Book ask ≠ market-object ask | 166 markets (1.4%), the quote moved between the two requests |
| Settlement source is an unfilled template | 2 markets (e.g. a name ending in "official government sources of ") |
| HTTP | 230 requests, 5 rate-limited and retried, 0 failures |

## Order-book snapshot recorder (optional, currently off)

The API keeps no past depth, so measuring how long an opportunity lasts needs our own snapshots. `scripts/record_snapshots.py` polls the tickers in `data/watchlist.txt` every few minutes and appends only the books that changed.

```bash
python scripts/record_snapshots.py --interval 5 --depth 10      # add --once for a single round
```

Output: `data/snapshots/books_<date>.jsonl.gz` (one line per changed book) and `data/snapshots/rounds.jsonl` (one line per round, with `gap: true` when a round was missed, e.g. the laptop slept). It ran for 130 rounds on 2026-12-01 and is stopped for now. Run it on an always-on machine if we turn it back on.

## Known pitfalls (failure analysis)

| Pitfall | What happens | How it is handled |
|---|---|---|
| Batch order-book tickers | `tickers=A,B` is read as one unknown ticker and returns **200 with an empty book**, no error | Send repeated params, `tickers=A&tickers=B`, at most 100 per call |
| Unknown tickers | 200 with empty arrays, not 404 | Counted as `empty` in the book-shape check |
| Rate limits | 429 with no `Retry-After` header (Basic tier, about 20 requests/s) | Throttle to about 16/s, exponential backoff with jitter |
| Data spread over three levels | category, tags, sources and fees are on the **series**; rules, prices and times on the **market** | Join series → event → market; event-level overrides win |
| Quote skew | Market object and order book come from two requests seconds apart | Book is the source of truth; mismatches are counted |
| Missing quotes | Kalshi shows no bid as `0` and no ask as `1` on the market object | Converted to `null` |
| Rule text defects | e.g. `KXFEDDECISION-26DEC-H25` reads "Hike   25 bps", where the context suggests "Hike >25 bps" | Kept verbatim; matching should not trust single characters |
| Snapshot gaps | Sleep or network loss skips rounds | Flagged in `rounds.jsonl` |

## Integration notes

- Bill's pricing adapter (`backend/src/arbscan/payoff/adapters.py` on branch `find_arb`) reads these records directly: `asks_yes` / `asks_no` (falling back to the bids), `fee_type` / `fee_multiplier`, `close_time_utc` / `expected_expiration_utc`, `fetched_at_utc`, `status`.
- `backend/src/arbscan/contracts.py` expects prices and sizes as **Decimal strings** and the venue as `"KALSHI"`. Records here use floats and `"kalshi"`, so convert at the boundary.
- Kalshi and Polymarket must be pulled **at the same time** (within a minute or two) for an evaluation set. Otherwise most spreads are artefacts of time skew. The 2026-12-01 pull is fine for development but not on its own for the final evaluation.
- The fee formula is not applied here. `fee_type` and `fee_multiplier` are passed through as Kalshi reports them, to be checked against Kalshi's current fee schedule.

## Layout

```
kalshi/
  kalshi_agent/
    config.py      parameters (categories to exclude, days to close, min volume, book depth, throttling)
    client.py      HTTP: throttling, retry with backoff on 429 / 5xx / network errors, cursor pagination
    fetch.py       series, open events with nested markets, batch order books
    filters.py     filter funnel with counts per stage
    normalize.py   unified record, bids → asks
    quality.py     integrity report
    agent.py       run(config) -> {"records", "report"}
  scripts/
    fetch_kalshi.py       one full pull, writes data/ and samples/
    record_snapshots.py   order-book snapshot recorder
  tests/                  offline tests; fixtures are real API responses saved on 2026-12-01
  samples/                small committed samples
```

API facts were checked against docs.kalshi.com and live responses on 2026-12-01. Base URL: `https://external-api.kalshi.com/trade-api/v2`.
