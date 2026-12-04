#!/usr/bin/env python3
"""The 2025 class project's matching benchmark (300 hand-labelled Kalshi markets).

Task, as defined by that project: given one Kalshi market and the Polymarket markets of the
matched event, return the subset of Polymarket markets that is logically equivalent to the
Kalshi market, or an empty list. A market counts as correct only when the returned set equals
the hand-labelled set exactly. Titles only: the benchmark files carry no rules text.

The data stays in the past project's repository. Clone it and pass the path:
    git clone --depth 1 https://github.com/AgenticsFintekColumbia/cross-platform-pm-arbitrage PAST

Subcommands
    reproduce   score the stored 2025 model responses and the trivial baselines
    recall      TF-IDF candidate recall@k (arbscan.semantic_matching.discovery)
    numeric     rule-based interval extraction for score buckets, no model call
    solve       extraction JSON -> predicted sets, decided by set algebra (sympy)
    score       predictions JSON -> accuracy table
The model-backed steps (extract, direct) are in llm.py; run_all.py runs them end to end.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'demo/backend/src'))

NUMERIC_TITLE = re.compile(r'rotten tomatoes|metacritic', re.I)  # the write-up's own split


# ---------------------------------------------------------------- data
def load(past: str | Path) -> list[dict]:
    """The 300 labelled markets, in the label file's order."""
    data = Path(past) / 'data'
    labels = json.loads((data / 'MarketMatchCheck_sample_labeled.json').read_text(encoding='utf-8'))
    cands = {r['ticker.kalshi']: r for r in
             json.loads((data / 'CandidateMatchesAll.json').read_text(encoding='utf-8'))}
    items = []
    for row in labels:
        c = cands[row['ticker.kalshi']]
        items.append({
            'ticker': row['ticker.kalshi'],
            'series': c['series_ticker.kalshi'],
            'title': c['title.kalshi'],
            'sub': c.get('yes_sub_title.kalshi') or '',
            'candidates': [{'id': int(m['id.polym']), 'question': m['question.polym']}
                           for m in c['markets.polym']],
            'label': sorted(int(m['id.polym']) for m in row['markets']),
            'numeric': bool(NUMERIC_TITLE.search(c['title.kalshi'])),
        })
    return items


def universe(past: str | Path) -> list[dict]:
    """Every distinct Polymarket market that appears in the past project's candidate lists."""
    seen: dict[int, str] = {}
    for r in json.loads((Path(past) / 'data/CandidateMatchesAll.json').read_text(encoding='utf-8')):
        for m in r['markets.polym']:
            seen.setdefault(int(m['id.polym']), m['question.polym'])
    return [{'id': i, 'question': q} for i, q in sorted(seen.items())]


# ---------------------------------------------------------------- metric
def score(preds: dict[str, list[int]], items: list[dict], only: str | None = None) -> dict:
    """Exact set match per Kalshi market. A missing prediction counts as an empty list."""
    groups = {'all': items,
              'ordinary': [i for i in items if not i['numeric']],
              'numeric': [i for i in items if i['numeric']]}
    if only:
        groups = {only: groups[only]}
    out = {}
    for name, group in groups.items():
        rows = [(sorted(preds.get(i['ticker'], [])), i['label']) for i in group]
        has = [(p, l) for p, l in rows if l]
        none = [(p, l) for p, l in rows if not l]
        ok = lambda rs: sum(p == l for p, l in rs)
        out[name] = {
            'n': len(rows), 'correct': ok(rows),
            'accuracy': ok(rows) / len(rows) if rows else None,
            'label_has_match': {'n': len(has), 'correct': ok(has)},
            'label_empty': {'n': len(none), 'correct': ok(none)},
            'returned_empty': sum(not p for p, _ in rows),
        }
    return out


