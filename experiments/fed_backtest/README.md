# Fed backtest: every cross-venue pair of the Fed folder, replayed at executable prices

This folder is the backtest behind the final presentation. It takes the recorded Fed data folder
(every Fed contract with an order book on Kalshi and Polymarket, 2026-05-14 to 2026-05-22, from
pmxt's archives; see `scripts/seeker_eval/fed_folder.py`), reviews the cross-venue pairs from
their full rule texts, rebuilds each leg's ask ladder tick by tick, and runs the team's replay
(`experiments/fed_replay/replay.py`, unchanged) over them. Nothing here places an order.

All scripts read the folder through `paths.py`:

| name | what | default |
|---|---|---|
| `FED_FOLDER` | the Fed data folder | `/Volumes/T7/data/Fed` |
| `FED_BACKTEST_WORK` | where outputs go (`out_b/`, `review/`) | `./work` beside these scripts |

Run every step from the work folder (`cd "$FED_BACKTEST_WORK"`), with a Python 3.12+ that has
this folder's `requirements.txt` (`python -m venv .venv && .venv/bin/pip install -r
experiments/fed_backtest/requirements.txt`). `-I` keeps the current folder off the import path.

## Inputs kept in the repository

`inputs/` holds what the first steps produced, so the replay can be rerun without them:

* `markets.json` - public metadata of every contract (B2), from the venues' own APIs.
* `pairs.json` - every cross-venue relation, reviewed from the full rules text (B2,
  `build_pairs.py`): `rules_match` is `yes` (same quantity, period and bucket edges) or `unclear`.
* `fees_window.json` - fees in force during the window; `fees_today.json` - fees as published
  on 2026-12-02; `fees.json` - the shape the replay reads.

```bash
mkdir -p "$FED_BACKTEST_WORK/out_b" && cp experiments/fed_backtest/inputs/*.json "$FED_BACKTEST_WORK/out_b/"
```

## Steps

| step | script | reads | writes |
|---|---|---|---|
| B1 inventory | `inventory.py FED OUT_JSON` | the folder's parquet files | rows, spans and gaps per contract |
| B2 metadata | `fetch_meta.py FED/contracts.jsonl out_b` | public Kalshi and Gamma endpoints | `out_b/api/` |
| B2 markets | `build_markets.py` | `contracts.jsonl`, `out_b/api/` | `out_b/markets.json` |
| B2 pairs | `build_pairs.py` | `out_b/markets.json` | `out_b/pairs.json` |
| B4 books | `build_books.py FED out_b/pairs.json out_b/books` | order books | one ask ladder per leg |
| B5 prices | `build_prices.py FED out_b/prices_last_trade.csv` | trades | last-trade prices for the naive comparison |
| B4/B5 replay | `run_all_b4.sh` (or `run_replay.py ...`) | `out_b/books`, `out_b/pairs.json` | `out_b/main*`, `out_b/unclear*` |
| follow-ups | `followups.py out_b/main_gap900` | a run, `markets.json` | return on capital, naive vs executable |
| audit | `audit_episodes.py RUN BOOKS PAIRS FEES FED` | a run and the raw books | episodes recomputed from the venues' quotes |
| pairs report | `pairs_report.py RUN` | a run | the pairs behind its headline episodes |
| B7 example | `relation_example.py out_b OUT` | books | one cross-horizon relation worked through |
| B8 settlement | `settlement_check.py out_b/markets.json out_b/pairs.json OUT` | markets, pairs | what each hedge paid at settlement |
| dataset cards | `d1_dataset_card.py`, `d2_dataset_card.py` | the folder | `review/dataset_card*.json` |
| pair review | `make_review26_json.py`, `make_review26.py` | `out_b/main_gap900` | `review/pairs26_*` (a person's review sheet) |
| slide numbers | `s8_slide8.py`, `s9_dataset_stats.py`, `s11_rows.py` | `out_b`, the folder | `review/s*.json` |
| checks | `check_poly_order.py FOLDER...`, `dump_rules.py CONTRACTS [GROUP...]` | the folder | which clock orders Polymarket rows; rule texts per group |

`run_replay.py` explains liveness and the shard split; `experiments/fed_replay/README.md` defines
hedges, episodes and the headline count. `run_all_b4.sh` calls `out_b/main` (60 s gap) its
headline; the slide numbers (`s8_slide8.py`) come from `out_b/main_gap900` (900 s gap). Both use
pairs whose rules match, the venue clock and the fees in force in the window.
