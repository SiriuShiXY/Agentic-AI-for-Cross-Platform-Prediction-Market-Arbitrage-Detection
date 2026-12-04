# The 2025 matching benchmark (300 hand labels)

The Project 6 brief asks us to reuse the past project's 300 hand labels and to report accuracy
separately for numeric partitions. This folder does that without copying their data: clone their
repository and pass the path.

```bash
git clone --depth 1 https://github.com/AgenticsFintekColumbia/cross-platform-pm-arbitrage ../past
pip install -r backtest/semantic/requirements.txt            # sympy
```

## The task and the metric

One item is one Kalshi market plus the Polymarket markets of the matched event (6 on
median, up to 39). Titles only: the files carry no rules text. The answer is the subset of
Polymarket markets that is logically equivalent to the Kalshi market, or an empty list. An item
is correct only when the returned set equals the hand-labelled set exactly. "Numeric" means the
Kalshi title mentions Rotten Tomatoes or Metacritic (77 items); the other 223 are "ordinary".
158 of the 300 labels are empty, so a method that always answers "no match" scores 52.7%.

`reproduce` scores the model answers stored in the past repository and checks that we get the
write-up's numbers back.

```bash
python backtest/baseline300/bench.py --past-repo ../past reproduce
```

| | all (300) | ordinary (223) | numeric (77) |
|---|---|---|---|
| gpt-4.1, 2025 | 210 = 70.0% | 192 = 86.1% | 18 = 23.4% |
| gpt-4o, 2025 | 179 = 59.7% | 173 = 77.6% | 6 = 7.8% |
| always "no match" | 158 = 52.7% | 90 = 40.4% | 68 = 88.3% |

The 2025 errors are mostly false matches: on the 158 items whose label is empty, gpt-4.1
returned a match 79 times (56 of the 68 numeric ones).

## What runs without a model

```bash
# candidate recall of the TF-IDF retrieval (arbscan.semantic_matching.discovery)
python backtest/baseline300/bench.py --past-repo ../past recall

# numeric partitions: fixed parsing rules for the bucket wording, then set algebra
python backtest/baseline300/bench.py --past-repo ../past numeric --out out/numeric_extractions.json
python backtest/baseline300/bench.py --past-repo ../past solve --extractions out/numeric_extractions.json --out out/numeric_predictions.json
python backtest/baseline300/bench.py --past-repo ../past score --predictions out/numeric_predictions.json --only numeric
```

Results of 2026-12-02 (commit of this file):

* **Recall.** 142 labelled Kalshi markets have a match, 171 labelled pairs in all. Each is
  searched by title against the 1,651 Polymarket markets that appear in the past project's
  candidate lists. Pairs found in the top k: 66.1% at k = 1, 84.8% at k = 5 (the module's
  default), 94.7% at k = 10, 95.9% at k = 20, 98.2% at k = 50.