def show(title: str, table: dict) -> None:
    print(title)
    for name, r in table.items():
        acc = f"{100 * r['accuracy']:.1f}%" if r['accuracy'] is not None else 'n/a'
        print(f"  {name:9s} {r['correct']:3d}/{r['n']:3d} = {acc:>6s}   "
              f"match exists {r['label_has_match']['correct']}/{r['label_has_match']['n']}, "
              f"no match {r['label_empty']['correct']}/{r['label_empty']['n']}, "
              f"returned empty {r['returned_empty']}")


# ---------------------------------------------------------------- set algebra
def solve_one(ex: dict) -> tuple[list[int], str]:
    """Decide the equivalent subset from an extraction, with the team's sympy set builder.

    ex = {domain, universe | domain_intervals, kalshi: {values | intervals},
          candidates: {id: {values | intervals} | null}, uncertainties: [...]}
    Returns (ids, reason). Order of preference: the candidates whose union has the same YES set;
    failing that, the candidates whose union is the exact complement (the benchmark counts
    "the opposite" as logically equivalent); otherwise nothing. Any stated uncertainty abstains.
    """
    import sympy as s
    from arbscan.semantic_matching.logic import sets, empty

    if ex.get('uncertainties'):
        return [], 'abstain: ' + '; '.join(map(str, ex['uncertainties']))[:200]
    if not isinstance(ex.get('kalshi'), dict):
        return [], 'abstain: no Kalshi set'

    def norm(x):
        if isinstance(x, (int, float)) and not isinstance(x, bool):
            return ('n', float(x))
        return ('s', str(x).strip().casefold())

    # Finite outcomes are replaced by their position in the universe before they reach sympy:
    # sympy cannot tell two named symbols apart, so `{"A"} - {"B"}` would be undecidable.
    codes = {norm(v): n for n, v in enumerate(ex.get('universe') or [])} if ex.get('domain') == 'finite' else {}

    def build(part: dict):
        if ex.get('domain') == 'finite':
            if len(codes) != len(ex.get('universe') or []) or not codes:
                raise ValueError('universe is empty or lists an outcome twice')
            values = [codes[norm(v)] for v in part['values']]     # KeyError: outside the outcome space
            return sets({'domain': 'finite', 'values': values, 'universe': list(codes.values())})
        return sets({'domain': ex['domain'], 'intervals': part.get('intervals'),
                     'domain_intervals': ex.get('domain_intervals')})

    try:
        a, u = build(ex['kalshi'])
        if empty(u) or not empty(a - u):
            return [], 'abstain: Kalshi set outside the outcome space'
        cands = {}
        for cid, part in (ex.get('candidates') or {}).items():
            if not isinstance(part, dict):
                continue                      # a market about something else
            b, _ = build(part)
            if not empty(b - u):
                return [], f'abstain: candidate {cid} outside the outcome space'
            if not empty(b):
                cands[int(cid)] = b
        def cover(target):
            # Candidates inside the target, without those strictly inside another one (nested
            # thresholds such as "at least 80" and "at least 82" are not a partition).
            inside = {i: b for i, b in cands.items() if empty(b - target)}
            top = sorted(i for i, b in inside.items()
                         if not any(j != i and empty(b - c) and not empty(c - b) for j, c in inside.items()))
            if top and empty(s.Union(*(inside[i] for i in top)).symmetric_difference(target)):
                return top
            return None
        same = cover(a)
        if same:
            return same, 'same YES set'
        rest = u - a
        opp = cover(rest) if not empty(rest) else None
        if opp:
            return opp, 'exact complement'
        return [], 'no subset is equivalent'
    except Exception as exc:                  # malformed extraction: never guess
        return [], f'abstain: {type(exc).__name__}: {exc}'[:200]


