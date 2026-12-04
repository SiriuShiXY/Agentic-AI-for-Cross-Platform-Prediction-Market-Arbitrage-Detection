# The matching agent on the Fed markets

The tool-calling agent of `experiments/baseline300/agent.py`, unchanged (prompt, tool, loop), on
the Fed markets of the recorded data set: 354 Kalshi and 140 Polymarket contracts. Each Kalshi
market is answered twice, from the titles and with the rules text of both sides in the input,
one repetition each. There are no labels for these markets, so the run ends in a page on which a
person marks every answer right or wrong; the page counts the marks.

```bash
export OPENAI_API_KEY=...        # read from the environment, never written
python experiments/fed_agent/run.py --contracts /Volumes/T7/data/Fed/contracts.jsonl \
    --pairs ../out_b/pairs.json --model gpt-4.1 --out out/fed-agent-gpt-4.1
open out/fed-agent-gpt-4.1/review.html
```

`--check` instead of `--model` asks no model and needs no key: it builds the items, the rules
file and the messages, says how long they are, and writes the page without answers. Conversations
are cached per market, so a stopped run resumes and a second start costs nothing.
`mac_run.sh` is the same command with the paths of the Mac that holds the data.

| file in `--out` | what it is |
|---|---|
| `fed_items.json`, `rules.sqlite` | the items and the rules text, as the agent reads them |
| `agent.json`, `agent_rules.json` | every call and verdict of every market, titles only and with rules |
| `review.html` | the page to judge on; `review.csv` is the same table |
| `summary.json` | the counts that need no judging |
| `COMPLETE` | written when both ways answered every market |

## What the agent is shown

The benchmark came with the Polymarket markets "of the same event" for every Kalshi market. The
Fed data has no such list. `items.py` ranks the Polymarket markets against each Kalshi market with
the team's TF-IDF retrieval (`arbscan.semantic_matching.discovery`) on title, event title, outcome
label and rules text, and shows the agent every market of the first two Polymarket events: 16
candidates on median, 35 at most. Both ways of running get the same candidates, so the retrieval
reads the rules also for the run in which the agent sees titles only.

Checked on the real file on 2026-12-04 against the pair list written by hand from the rules
(`--pairs`; one reading, never used as a label). Of the 31 Kalshi markets that list holds to be
the same as one Polymarket market, a ranking on titles alone had the market among the candidates
for 18, the ranking with rules for all 31. Two markets the list holds to be the exact opposite of
a Polymarket market are not covered (`KXRATECUT-26DEC31`, `KXEMERCUTS-26-T0`): the agent cannot
find those. `items.py --probe` prints this check for other settings.

How a market settled is never put into an item, a message or the page.

## Judging

On the page every answer gets "right", "wrong" or "unsure". `same` is right when the returned
Polymarket markets together are exactly the Kalshi YES; `complement` when they are exactly the
Kalshi NO; `no_match` when no such group is among the candidates. An answer held back for a
person (`needs_rules`, `needs_review`) counts as on the benchmark, as no match returned. The page
shows accuracy over the judged answers and the precision of the returned matches, keeps the marks
in the browser, and saves or loads them as a file. Marks set in bulk are counted as such.

## The relations run (`relations_run.py`)

The run above asks for "the same" and "the opposite". The backtest also prices one market inside
another and groups, so a second run asks the agent in its relations mode (`experiments/baseline300`,
"Every relation a hedge can be built on") and writes what it finds as a pair file the backtest reads.

```bash
export OPENAI_API_KEY=...        # read from the environment, never written
python experiments/fed_agent/relations_run.py --contracts /Volumes/T7/data/Fed/contracts.jsonl \
    --pairs ../out_b/pairs.json --model gpt-4.1 --out out/fed-relations-gpt-4.1
```

`mac_run_relations.sh` is this command with the paths of the Mac that holds the data. `--check`
asks no model and needs no key; `--peek`, with the options of a run, writes what that run has
answered so far into `OUT/peek` without touching the run.

**Which markets are compared (`blocks.py`).** Two nearest events are enough for "the same", but a
one-sided relation ties markets with different wording: a decision at one meeting and "a cut by
that meeting". Here a Polymarket event is a candidate when it is on the same subject (policy rate,
Treasury yield of one maturity, dissent, ...) and the two markets can be about the same time: two
moments in the same month, a moment inside a window, two windows that overlap. Whole events are
shown, in messages of at most 20 candidates, so one Kalshi market can take several messages. Only
titles, event titles, labels and ticker dates are read, and the rules for a year a title leaves out.

**What is written to `--out`.**

| file | what it is |
|---|---|
| `relations_items.json`, `rules.sqlite` | the messages and the rules text |
| `relations_rules.json`, `relations_titles.json` | every conversation, call and relation, with rules and titles only |
| `seeker_pairs_rules.json`, `seeker_pairs_titles.json` | the relations returned without a doubt, as pairs for `fed_replay/replay.py`: `rules_match` is `yes` when the relation holds on the sets as written and `unclear` when it holds only on the grid of the step |
| `relations_summary.json` | counts per relation, and how much of the hand-written list was found again |
| `relations_export.txt` | a compact copy of every answer for judging, each line with the start of its checksum |
| `COMPLETE` | written when every message of every way was answered |

The hand-written list (`--pairs`) is one reading of the rules: the summary says how many of its
entries the run found again, per relation, and never calls that an accuracy.

## Limits

One repetition and one model. The candidates come from a retrieval step, so a true match outside
the two events shown is counted as nothing to find. The accuracy is one person's judgement of
each answer, not a label set made beforehand.