* **Numeric partitions, rules plus set check, no model.** 73 of 77 = 94.8%. No false match on
  the 68 items without a match. The 4 misses: three labels treat Kalshi "Above N" as including
  N (the write-up's own example treats "Above 95" as 96 and up), and one is an abstention
  because two buckets of that event share a boundary value in their titles.

This number is not the LLM pipeline. It shows what the set check does once the YES sets are
extracted correctly; the extraction here is done by regular expressions.

## What needs a model

`llm.py` talks to an OpenAI-compatible endpoint over HTTPS. The key comes from `SEMANTIC_API_KEY`
or `OPENAI_API_KEY` and is never written anywhere. Two methods, one request per market each:

* **ours** (`extract`): the model only describes each market as a set of outcomes; equivalence
  is decided by code (`bench.py solve`).
* **the 2025 method on the same model** (`direct`): the 2025 prompt and message, word for word.
  In 2025 it went through the Responses API with a typed output; here the same text goes through
  chat/completions with a line that asks for the same fields as JSON.

One command runs both methods three times and scores them:

```bash
python backtest/baseline300/run_all.py --past-repo ../past --model gpt-4.1 --out out/gpt-4.1 --limit 10 --runs 1   # smoke test, 20 requests
python backtest/baseline300/run_all.py --past-repo ../past --model gpt-4.1 --out out/gpt-4.1                       # 1,800 requests
```

`out/gpt-4.1/results.json` then holds the score tables of every repetition and their spread, the
model id the provider answered with, token counts, a paired comparison of the two methods (exact
McNemar test), and two references scored on the same markets: the answers stored in 2025 and the
answer that is always "no match". The reporting rule is fixed before the run: repetition 1 is
the number we report, the other two show how far a rerun moves it. The temperature is the
provider's default, as in 2025, and `response_format` is `json_object`.

Answers are cached per repetition. A call that failed is not cached, so starting the same command
again asks only for what is missing. A refused key or model name (HTTP 401, 403, 404) stops the
run at once, and so do five failed calls in a row. `ours_ignoring_uncertainties` is a sensitivity
run: by default any uncertainty the model states makes the solver abstain.

The single steps, one at a time:

```bash
python backtest/baseline300/llm.py extract --past-repo ../past --model gpt-4.1 --json-mode --out out/extractions.json
python backtest/baseline300/bench.py --past-repo ../past solve --extractions out/extractions.json --out out/predictions.json
python backtest/baseline300/bench.py --past-repo ../past score --predictions out/predictions.json

python backtest/baseline300/llm.py direct --past-repo ../past --model gpt-4.1 --json-mode --out out/direct.json
python backtest/baseline300/bench.py --past-repo ../past score --predictions out/direct.json
```

Each `llm.py` run writes a `.run.json` next to its output: what was asked, which model id
answered, token counts, times and failures.

Why the strict rule abstained, from the files of a finished run and without a model call:

```bash
python backtest/baseline300/abstain_breakdown.py --past-repo ../past --out out/gpt-4.1
```

It splits the abstentions by cause (a doubt the model listed, or an extraction the code cannot
use), shows what the same extractions give once the doubts are ignored (right, wrong, or still
nothing), counts how stable the doubts are across repetitions, and prints a sample of the doubts
verbatim. The keyword topics are a rough first cut; read the sample before quoting them.

## The matcher as a tool-calling agent (`agent.py`)

In the run above the set check is a step after the model call: the model never sees it. In
`agent.py` it is a tool. The model gets the same message (titles only) and one tool, `check_sets`.
It writes the Kalshi market and every Polymarket market as a set of outcomes and calls the tool;
the tool is code (`agent.check_sets`, sympy) and answers with a verdict and the reason:

| verdict | meaning | answer |
|---|---|---|
| `same` | a group of candidates has exactly the Kalshi YES set | those ids |
| `complement` | a group has exactly the Kalshi NO set | those ids |
| `no_match` | no group does; the reply says what is missing ("cover 80..100 and miss 76..79") | empty |
| `needs_rules` | a group does, but only with a candidate that carries a doubt; or Kalshi has no set | abstain |
| `invalid` | the call broke a rule; the reply names every problem | abstain if never fixed |

The model may correct a misreading and call again, three calls at most. The first request must
call the tool. The answer is the verdict of the last call, never the model's closing sentence.

What changes against `ours` above, and only this:

* **Reading rules instead of doubts.** How to read "above", "at least", "between A and B" and a
  bucket edge that two buckets share is fixed in the prompt (`agent.SYSTEM`), so a boundary is no
  longer a reason to abstain.
* **A doubt holds a match back only when it matters.** A doubt is one of four kinds (entity,
  deadline, source, event), must quote the differing words of both titles (the code looks the
  quotes up) and is attached to one candidate. A match made of undoubted candidates is returned;
  a match that needs a doubted candidate is `needs_rules`. A doubt once raised stays for the rest
  of the conversation: the model cannot drop it to free the match.
* **The set arithmetic is the same** as `bench.solve_one`: on the 77 numeric items, with sets
  from the rule-based parser, `check_sets` and `solve_one` agree 77 of 77 (2026-12-03). With the
  prompt's reading rule for shared edges applied by code, that is 74 of 77 and no false match;
  the three misses are the labels that read "Above N" as "N or higher". No model was involved, and
  the rules were written knowing these titles, so this is a check of the tool, not a result.

```bash
python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --out out/agent-gpt-4.1 --limit 10 --runs 1   # smoke test
python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --out out/agent-gpt-4.1 --compare out/gpt-4.1
```

A market takes two requests when the first call stands and five at most, so one repetition of
the 300 markets is at least 600 requests (`--max-requests` is 1,500 per repetition). `--compare` names the directory of a finished `run_all.py`
run: its repetitions (the 2025 prompt on the same model, and `ours`) are scored on the same
markets and paired with the agent; that directory is only read.

`out/agent-gpt-4.1/agent_results.json` holds, per repetition and as a spread, three readings of
the same conversations:

* `agent`: the method.
* `agent_first_call`: the verdict of the first call, which shows what calling again adds.
* `agent_doubts_ignored`: a diagnostic, never the headline. Held-back matches are returned.

It also holds how every market ended, by group; the verdict paths (`invalid > same`,
`no_match > same`, ...); which kind of doubt held matches back; and the list of markets where a
second call turned a non-match into a match, with whether the result equals the label. Read that
list before trusting the loop: it is where a model that changes a set to make a match appear would
show. `run<k>/agent.json` has every call and every reply of every market.

The reporting rule is the same: repetition 1 is the number, the others give the range. This is
a new method: report it as a new row next to the earlier ones. The 300 labels were looked at
while the abstention rule was redesigned, so the row is in-sample for that design.

If the provider refuses a field (HTTP 400, the reason is printed), `--first-call required` or
`--first-call auto` changes how the first request is made to call the tool, and
`--no-parallel-flag` leaves out `parallel_tool_calls`.

## The rules text (`rules.py`)

The benchmark files carry titles only, so everything above reads titles only. `rules.py` fetches
the resolution rules of the 300 Kalshi markets and of their 1,148 candidate Polymarket markets
from the venues' public APIs into one local SQLite file. No key is needed and nothing else is
written.

```bash
python backtest/baseline300/rules.py --past-repo ../past --out out/rules.sqlite --limit 10   # a try: the first 10 items
python backtest/baseline300/rules.py --past-repo ../past --out out/rules.sqlite              # all, about 1,450 requests
```

Kalshi is asked at `GET /historical/markets/{ticker}` (markets settled before the venue's cutoff)
and, if the market is not there, at `GET /markets/{ticker}`; the text is `rules_primary` and
`rules_secondary`. Polymarket is asked at `GET /markets/{id}` on the Gamma API; the text is
`description`. Endpoints as documented on 2026-12-03. A market already stored is not asked again;
one that failed is.

The report at the end says how many markets were found on each venue, how many have rules text
and how long it is, whether the title that came back equals the benchmark's title (the check
that an id still names the same market), and for how many benchmark items the rules of the
Kalshi market and of every candidate are there. The file also keeps how each market settled, for
checking labels later; `rules.text` is the only way a model gets at the file and leaves that out.

Whether these markets, most of them settled in 2025, are still served has not been tried yet:
the cloud session cannot reach either venue.

## The agent with the rules in its input (`agent.py --rules`)

With `--rules FILE` (the file `rules.py` wrote) the same agent reads the rules. There is no tool
for that and no second stage: the rules text is part of the message, and the prompt tells the
model how to judge it.

* **The message** carries, next to the titles, `rules.kalshi` and for every Polymarket market
  `rules.polym`: the stored rules text (Kalshi `rules_primary`, `rules_secondary`,
  `early_close_condition`; Polymarket `description`, `resolutionSource`), or `null` when the
  market is not stored or has no rules text. A field longer than 4,000 characters is cut and
  marked `[cut]`, and the result counts those. The scheduled closing times (`close_time`,
  `endDate`) are left out: they say when trading ends, not which deadline the rules name, and
  the two venues set them differently. How a market settled is never in the message.
* **The prompt** (`agent.SYSTEM_RULES`) is the titles prompt with three changes, and a test holds
  it to exactly these: the INPUT lines name the rules, step 5 lists one more verdict, and a
  section RULES is added. That section says: read the rules before writing a set, and where they
  are more precise than the title write the set as the rules say; where both sides have rules,
  judge entity, deadline, source and event from the two rules (clearly different: `null` for
  that market; the same: no doubt; cannot tell: a doubt that quotes the two rules); a market
  without rules is judged from its title.
* **The tool** is `check_sets` with the same parameters. A doubt may quote the rules of a side as
  well as its title. One verdict is new: `needs_review`, a match held back although the model
  had the rules of both sides for every doubted market the match needs (or a Kalshi market
  without a set although its rules were there). More rules text cannot settle those, so a
  person has to look. `needs_rules` keeps its meaning: rules are missing on a side.

Whether two rules mean the same is the model's judgement. The code decides the sets, as before;
it does not check what the model made of the rules.

```bash
python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --rules out/rules.sqlite --out out/agent-rules-gpt-4.1 --limit 10 --runs 1   # smoke test
python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --rules out/rules.sqlite --out out/agent-rules-gpt-4.1 \
    --compare out/gpt-4.1 --titles-run out/agent-gpt-4.1
```

Without `--rules` the command is the titles-only agent: prompt, tool, cache and file names are
what they were, and a cache written before this option existed is still used. With it the files
are named `agent_rules*` (`agent_rules_results.json`, `run<k>/agent_rules.json`, ...).
`--titles-run` names the directory of a finished titles-only run: it is scored on the same
markets and paired with this run. The rules file is opened read-only. The cache key covers the
rules text, so a market whose stored rules changed is asked again. An input without rules is
handled either way: a market that has none in the file is sent with `null` and judged from its
title, and with a file that has no rules at all the verdicts are those of the titles-only tool.

`agent_rules_results.json` adds, under `loop.rules` of each repetition:

* `rules_in_the_input`: for how many Kalshi markets and candidates the model had rules, for how
  many items it had them for the Kalshi market and every candidate, and how many fields were cut.
* `matches_by_basis`: the returned matches by whether the model had both rules for every chosen
  market (`rules`), for some (`mixed`) or for none (`titles`), with how many equal the label.
* `labelled_markets_given_null_with_both_rules`: the labelled markets the model set aside
  although it had the rules of both sides.

Read that last list before quoting the accuracy. The 300 labels were made from titles. A model
that reads the rules can find that two markets with matching titles settle differently; the
labelled match then comes back empty and counts as wrong. Each entry is either a real difference
in the rules (the label is loose) or a misreading by the model, and only a person who reads the
two rules can say which. This is one more method: one more row, next to the titles-only agent.

### The rows side by side (`compare.py`)

```bash
python backtest/baseline300/compare.py --titles out/agent-gpt-4.1 --rules out/agent-rules-gpt-4.1
```

Reads the result files of the two agent runs and prints one table for repetition 1 (`--run K`
for another): always "no match", the stored 2025 answers, the rows of the earlier `run_all.py`
run when the agent runs were given `--compare`, and the agent titles-only and with rules, each
with correct by group, false matches, matches found, empty answers and abstentions. Under it:
how the markets ended, the counts per repetition, and who is right where against the other rows
(exact McNemar). No model and no network; the runs are only read. Either directory may be left
out, and `--limit N` reads the files of a smoke test, which are not results.

## Every relation a hedge can be built on (`relations.py`, the agent's relations mode)

The benchmark asks one question: is the Kalshi market the same as, or the opposite of, a group of
Polymarket markets. The backtest (`backtest/fed_replay`) also prices one market inside another
and groups. In relations mode the same agent returns all of them; the runs above are untouched
(`SYSTEM`, `SYSTEM_RULES` and the tool keep their hashes, and a test says so).

| relation | what the sets say | what to buy (pays at least 1) |
|---|---|---|
| `equivalent` | the candidate has exactly the Kalshi YES set | NO Kalshi + YES it, YES Kalshi + NO it |
| `complement` | exactly the Kalshi NO set | YES + YES, NO + NO |
| `kalshi_inside` | Kalshi YES forces the candidate YES | NO Kalshi + YES it |
| `polymarket_inside` | the candidate YES forces Kalshi YES | YES Kalshi + NO it |
| `exclusive` | the two cannot both be YES | NO Kalshi + NO it |
| `exhaustive` | at least one of the two is YES | YES Kalshi + YES it |
| `cover_yes`, `cover_no` | several candidates, no two both YES, together YES wherever Kalshi is YES (NO) | NO (YES) Kalshi + YES of each |

What the model is asked for on top of the sets, and nothing else:

- `step`: the step of the variable when it only takes values a fixed step apart ("0.25" for a
  rate set in quarter points). The sets are still written as the markets say; the code compares
  them as written (basis `exact`) and on the multiples of the step (basis `grid`), and says which.
- `fit` per candidate: `exact`, or `at_least` (YES for certain on its set, perhaps elsewhere: a
  wider window) or `at_most` (YES only on its set, perhaps not even there: a narrower window).
  That is how a market about another window, moment or count is tied to the Kalshi variable.

`agent.REL_CHANGES` lists every sentence of the prompt that differs from the approved one;
`agent.ONE_SIDED` is the one new section. Within one Polymarket event only the tightest hedge per
Kalshi leg is reported, and a relation that depends on a doubted market is listed as `held`.
`check_sets` answers `related` when no group matches and a one-sided relation holds.
`test_relations.py` covers it without a model. The run that uses it is
`backtest/fed_agent/relations_run.py`.

## How equivalence is decided

`bench.solve_one` builds the sets with `arbscan.semantic_matching.logic.sets` and returns, in
this order: the candidates whose union has the same YES set as the Kalshi market; failing that,
the candidates whose union is its exact complement (the benchmark counts "the opposite" as
equivalent); otherwise nothing. Candidates nested inside another chosen candidate are dropped,
so "at least 80" and "at least 82" are not reported together.

One thing to know about `logic.py`: on the `semantic_matching` branch named outcomes become
sympy symbols, and sympy cannot tell two symbols apart. `verify_pair` there answers "uncertain:
undecidable set operation" when two categorical YES sets differ (Cut against Hold, or Cut against
Hold plus Hike), instead of proving or rejecting the relation. Numeric sets are not affected.
This branch fixes it in `logic.py` (a named outcome is encoded as the bytes of its name; see
`demo/backend/tests/test_semantic_categorical.py`). The solver here does not depend on the fix: it
replaces each outcome by its position in the universe before calling `sets`.

