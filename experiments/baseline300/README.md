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

`llm.py` talks to an OpenAI-compatible endpoint. The key comes from `SEMANTIC_API_KEY` or
`OPENAI_API_KEY`. Answers are cached in SQLite, so a stopped run resumes.

```bash
# ours: the model only describes each market as a set; equivalence is decided by code
python experiments/baseline300/llm.py extract --past-repo ../past --model gpt-4.1 --out out/extractions.json --max-requests 400
python experiments/baseline300/bench.py --past-repo ../past solve --extractions out/extractions.json --out out/predictions.json
python experiments/baseline300/bench.py --past-repo ../past score --predictions out/predictions.json

# the 2025 method on the same model: its prompt and message format, verbatim
python experiments/baseline300/llm.py direct --past-repo ../past --model gpt-4.1 --out out/direct.json --max-requests 400
python experiments/baseline300/bench.py --past-repo ../past score --predictions out/direct.json
```

Use `--limit 10` for a smoke test first. `solve --ignore-uncertainties` is a sensitivity run:
by default any uncertainty the model states makes the solver abstain.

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
