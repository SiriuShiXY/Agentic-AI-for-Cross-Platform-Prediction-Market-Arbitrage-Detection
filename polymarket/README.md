# Polymarket Live L2 Orderbook Pipeline

## Overview

A real-time Polymarket L2 orderbook recorder for the
Agentic AI Cross-Platform Prediction Market Arbitrage project.

The pipeline collects live market data through the official
Polymarket WebSocket API, reconstructs full L2 orderbooks,
and stores normalized records in a Kalshi-compatible SQL schema.

## Pipeline Architecture

WebSocket API
-> Orderbook Reconstruction
-> Normalization
-> Data Quality Validation
-> SHA-1 Deduplication
-> SQL Database

## Current Features

- Official public WebSocket connection
- Multi-market subscription
- 199 Fed-related markets and 398 YES/NO orderbooks
- Real-time L2 orderbook reconstruction
- Decimal-based price and size processing
- Full-book storage on change
- Automatic reconnection and orderbook recovery
- External JSON watchlist
- Kalshi-compatible database schema

## Installation

Tested with Python 3.14.

From the polymarket directory:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

Start the live recorder:

```bash
python main.py
```

Stop the recorder using Ctrl+C.

The default database is:

data/polymarket_live_v2.sqlite

A custom database URL can be provided:

```bash
DATABASE_URL="sqlite:///data/live.sqlite" python main.py
```

## Market Coverage

The current watchlist contains 199 Fed-related binary markets,
including interest rate decisions, federal funds rates,
Treasury yields and Fed personnel-related markets.

Watchlist file:

data/fed_markets_discovered.json

The watchlist is currently loaded at startup.
Restart the recorder after modifying the watchlist.

## Database Schema

The recorder uses SQLAlchemy with three tables:

- orderbook_ticks
- poll_rounds
- feed_events

The schema is aligned with the Kalshi recorder.

### Data Conventions

- Venue: POLYMARKET
- Market ID: Polymarket condition ID
- Outcome: YES / NO
- Source: polymarket_ws
- Timestamps: UTC Unix milliseconds
- Prices: 0 to 1
- Sizes: contracts
- L2 ladders: JSON arrays of decimal strings
- Bids: descending price order
- Asks: ascending price order
- Deduplication: SHA-1 of bids + "|" + asks
- round_ts_ms: NULL for WebSocket records

## Sample Database

samples/fed_live_test.sqlite

Local test results:

| Metric | Result |
|---|---:|
| Markets | 199 |
| YES/NO orderbooks | 398 |
| Stored records | 8,032 |
| Market coverage | 100% |
| Missing orderbooks | 0 |
| Invalid records | 0 |
| Hash mismatches | 0 |
| Collection span | 53.82 seconds |
| Average records per second | 149.25 |
| Database size | 13.57 MiB |
| Database integrity | Passed |

## Cross-Platform Compatibility

The Polymarket recorder follows the Kalshi recorder's
column definitions, timestamp conventions, L2 serialization,
index structure and deduplication algorithm.

Kalshi currently uses REST polling, while Polymarket uses
an event-driven WebSocket connection.

## Current Limitations and Future Work

- Dynamic watchlist updates
- Logging and performance optimization
- Long-duration stability testing
- Shared database concurrent-write testing
- PostgreSQL integration testing
- Raw WebSocket event completeness verification

Multiple updates within one WebSocket message may be
consolidated into one stored orderbook state.

The current version is intended for local testing and
team integration before server deployment.
