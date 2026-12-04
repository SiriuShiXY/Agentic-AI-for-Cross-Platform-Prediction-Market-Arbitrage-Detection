#!/usr/bin/env python3
"""The rows of the benchmark side by side, from finished agent.py runs. No model, no network.

    python experiments/baseline300/compare.py --titles out/agent-gpt-4.1 --rules out/agent-rules-gpt-4.1

Reads the result files those runs wrote (agent_results.json, agent_rules_results.json) and prints
one table for one repetition, the first by default because that is the reported one: always
"no match", the stored 2025 answers, the rows of the earlier run_all.py run (when the agent runs
were given --compare), and the agent, titles-only and with the rules. Under the table: how the
agent's markets ended (everything but same, complement and no_match is an abstention), the range
over the repetitions, and who is right where against the other rows (exact McNemar). A second
table gives precision, recall and F1 per row, counting a non-empty answer as a reported match and
only the exactly labelled set as right.

A "doubts ignored" row is a diagnostic, never a result. Either directory may be left out. With
--limit N the files of a smoke test (..._limitN.json) are read instead; those are not results.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

GROUPS = ('all', 'ordinary', 'numeric')
ANSWERS = ('same', 'complement', 'no_match')     # every other way a market ends is an abstention
EARLIER = (('prompt_2025_rerun', '2025 prompt, rerun'), ('ours_strict', 'ours before (one doubt, no match)'),
           ('ours_doubts_ignored', 'ours before, doubts ignored (diagnostic)'))
AGAINST = {'stored_2025_gpt-4.1': '2025 agent, stored answers', 'prompt_2025_rerun': '2025 prompt, rerun',
           'ours_strict': 'ours before', 'ours_doubts_ignored': 'ours before, doubts ignored',
           'agent_titles_only': 'agent, titles only'}
KINDS = (('titles', 'agent', 'agent, titles only'), ('rules', 'agent_rules', 'agent, with rules'))


def load(directory: str | None, files: str, limit: int | None = None) -> dict | None:
    """The result file of a finished agent.py run, or None when no directory was named."""
    if not directory:
        return None
    path = Path(directory) / (f'{files}_results.json' if limit is None else f'{files}_results_limit{limit}.json')
    if not path.is_file():
        raise SystemExit(f'{path} is not there: has that run finished?')
    return json.loads(path.read_text(encoding='utf-8'))


def rep(result: dict | None, k: int) -> dict | None:
    return next((r for r in result['runs'] if r['run'] == k), None) if result else None


def row(name: str, table: dict, ended: dict | None = None, complete: bool = True) -> dict:
    """One line of the comparison from a bench.score table. `ended` is how the markets ended, when known."""
    a = table['all']
    return {'row': name + ('' if complete else ' (INCOMPLETE, not a result)'),
            **{g: [table[g]['correct'], table[g]['n']] for g in GROUPS},
            'false_matches': [a['label_empty']['n'] - a['label_empty']['correct'], a['label_empty']['n']],
            'matches_found': [a['label_has_match']['correct'], a['label_has_match']['n']],
            'returned_empty': a['returned_empty'],
            'abstained': None if ended is None else sum(n for verdict, n in ended.items() if verdict not in ANSWERS)}


def compare(titles: dict | None, rules: dict | None, k: int = 1) -> dict:
    """Everything the comparison shows, as data: the rows of repetition k and what stands under them."""
    runs = {kind: result for (kind, _, _), result in zip(KINDS, (titles, rules)) if result}
    if not runs:
        raise SystemExit('name a finished run: --titles DIR, --rules DIR or both')
    sizes = {(r['markets'], r['limit']) for r in runs.values()}
    if len(sizes) > 1:
        raise SystemExit(f'the two runs are not on the same markets: {sorted(sizes, key=str)}')
    first = next(iter(runs.values()))
    rows = [row('always "no match"', first['reference']['always_no_match']),
            row('2025 agent, stored gpt-4.1 answers', first['reference']['stored_2025_gpt-4.1'])]
    others = {}
    for result in runs.values():
        others.update((rep(result, k) or {}).get('others', {}))
    rows += [row(name, others[key]) for key, name in EARLIER if key in others]
    if 'titles' not in runs and 'agent_titles_only' in others:      # only the run with rules was named, and it read a titles-only run
        rows.append(row('agent, titles only (as read by the run with rules)', others['agent_titles_only']))
    out = {'repetition': k, 'markets': first['markets'], 'limit': first['limit'], 'rows': rows, 'runs': {}}
    for kind, _, name in KINDS:
        result, r = runs.get(kind), rep(runs.get(kind), k)
        if result is None:
            continue
        info = {key: result.get(key) for key in ('script', 'model', 'answered_by', 'rules_file', 'runs_complete', 'failures', 'requests',
                                                 'prompt_tokens', 'completion_tokens', 'first_answer_utc', 'last_answer_utc')}
        info['prompt_sha256'] = result['prompt_sha256'][:12]
        out['runs'][name] = info
        if r is None:
            info['missing'] = f'repetition {k} is not in the file'
            continue
        rows.append(row(name, r['agent']['table'], r['verdicts']['all'], r['complete']))
        rows.append(row(name + ', doubts ignored (diagnostic)', r['agent_doubts_ignored']['table'], None, r['complete']))
        info['ended_as'] = r['verdicts']
        info['matches'] = r['agent']['matches']['all']
        if len(result['runs_complete']) > 1:
            info['correct_per_repetition'] = {g: result['summary']['agent'][g]['correct_per_run'] for g in GROUPS}
        info['against'] = {AGAINST.get(other, other): cells['all'] for other, cells in r['agent_versus'].items()}
        if 'rules' in r['loop']:
            info['rules'] = r['loop']['rules']
    return out


def _share(pair: list[int]) -> str:
    correct, n = pair
    return f'{correct}/{n} {100 * correct / n:.1f}%' if n else f'{correct}/{n}'


def text(c: dict) -> list[str]:
    """The comparison as lines to print: a table, then what stands under it."""
    smoke = '' if c['limit'] is None else f" (a smoke test on the first {c['limit']} markets, not a result)"
    lines = [f"Repetition {c['repetition']}, {c['markets']} markets{smoke}. Correct means exactly the labelled set.", '',
             '| row | all | ordinary | numeric | false matches | matches found | returned empty | abstained |',
             '|---|---|---|---|---|---|---|---|']
    for r in c['rows']:
        lines.append(f"| {r['row']} | {_share(r['all'])} | {_share(r['ordinary'])} | {_share(r['numeric'])} | "
                     f"{r['false_matches'][0]} of {r['false_matches'][1]} | {r['matches_found'][0]} of {r['matches_found'][1]} | "
                     f"{r['returned_empty']} | {'' if r['abstained'] is None else r['abstained']} |")
    lines += ['', 'Matches reported (a non-empty answer), and how many are exactly the labelled set. Precision is right of reported, '
                  'recall is right of the markets that have a match.', '',
              '| row | reported | right | precision | recall | F1 |', '|---|---|---|---|---|---|']
    for r in c['rows']:
        reported, (right, have) = r['all'][1] - r['returned_empty'], r['matches_found']
        pct = lambda a, b: f'{100 * a / b:.1f}%' if b else ''
        lines.append(f"| {r['row']} | {reported} | {right} | {pct(right, reported)} | {pct(right, have)} | {pct(2 * right, reported + have)} |")
    for name, info in c['runs'].items():
        lines += ['', f"{name}: {info['model']}, answered by {info['answered_by']}, repetitions complete {info['runs_complete']}, "
                      f"{info['failures']} failed market(s), {info['requests']} requests, {info['prompt_tokens']} prompt and "
                      f"{info['completion_tokens']} completion tokens."]
        if 'missing' in info:
            lines.append(f"  {info['missing']}")
            continue
        lines.append('  ended as: ' + '; '.join(f"{g} {', '.join(f'{v} {n}' for v, n in ended.items())}" for g, ended in info['ended_as'].items()))
        m = info['matches']
        lines.append(f"  matches returned {m['returned']}: {m['exact']} exactly the label, {m['false_matches']} where the label is empty, "
                     f"{m['wrong_set']} another set")
        if 'correct_per_repetition' in info:
            lines.append('  correct per repetition: ' + '; '.join(f'{g} {v}' for g, v in info['correct_per_repetition'].items()))
        for other, cells in info['against'].items():
            p = cells['mcnemar_exact_p']
            lines.append(f"  against {other}: both right {cells['both']}, only the agent {cells['agent_only']}, only the other "
                         f"{cells['other_only']}, neither {cells['neither']}" + ('' if p is None else f', exact McNemar p {p:.3g}'))
        if 'rules' in info:
            have, null = info['rules']['rules_in_the_input'], info['rules']['labelled_markets_given_null_with_both_rules']
            lines.append(f"  rules in the input: Kalshi {have['kalshi_markets_with_rules']} of {have['kalshi_markets']}, candidates "
                         f"{have['candidates_with_rules']} of {have['candidates']}, {have['rules_fields_cut_to_fit']} field(s) cut; "
                         f"labelled markets given null with both rules in hand: {null['n']} (read these before quoting the row)")
    return lines


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--titles', default=None, help='the --out directory of a finished titles-only agent.py run')
    ap.add_argument('--rules', default=None, help='the --out directory of a finished agent.py --rules run')
    ap.add_argument('--run', type=int, default=1, help='the repetition to show; the first is the reported one')
    ap.add_argument('--limit', type=int, default=None, help='read the files of a smoke test made with this --limit')
    a = ap.parse_args(argv)
    c = compare(load(a.titles, 'agent', a.limit), load(a.rules, 'agent_rules', a.limit), a.run)
    print('----- comparison: paste from here -----')
    print('\n'.join(text(c)))
    print()
    print(json.dumps(c))
    print('----- to here -----')
    return c


if __name__ == '__main__':
    main()