def solve_all(extractions: list[dict], ignore_uncertainties: bool = False) -> tuple[dict, Counter]:
    """solve_one over a list of extractions: ({ticker: {ids, reason}}, how each one was decided)."""
    preds, reasons = {}, Counter()
    for e in extractions:
        if ignore_uncertainties:
            e = {**e, 'uncertainties': []}
        ids, why = solve_one(e)
        preds[e['ticker']] = {'ids': ids, 'reason': why}
        reasons[why.split(':')[0]] += 1
    return preds, reasons


def stored(past: str | Path, model: str = 'gpt-4.1') -> dict[str, list[int]]:
    """The answers the 2025 project stored for `model`, as {ticker: ids}."""
    raw = json.loads((Path(past) / f'data/OpenAIResponses_{model}.json').read_text(encoding='utf-8'))
    return {r['ticker_kalshi']: [int(m['id']) for m in r['polymarket_markets']] for r in raw}


# ---------------------------------------------------------------- rule-based numeric extraction
SCORE = list(range(0, 101))                   # Tomatometer and Metascore are integers 0..100


def _tail(text: str) -> str:
    """The part of a title after the film or game name, so digits in names are not parsed."""
    t = text.replace('–', '-').replace('—', '-').replace('%', '')
    m = re.search(r'score at least \d+', t, re.I)
    if m:
        return m.group(0).lower()
    cut = max(t.lower().rfind(k) for k in ('rotten tomatoes', 'metascore', 'metacritic'))
    return t[cut:].lower() if cut >= 0 else t.lower()


def parse_bucket(text: str) -> list[int] | None:
    """Integer YES set of one score-bucket title, or None when the wording is not recognised."""
    t = _tail(text)
    m = re.search(r'between\s*(\d+)\s*(?:and|to|-)\s*(\d+)', t) or re.search(r'(?<![\d.])(\d+)\s*-\s*(\d+)(?![\d.])', t)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        return list(range(lo, hi + 1)) if 0 <= lo <= hi <= 100 else None
    m = re.search(r'(?:less than|lower than|below|under)\s*(\d+)', t) or re.search(r'<\s*(\d+)', t)
    if m:
        return list(range(0, int(m.group(1)))) if 0 < int(m.group(1)) <= 101 else None
    m = re.search(r'(\d+)\s*(?:or higher|or more|or above|or greater|\+)', t) or re.search(r'at least\s*(\d+)', t)
    if m:
        return list(range(int(m.group(1)), 101)) if 0 <= int(m.group(1)) <= 100 else None
    m = re.search(r'(?:more than|greater than|higher than|above|over)\s*(\d+)', t)
    if m:
        return list(range(int(m.group(1)) + 1, 101)) if 0 <= int(m.group(1)) <= 100 else None
    return None


def numeric_extraction(item: dict) -> dict:
    """Extraction for a score-bucket market from titles alone, by fixed rules (no model)."""
    notes = []
    kalshi = parse_bucket('score ' + item['sub']) or parse_bucket(item['title'])
    if kalshi is None:
        notes.append('Kalshi wording not recognised')
    cands = {}
    for c in item['candidates']:
        values = parse_bucket(c['question'])
        if values is None:
            notes.append(f"candidate {c['id']} wording not recognised")
        cands[str(c['id'])] = {'values': values} if values is not None else None
    parsed = [(i, set(v['values'])) for i, v in cands.items() if v]
    for n, (i, a) in enumerate(parsed):
        for j, b in parsed[n + 1:]:
            if a & b and not (a <= b or b <= a):   # nested thresholds are fine, shared edges are not
                notes.append(f'buckets {i} and {j} share {sorted(a & b)}: the titles do not say which one owns the boundary')
    return {'ticker': item['ticker'], 'variable': 'review score, integer 0 to 100', 'domain': 'finite',
            'universe': SCORE, 'kalshi': {'values': kalshi} if kalshi is not None else None,
            'candidates': cands, 'uncertainties': notes}


