# The Seeker: relations between contracts, and what they were worth

The Seeker is the second agent of the pairing side. The Verifier lists every open contract of a
topic and queues the ones nobody has looked at; the Seeker works out how those contracts are tied
to each other and puts the ties before a person.

It does not ask a model whether two contracts are the same bet. A model only *reads*: it turns
each contract's title and rules into a **claim** - the set of outcomes the contract pays in - and
it lists where two rule texts differ. Whether two claims describe the same cases is then decided
by code that goes through every case that can still happen.

```
contracts ──► claims ──► relations ──► baskets ──► prices
 (venues)    by name      by code       positions    order books:
             or by a      (every case   worth at     asks, depth,
             model        of the path)  least $1     both fees
```

## The five relations

| Relation | Must hold | Worth buying when |
| --- | --- | --- |
| **Equivalent**: A and B pay in the same cases (or A pays exactly when one of B1..Bn does) | P(A) = P(B) | A's YES and B's NO together cost under $1, or the reverse |
| **Complement**: exactly one of A and B pays | P(A) + P(B) = 1 | both YES, or both NO, together cost under $1 |
| **Subset**: whenever A pays, B pays | P(A) ≤ P(B) | B's YES and A's NO together cost under $1 |
| **Partition**: exactly one contract of a set pays | Σ P(Aᵢ) = 1 | every YES costs under $1 in all, or every NO under $(n − 1) |
| **Cross-horizon**: any of the above between contracts decided on different days | the earlier one bounds the later one | as above; once the earlier one settles, the later one's forced side under $1 |

Every relation carries what it rests on:

- **strict** - holds in every case the rate-path model allows, given what has already settled;
- **if no unscheduled move** - holds unless the Fed moves between scheduled meetings (as in 2008
  and 2020). A position built on it is a bet that it does not;
- **rests on a move cap** - holds only while no single move exceeds 150 bp. A bound on what is
  plausible, not a logical tie.

What has settled is read from Kalshi's own settlements (`relations/fed_history.py`), which is how
a contract about three meetings reduces to the one meeting still open, and why "a cut from
February 26" and "no cut in 2026" are complements in May but were not in January.

## Running it

```bash
python -m arbscan.agents.seeker            # one run: stores a report, handles the Verifier's queue
python -m arbscan.agents.seeker --dry-run  # the same, printed and not stored
```

- Contracts of the families both venues name alike are read by rule (`agents/seeker_rules.py`).
  The rest need a model, and a run takes the first of these that is there: `OPENAI_API_KEY` in
  `.env` (`demo/scripts/set-api-key.sh OPENAI_API_KEY`; `SEEKER_MODEL`, default `gpt-4.1`); the flow
  `seeker-reader` in the project's Langflow (`make agent`), whose model and key are Langflow's
  own, entered under Settings -> Model Providers; the answers already recorded. Without any, the
  contracts wait in the queue.
- `make seeker-today` is that run in the stack, by naming rule only (`SEEKER_LLM=off`): about
  three and a half minutes for the 868 contracts listed on 2026-12-09, no model call. It is stored
  as `fed`; with `SEEKER_DESK_SOURCE=fed` the "Ask the Seeker" box finds its pairs in it, and those
  are contracts that are open now.
- `make seeker-fed` runs the Seeker over the recorded Fed data folder instead of today's
  listing: the contracts with order books for 2026-05-14 to 2026-05-22, the Fed as of the first
  day. The run is stored as `fed-folder`, handles no queue and proposes no pair by itself.
