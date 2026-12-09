# arb-scanner · Kalshi × Polymarket cross-venue arbitrage scanner

IEOR E4011 Team 4. The scanner watches pairs of binary contracts that are listed on both Kalshi and Polymarket, and reports when buying one side on each venue costs less than the pair pays out:

```
order books → deterministic pricing (Python Decimal) → PostgreSQL → FastAPI → Next.js
```

It only reads public market data and does paper calculations. Nothing here places an order or connects to a trading account.

Three kinds of results live side by side and are always labelled:

- **Live** (`LIVE`): Fed-decision markets read from both venues by the worker, priced on the full order books it stores.
- **History**: the time before the worker started, from Kalshi's own price history and an archive of Polymarket's order books. Best prices only, with Kalshi's size assumed; kept in its own tables and never added to the live figures.
- **Synthetic** (`SYNTHETIC`): a hand-built sample that reproduces the design document's worked example. It never counts towards the live figures.

Beside them, the **trading side** keeps recorded tick-level order books in SQL and runs a simulated executor over them. Its runs are in tables of their own and are described under "The trading side".

## What is in this repository

One project, from finding pairs to replaying them. `demo/` is what runs, `collectors/` gets order books into SQL, `backtest/` is the research behind it (see [Layout](#layout)):

| Part | Where | What it is |
| --- | --- | --- |
| Web app | `demo/web/` | Two pages: **Live** (both venues' L2 order books as they move) and **Watchlist** (the "Ask the Seeker" box, candidates to approve or reject, tracked pairs). A **Daily update** bar under the top bar shows what the Verifier found changed, rule texts first |
| API, worker, agents | `demo/backend/` | Pricing, storage, live collection, the Verifier, the Seeker, the tick store and the simulated executor (Python, PostgreSQL, FastAPI) |
| Agents in Langflow | `demo/langflow/` | The rules-reading Seeker (an Agent with the `check_sets` tool), the "Ask the Seeker" desk, the reader; `demo/langflow/setup.py` builds the flows |
| Collectors | `collectors/kalshi/`, `collectors/polymarket/`, `collectors/pmxt/` | Stand-alone recorders of each venue's Fed order books into SQL (`make collect-kalshi`, `make collect-polymarket`), and the loader of pmxt's archived books into the tick store |
| Benchmark | `backtest/baseline300/` | The past project's 300 hand labels; the matcher as a tool-calling agent, titles only and with the rules |
| Backtests | `backtest/fed_replay/`, `backtest/fed_backtest/`, `backtest/seeker_eval/` | The order-book replay, the full Fed-folder backtest, the Seeker's evaluation |
| Semantic matching | `demo/backend/src/arbscan/semantic_matching/`, `demo/backend/src/arbscan/payoff/`, `backtest/semantic/semantic_experiment.py` | Set-based market logic, TF-IDF candidate retrieval, payoff checks ([backtest/semantic/README.md](backtest/semantic/README.md), [docs/payoff-handoff.md](docs/payoff-handoff.md)) |

The recorded Fed data (order books and trades of every Fed contract on both venues, 2026-05-14 to 05-22) is not in the repository: it is 421 MB on an external drive, built from pmxt's public archives by `backtest/seeker_eval/fed_folder.py`. Commands that need it take its path as `FED_FOLDER` (default `/Volumes/T7/data/Fed`); everything else runs without it.

## Run it

You need Docker (with Compose v2) and make. Everything else runs in containers.

```bash
make live
```

`make live` migrates the database and starts the API, the web app and the worker. The worker reads the open Fed-decision markets on both venues, proposes candidate pairs, and then prices every pair on a schedule. Beside that it reads the last 30 days of history and keeps it current: the last day within a minute or two, the rest in about twenty minutes (it fetches 4 to 8 GB from the order-book archive once; see below to turn that off).

| Page | Address | What it shows |
| --- | --- | --- |
| Live | <http://localhost:3000/live> | Both venues' order books as they move: a YES ladder per venue for the pair you pick, the best prices of every pair, the cross between the venues, and a tape of every level change. Straight from the venues' public feeds, not stored |
| Watchlist | <http://localhost:3000/watchlist> | Tracked pairs with live quotes, and candidates waiting for a person to approve or reject them. Opening a pair shows its rule texts, its review form and a chart of its price history; "Detail" on a quote shows the whole calculation behind it |
| API | <http://localhost:8000/docs> | Every endpoint, with what it returns |

**Kalshi over its WebSocket (optional).** Without a key the Live page reads Kalshi's public REST books once a second. With a Kalshi API key the API holds Kalshi's WebSocket and the page gets every change (the Kalshi badge on the page says `streaming` or `REST every 1 s`; hover it for the reason when it is REST). Only market data is read. Put the key ID in `.env` and the private key next to it, never in git:

```bash
# .env
KALSHI_API_KEY_ID=<your key id>
# then either the key file (a Mac):    secrets/kalshi_private_key.pem
# or the PEM itself in .env (a server): KALSHI_PRIVATE_KEY=-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----
make live
```

Whoever runs `make live` needs a key of their own on that machine; the repository never holds one.

<http://localhost:3000> opens the Live page. The web app has only these two pages; everything else that is stored is read through the API or printed by a command:

| What | Where |
| --- | --- |
| Arbitrage episodes the scanner found in the last days, and their totals | `GET /api/overview?days=7`, `GET /api/episodes.csv` |
| Past arbitrages estimated from price history, over every pair | `GET /api/history?days=7`, `GET /api/history.csv` |
| How many evaluations survive each gate | `GET /api/funnel?days=7`, `GET /api/funnel.csv` |
| Scan runs and every evaluation of one | `GET /api/runs`, `GET /api/runs/{run_id}/evaluations` |
| The Verifier's latest report, and the queue it leaves for the Seeker | `GET /api/agents/verifier`, `GET /api/agents/seeker/tasks`; `make verifier` runs it now and prints its report |
| What the Seeker recommends | `GET /api/agents/seeker` |
| The simulated executor's runs | `GET /api/executor`, `GET /api/executor/runs/{run_id}/trades.csv`; `make executor` runs the standard set again and prints each run |

**Nothing counts until a person approves it.** Candidate pairs are proposed by matching market names. Open one from the Watchlist, compare the two rule texts side by side, and approve or reject it. Only approved pairs can pass the verdict gate, so only they show up as arbitrages. If a venue later changes its rule text, the approval stops applying and the pair goes back to awaiting review.

| Command | What it does |
| --- | --- |
| `make live` | Start live collection (API, web app, worker) |
| `make down` | Stop everything, keep the data |
| `make logs` | Follow the logs, the worker's rounds included |
| `make backfill` | Read the history now: venue price history and archived order books (the worker also does this every hour) |
| `make verifier` | Run the Verifier now: both venues' fee rules, the topic's contracts, the Seeker's queue (the worker also does this once a day) |
| `make executor` | Run the simulated executor's standard set over the stored ticks and replace its earlier results (about five minutes; no order is sent) |
| `make sample` | Add or re-check the synthetic sample without touching live data |
| `make demo` | Rebuild from an **empty** database with only the synthetic sample (refuses if live data exists, unless `FORCE=1`) |
| `make verify` | Check database = API = each evaluation's page = the sample's expected values, and models = migrations. When an executor run is stored, also its totals = its trades added up = API |
| `make test` | Unit tests; no database needed |
| `make reset` | Stop everything and delete the database, collected live data included |
| `make psql` | Open psql in the database |

Settings are in `.env` (created from `.env.example` on first run): ports, scan interval, book depth, position cap, how far back and at what size the price history is estimated, the Verifier's schedule, and an optional Claude API key for its model review. All ports are bound to `127.0.0.1` only.

Disk use: with the defaults (20 pairs, a round every 30 seconds, 10 price levels per side) the database grows by roughly 0.3 GB a day. Raise `SCAN_INTERVAL_SECONDS` to trade time resolution for space. The history adds about 320 MB for the first 30 days and 11 MB a day after that.

## The agents

Before a pair is tracked, three steps prepare it. The first two are agents; the third is a person.

| Step | What it does | State |
| --- | --- | --- |
| **Verifier** | Once a day: checks that the fee rules the scanner assumes are the ones both venues state, reads every watchlist contract's rules again from its venue, lists every contract of the topic, and queues what is new. What changed is shown in the Daily update bar | Built |
| **Seeker** | Reads each Kalshi contract with its Polymarket candidates and both rule texts, writes them as sets of outcomes and lets exact set arithmetic decide which pay in the same cases (the rules-reading agent, in Langflow). The relations Seeker beside it derives all five kinds of relation by code | Built for the Fed topic: below, and [docs/seeker.md](docs/seeker.md) |
| **A person** | Compares the two rule texts on the Watchlist and approves or rejects the pair | Built |

No agent approves anything, and nothing an agent writes changes a price: the fees used in pricing still come from the venue adapters. An agent reports, and fills the next step's queue.

### The Verifier

It watches a *topic*, which is wider than what the scanner can pair. The Fed topic is every series Kalshi tags `Fed` (37 of them) and every event Polymarket tags `fed` or `fed-rates`: about 650 and 200 open contracts, of which the Fed-decision markets the name matcher pairs are 50 and 20.

- **Fee sources.** Ten places where the venues state their fees. On Kalshi: the fee type and multiplier of every series of the topic, scheduled fee changes and event-level fee overrides (API), the Fee Rounding page of the API docs, and the Help Center's fees article. On Polymarket: the fee schedule of every market of the topic (API), the Fees page, the Trading Fees section of Market Details, and the Taker Rebate Program page. Each is compared with the version stored before, API fields entry by entry and pages as text, so a newly listed market is not mistaken for a fee change. Every new version is kept with the date it was first seen, so a replay of an older period can use the fees in force then.
- **Published figures.** A page that changed says only that something changed. So the Verifier also recomputes, with the scanner's own fee code, the figures the venues publish: the worked example on Kalshi's Fee Rounding page (the fee before rounding, which is where the 0.07 coefficient is checked, then the fill rounding and the order rounding) and Polymarket's formula, category rate, fee table and rounding. A figure that no longer matches, or a passage that is gone, needs a person.
- **Contracts.** Every open contract of the topic on both venues is recorded. From the second run on, a contract that was not there before is new, one that is no longer listed is marked, and a changed rule text is noticed.
- **Hand-off.** Every contract that is not yet part of a pair goes into the Seeker's queue: one open task per contract, with the reason it is there (listed before the first run, newly listed, or rules changed).
- **Model review (optional).** With `ANTHROPIC_API_KEY` in `.env`, a Claude model reads the pages and the differences and says, per venue, whether anything changes a fee the scanner charges. It has one tool: it can ask the scanner's fee code what it charges for a fill, to check an example no fixed check covers. Every quote it gives is looked up in the source by code and marked when it is not there, and every fee it asked for is kept with the report. It is called only when something is new, and what the program found is never overruled by it. Without a key everything else runs unchanged and the report says that no model read it.

- **Watchlist rules.** Every open contract of a watchlist pair is read again from its venue and stored the way discovery stores it, so a rule text not seen before becomes a new rule version. An approval is tied to the rule versions it was made for, so an approved pair whose rules changed is back to awaiting review without anyone touching it. The report lists each such change since the previous run with the text before and after; `GET /api/agents/daily` serves it, and the **Daily update** bar under the top bar of every page shows it (red when a watchlist rule changed, with the removed and added words marked). Topic contracts whose rules changed are listed there too, with both texts.

What it cannot read: Kalshi's fee schedule PDF. Kalshi's website answers programs with a browser check, so the PDF is attempted, reported as unreadable, and left for a person to open.

A finding is either a note or something to look at. A run with something to look at ends with the status `ATTENTION`, which `make verifier` prints and `GET /api/agents/verifier` serves; a fee change, a failed figure, an event-level fee override (which the scanner does not model yet) and a page that stopped being readable all count.

### The hand-off, for whatever reads it

| Table | What it holds |
| --- | --- |
| `agent_runs` | One row per run of an agent, with its whole report as JSON |
| `fee_source_versions` | What each fee source said, appended whenever it says something new |
| `topic_contracts` | Every contract of a topic: venue, id, title, event, series, family, rule text, the venue's fee fields, when it was listed and closes, when it was first and last seen |
| `seeker_tasks` | The queue. `contract_id` points at `topic_contracts`; `reason` is `BASELINE`, `NEW_CONTRACT` or `RULES_CHANGED`; `status` goes from `PENDING` to `DONE` or `DISMISSED`, with `handled_at`, `handled_run_id` and a free-form `result` |

At most one task per contract is `PENDING`. A contract that is delisted before anyone handles its task has the task dismissed by the next Verifier run. `GET /api/agents/seeker/tasks` serves the queue, `GET /api/agents/verifier` the latest report.

### The rules-reading Seeker: one flow in Langflow

The Seeker is the benchmark's tool-calling agent run as one Langflow flow, `seeker-agent`: an Agent node (LangChain's tool-calling agent underneath) with one tool, **Check Sets** (`demo/langflow/components/arbscan/check_sets.py`).

- **One copy of the prompt and the tool.** The prompt (four variants: titles or rules, with or without relations mode), the tool's schema, `check_sets` and the relations finder live in `demo/backend/src/arbscan/agents/rules_seeker/` (`prompt.py`, `check.py`, `relations.py`). `make agent` writes the default variant - rules and relations mode - into the flow's Agent node, so the prompt is visible in Langflow; the benchmark script imports the same modules, and a test holds it to that.
- **The tool decides, the model does not.** The agent writes the Kalshi contract and every candidate as a set of outcomes and calls Check Sets, which forwards the call to `POST /api/seeker-agent/check`. There exact set arithmetic decides `same`, `complement`, `related` (a one-sided relation or a group: one inside the other, exclusive, exhaustive, a group covering one side, each with what to buy), `no_match`, `needs_rules` or `needs_review`, and the call is kept with the run. The verdict of a contract is the one of its last call, never the model's prose. At most three calls per contract; a doubt once raised stays.
- **The data source is an input.** Whoever asks the flow sends the item as the message and, as tweaks, the run the item belongs to (Check Sets' *Run* field) and the prompt variant. The same flow reads three sources:

| Source | How it is asked | Stored as |
| --- | --- | --- |
| live Fed markets the scanner collects (`make live`) | `make seeker-live` | Seeker run `fed-live` |
| the recorded Fed folder | `make seeker-agent` | Seeker run `fed-agent` (the desk's default) |
| the 300-label benchmark, the Fed experiments | `backtest/baseline300/agent.py --langflow URL`, `backtest/fed_agent/run.py --langflow URL`, `backtest/fed_agent/relations_run.py --langflow URL` | experiment runs (`/api/seeker-agent/runs`), which the desk never reads |

```bash
make agent           # Langflow, with the flows (once)
make seeker-agent    # one conversation per Kalshi contract of the Fed folder
make seeker-agent SEEKER_AGENT_ARGS="--series KXFEDDECISION --limit 5 --name fed-agent-sample"   # a sample
make seeker-live     # the same flow over the open Fed markets the scanner collects now
```

For every Kalshi contract the Polymarket candidates are found by TF-IDF over title, event, label and rules (`arbscan.semantic_matching.discovery`), and each hit brings the rest of its Polymarket event along. `--no-relations` asks for `same` and `complement` only, as the first benchmark runs did.

The benchmark numbers below were measured on the direct path (the script calling OpenAI's API itself, before the flow existed). The experiment scripts still have that path; `--langflow` sends the same items through the flow instead. The flow's agent loop is LangChain's, so a run through it is a new run, not a reproduction of these numbers; it has not been run on the benchmark yet.

| | all (300) |
| --- | --- |
| gpt-4.1 in 2025 (the past project) | 210 = 70.0% |
| the agent, titles only (gpt-4.1, one repetition) | 270 = 90.0% |
| the agent with both rule texts (gpt-4.1, one repetition) | 265 = 88.3% |

That is on the past project's 300 hand labels (`backtest/baseline300/`), direct path. A finished Fed run is stored as a Seeker run named `fed-agent`; its one-to-one `same` verdicts read from both rule texts are the pairs the "Ask the Seeker" box can add. `GET /api/seeker-agent` shows the newest run contract by contract. A five-contract sample on 2026-12-04 (`gpt-5.6-luna` in Langflow) took 26 s and 63k tokens, about 12.6k per contract, and paired June "hold" and June "hike 25" correctly; it set aside June "cut 25" and July "hold", which the rules do pair, so the model reading matters as much as on the benchmark.

### Candidates the Seeker reads in

By default the Watchlist's "Candidates awaiting review" holds every pair the worker's name matcher proposes, so it is full a minute after `make live`. With

```bash
WATCHLIST_CANDIDATES=seeker     # in .env, then `make live` again
```

the Seeker feeds that list instead (`agents/candidates.py`). The list starts empty. `make seeker-live` reads each open Kalshi Fed contract with its Polymarket candidates and both rule texts, and a name-matched pair appears on the list as soon as the run reads it as paying in exactly the same cases: one pair after another while the run is going, with the page following it. A pair the "Ask the Seeker" box adds (below) appears on the list too, from the moment it is added. The next run starts the list empty again, and `make seeker-clear` empties it without a run: what the run read and what the box added before that moment are both off the list. `make seeker-clear` also takes every rejection back, so that a rejected pair can be found and listed again (a rejected pair is not scanned, and neither a run nor the box lists it): each is recorded as one more line in the pair's review history, under the name `make seeker-clear`, and the rejection stays there. A new run alone does not take rejections back. Approved pairs stay approved; `make seeker-clear SEEKER_CLEAR_ARGS=--keep-rejected` leaves the rejections in force too.

Only what the list shows changes. The pairs stay stored, the worker prices the open ones every round and the Live page shows all of them (unless `LIVE_PAIRS=approved`, below); no pair, run or decision is deleted. Pairs a person approved or rejected are never held back, and neither are pairs proposed by hand. The run creates no pair: one it reads as the same but the name matcher did not pair is counted on the page and not listed.

A pair can therefore be stored without being listed. The box treats such a pair as not yet on the watchlist: asked for it, it puts the pair on the list (nothing new is stored; the pair is stamped with the moment) and answers "added".

In this mode the live run does not become the run the box below answers from, unless no other Seeker run is stored or `SEEKER_DESK_SOURCE=fed-live` names it.

`GET /api/candidates` returns the listed pairs and where the run stands; a run that kept nothing for 15 minutes is shown as stopped. The five-contract sample above took about 5 s per contract, so the 50 Kalshi contracts open in December 2026 are an estimated 4 to 5 minutes; `make seeker-live SEEKER_AGENT_ARGS="--limit 10"` reads the first ten.

### Only approved pairs on the Live page

By default the Live page shows every open pair nobody rejected, so it is full as soon as the worker has proposed its pairs. With

```bash
LIVE_PAIRS=approved             # in .env, then `make live` again
```

it shows a pair only once a person has approved it. The page starts empty and says so. On the Watchlist, "Compare rules and decide" opens a candidate with both rule texts; "Approve and track" there needs the reviewer's name, and the pair is then on the Live page with both venues' books. "Back to awaiting review" or "Reject" takes it off again, and so does a rule text that a venue changes, because the approval was for the two texts as they were.

The page streams order books, so it can only show a pair whose two markets are open. An approved pair of a market that has closed or settled (a pair from the recorded data folder, say) is tracked on the Watchlist and not shown here; the page and the notice after the approval say so.

Only the Live page changes (`api/ticker.py`): Kalshi's books are read for the pairs on it, and the worker scans and prices the same pairs as before. `GET /api/live/view` says which pairs the page shows, how many wait for an approval and how many approved pairs have closed. Together with `WATCHLIST_CANDIDATES=seeker` the path of a pair is: the Seeker reads both rule texts (or the box adds the pair), the pair becomes a candidate, a person approves it, and it is tracked and on the Live page.

### Ask the Seeker

```bash
make agent
```

starts Langflow beside the other services and builds one flow in it. The Watchlist then has a box with one sentence and one blank:

> Give me some pairs of the contracts that are **equivalent** *across the two venues* and add them to my watchlist for approval

The blank is one of the five relations, optionally followed by a few words. The sentence goes to an agent in Langflow; the agent finds the relations, puts the ones the watchlist can track on it as candidates, and the answer comes back into the box. What it added appears under "Candidates awaiting review".

The desk covers one topic, the Fed and interest rates: its agent declines anything else and says which request it takes.

**Where the pairs come from.** The box finds its pairs in one stored run of the Seeker, the one named by `SEEKER_DESK_SOURCE`. The default, `fed-agent`, is the rules-reading agent's run (`make seeker-agent`); while it has none, the newest Seeker run of any source stands in. `fed-folder` is the relations Seeker's run over the recorded Fed data folder: the 494 contracts of both venues that have order books for 2026-05-14 to 2026-05-22 (`/Volumes/T7/data/Fed/contracts.jsonl`), with the Fed read as of the window's first day. `fed` switches the box to the run over what the venues list today. The box names its source under the form, and the agent names it in the first line of every answer, with the day the listing was read when that was not today.

The two folder sources answer about a window in May 2026, so most of their contracts have settled since: a pair they add can be reviewed and replayed, and it never has a live book. For pairs that are trading now:

```bash
SEEKER_DESK_SOURCE=fed          # in .env, then `make live` again
make seeker-today               # the Seeker over what both venues list today; run it again whenever the listing should be fresh
```

`make seeker-today` reads the Verifier's listing (`make verifier`; the worker refreshes it daily) by naming rule only, without a model: on 2026-12-09 that was 868 open contracts, 447 of them read, 1,337 relations and 61 strict equivalences across the two venues, in about three and a half minutes. Like every run over the listing it handles the Verifier's queue, and it stores a pair by itself where both markets are already stored (with `WATCHLIST_CANDIDATES=seeker` such a pair is not listed until the box is asked for it). Every pair the box adds from this source is open on both venues, so once approved it is tracked, scanned every round and, with `LIVE_PAIRS=approved`, on the Live page.

```bash
make seeker-fed
```

makes the folder run. The folder's contract list is piped into the container (Docker needs no access to the drive), the naming rules read the contracts they recognise, and a model reads the rest through the flow `seeker-reader` in Langflow: one question per event, each answer kept under `demo/langflow/answers/fed-folder/`, so a repeat asks nothing again. Then code derives the relations, as on every run. On 2026-12-03 that was 330 contracts read by naming rule and 164 by `gpt-5.6-luna` (25 questions, 91,197 tokens), 854 relations, 43 of them strict equivalences across the two venues - the kind the watchlist takes.

| Piece | Where | What it does |
| --- | --- | --- |
| The box | `demo/web/components/seeker-desk.tsx` | Builds the sentence, submits it, asks for the job until it has ended |
| The relay | `GET /api/desk`, `POST /api/desk/ask`, `GET /api/desk/jobs/{id}` (`agents/desk.py`) | Checks the blank, submits the sentence to Langflow in background mode, reads the job. The browser never talks to Langflow |
| The agent | flow `seeker-desk` in Langflow, built by `demo/langflow/setup.py` | A model reads the sentence, picks the tool's arguments, and writes the answer from what the tool returned |
| The tool | `demo/langflow/components/arbscan/seeker_pairs.py` | `find_pairs` asks `GET /api/agents/seeker` for the relations the Seeker derived; `add_to_watchlist` hands their refs to `POST /api/desk/propose`. No model, no logic of its own |
| The gate | `agents/propose.py` | Decides what may be added: only a relation of the run the box works on, only a strict equivalence between one Kalshi and one Polymarket contract, at most five per request, and always as a candidate in PENDING |
| The reader | flow `seeker-reader` in Langflow; `agents/seeker_llm.py` sends the questions | The Seeker's own model step, used by `make seeker-fed`: reads what a contract pays on from its rule text and returns it as JSON. It derives nothing |

The model is used for exactly one thing: turning the sentence into tool calls and the tools' output into prose. Which contracts are tied was worked out by code on the Seeker's last run. The agent cannot invent a pair (it can only name refs the API gave it), cannot add a complement, subset, partition or cross-horizon relation (the watchlist prices YES against YES across the two venues, nothing else), and cannot approve anything: an added pair waits until a person approves or rejects it, exactly like a pair proposed by name matching.

Adding a pair reads both markets from their venues once and stores them; from then on the worker reads their books every round and keeps their history. Discovery refreshes only the Fed-decision markets, so a market added this way keeps the status it had when it was added.

A pair from the data folder may tie contracts that have closed since the window. A contract its venue still lists as open is stored from the venue, like any other; one that has closed is stored from the record the run kept of it, as CLOSED or SETTLED. Such a pair can be reviewed and approved, nothing is collected live for it, and its order books are the recorded ones in the folder. The answer says which of the two it is for every pair it adds.

A question is submitted and then polled, so no request stays open while the agent works and a run has no time limit. `make agent` also runs a second flow, `seeker-desk-check`, which calls the tool with fixed arguments and no model: it shows that Langflow reaches the API.

The agent and the reader need a model key. Enter it in Langflow itself, under Settings -> Model Providers (<http://localhost:7862/settings/model-providers>), or put it in `.env` with `demo/scripts/set-api-key.sh OPENAI_API_KEY` and run `make agent` again; `make agent` ends by asking the reader one question and says whether the model answered. Without a key the box answers with the agent's own message that the key is missing, and `make seeker-fed` leaves the contracts no naming rule reads unread. The flow is at <http://localhost:7862> (model and instructions are fields of the Agent node); both flows are also saved under `demo/langflow/flows/`.

## The trading side

```
recorded order books → tick store (PostgreSQL) → executor: decide, simulated orders, fills → stored runs
```

The agents and the Watchlist decide which pairs may be traded. The trading side reads both venues' order books change by change, decides when a pair costs less than it pays, and executes on paper. **No order is ever sent to a venue**: an order here is a record, and what it gets is what the recorded book held when it would have arrived.

### Ticks in SQL

| Table | What it holds |
| --- | --- |
| `tick_streams` | One recorded book: venue, instrument, the pair it belongs to, when that pair pays, the fee schedule to charge, where the recording came from, and what the loader measured about it |
| `tick_updates` | Every change, in order. `R`: the book starts again, and the rows at the same instant rebuild it. `L`: the size resting at a side and price is now this much (0: the level is gone). `U`: from here the book, or one side of it, cannot be trusted. `K`: it can again |
| `tick_quotes` | The best bid and ask after every change that moved them, so that most questions can be asked in SQL alone |
| `executor_runs`, `executor_trades` | Every run of the executor with its limits and totals, and every decision with what its two orders got |

A stream is one venue's YES book. Kalshi lists bids on both sides, so its NO bids are stored as YES asks at 1 − price; of Polymarket's two tokens only YES is stored, because NO mirrors it level for level. The whole book is written again at every UTC midnight, so a reader can start at any day. Recorded history and a live recorder write the same rows, and the executor reads nothing else (`demo/backend/src/arbscan/ticks.py`).

Loaded so far: the Fed-decision books of both venues from 2026-05-14 14:00 to 2026-05-23 00:00 UTC, cut from pmxt's archive and cleaned by the tools in `collectors/pmxt/` (their README says how to load them). That is 15 pairs, the June, July and September meetings with five outcomes each, in 30 books and 2.15 million changes. Read back from SQL, Kalshi's best bid and ask at the end of each minute equal Kalshi's own one-minute candlesticks in 16,860 of 16,866 minutes.

### The executor

After every change to either book of a pair, `demo/backend/src/arbscan/executor.py` asks the scanner's own pricing whether buying YES on one venue and NO on the other costs less than the $1 a pair pays, both taker fees included. When it does, it buys the size that earns most. What happens then is simulated, by these rules:

- **Orders.** Two immediate-or-cancel orders, each with a limit: the worst price the decision was willing to pay. An order arrives after its venue's delay, takes what rests at or below the limit in the book as it is then, and the rest is cancelled.
- **No liquidity twice.** What the executor took from a price level stays taken until the venue removes that level.
- **Both legs, or out.** Contracts filled on both venues are held until the meeting and pay $1 a pair: that profit is locked. Contracts one venue filled alone are sold back at once at that venue's best prices, fees included. That loss is what delay costs.
- **Cash.** A run starts with a sum of cash. A decision never commits more than is left, one pair may tie up only a share of it, and cash in held pairs does not come back before the meeting. With a floor on the return a year, a contract is bought only while it clears the floor on its own.
- **Holes.** Where a recorded book could not be trusted, nothing is decided and nothing fills.

### What it found on 2026-05-14 to 05-22

`make executor` runs a standard set over the stored ticks, prints each run when it is done and replaces its earlier results; `python -m arbscan executor run --help` shows how to run one with limits of your own. `GET /api/executor` serves the stored runs, the newest (or the one asked for with `run_id`) broken down by pair and by return, and `GET /api/executor/runs/{run_id}/trades.csv` every decision of one. The ten runs answer two questions: what would an account of $10,000 have done, and what did the two books offer in all, whatever the cash. The delay is the time from a decision to its orders reaching the venues.

| Run | Decisions | Filled in full / in part / on one venue only | Cash tied up | Expected | Net profit | A year |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Account of $10,000 · everything that pays | 18 | 18 / 0 / 0 | $10,000.00 | $26.77 | $26.77 | 2.19% |
| Account of $10,000 · only above 10% a year | 106 | 104 / 0 / 2 | $6,334.37 | $154.66 | $151.56 | 13.04% |
| Account of $10,000 · only above 25% a year | 5 | 4 / 0 / 1 | $54.03 | $6.48 | $3.96 | 21.53% |
| Account of $10,000 · only above 100% a year | 0 | | | | | |
| Unlimited cash · no delay | 10,454 | 10,454 / 0 / 0 | $3,034,243.57 | $10,596.22 | $10,596.22 | 3.16% |
| Unlimited cash · 250 ms | 10,143 | 9,537 / 447 / 159 | $2,986,083.56 | $10,602.70 | $9,407.31 | 2.85% |
| Unlimited cash · 1 s | 9,751 | 9,006 / 466 / 278 | $2,949,420.14 | $10,296.86 | $8,722.22 | 2.70% |
| Unlimited cash · 5 s | 8,245 | 7,660 / 221 / 362 | $2,880,007.84 | $9,638.93 | $7,760.14 | 2.46% |
| Unlimited cash · 250 ms · only above 100% a year | 0 | | | | | |
| Unlimited cash · 250 ms · no Polymarket fee | 10,284 | 9,646 / 474 / 164 | $2,989,704.44 | $11,066.09 | $9,839.48 | 2.97% |

- **The gap is real, and thin.** With no limit on cash and no delay, the books absorbed $3,034,244 in nine days for a profit of $10,596: 0.35% on cash that stays tied up until the meeting, 3.16% a year. Nearly all of it locks in less than 10% a year, and nothing reached 100% a year. It is the price of holding a position until a meeting weeks or months away more than it is free money.
- **Delay costs a tenth to a quarter.** With 250 ms between a decision and its orders arriving, 6% of the decisions fill short or on one venue only, and the profit is 11% lower; after 1 s it is 18% lower, after 5 s 27%.
- **An account is limited by its cash, so what it accepts matters more than how fast it is.** $10,000 that takes everything is fully committed within an hour of the first recorded book, at 2.19% a year. The same account waiting for at least 10% a year earns $151.56 on $6,334.37, 13.04% a year. Waiting for 25%, it finds $54.03 worth in nine days.
- **Where.** Four fifths of the cash went into the nearest meeting, June, mostly "hold" and "cut 25 bp".

What these figures do not show:

- **No order was sent.** A real order waits in a queue and other traders react to it. Here the only effect of a fill is that the liquidity it took is gone, and a quote that is posted again after it was taken is bought again. The runs with unlimited cash are closer to an upper bound on what the books would have absorbed than to an estimate of it.
- **The pairs are unreviewed.** They are matched by name, same meeting and same outcome, and no person has compared their rules. Kalshi's "more than 25 bp" contracts stand against Polymarket's "50+ bps", which is the same bet only if the Fed moves in steps of 25.
- **Fees.** Kalshi's is the formula the Verifier recomputes from Kalshi's documentation. Polymarket's is today's schedule; its recorded trades of May 2026 show no fee, which is what the run without a Polymarket fee prices.
- **One pool of cash.** In practice it sits in two accounts, one per venue, and moving it between them takes time that is not modelled.

## What an arbitrage is here

Every round, each pair is priced in both directions (buy Kalshi YES + Polymarket NO, and buy Kalshi NO + Polymarket YES). An evaluation runs four gates and stops at the first one it fails:

1. **Books valid** – both legs have a fresh snapshot with asks, read close together in time.
2. **Gross-spread pre-screen** – `payout − best Kalshi ask − best Polymarket ask` is positive.
3. **Match verdict** – a person approved the pair for the rule versions in force.
4. **Depth walk and fees** – asks are bought cheapest first, both venues' taker fees are charged, and net profit is still positive.

For live rounds the position is the largest size at which every unit still earns more than it costs, capped at `MAX_POSITION_QTY`. That is the **theoretical profit** of the opportunity. It assumes both legs fill in full, at the same time, at the snapshot prices; slippage and a second leg that fills partly or not at all are out of scope.

An **arbitrage episode** is a run of consecutive rounds in which one direction of a tracked pair passed all four gates. It starts at the first such round and ends at the round that finds it gone, so durations are only as fine as the scan interval. `GET /api/overview` totals profit two ways, which are alternatives rather than amounts to add up: each episode priced on the round it first appeared, and each priced on its best round.

## Past arbitrages, from history

The scanner can only price what it has collected, and neither venue serves its past order books. For the days before collection started, three sources are read:

| | What is read | What it is |
| --- | --- | --- |
| Kalshi | One-minute candlesticks | The real best YES bid and ask of every minute in which the market changed; a minute without one means the last quote still stood |
| Polymarket | The [Pendulum Flow archive](https://archive.pendulumflow.com) | A recording of Polymarket's public order-book feed, published hour by hour, two to three hours behind real time. Replayed, it gives the **real best bid and ask** of every minute and the size resting at them |
| Polymarket | The venue's own price history and trade feed | Only the **midpoint** of the book, and every fill with the side its taker was on. Used for the hours the archive has not published yet, and as independent evidence |

For every minute:

- **Kalshi leg**: the worst quote Kalshi showed during the minute (highest ask, lowest bid).
- **Polymarket leg**: the worst real quote during the minute, from the replayed book. So an arbitrage is only counted when it held against both venues' worst prices of that minute, whatever the timing inside it.
- **Size**: `HISTORY_NOTIONAL_QTY` contracts (100 by default), or less where Polymarket's best price held less when the minute ended; nothing if it held less than Polymarket's minimum order of 5. Kalshi's past depth is not available anywhere, so on its side the size is assumed.
- **Net profit** for that size after both venues' taker fees, with the same fee code as live pricing.

A **past arbitrage** is a run of consecutive minutes with a positive net profit. Each one says what Polymarket's side rests on: **real quotes** throughout, **partly estimated**, or **estimated**. Estimated means the archive had no hour there yet (the newest two or three hours, or a gap), and Polymarket's price is its midpoint plus half the spread, the half spread being measured from the prices takers really paid around that time. Independently of the quotes, an arbitrage is marked when a real Polymarket **fill** inside it was itself at an arbitrage price.

What this cannot say, and the pair page repeats it next to the numbers:

- **Kalshi's size.** No source has Kalshi's past depth. The live scanner often finds far less than 100 contracts at Kalshi's best price.
- **Whether the pair is the same bet.** History covers every candidate pair, approved or not, so that the past can help decide what to review. A gap that lasts for days is as likely to be a difference in the rules, or the price of locking money up until a meeting months away, as it is free money.
- **Exactness.** The history is checked against the scanner's own order books wherever the two overlap, and the pair page states the current result.

How the archive is read: one manifest and one data file per hour (the `economy` category, about 10 MB), each fetched once and checked against the sha256 in its manifest; nothing is written to disk but the tracked markets' minute quotes. A month of history is 4 to 8 GB of traffic on the first run (4.4 GB when this was written, in about twenty minutes) and 150 to 250 MB a day after that. Set `HISTORY_ARCHIVE=off` in `.env` to skip it: Polymarket's side is then the midpoint estimate throughout.

The archive is free, needs no account and is paid for by donations. Its data is published under CC BY-NC 4.0: non-commercial use with attribution, which covers a course project but not a product. See Credits.

The method is in `demo/backend/src/arbscan/history.py`, the order-book replay in `replay.py`, the archive reader in `archive.py`, and the reading and storing in `backfill.py`.

## What the venues provide

| | Kalshi | Polymarket |
| --- | --- | --- |
| Order book | Level 2: total size per price level, no individual orders. Bids on both sides only; asks are rebuilt as `1 − the other side's bid` | Level 2: total size per price level, bids and asks, one book per outcome token |
| Depth | Every level (about 40 to 100 seen on Fed markets); sizes to 0.01 contracts | Every level (about 50 to 150 seen); tick 0.001 to 0.01, minimum order 5 |
| Access | Public REST, no key; up to 100 markets per call | Public REST, no key; many tokens per call |
| History of the book | None | None from the venue. Third parties recorded it themselves: the free Pendulum Flow archive is used here (see above) |
| Other history | Best bid and ask of each minute (candlesticks at 1 minute, 1 hour or 1 day) back to the market's listing; every trade | The midpoint of each token's book (1-minute steps for about 8 days, 5-minute for about 60, 30-minute for about 90, coarser for ever); every fill with its taker side for three years. No past bid or ask |
| Taker fee | `0.07 × contracts × price × (1 − price)` × the series multiplier; each fill rounded up to $0.000001, the order rounded up to the balance grid | `rate × shares × price × (1 − price)`, rate from the market (0.01 for Economics), rounded to 5 decimals; makers pay nothing |

Live, Polymarket streams every book change over a public WebSocket, and the Live page connects to it from the browser. Kalshi's WebSocket needs an API key, which must stay on the server, so the API holds that connection (`demo/backend/src/arbscan/venues/kalshi_ws.py`): it subscribes to the Live pairs' markets, applies every `orderbook_delta` in `seq` order, reconnects for fresh snapshots on a gap or when the pairs change, and the Live page reads those books from the API four times a second. Without a key, while the stream connects, or whenever it cannot be trusted, the API reads Kalshi's public REST book instead, at most once a second (one batched call for every pair, whatever the number of open pages), and says so in its answer (`source`, `note`). The worker's scan rounds still read REST. The Live page shows a cross as positive after fees using each venue's taker rate at the best price, per contract; depth and rounding are priced only by the scanner's own rounds.

Neither venue serves past order books, so full depth on both venues has to be collected going forward. That is what the worker does, and it is why the history is kept in tables of its own, apart from what the scanner collected itself. The Kalshi fee coefficient is the one that reproduces the worked example in Kalshi's API documentation, which the Verifier recomputes every day; the fee-schedule PDF itself is on a site that refuses programs, so open it by hand before relying on the fee figures.

## The synthetic sample

`demo/fixtures/fomc_synthetic_v1.json` holds one pair of contracts, two rule texts, one manual verdict and four order books, all hand-built. It reproduces the 100-contract example in section 03 of the design document, and `make verify` requires the stored result to match:

| Direction | Result |
| --- | --- |
| A: buy Kalshi YES + buy Polymarket NO | Kalshi 60 @ 0.44 + 40 @ 0.47 = **45.20**; Polymarket 100 @ 0.50 = **50.00**; fees **2.60**; net profit **2.20** (pass) |
| B: buy Kalshi NO + buy Polymarket YES | Gross spread 1 − 0.58 − 0.52 = −0.10 (no positive gross spread) |

Its fee (a flat 0.013 per contract on each leg) is a demo assumption that reproduces the document's "total fees 2.60", not either venue's schedule, and its verdict was written for the sample's own synthetic rule texts.

## Layout

The repository is split into three top-level folders. Each one can be used without the others' data:

```
demo/          everything `make demo` / `make live` / `make agent` run: the web app, the API and worker, the agents
  backend/       Python: shared contracts, pricing, SQLAlchemy models, Alembic migrations, FastAPI, worker, CLI, tests
  web/           Next.js: Live, Watchlist, pair review with its price-history chart, Pair Detail (the calculation behind one quote)
  langflow/      the Langflow side: the tool components (Seeker Pairs, Check Sets), the script that builds the flows, the flows as JSON, the reader's answers
  fixtures/      the synthetic sample
  scripts/       guard-live-data.sh (used by `make demo`), set-api-key.sh
collectors/    getting order books into SQL
  kalshi/        the Kalshi recorder (REST or websocket order books -> SQL)
  polymarket/    the Polymarket recorder (WebSocket L2 books -> SQL)
  pmxt/          cutting the Fed markets out of pmxt's order-book archive, checking them, loading them into the tick store
backtest/      research and backtests; none of it is needed to run the demo
  baseline300/   the 300-label matching benchmark and the rules-reading agent it measured
  fed_replay/    the order-book replay: episodes at executable prices
  fed_backtest/  the full Fed-folder backtest behind the presentation
  seeker_eval/   the relations Seeker's evaluation and the builder of the Fed folder
  semantic/      the semantic-matching experiment (TF-IDF retrieval, labelling set)
docs/          design notes (the Seeker, the payoff hand-off)
Makefile, docker-compose.yml, .env.example   entry points, kept at the root
```

Inside `demo/backend/`:

```
  src/arbscan/contracts.py     NormalizedMarket · OrderBookSnapshot · MatchVerdict · EvaluationResult · FeeSchedule
  src/arbscan/pricing.py       deterministic pricing: gates, fees, position sizing
  src/arbscan/venues/          Kalshi and Polymarket adapters (read-only)
  src/arbscan/pairing/         candidate pairs for the Fed-decision theme
  src/arbscan/agents/          the Verifier (topics, fee sources and their checks, listings, the watchlist's rules, the report, the model review),
                               the relations Seeker, the desk, and rules_seeker/: the rules-reading Seeker's tool, items and runs
  src/arbscan/review.py        manual approval of pairs
  src/arbscan/worker.py        the scheduled loop: discover, scan, evaluate
  src/arbscan/evaluator.py     stored snapshots → pricing → stored evaluations and episodes
  src/arbscan/episodes.py      consecutive passing rounds → arbitrage episodes
  src/arbscan/history.py       past arbitrages from the venues' price history and archived order books
  src/arbscan/replay.py        Polymarket's order book replayed from archived events
  src/arbscan/archive.py       reader for the Pendulum Flow order-book archive
  src/arbscan/backfill.py      reading all of that, storing it, keeping it current
  src/arbscan/ticks.py         the tick store: recorded order books in SQL, written once, read in time order
  src/arbscan/executor.py      the simulated executor: decide on every change, fill against the recorded book after a delay
  src/arbscan/api/             the API
  src/arbscan/verify.py        the consistency check for the sample
  tests/samples/               recorded venue responses used by the adapter tests
  migrations/                  Alembic
  payoff_demo/                 the payoff module's printed walk-through
```

The web app's colours and sizes are tokens at the top of `demo/web/app/globals.css` (one dark theme in the style of a trading terminal).

Prices and amounts are `Decimal` in Python, `NUMERIC` in PostgreSQL and strings in JSON; the web app displays them and never computes with them. Every evaluation keeps its direction, both order-book snapshot ids and the full working, and re-evaluating a run overwrites rather than duplicates.

To work on the backend locally: `cd demo/backend && uv sync && uv run pytest`. Dependencies are locked in `demo/backend/uv.lock` and `demo/web/package-lock.json`.

## Collectors

`collectors/kalshi/` and `collectors/polymarket/` are the stand-alone recorders: each reads its venue's public Fed order books and writes them to SQL (SQLite by default, any SQLAlchemy URL with `--db-url`), with their own READMEs and tests.

```bash
make collect-kalshi COLLECT_ARGS="--duration 15m"   # REST, every second, no key
make collect-kalshi COLLECT_ARGS="--source ws --duration 15m"   # websocket, every change; key in collectors/kalshi/.env
make collect-polymarket                              # public WebSocket, full L2 books
```

The scanner's own live collection (`make live`) reads both venues itself; these recorders keep the raw books for replays (`backtest/fed_replay/replay.py --db ...` reads their files).

## Backtests and experiments

| Folder | What | Needs |
| --- | --- | --- |
| `backtest/baseline300/` | The 300-label matching benchmark: reproduce 2025's numbers, the set check, the agent with and without rules, comparisons | a clone of the past project's repository; a model key for model runs |
| `backtest/fed_replay/` | The order-book replay: arbitrage episodes at executable prices, against last-trade prices | recorded books |
| `backtest/fed_backtest/` | The full backtest over the Fed folder: pairs reviewed from the rules, ladders rebuilt, every replay variant, settlement check, slide numbers | `FED_FOLDER` |
| `backtest/seeker_eval/` | The relations Seeker's evaluation and the builder of the Fed folder | the archives |

Tests that need no data run with `make test` (backend) and `python -m pytest backtest` (benchmark, replay; from `demo/backend/.venv`).

## From a clean clone

```bash
git clone git@github.com:SiriuShiXY/Agentic-AI-for-Cross-Platform-Prediction-Market-Arbitrage-Detection.git arb-scanner
cd arb-scanner
make test            # backend unit tests in the api image
make demo            # empty database + synthetic sample, checked end to end (refuses if live data exists)
make live            # live collection: Live and Watchlist pages
make agent           # Langflow with the Seeker's flows; enter the OpenAI key in Langflow's Model Providers
make verifier        # the Verifier now: fees, the topic's contracts, the watchlist's rules
make seeker-agent    # the rules-reading Seeker over the Fed folder (needs FED_FOLDER)
```

## Credits

Polymarket order-book history comes from the [Pendulum Flow archive](https://archive.pendulumflow.com), published under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/). `demo/backend/tests/samples/polymarket_archive_lean.parquet` is a ten-minute excerpt of it for one market, used by the tests. The tick-level order books the executor runs on come from [pmxt's archive](https://archive.pmxt.dev), published under CC BY 4.0; the data itself is not part of the repository. Everything else is read from Kalshi's and Polymarket's public APIs.

## Not built yet

A full `make seeker-agent` run over all 354 Kalshi contracts of the Fed folder (about 4.5M tokens at the sample's rate). On the trading side: a recorder that writes both venues' live order books into the tick store, after which the executor runs on live ticks as it does on recorded ones (Polymarket's feed is public; Kalshi's tick stream needs an account's read-only key). Sending real orders is not planned: the executor simulates. From the design document: topics other than the Fed, embedding-based pair finding, and the three-way method comparison. Execution stress testing is out of scope for this project.
