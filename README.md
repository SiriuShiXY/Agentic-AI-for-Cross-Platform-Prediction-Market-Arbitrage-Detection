# arb-scanner · Kalshi × Polymarket cross-venue arbitrage scanner

IEOR E4011 Team 4 · **Milestone 1**: one manually confirmed equivalent pair of Kalshi / Polymarket binary contracts, taken end to end through

```
order books → deterministic arbitrage pricing (Python Decimal) → PostgreSQL → FastAPI → Next.js
```

This milestone is read-only data and paper simulation. The sample is **synthetic** (`SYNTHETIC`) and the match verdict is **manual** (`MANUAL`); both labels are carried in the database, the API and the pages.

## Run it

You need Docker (with Compose v2) and make. Everything else runs in containers.

```bash
make demo
```

`make demo` always starts from an empty database: delete the data volume → build the images → start PostgreSQL → apply the Alembic migrations → import the synthetic FOMC sample → evaluate one round → start the API and the web app → check the results.

| What | Where |
| --- | --- |
| Scanner list | <http://localhost:3000> |
| Pair Detail (direction A, passes) | <http://localhost:3000/runs/9f93baeb-38e8-5d94-8d15-90a3286f3eba/evaluations/56eb4218-9d02-570b-a4d0-8b4a2a43fba4> |
| Pair Detail (direction B, eliminated) | <http://localhost:3000/runs/9f93baeb-38e8-5d94-8d15-90a3286f3eba/evaluations/0047893a-bb0b-5e15-85d8-fd921bd6f5f7> |
| API | <http://localhost:8000/api/runs> (docs at <http://localhost:8000/docs>) |

Row ids are derived from natural keys, so these links are the same on every machine and after every `make demo`. If a port is taken, change `WEB_PORT` / `API_PORT` / `POSTGRES_PORT` in `.env` (created from `.env.example` on first run). All ports are bound to `127.0.0.1` only.

| Command | What it does |
| --- | --- |
| `make demo` | Full run from an empty database, then the check |
| `make verify` | Checks database = API = pages = the sample's expected values, and models = migrations |
| `make urls` | Prints the page and API addresses of the latest run |
| `make test` | Unit tests (pricing, contracts, sample, the check itself); no database needed |
| `make up` / `make down` | Start / stop, keeping the data |
| `make reset` | Stop and delete the data volume |
| `make psql` | Open psql in the database |

## The sample and the worked example

`fixtures/fomc_synthetic_v1.json` holds one pair of contracts on whether the FOMC lowers rates in December 2026, the two rule texts, one manual verdict and the four order books of a single round. All of it is hand-built; none of it is real venue data.

The books reproduce the 100-contract example in section 03 of the design document, and the evaluation has to match it:

| Direction | Result |
| --- | --- |
| A: buy Kalshi YES + buy Polymarket NO | Kalshi 60 @ 0.44 + 40 @ 0.47 = **45.20**; Polymarket 100 @ 0.50 = **50.00**; fees **2.60**; net profit 100 − 45.20 − 50.00 − 2.60 = **2.20** (pass) |
| B: buy Kalshi NO + buy Polymarket YES | Gross spread 1 − 0.58 − 0.52 = −0.10 (no positive gross spread, eliminated) |

Two things to know:

- **The fee is a demo assumption.** The design document gives only "total fees 2.60". The sample models it as a flat 0.013 per contract on each leg (`PER_CONTRACT`). It is not either venue's published fee schedule; real schedules plug into `contracts.FeeSchedule`.
- **The verdict is hand-written.** The `MANUAL` verdict compares the two synthetic rule texts in the sample, and its `decided_by` reads "demo sample author (pending team review)". A real rule sample needs a fresh review signed by a team member.

## How the pricing works

`backend/src/arbscan/pricing.py`: pure functions, `Decimal` throughout, run in a context that raises instead of rounding. Nothing is quantised.

1. **Books valid** – both legs need a snapshot with asks; otherwise the result is insufficient data.
2. **Gross-spread pre-screen** – `payout per pair − best Kalshi ask − best Polymarket ask`, for both directions; not positive means eliminated.
3. **Match verdict** – only an `EQUIVALENT` verdict for the current rule versions lets a pair through; once a rule text changes, the old verdict no longer applies.
4. **Depth walk and fees** – buy asks cheapest first up to the target (or up to what the books can fill), cost and fee per level, then `net profit = position × payout − cost of both legs − fees of both legs`.

An evaluation that clears all four gates is a `PASS`. That holds for the stored snapshots and under the run's stated assumptions, the main one being that both legs fill in full at the snapshot prices. Execution stress testing (slippage, a second leg that fills partly or not at all) is out of scope for this project.

Every evaluation keeps its direction, both order-book snapshot ids and the full working (`evaluations.details`). Evaluating a run again overwrites on `(run_id, pair_id, direction, method)`, so there are never duplicate rows.

## Layout

```
backend/     Python: shared contracts, pricing, SQLAlchemy models, Alembic migrations, FastAPI, CLI, tests
  src/arbscan/contracts.py   NormalizedMarket · OrderBookSnapshot · MatchVerdict · EvaluationResult
  src/arbscan/pricing.py     deterministic pricing
  src/arbscan/evaluator.py   stored snapshots → pricing → stored evaluations
  src/arbscan/api/           read-only API
  src/arbscan/verify.py      the consistency check
  migrations/                Alembic (markets, market_rule_versions, scan_runs, book_snapshots,
                             candidate_pairs, match_verdicts, evaluations)
fixtures/    frozen samples
web/         Next.js: Scanner and Pair Detail (server-rendered, reading the API)
```

API: `GET /api/runs`, `GET /api/runs/{id}/evaluations`, `GET /api/runs/{id}/evaluations/{evaluation_id}`. Prices and amounts travel as strings; the web app displays them and never computes with them.

To work on the backend locally: `cd backend && uv sync && uv run pytest`. Dependencies are locked in `backend/uv.lock` and `web/package-lock.json`.

## Next milestone

Live collection (Kalshi / Polymarket adapters), automatic pair finding, the Langflow verification agent, the worker and langflow services, and the Evaluation funnel page.