Tests: `python -m pytest backtest/baseline300/` (no data and no model needed).

## Where the prompt and the tool live, and asking the Seeker flow in Langflow

The prompts (`SYSTEM`, `SYSTEM_RULES`, `SYSTEM_REL`, `SYSTEM_RULES_REL`), the tool's schema
(`TOOLS*`), `check_sets` and the relations finder are one copy in the scanner's package,
`demo/backend/src/arbscan/agents/rules_seeker/` (`prompt.py`, `check.py`, `relations.py`).
`agent.py` imports them under the same names, and `relations.py` here is that module under its
old name, so every command above runs unchanged. The Seeker flow in Langflow shows the same
prompt (`make agent` writes it into the flow).

Every script that asks the model (`agent.py`, `../fed_agent/run.py`, `../fed_agent/relations_run.py`)
can ask the flow instead of the model's API:

```bash
make agent            # in the repository root: Langflow with the flow; writes LANGFLOW_API_KEY to .env
export LANGFLOW_API_KEY=...        # from .env
python backtest/baseline300/agent.py --past-repo ../past --rules out/rules.sqlite --out out/agent-rules-langflow \
    --langflow http://127.0.0.1:7862 --scanner-api http://127.0.0.1:8000 --runs 1 --limit 10
```

The script opens an experiment run in the scanner, adds each item before it asks the flow about
it, and reads back the calls the tool kept (`via_langflow.py`). Rows, scoring and the cache work as
on the direct path; the cache is kept apart from the direct path's. The flow's loop is LangChain's:
the first request is not forced to call the tool. A run through the flow is a new run; the
numbers above came from the direct path and have not been rerun through the flow.
