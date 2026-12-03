# The 2025 matching benchmark (300 hand labels)

The Project 6 brief asks us to reuse the past project's 300 hand labels and to report accuracy
separately for numeric partitions. This folder does that without copying their data: clone their
repository and pass the path.

```bash
git clone --depth 1 https://github.com/AgenticsFintekColumbia/cross-platform-pm-arbitrage ../past
pip install -r requirements-semantic.txt            # sympy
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
python experiments/baseline300/bench.py --past-repo ../past reproduce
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
python experiments/baseline300/bench.py --past-repo ../past recall

# numeric partitions: fixed parsing rules for the bucket wording, then set algebra
python experiments/baseline300/bench.py --past-repo ../past numeric --out out/numeric_extractions.json
python experiments/baseline300/bench.py --past-repo ../past solve --extractions out/numeric_extractions.json --out out/numeric_predictions.json
python experiments/baseline300/bench.py --past-repo ../past score --predictions out/numeric_predictions.json --only numeric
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

## What needs a model (not run yet)

`llm.py` talks to an OpenAI-compatible endpoint over HTTPS. The key comes from `SEMANTIC_API_KEY`
or `OPENAI_API_KEY` and is never written anywhere. Two methods, one request per market each:

* **ours** (`extract`): the model only describes each market as a set of outcomes; equivalence
  is decided by code (`bench.py solve`).
* **the 2025 method on the same model** (`direct`): the 2025 prompt and message, word for word.
  In 2025 it went through the Responses API with a typed output; here the same text goes through
  chat/completions with a line that asks for the same fields as JSON.

One command runs both methods three times and scores them:

```bash
python experiments/baseline300/run_all.py --past-repo ../past --model gpt-4.1 --out out/gpt-4.1 --limit 10 --runs 1   # smoke test, 20 requests
python experiments/baseline300/run_all.py --past-repo ../past --model gpt-4.1 --out out/gpt-4.1                       # 1,800 requests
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
python experiments/baseline300/llm.py extract --past-repo ../past --model gpt-4.1 --json-mode --out out/extractions.json
python experiments/baseline300/bench.py --past-repo ../past solve --extractions out/extractions.json --out out/predictions.json
python experiments/baseline300/bench.py --past-repo ../past score --predictions out/predictions.json

python experiments/baseline300/llm.py direct --past-repo ../past --model gpt-4.1 --json-mode --out out/direct.json
python experiments/baseline300/bench.py --past-repo ../past score --predictions out/direct.json
```

Each `llm.py` run writes a `.run.json` next to its output: what was asked, which model id
answered, token counts, times and failures.

Why the strict rule abstained, from the files of a finished run and without a model call:

```bash
python experiments/baseline300/abstain_breakdown.py --past-repo ../past --out out/gpt-4.1
```

It splits the abstentions by cause (a doubt the model listed, or an extraction the code cannot
use), shows what the same extractions give once the doubts are ignored (right, wrong, or still
nothing), counts how stable the doubts are across repetitions, and prints a sample of the doubts
verbatim. The keyword topics are a rough first cut; read the sample before quoting them.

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
`backend/tests/test_semantic_categorical.py`). The solver here does not depend on the fix: it
replaces each outcome by its position in the universe before calling `sets`.

Tests: `python -m pytest experiments/baseline300/test_bench.py` (no data and no model needed).