- `GET /api/agents/seeker` serves the run the desk works on (`SEEKER_DESK_SOURCE`, default
  `fed-folder`; `?source=fed` for today's listing) and what it recommends.
- `make agent` puts an "Ask the Seeker" box on the Watchlist: one fixed sentence ("Give me some
  pairs of the contracts that are ... and add them to my watchlist for approval") goes to an agent
  in Langflow. Its tool reads that endpoint and can put strict cross-venue equivalences on the
  watchlist as candidates (`agents/propose.py`); the model turns the sentence into tool calls and
  their output into prose, and derives and approves nothing. The README's section "Ask the
  Seeker" has the pieces.
- A strict cross-venue equivalence whose two markets are already stored also becomes a candidate
  pair on the Watchlist. Nothing else is added to the scan on the Seeker's own initiative.

## Evaluation: Fed contracts, 2026-05-14 14:00 to 2026-05-22 24:00 UTC

**Universe.** Every contract tagged Fed that was listed on either venue during the window: 352 on
Kalshi, 147 on Polymarket; 260 of them have resolved since. 435 could be stated as claims (335 on
the rate path, 100 threshold ladders on yields and the balance sheet); 64 pay on something the
claims cannot state (who chairs the Fed, one member's vote).

Two more Kalshi contracts were found after the relations below had been derived:
`KXFEDCHGCOUNT-27JAN01-E0` ("exactly 0 rate changes before 2027") and `KXFEDREFORM-27-FGUI`. Each
had settled early and left `/markets` while the rest of its event stayed, and the first reading
asked Kalshi's archive only for events with nothing left; `universe.py` now asks it for every
event, and no third one turned up. They are in the contract list and in the data (354 Kalshi
contracts), not yet in the claims and relations.

**Relations as of 2026-05-14** (upper bound 3.75%; September, October and December 2025 cut 25 bp
each; January, March and April 2026 unchanged): 4,050 derived, 859 after dropping the subsets that
follow from two others.

| | strict | if no unscheduled move | rests on a move cap |
| --- | --- | --- | --- |
| Equivalent | 61 (49 across venues) | 11 (6) | - |
| Complement | 3 (2) | 5 (4) | - |
| Subset | 337 (73) | 16 (11) | 9 (8) |
| Partition | 29 (within one venue; 3 are listed on both and also priced mixed) | - | - |
| Cross-horizon | 145 (61) | 41 (19) | 202 (37) |

**Order books.** Tick-by-tick books - snapshots and every level change, from pmxt's hourly archive
(CC BY 4.0) - are on disk for all 354 Kalshi contracts and for 140 of Polymarket's 147:

| | contracts | how it got here |
| --- | --- | --- |
| Kalshi decision buckets | 70 | the scanner's own pull (`scripts/pmxt`) |
| Kalshi series that sort next to them (rate after each meeting, change count, combo, dissents) | 151 | cut from the same raw slices, nothing downloaded (`kalshi_extra.py`) |
| Kalshi's other Fed series (cut count, cut / hike / emergency / large cut / zero rate, yields, balance sheet, dot plot) | 133 | 7.2 GB of row groups fetched through a browser, because the archive's Kalshi host is blocked from the terminal on this network (`kalshi_bundle_more.js`) |
| Polymarket June, July and September decision events | 15 | the scanner's own pull |
| Polymarket's other Fed markets | 125 of 132 | 66.9 GB of range reads from the archive's mirror, 308 MB kept (`polymarket_extra.py`) |

The seven without a book are Polymarket's duplicate "Fed Decision in September?" event, which was
closed during the window and left 219 level changes and no full book, and two inactive markets on
the Fed chair nomination (`coverage.py` counts all of this from the files). The rebuilt Kalshi
books were checked against Kalshi's own one-minute quotes (`book_check.py`): at 261,444 minute
closes of all 354 contracts the rebuilt best bid and ask equal Kalshi's in **99.2%**, and in 99.8%
inside the stretches the rebuild itself marks as free of gaps. Polymarket publishes no such series
to check against; its rows carry the venue's own best bid and ask, and a book whose best ask
disagrees with them is not priced until it agrees again.

The same rows, only for the contracts that have a book and with nothing coarser than a tick, are
laid out by venue and market in `/Volumes/T7/data/Fed/` (`fed_folder.py`; its README lists every
market and column): `kalshi/<SERIES>/orderbook/<day>.parquet`, `polymarket/<event>/orderbook/<day>.parquet`
and a `trades.parquet` beside each. The tools below still read the folders the data was fetched
into.

842 of the 862 relations (859 and the three partitions listed on both venues, priced mixed) have a
book for every leg and were replayed tick by tick (`backtest.py`); the other 20 involve the
duplicate September event.

> **Not yet brought up to date:** the examples and sections 2 to 4 below still show the first
> run, on the 310 relations that had a book for every leg before the rest was fetched. The full
> run's output is in `backtest_full/` and has not been read into this page.

### One example and one opportunity per relation

| Relation | Example | Best opportunity in the window |
| --- | --- | --- |
| Equivalent (strict, across venues) | Kalshi "Fed maintains rate" in June ≡ Polymarket "No change" after the June meeting | Kalshi YES at 0.97 + Polymarket NO at 0.02: **$2,025** on 411,305 units ($408,351 paid, $930 of it fees) at 05-15 15:14 UTC; open the whole window; settled June 17 and paid in full |
| Complement (strict, Kalshi, minute quotes) | "Fed rate cut before 2027" against "Exactly 0 cuts in 2026" - complements because nothing was cut between January 1 and February 26 | both NO at 0.618 + 0.319: **3.1 cents a unit** after fees at 05-15 16:18 UTC; positive in 1,605 of 12,120 minutes; size unknown; resolves at year end |
| Complement (if no unscheduled move, across venues) | Kalshi "upper bound above 3.25% after June" against Polymarket "50+ bps decrease" in June | both YES at 0.99 + 0.005: **$160** on 37,677 units, for 6.8 hours; paid in full |
| Subset (strict, Kalshi) | "No change and 0 dissents" (combo) ⊂ "0 dissenting votes" | wider YES at 0.44 + narrower NO at 0.44: **$35.60** on 598 units, for 3.3 hours; paid in full |
| Partition (strict, Polymarket) | the five buckets of "Fed decision in June" | every NO for 3.995 against 4: **$100** on 31,310 units, for 25 minutes; paid in full. Mixed across venues, cheaper venue per bucket: $1,937 on 155,742 units |
| Cross-horizon (strict) | Polymarket "cut by the June meeting" ⇒ "cut by the July meeting"; Kalshi "hike by June 30" ⇒ "hike by December 31" | **none**: at Kalshi's minute quotes the cheapest such basket cost 1.15 for a payout of 1, and Polymarket's books are not on disk. The only priced hits are move-cap ties in far-dated Kalshi ladders ($2.01 on 23 units, one tick) |

### 1. Matching accuracy against hand labels

The past project's 300 hand-labelled Kalshi markets, each with its candidate Polymarket markets,
titles only, scored as that project did (the returned set has to equal the labelled set):

| | Seeker | past project, gpt-4.1 |
| --- | --- | --- |
| all 300 | **271 (90.3%)** | 210 (70.0%) |
| score buckets (Rotten Tomatoes, Metacritic), 77 | **74 (96.1%)** | 18 (23.4%) |
| other markets, 223 | 197 (88.3%) | 192 (86.1%) |

The gain is on the numeric partitions, where the model no longer judges equivalence: it states
each bucket as a range and code finds the buckets that cover the same set. Of the 29 misses about
a third are conventions of the labels (a deadline in one title only, "19.9%" against "20%", 2025
against 2026), four are the same equivalence given from the opposite side, and the rest are the
model naming one quantity differently on the two venues, so that code never compared them.

Extended to the Fed universe, against reference claims built from the venues' strike fields and
labels without a model: **433 of 435 claims equal (99.5%)**; the two differences are "before
December 31" read as including that day. All 499 quotes the model gave are in the texts word for
word. Relations derived from the model's claims reproduce 852 of the 859 reference relations
(precision 99.4%, recall 99.2%). The settlement check then found the one error in the reference
itself: Kalshi's `strike_type` says "less" on balance-sheet contracts whose rules say "above".
The model had followed the rules and said so.

### 2. Precision of the arbitrage list

35 relations showed an executable arbitrage. A second model pass compared the rule texts behind
them (163 quotes, all found in the texts):

| | relations | rule texts |
| --- | --- | --- |
| strict | 27 | 7 match; 19 differ only in cases that have rarely or never happened (a move that is not a multiple of 25 bp, a postponed meeting, a cut-off time); 1 has a rule text that contradicts its own title |
| if no unscheduled move | 4 | edge cases only - but each is by construction a bet against an emergency move |
| rests on a move cap | 4 | edge cases only - plausibility bounds |

None of the 35 is a different bet in disguise. The one case of that kind in the whole relation
set was not flagged because it had no book on disk: Polymarket's "Kevin Warsh cuts rates at first
Fed meeting", which reads like "a cut in June" and is not (it follows his first meeting as chair
and resolves No if he is not confirmed). Five more "breaks" are Kalshi rule texts that lost a ">"
sign ("Cut of   25bps" for the ">25bps" bucket); the title and the strike fields keep it.

### 3. Settlement check

Of the 859 relations, 355 have every contract resolved. **351 hold.** Counting only outcomes that
could have contradicted the relation: 285 of 289. All four failures are one event: Polymarket
listed "Fed Decision in September?" twice, and resolved the small duplicate (slug `...-568`,
$53,000 traded) to "No change" in mid-May - four months before the meeting, at which the Fed
raised by 25 bp. By its rule text it is equivalent to Kalshi's September contracts; a position
built on that would have been paid on one leg only. The Seeker now marks a bet that one venue
lists twice.

Of the baskets the backtest flagged, 25 have resolved and **all 25 paid in full**; 11 resolve later.

### 4. Size and persistence, against last-traded prices

| 310 relations with books | at executable prices | at last-traded prices |
| --- | --- | --- |
| relations that ever showed an arbitrage | **35** | 133 |
| stretches | 4,100 | 1,725 |
| median length | **2 seconds** | 13 minutes |
| time open, summed over baskets | 2,522 hours | 13,898 hours |
| median gain per unit | 0.14 cents | 0.53 cents |

98 relations look like an arbitrage on last-traded prices and never were one at prices that could
be bought; none the other way. At executable prices 805 stretches lasted under a second, 2,739
under a minute, 103 over an hour; 3,333 were worth under ten cents and 18 over $100. Almost all
the money is one gap of about a cent on the June meeting that stood for days, which is a yield on
capital locked until June 17 rather than free money: about 0.5% for five weeks.

By relation (strict unless noted; dollars are the sum over stretches, taken when each first
appeared and at its best moment - the mixed partitions and the equivalent pairs count the same
gap twice):

| | relations | with arbitrage | stretches | median seconds | $ at first sight | $ at best |
| --- | --- | --- | --- | --- | --- | --- |
| Equivalent, across venues | 17 | 12 | 1,025 | 5.0 | 667 | 5,709 |
| Equivalent, one venue | 2 | 1 | 9 | 126 | 0.16 | 0.17 |
| Equivalent, if no unscheduled move | 6 | 2 | 3 | 10,292 | 42 | 131 |
| Complement, if no unscheduled move | 2 | 1 | 6 | 2,468 | 161 | 303 |
| Subset, one venue | 107 | 8 | 62 | 0.1 | 15 | 50 |
| Subset, across venues | 4 | 0 | - | - | - | - |
| Subset, if no unscheduled move | 10 | 1 | 3 | 61,841 | 2.69 | 5.63 |
| Partition, one venue | 20 | 3 | 1,179 | 1.4 | 121 | 666 |
| Partition, mixed across venues | 3 | 3 | 1,806 | 1.9 | 2,020 | 4,887 |
| Cross-horizon, rests on a move cap | 139 | 4 | 7 | 0.1 | 4.07 | 4.16 |

### 5. Track B: relationships against settlement, and trading the follower

**Baseline.** `cross-encoder/nli-roberta-base`, given two titles, calls them entailing,
contradicting or neutral. Over the 129 resolved rate-path contracts (8,256 pairs) it finds 5,303
relationships; where settlement could have contradicted one, **82.8%** held (2,391 of 2,887). The
derived relations: **98.3%** (232 of 236; the four failures are the duplicate event). The model
agrees with a derived relation on 145 pairs - 2.7% of what it finds, 36.8% of what there is.

**Leader and follower.** When the first of two related contracts resolves and that decides the
second, buy the decided side of the second at its first price afterwards. 35 such calls: 31
confirmed by settlement (88.6%), mean return −10.8% - because four of them followed the duplicate
event's early resolution and lost everything. A check that the leader's outcome could be known,
by its own rules, on the day it was resolved (`evaluate.py leaders`, using the same rate-path
model) removes those: 27 calls, all confirmed, mean return +0.13% after fees. Counting one trade
per follower and only followers that resolved after June 30, 2026: 12 trades, all confirmed,
+0.10% each. The follower was already at 0.999 at its first print: there is nothing left to earn.

## What the numbers rest on

- **The model step was not run through an API.** No key was configured, so the same prompt files
  were answered by Claude Sonnet running as Claude Code subagents on 2026-12-02 and recorded
  under `runs/*/responses`. With `OPENAI_API_KEY` set, the same commands ask OpenAI and should be
  re-run before the accuracy figures are quoted as an API result.
- **The reference claims are not hand labels by a person.** They are rules over the venues'
  structured fields, written and checked by the assistant; a second, independent set of rules
  over tickers and labels agrees with them on all 334 contracts both cover.
- **Opportunities are what the books allowed at an instant**: no latency, no queue, no price
  impact, every leg filled in full. Fees as published on 2026-12-02 (Polymarket's May trade rows
  carry a fee rate of 0). 3,312 of the 4,100 stretches have every Kalshi book verified against a
  snapshot at both ends.
- **The rate-path model** assumes moves in multiples of 25 bp and at most one unscheduled move
  between two neighbouring boundaries. 558 comparisons had more cases than it goes through and
  nothing is claimed for them.

## Reproducing it

```bash
PY="demo/backend/.venv/bin/python -I"; E=/Volumes/T7/data/seeker_eval; B=/Volumes/T7/data/pmxt_fed_0514_0522
$PY backtest/seeker_eval/universe.py --out $E/universe            # every Fed contract of the window
$PY backtest/seeker_eval/fed_history.py --out $E/universe/fed_history.json
$PY backtest/seeker_eval/reference.py $E/universe                 # claims without a model
$PY backtest/seeker_eval/relations.py $E/universe                 # relations as of 2026-05-14

# order books beyond the decision markets, and Kalshi's own trades and minute quotes
$PY backtest/seeker_eval/kalshi_extra.py /Volumes/T7/data/pmxt/kalshi_raw --out $E/kalshi_l2
#   in a browser on https://r2kalshi.pmxt.dev/ : paste backtest/seeker_eval/kalshi_bundle_more.js,
#   measure, prepare and save the bundles into /Volumes/T7/data/pmxt/kalshi_raw_more, then
$PY backtest/seeker_eval/kalshi_extra.py /Volumes/T7/data/pmxt/kalshi_raw_more --pattern 'kalshi_more_*.bin' --out $E/kalshi_l2_more \
    --prefix FEDHIKE- --prefix KX3MTBILL- --prefix KXBALANCESHEET- --prefix KXCREDITC- --prefix KXDOTPLOT- \
    --prefix KXEMERCUTS- --prefix KXLARGECUT- --prefix KXRATECUT --prefix KXUSTYLD- --prefix KXZERORATE-
$PY backtest/seeker_eval/polymarket_extra.py $E --have $B/polymarket_fed --out polymarket_l2
$PY backtest/seeker_eval/kalshi_official.py $E --all-series --all-contracts --all-candles
$PY backtest/seeker_eval/coverage.py --books $B --eval $E         # what is on disk, per contract
$PY backtest/seeker_eval/book_check.py --books $B --eval $E       # rebuilt Kalshi books against Kalshi's minute quotes
$PY backtest/seeker_eval/fed_folder.py --books $B --eval $E --out /Volumes/T7/data/Fed   # one folder, by venue and market

# the replay: eight processes, then one set of files
for i in 0 1 2 3 4 5 6 7; do $PY backtest/seeker_eval/backtest.py --books $B --eval $E --shard $i/8 & done; wait
$PY backtest/seeker_eval/backtest.py --books $B --eval $E --merge 8
$PY backtest/seeker_eval/report.py $E/backtest_full               # per relation type, with the best examples

$PY backtest/seeker_eval/extract.py fed   --eval $E --run runs/<name>      # the model's claims, scored
$PY backtest/seeker_eval/extract.py bench --eval $E --run runs/<name> --labels <past project>/data
$PY backtest/seeker_eval/extract.py rules --eval $E --run runs/<name>      # rule texts compared
$PY backtest/seeker_eval/evaluate.py settlement --eval $E
$PY backtest/seeker_eval/evaluate.py leaders --eval $E
HF_HOME=$E/hf_cache uv run --no-project --python 3.12 --with torch --with transformers python backtest/seeker_eval/nli_baseline.py $E
```

`backtest_reference/` holds the first run, on the 310 relations that had books before the rest was
fetched; replaying those 310 with the present code gives the same 4,100 stretches row for row.

The past project's labels are read from a clone of
<https://github.com/AgenticsFintekColumbia/cross-platform-pm-arbitrage> (`data/`); they are not
copied here because that repository states no licence.

## Not built yet

- Approving or rejecting a relation that is not a pair: recommendations live in the run's report
  and there is no table for a person's decision on them.
- Adding the strict cross-venue equivalences beyond the decision markets to the Watchlist scan.
- Passing `OPENAI_API_KEY` and a folder for the model's answers into the containers
  (`docker-compose.yml`); until then a run with a model is started from the host.
- Order books for Polymarket's other Fed markets in the window (about 56 GB of range reads).
