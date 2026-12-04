# Semantic matching — Team 4 (v2)

This is an additive update to the existing semantic-match branch. No changes to shared contracts, pricing, database, or web code. Simulation/research only; no trading. Keep the existing branch and overlay the patch at the repository root. The full snapshot is also supplied for local use. Do not overwrite other members' branches.

## Install and test
Python 3.12+; install the existing backend dependencies and `python -m pip install -r backtest/semantic/requirements.txt` in the same environment. For uv-managed integration, the team should add sympy to backend dependencies and regenerate its shared lockfile together. This patch does not edit the shared lockfile.

```
PYTHONPATH=demo/backend/src python -m unittest discover -s demo/backend/tests -p 'test_semantic*.py' -v
```

## Team API
```
from arbscan.semantic_matching import semantic_match
verdict, diagnostics = semantic_match(kalshi_market, polymarket_market, call_text, model='actual-model-version')
```
`call_text(prompt)` is a model-neutral callable returning JSON text. Both markets must be team's NormalizedMarket objects. The default formal verdict is NEEDS_REVIEW. Exact set operations are conditional on extraction fidelity, not proof of complete real-world settlement equivalence. Verbatim quotations do not guarantee coverage. A reviewed extraction is accepted only with explicit `rules_confirmed=True` and `reviewed=[{'external_id': ..., 'rule_hash': ..., 'extraction': ...}, ...]` in Kalshi then Polymarket order. Review the exact extraction, all rule clauses, payout and currency first. Do not re-extract on approval. This is caller attestation, not authentication; the caller is responsible for protecting review artifacts. A currency mismatch stays NEEDS_REVIEW pending a team-approved policy. Complement/inverted and group relationships stay in diagnostics, not the shared pair pricing interface. Do not submit these to the existing same-alignment evaluator.

## Reproduce the experiment (Colab or terminal)
The supplied labeling_dataset.csv was sampled from the uploaded 9,845 candidate pairs (120 rows, seed 4011, four score strata; deliberately not representative of population prevalence). Labels are blank. Polymarket canonical condition IDs are verified against the uploaded normalized snapshot; title and rules are checked for equality, duplicates rejected. Kalshi rules are taken from the candidate CSV; full Kalshi snapshot was not supplied for this revision. Keep the CSV and original source snapshots outside public Git unless authorized. To regenerate:
```
python backtest/semantic/semantic_experiment.py prepare --pairs candidate_pairs.csv --poly polymarket_markets.json --out labeling_dataset.csv --size 120
```
Have independent reviewers label `expected` with EQUIVALENT / NON_EQUIVALENT; leave uncertain cases blank or NEEDS_REVIEW. Do not show predictions to reviewers. Keep an unchanged copy. The included labeling file may be used locally directly. API key goes in an environment variable or Colab secret, not source code. Select a model supported by the team's provider. Example shell (replace MODEL with the actual model identifier):
```
python backtest/semantic/semantic_experiment.py run --dataset backtest/semantic/semantic_evaluation/labeling_dataset.csv --out experiment_output --model MODEL --direct-baseline --max-requests 500
```
The optional OpenAI-compatible HTTPS transport supports a configurable --base-url; only use a trusted provider. Timeouts, bounded retry, request caps, cached extraction by rule/title/model/prompt version, and SQLite pair checkpoints support repeat execution. Rerun the same command to resume; use a different output directory for changed model/config. The results JSON is exported on normal completion; SQLite retains committed rows after interruption. Errors remain retryable. No API key is included. Request caps are not dollar caps. Actual live model calls have not been tested here.

```
python backtest/semantic/semantic_experiment.py evaluate --dataset backtest/semantic/semantic_evaluation/labeling_dataset.csv --results experiment_output/results.json --threshold 0.7
```
Reports metrics on the common completed independently labeled subset only. The TF-IDF threshold is a fixed illustrative baseline, not tuned on the test set. Conditional set verdicts are experimental, never automatically production-approved. Direct LLM baseline is optional. No accuracy without labels. Candidate retrieval recall requires an independent exhaustive or known-positive benchmark; the sampled evaluation cannot establish it. No live order-book synchronization or Langflow orchestration included in this module.
