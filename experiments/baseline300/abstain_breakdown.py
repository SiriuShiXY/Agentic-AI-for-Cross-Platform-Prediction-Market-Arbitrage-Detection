#!/usr/bin/env python3
"""Why did our method abstain? A breakdown of a finished run_all.py output. No model call.

    python experiments/baseline300/abstain_breakdown.py --past-repo ../past --out out/gpt-4.1

run_all.py decides every extraction twice: predictions_ours.json abstains as soon as the model
lists one uncertainty, predictions_ours_ignoring_uncertainties.json decides the same extraction
with that list ignored. This script lines the two up with the labels, for repetition --run
(default 1, the reported one), and prints and writes OUT/abstain_breakdown.json:

  decided           how each market was decided under the strict rule
  abstain_by_cause  the abstentions by cause: a doubt the model listed, or an extraction the code cannot use
  flagged           the markets abstained on because of a listed doubt: by group and by label, how many
                    doubts each carries, and what the same extraction gives once the doubts are ignored
  stability         in how many repetitions each market carried a doubt
  topics            share of flagged markets whose doubts mention a topic: keyword match, a rough first cut
  sample            every Nth flagged market with its doubts verbatim, to be read by a person

It also writes OUT/abstain_doubts_run<k>.json: every flagged market with its titles and doubts.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402

LISTED = 'the model listed a doubt'
# Keyword topics. A market counts once per topic; one market can fall under several, or none.
TOPICS = {
    'timing or deadline': r'deadline|by when|time ?frame|time window|timing|\bdates?\b|cut-?off|expir|\bas of\b|'
                          r'\bwhen\b|\bbefore\b|\bafter\b|\buntil\b|\bperiod\b|\byear\b|\bmonth\b',
    'boundary or rounding': r'boundar|inclusive|exclusive|strictly|at least|or more|or above|or below|or higher|or lower|'
                            r'greater than|less than|\bround|decimal|endpoint|threshold|\bedge\b|both (seem to )?include|overlap',
    'source or measurement': r'\bsource|measur|according to|official|data provider|tomatometer|audience|critic|'
                             r'which (site|index|poll|tracker|score)',
    'what the event or entity is': r'defin|what counts|counts? as|qualif|meaning of|interpret|refers? to|ambiguous|ambiguity|'
                                   r'unclear (whether|if|what|which)|not (specified|stated|clear) (whether|if|what|which)|'
                                   r'which (film|movie|season|episode|person|candidate|event|election|award|category|version|edition)|'
                                   r'same (event|entity|person|film|movie|season|election|award)',
    'other outcomes, ties, no outcome': r'exhaustive|\bother\b|not listed|\bties?\b|\bdraw\b|multiple winners|no winner|'
                                        r'cancel|postpon|does not (happen|occur)|none of|neither|both',
}


def cause(row: dict, reason: str) -> str | None:
    """Why the strict rule abstained on this market; None when it decided."""
    if not reason.startswith('abstain'):
        return None
    if 'error' in row:
        return 'the model call or its JSON failed'
    if row.get('uncertainties'):
        return LISTED
    if 'no Kalshi set' in reason:
        return 'no Kalshi set in the extraction'
    if 'outside the outcome space' in reason:
        return 'a set outside the stated outcome space'
    return 'the extraction could not be turned into sets'


def if_ignored(label: list[int], ids: list[int]) -> str:
    if label:
        return 'exactly right' if ids == label else 'wrong set' if ids else 'still no answer'
    return 'false match' if ids else 'no answer, which is right'


def one_run(out: Path, k: int) -> tuple[dict, dict, dict]:
    d = out / f'run{k}'
    read = lambda name: json.loads((d / name).read_text(encoding='utf-8'))
    rows = {r['ticker']: r for r in read('extractions.json')}
    return rows, read('predictions_ours.json'), read('predictions_ours_ignoring_uncertainties.json')


def breakdown(past: str | Path, out: str | Path, run: int = 1, sample: int = 30) -> dict:
    out = Path(out)
    items = bench.load(past)
    rows, strict, loose = one_run(out, run)
    items = [i for i in items if i['ticker'] in rows]            # a --limit run holds the first N markets only
    causes = {i['ticker']: cause(rows[i['ticker']], strict[i['ticker']]['reason']) for i in items}
    flagged = [i for i in items if causes[i['ticker']] == LISTED]

    share = lambda group: [sum(causes[i['ticker']] == LISTED for i in group), len(group)]
    doubts = {i['ticker']: [str(u) for u in rows[i['ticker']]['uncertainties']] for i in flagged}
    outcome = {i['ticker']: if_ignored(i['label'], sorted(loose[i['ticker']]['ids'])) for i in flagged}
    topics = Counter()
    for t, texts in doubts.items():
        hit = [name for name, rx in TOPICS.items() if re.search(rx, ' '.join(texts), re.I)]
        topics.update(hit or ['none of these keywords'])

    runs = sorted(int(p.name[3:]) for p in out.glob('run[0-9]*') if (p / 'predictions_ours.json').exists())
    times = Counter()
    for k in runs:
        r, s, _ = one_run(out, k)
        times.update(t for t in rows if t in r and cause(r[t], s[t]['reason']) == LISTED)
    step = max(1, len(flagged) // sample) if sample else 0
    card = lambda i: {'ticker': i['ticker'], 'kalshi': (i['title'] + ' | ' + i['sub']).strip(' |'),
                      'polymarket_markets': len(i['candidates']), 'numeric': i['numeric'], 'label_has_match': bool(i['label']),
                      'doubts': doubts[i['ticker']], 'if_ignored': outcome[i['ticker']]}
    result = {
        'run': run, 'runs_found': runs, 'markets': len(items),
        'decided': dict(Counter(strict[i['ticker']]['reason'].split(':')[0] for i in items)),
        'abstain_by_cause': dict(Counter(c for c in causes.values() if c)),
        'flagged': {
            'n': len(flagged),
            'by_group': {'ordinary': share([i for i in items if not i['numeric']]), 'numeric': share([i for i in items if i['numeric']])},
            'by_label': {'with match': share([i for i in items if i['label']]), 'without match': share([i for i in items if not i['label']])},
            'doubts_per_market': dict(sorted(Counter(len(v) for v in doubts.values()).items())),
            'if_ignored': {
                'label with match': dict(Counter(outcome[i['ticker']] for i in flagged if i['label'])),
                'label without match': dict(Counter(outcome[i['ticker']] for i in flagged if not i['label'])),
                'decided': dict(Counter(loose[i['ticker']]['reason'].split(':')[0] for i in flagged)),
            },
        },
        'stability': {f'flagged in {n} of {len(runs)} repetitions': sum(times[t] == n for t in rows) for n in range(len(runs), -1, -1)},
        'topics': {name: [n, len(flagged)] for name, n in topics.most_common()},
        'sample': [card(i) for i in flagged[::step]] if step else [],
    }
    (out / f'abstain_doubts_run{run}.json').write_text(
        json.dumps([card(i) for i in flagged], indent=1, ensure_ascii=False), encoding='utf-8')
    (out / 'abstain_breakdown.json').write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding='utf-8')
    return result


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--past-repo', required=True)
    ap.add_argument('--out', required=True, help='the directory run_all.py wrote')
    ap.add_argument('--run', type=int, default=1, help='repetition to break down (default 1, the reported one)')
    ap.add_argument('--sample', type=int, default=30, help='about how many flagged markets to print verbatim (0: none)')
    a = ap.parse_args(argv)
    result = breakdown(a.past_repo, a.out, a.run, a.sample)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return result


if __name__ == '__main__':
    main()