# ---------------------------------------------------------------- recall
def tfidf_recall(items: list[dict], docs: list[dict], ks=(1, 5, 10, 20, 50)) -> dict:
    """Is each labelled Polymarket market among the top k TF-IDF hits for its Kalshi market?"""
    from arbscan.semantic_matching.discovery import candidates
    queries = [i for i in items if i['label']]
    left = [{'title': i['title'], 'outcome_label': i['sub'], '_t': i['ticker']} for i in queries]
    right = [{'title': d['question'], '_id': d['id']} for d in docs]
    ranked: dict[str, list[int]] = {q['_t']: [] for q in left}
    for a, b, _ in candidates(left, right, top_k=max(ks)):
        ranked[a['_t']].append(b['_id'])
    out = {'universe': len(docs), 'queries': len(queries), 'positive_pairs': sum(len(i['label']) for i in queries), 'k': {}}
    for k in ks:
        pair_hits = sum(len(set(i['label']) & set(ranked[i['ticker']][:k])) for i in queries)
        full = sum(set(i['label']) <= set(ranked[i['ticker']][:k]) for i in queries)
        out['k'][k] = {'pair_recall': pair_hits / out['positive_pairs'], 'pairs_found': pair_hits,
                       'markets_fully_covered': full, 'market_recall': full / len(queries)}
    return out


# ---------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--past-repo', required=True, help='local clone of cross-platform-pm-arbitrage')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('reproduce')
    sub.add_parser('recall')
    p = sub.add_parser('numeric'); p.add_argument('--out', required=True)
    p = sub.add_parser('solve'); p.add_argument('--extractions', required=True); p.add_argument('--out', required=True)
    p.add_argument('--ignore-uncertainties', action='store_true', help='sensitivity run: do not abstain on stated uncertainties')
    p = sub.add_parser('score'); p.add_argument('--predictions', required=True); p.add_argument('--only', choices=['all', 'ordinary', 'numeric'])
    a = ap.parse_args()
    items = load(a.past_repo)

    if a.cmd == 'reproduce':
        result = {}
        for model in ('gpt-4.1', 'gpt-4o-2024-08-06'):
            result[model] = score(stored(a.past_repo, model), items); show(f'2025 stored responses, {model}', result[model])
        result['always_empty'] = score({}, items); show('Trivial baseline: always return an empty list', result['always_empty'])
        g = result['gpt-4.1']
        assert (g['all']['correct'], g['ordinary']['correct'], g['numeric']['correct']) == (210, 192, 18), 'baseline not reproduced'
        print('Reproduced the write-up: gpt-4.1 70.0% overall, 86.1% ordinary, 23.4% numeric.')
        print(json.dumps(result))
    elif a.cmd == 'recall':
        print(json.dumps(tfidf_recall(items, universe(a.past_repo)), indent=1))
    elif a.cmd == 'numeric':
        ex = [numeric_extraction(i) for i in items if i['numeric']]
        Path(a.out).write_text(json.dumps(ex, indent=1), encoding='utf-8')
        print(f'{len(ex)} extractions written to {a.out}; '
              f'{sum(bool(e["uncertainties"]) for e in ex)} carry an uncertainty')
    elif a.cmd == 'solve':
        ex = json.loads(Path(a.extractions).read_text(encoding='utf-8'))
        preds, reasons = solve_all(ex, a.ignore_uncertainties)
        Path(a.out).write_text(json.dumps(preds, indent=1), encoding='utf-8')
        print(f'{len(preds)} predictions written to {a.out}: {dict(reasons)}')
    elif a.cmd == 'score':
        raw = json.loads(Path(a.predictions).read_text(encoding='utf-8'))
        preds = {t: (v['ids'] if isinstance(v, dict) else v) for t, v in raw.items()}
        table = score(preds, [i for i in items if i['ticker'] in preds] if a.only is None and len(preds) < len(items) else items, a.only)
        show(f'Exact set match, {len(preds)} predictions', table)
        print(json.dumps(table))


if __name__ == '__main__':
    main()
