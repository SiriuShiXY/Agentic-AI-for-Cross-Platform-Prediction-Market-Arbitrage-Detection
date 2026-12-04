#!/usr/bin/env python3
"""The model-backed benchmark in one command: our extraction plus set check, and the 2025 prompt.

    python experiments/baseline300/run_all.py --past-repo ../past --model gpt-4.1 --out out/gpt-4.1

Each repetition asks the model twice per market: once to describe the markets as sets
(llm.py extract; equivalence is then decided by bench.solve_one) and once with the 2025
project's own prompt (llm.py direct). 300 markets x 2 methods x 3 repetitions = 1,800 requests.
Every answer is cached per repetition, so the command can be stopped and started again: answers
already given are not asked for twice, calls that failed are.

Writes OUT/run<k>/ (answers, predictions, run records) and OUT/results.json: the score tables of
every repetition and their spread, which model id answered, token counts, a paired comparison of
the two methods, and two references scored on the same markets (the answers stored in 2025 and
the answer that is always "no match"). With --limit N only the first N markets are used and the
file is results_limit<N>.json.

Fix the reporting rule before looking: repetition 1 is the reported number, the others give the
run-to-run range.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from math import comb
from pathlib import Path
from statistics import mean

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402
import llm    # noqa: E402

GROUPS = ('all', 'ordinary', 'numeric')
METHODS = ('ours', 'ours_ignoring_uncertainties', 'direct')


def _ids(preds: dict) -> dict[str, list[int]]:
    return {t: (v['ids'] if isinstance(v, dict) else v) for t, v in preds.items()}


def spread(tables: list[dict]) -> dict:
    """Score tables of several repetitions -> per group: counts per repetition, mean and range."""
    out = {}
    for g in GROUPS:
        n = tables[0][g]['n']
        correct = [t[g]['correct'] for t in tables]
        share = lambda c: c / n if n else None
        out[g] = {'n': n, 'correct_per_run': correct, 'accuracy_run1': share(correct[0]),
                  'accuracy_mean': share(mean(correct)), 'accuracy_min': share(min(correct)),
                  'accuracy_max': share(max(correct)),
                  'false_matches_per_run': [t[g]['label_empty']['n'] - t[g]['label_empty']['correct'] for t in tables],
                  'of_labels_without_match': tables[0][g]['label_empty']['n'],
                  'true_matches_per_run': [t[g]['label_has_match']['correct'] for t in tables],
                  'of_labels_with_match': tables[0][g]['label_has_match']['n'],
                  'returned_empty_per_run': [t[g]['returned_empty'] for t in tables]}
    return out


def paired(ours: dict, direct: dict, items: list[dict]) -> dict:
    """Same markets, two methods: who is right where, with the exact McNemar p-value."""
    out = {}
    for g in GROUPS:
        cells = Counter()
        for i in items:
            if g != 'all' and i['numeric'] != (g == 'numeric'):
                continue
            a = sorted(ours.get(i['ticker'], [])) == i['label']
            b = sorted(direct.get(i['ticker'], [])) == i['label']
            cells['both' if a and b else 'ours_only' if a else 'direct_only' if b else 'neither'] += 1
        b, c = cells['ours_only'], cells['direct_only']
        p = min(1.0, 2 * sum(comb(b + c, k) for k in range(min(b, c) + 1)) / 2 ** (b + c)) if b + c else None
        out[g] = {k: cells[k] for k in ('both', 'ours_only', 'direct_only', 'neither')} | {'mcnemar_exact_p': p}
    return out


def repetition(k: int, items: list[dict], a: argparse.Namespace, out: Path) -> dict:
    d = out / f'run{k}'
    d.mkdir(parents=True, exist_ok=True)
    provider = lambda: llm.Provider(a.model, a.base_url, a.timeout, a.max_requests, a.temperature, a.json_mode)
    rec: dict = {'run': k, 'calls': {
        'extract': llm.execute('extract', items, provider(), d / 'extractions.json'),
        'direct': llm.execute('direct', items, provider(), d / 'direct.json')}}
    rec['complete'] = all(c['markets'] == c['of'] and not c['stopped_early'] for c in rec['calls'].values())
    rec['failures'] = sum(c['failures'] for c in rec['calls'].values())
    extractions = json.loads((d / 'extractions.json').read_text(encoding='utf-8'))
    preds = {}
    for name, ignore in (('ours', False), ('ours_ignoring_uncertainties', True)):
        solved, decided = bench.solve_all(extractions, ignore)
        (d / f'predictions_{name}.json').write_text(json.dumps(solved, indent=1), encoding='utf-8')
        preds[name] = _ids(solved)
        rec[name] = {'table': bench.score(preds[name], items), 'decided': dict(decided)}
    preds['direct'] = _ids(json.loads((d / 'direct.json').read_text(encoding='utf-8')))
    rec['direct'] = {'table': bench.score(preds['direct'], items)}
    rec['ours_vs_direct'] = paired(preds['ours'], preds['direct'], items)
    for name in METHODS:
        bench.show(f'repetition {k}, {name}' + ('' if rec['complete'] else '  (INCOMPLETE, not a result)'), rec[name]['table'])
    return rec


def main(argv: list[str] | None = None) -> Path:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--past-repo', required=True)
    ap.add_argument('--model', required=True)
    ap.add_argument('--out', required=True, help='directory')
    ap.add_argument('--runs', type=int, default=3, help='repetitions (default 3)')
    ap.add_argument('--base-url', default='https://api.openai.com/v1')
    ap.add_argument('--max-requests', type=int, default=400, help='per method and repetition')
    ap.add_argument('--timeout', type=float, default=120)
    ap.add_argument('--temperature', type=float, default=None, help='default: the provider\'s own default, as in 2025')
    ap.add_argument('--no-json-mode', dest='json_mode', action='store_false', help='do not send response_format json_object')
    ap.add_argument('--limit', type=int, default=None, help='first N markets only, for a smoke test')
    a = ap.parse_args(argv)
    items = bench.load(a.past_repo)[: a.limit]
    out = Path(a.out)
    runs = [repetition(k, items, a, out) for k in range(1, a.runs + 1)]
    done = [r for r in runs if r['complete']]
    calls = [c for r in runs for c in r['calls'].values()]
    times = [c[key] for c in calls for key in ('first_answer_utc', 'last_answer_utc') if c[key]]
    result = {
        'script': llm.VERSION, 'model': a.model, 'base_url': a.base_url, 'temperature': a.temperature,
        'json_mode': a.json_mode, 'markets': len(items), 'limit': a.limit,
        'runs_requested': a.runs, 'runs_complete': [r['run'] for r in done],
        'failures': sum(r['failures'] for r in runs),
        'answered_by': dict(sum((Counter(c['answered_by']) for c in calls), Counter())),
        'prompt_tokens': sum(c.get('prompt_tokens', 0) for c in calls),
        'completion_tokens': sum(c.get('completion_tokens', 0) for c in calls),
        'first_answer_utc': min(times, default=None), 'last_answer_utc': max(times, default=None),
        'summary': {m: spread([r[m]['table'] for r in done]) for m in METHODS} if done else None,
        'ours_vs_direct_run1': done[0]['ours_vs_direct'] if done and done[0]['run'] == 1 else None,
        'reference': {'stored_2025_gpt-4.1': bench.score(bench.stored(a.past_repo), items),
                      'always_no_match': bench.score({}, items)},
        'runs': runs,
    }
    path = out / ('results.json' if a.limit is None else f'results_limit{a.limit}.json')
    path.write_text(json.dumps(result, indent=1), encoding='utf-8')
    if len(done) < len(runs) or result['failures']:
        print(f"{len(runs) - len(done)} repetition(s) incomplete, {result['failures']} failed market call(s). "
              'Run the same command again: only the missing answers are asked for.', file=sys.stderr)
    print(path)
    return path


if __name__ == '__main__':
    main()
