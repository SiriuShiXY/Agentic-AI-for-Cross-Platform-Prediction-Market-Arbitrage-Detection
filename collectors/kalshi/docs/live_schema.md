# Live order-book tables (draft for alignment with the Polymarket recorder)

Status: draft. Column names and types are proposed by the Kalshi side and still need to be agreed with the Polymarket recorder before the shared database is set up.

## Conventions
- **Time:** UTC, integer milliseconds since the Unix epoch (`*_ts_ms`). Same unit as the Polymarket recorder and the historical backtest data.
- **Venue:** upper case, `KALSHI` / `POLYMARKET`, matching `Venue` in `demo/backend/src/arbscan/contracts.py`.
- **Outcome:** `YES` / `NO`. A binary market produces two books, one per outcome, each with its own bids and asks.
- **Prices and sizes:** decimals. Prices are in 0–1 (one contract pays 1 dollar), sizes are contracts. L1 columns are SQL `NUMERIC`; the full ladders are JSON arrays of **strings** so no float rounding is introduced.
- **Ladders:** `[["price", "size"], ...]`, best price first (bids high→low, asks low→high). An empty side is `[]`.

## `orderbook_ticks`: one row per (market, outcome) each time its book changes
| Column | Type | Meaning |
|---|---|---|
| `id` | integer PK | |
| `venue` | text | `KALSHI` / `POLYMARKET` |
| `market_id` | text | Kalshi ticker, e.g. `KXFEDDECISION-26DEC-H25`; Polymarket: to be agreed |
| `outcome` | text | `YES` / `NO` |
| `source` | text | how it was obtained: `kalshi_rest` (polling) or `kalshi_ws` (websocket); Polymarket: `polymarket_ws` |
| `round_ts_ms` | bigint | scheduled polling tick (null for push feeds); joins `poll_rounds` |
| `recv_ts_ms` | bigint | when our server received the book |
| `source_ts_ms` | bigint | timestamp from the venue / vendor; **null for Kalshi REST**, which sends none |
| `best_bid`, `best_bid_size`, `best_ask`, `best_ask_size` | numeric | top of book (L1); null when that side is empty |
| `n_bid_levels`, `n_ask_levels` | integer | ladder lengths |
| `bids`, `asks` | text (JSON) | full ladders (L2) |
| `book_hash` | text | SHA-1 of the two ladders; identical consecutive books are not written |

Index: `(market_id, outcome, recv_ts_ms)`.

**Reading the book at time t:** take the latest row with `recv_ts_ms <= t` for that market and outcome (forward fill). For polled sources this is only valid if a successful round in `poll_rounds` covers t; otherwise t falls in a gap.

## `poll_rounds`: one row per polling round (polled sources only)
`source, round_ts_ms, started_ms, finished_ms, n_markets, n_books, n_changed_rows, n_requests, skipped_ticks, error`

It records that a round happened even when nothing changed, so "no new row" can be told apart from "not polled". `skipped_ticks` counts grid ticks missed because the previous round ran late.

## `feed_events`: connection and recorder log
`ts_ms, source, event, detail` with `event` in `start`, `stop`, `error`, `watchlist_update` (later also `connect` / `disconnect` for push feeds).

## Kalshi specifics
- Kalshi publishes bids only. The YES book's asks are `1 − NO bid` (same size), and the NO book's asks are `1 − YES bid`. Both rows come from the same Kalshi response, so they always change together.
- Kalshi REST books carry no exchange timestamp; `recv_ts_ms` is the best available time.
- `source = kalshi_ws` (authenticated websocket): one row per changed book after each `orderbook_delta`, same columns and formats as REST. `round_ts_ms` is null; `source_ts_ms` is the delta's `ts_ms` (for the initial snapshot, Kalshi's send time `sending_ts_ms`). `poll_rounds` is not used; connection state is in `feed_events` (`connect`, `subscribed`, `disconnect`, `seq_gap`).

## Questions for the Polymarket side
Answered by the Polymarket recorder on the `polymarket` branch (2026-12-03): (1) `market_id` is the condition id; (2) it rebuilds the book from websocket deltas and stores a full-book row on change, like here. (3) is still open.

1. `market_id`: condition id, token id, or slug? Polymarket has one token per outcome, so `(market_id, outcome)` maps to a token.
2. Is a full-book row on change workable for the Polymarket feed too (the websocket sends deltas, so the recorder would apply them and store the result), or should deltas be stored as well?
3. One shared database, or one per venue joined by Sirius?
