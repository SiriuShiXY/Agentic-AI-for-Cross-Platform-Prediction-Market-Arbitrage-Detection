#!/usr/bin/env python3
"""The Fed markets of the recorded data as input items for the matching agent. No model, no network.

    python experiments/fed_agent/items.py --contracts /Volumes/T7/data/Fed/contracts.jsonl --out out/fed

Reads the data set's own contracts.jsonl (one JSON record per contract of either venue, with its
title and rules text) and writes
    OUT/fed_items.json   one item per Kalshi contract, in the shape of the 2025 benchmark's items:
                         the Kalshi market and the Polymarket markets it is to be compared with
    OUT/rules.sqlite     the rules text of every contract, in the layout rules.py writes, so that
                         agent.py's rules mode reads it unchanged

The benchmark came with the Polymarket markets "of the same event" for every Kalshi market. The
Fed data has no such list, so the candidates are found the way the team's pipeline finds them:
arbscan.semantic_matching.discovery ranks every Polymarket market against the Kalshi market by
TF-IDF on title, event title and outcome label, and the item gets all markets of the first
--events (2) Polymarket events in that ranking. Whole events, because a Kalshi market can equal
several buckets of one event together. Both ways of running the agent get the same items.

How a market settled (result, settlement value, final prices) is never copied into an item or
into the rules file.

With --pairs FILE (the pair list written by hand from the rules on 2026-12-03) the report also
says how often the Polymarket markets of that list are among the candidates. That list is one
reading of the rules, not a label: it is used to check the candidate step only.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
MODEL_FIELDS = ('ticker', 'series', 'title', 'sub', 'candidates')    # what agent.py reads from an item


def load(path: str | Path) -> tuple[list[dict], list[dict]]:
    """(Kalshi contracts, Polymarket contracts) from contracts.jsonl, each sorted by its id.
    Only the terms are kept: ids, titles, the group a contract belongs to, the rules text, the page."""
    kalshi, poly = [], []
    with open(path, encoding='utf-8') as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            title, rules = str(r.get('title') or '').strip(), str(r.get('rules') or '').strip()
            if not r.get('id') or not title:
                raise SystemExit(f'{path}, line {n}: a contract without an id or a title')
            if r.get('venue') == 'KALSHI':
                kalshi.append({'ticker': str(r['id']), 'series': str(r.get('series_ref') or str(r['id']).split('-')[0]),
                               'event': str(r.get('event_ref') or ''), 'event_title': str(r.get('event_title') or '').strip(),
                               'title': title, 'sub': str(r.get('outcome_label') or '').strip(), 'rules': rules,
                               'url': r.get('url') or ''})
            elif r.get('venue') == 'POLYMARKET':
                if not str(r.get('market_id') or '').isdigit():
                    raise SystemExit(f'{path}, line {n}: Polymarket contract {r["id"]} has no numeric market_id')
                poly.append({'id': int(r['market_id']), 'cid': str(r['id']), 'question': title,
                             'label': str(r.get('outcome_label') or '').strip(), 'event': str(r.get('event_ref') or ''),
                             'event_title': str(r.get('event_title') or '').strip(), 'rules': rules, 'url': r.get('url') or ''})
            else:
                raise SystemExit(f'{path}, line {n}: venue {r.get("venue")!r} is neither KALSHI nor POLYMARKET')
    for name, rows, key in (('Kalshi', kalshi, 'ticker'), ('Polymarket', poly, 'id'), ('Polymarket', poly, 'cid')):
        twice = [k for k, c in Counter(r[key] for r in rows).items() if c > 1]
        if twice:
            raise SystemExit(f'{path}: {name} {key} listed twice: {twice[:5]}')
    if not kalshi or not poly:
        raise SystemExit(f'{path}: {len(kalshi)} Kalshi and {len(poly)} Polymarket contracts; both venues are needed')
    return sorted(kalshi, key=lambda r: r['ticker']), sorted(poly, key=lambda r: r['id'])


def _ranker(repo: str | Path | None = None):
    sys.path.insert(0, str(Path(repo or ROOT) / 'backend' / 'src'))
    from arbscan.semantic_matching.discovery import candidates
    return candidates


def nearest_events(kalshi: list[dict], poly: list[dict], events: int = 2, repo=None, with_rules: bool = False) -> dict[str, list[dict]]:
    """For each Kalshi ticker, the first `events` Polymarket events in the team's TF-IDF ranking of
    the Polymarket markets: [{event, event_title, score, best}] with the score and question of the
    event's best market. The ranking reads titles, event titles and outcome labels (and the rules
    text with with_rules, which the default leaves out so that the candidate step is the same
    whether or not the agent later reads the rules)."""
    rank = _ranker(repo)
    left = [{'title': k['title'], 'event_title': k['event_title'], 'outcome_label': k['sub'],
             **({'rules': k['rules']} if with_rules else {}), '_': k['ticker']} for k in kalshi]
    right = [{'title': p['question'], 'event_title': p['event_title'], 'outcome_label': p['label'],
              **({'rules': p['rules']} if with_rules else {}), '_': p} for p in poly]
    out: dict[str, list[dict]] = {k['ticker']: [] for k in kalshi}
    for a, b, score in rank(left, right, top_k=min(100, len(right))):
        chosen, p = out[a['_']], b['_']
        if len(chosen) < events and p['event'] not in {e['event'] for e in chosen}:
            chosen.append({'event': p['event'], 'event_title': p['event_title'], 'score': round(score, 4), 'best': p['question']})
    return out


def build(kalshi: list[dict], poly: list[dict], events: int = 2, repo=None, with_rules: bool = False) -> list[dict]:
    """One item per Kalshi contract. 'candidates' are all Polymarket markets of its nearest events,
    event by event in ranking order and by id inside an event."""
    near = nearest_events(kalshi, poly, events, repo, with_rules)
    by_event: dict[str, list[dict]] = {}
    for p in poly:
        by_event.setdefault(p['event'], []).append(p)
    items = []
    for k in kalshi:
        shown = [{**e, 'markets': len(by_event[e['event']])} for e in near[k['ticker']]]
        cands = [{'id': p['id'], 'question': p['question'], 'event': p['event']}
                 for e in shown for p in sorted(by_event[e['event']], key=lambda p: p['id'])]
        items.append({'ticker': k['ticker'], 'series': k['series'], 'title': k['title'], 'sub': k['sub'], 'candidates': cands,
                      'event': k['event'], 'event_title': k['event_title'], 'url': k['url'], 'events_shown': shown})
    return items


def store(path: str | Path, kalshi: list[dict], poly: list[dict]) -> None:
    """The rules text of every contract in the table rules.py writes (venue, id, status, source,
    fetched_at, body), so agent.stored_rules reads it as it reads the benchmark's rules file. The
    data set has one rules text per contract: it goes in as rules_primary (Kalshi) and description
    (Polymarket). A contract without rules text is stored without one and is judged from its title."""
    path = Path(path)
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE rules (venue TEXT, id TEXT, status TEXT, source TEXT, fetched_at TEXT, body TEXT, PRIMARY KEY (venue, id))')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    for k in kalshi:
        body = {'ticker': k['ticker'], 'title': k['title'], 'yes_sub_title': k['sub'], 'rules_primary': k['rules']}
        db.execute('INSERT INTO rules VALUES (?,?,?,?,?,?)', ('kalshi', k['ticker'], 'ok', 'contracts.jsonl', now, json.dumps(body, ensure_ascii=False)))
    for p in poly:
        body = {'id': str(p['id']), 'question': p['question'], 'description': p['rules'], 'conditionId': p['cid']}
        db.execute('INSERT INTO rules VALUES (?,?,?,?,?,?)', ('polymarket', str(p['id']), 'ok', 'contracts.jsonl', now, json.dumps(body, ensure_ascii=False)))
    db.commit()
    db.close()


def pair_list(path: str | Path | None, poly: list[dict]) -> list[dict]:
    """The hand-written pair list as [{pair_id, relation, rules_match, kalshi: [tickers], polymarket: [ids]}].
    A pair names its markets in a/b, a group in the legs of its hedges. [] without a file."""
    if not path or not Path(path).is_file():
        return []
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    number = {p['cid']: p['id'] for p in poly}
    out = []
    for e in (data.get('pairs') if isinstance(data, dict) else data) or []:
        legs = [(e[s].get('venue'), e[s].get('market_id')) for s in ('a', 'b') if isinstance(e.get(s), dict)]
        for h in e.get('hedges') or []:
            legs += [(leg[0], leg[1]) for leg in h.get('legs') or [] if isinstance(leg, (list, tuple)) and len(leg) >= 2]
        ours = sorted({m for v, m in legs if v == 'KALSHI'})
        theirs = sorted({number[m] for v, m in legs if v == 'POLYMARKET' and m in number})
        unknown = sorted({m for v, m in legs if v == 'POLYMARKET' and m not in number})
        out.append({'pair_id': e.get('pair_id'), 'relation': e.get('relation'), 'rules_match': e.get('rules_match'),
                    'kalshi': ours, 'polymarket': theirs, **({'unknown_polymarket': unknown} if unknown else {})})
    return out


def coverage(items: list[dict], pairs: list[dict]) -> dict:
    """Per relation and rules_match of the hand-written list: in how many entries every Polymarket
    market of the entry is among the candidates of every Kalshi market of the entry."""
    shown = {i['ticker']: {c['id'] for c in i['candidates']} for i in items}
    out: dict[str, list[int]] = {}
    for e in pairs:
        inside = bool(e['kalshi']) and bool(e['polymarket']) and all(k in shown and set(e['polymarket']) <= shown[k] for k in e['kalshi'])
        for key in (f"{e['relation']}|{e['rules_match']}", f"{e['relation']}|any", 'all'):
            cell = out.setdefault(key, [0, 0])
            cell[0] += inside
            cell[1] += 1
    return {k: out[k] for k in sorted(out)}


def report(items: list[dict], kalshi: list[dict], poly: list[dict], pairs: list[dict] | None = None) -> dict:
    """What the items are: sizes, how much text a rules run would carry, and the candidate check."""
    rules = {('k', k['ticker']): len(k['rules']) for k in kalshi}
    rules.update({('p', p['id']): len(p['rules']) for p in poly})
    n = sorted(len(i['candidates']) for i in items)
    chars = sorted(rules[('k', i['ticker'])] + sum(rules[('p', c['id'])] for c in i['candidates']) for i in items)
    q = lambda xs, f: xs[min(len(xs) - 1, int(f * len(xs)))]   # noqa: E731
    out = {'kalshi_markets': len(kalshi), 'kalshi_series': len({k['series'] for k in kalshi}),
           'kalshi_events': len({k['event'] for k in kalshi}),
           'polymarket_markets': len(poly), 'polymarket_events': len({p['event'] for p in poly}),
           'without_rules_text': {'kalshi': sum(not k['rules'] for k in kalshi), 'polymarket': sum(not p['rules'] for p in poly)},
           'rules_characters_median': {'kalshi': median(len(k['rules']) for k in kalshi), 'polymarket': median(len(p['rules']) for p in poly)},
           'rules_characters_max': {'kalshi': max(len(k['rules']) for k in kalshi), 'polymarket': max(len(p['rules']) for p in poly)},
           'items': len(items), 'candidates_total': sum(n),
           'candidates_per_item': {'min': n[0], 'median': median(n), 'p90': q(n, 0.9), 'max': n[-1]},
           'items_by_events_shown': dict(sorted(Counter(len(i['events_shown']) for i in items).items())),
           'rules_characters_per_item': {'median': median(chars), 'p90': q(chars, 0.9), 'max': chars[-1], 'total': sum(chars)},
           'polymarket_events_never_shown': sorted({p['event'] for p in poly} - {e['event'] for i in items for e in i['events_shown']})}
    if pairs:
        out['hand_written_pair_list'] = {'entries': len(pairs), 'polymarket_ids_not_in_the_data': sum(len(e.get('unknown_polymarket', [])) for e in pairs),
                                         'all_polymarket_markets_among_the_candidates': coverage(items, pairs)}
    return out


def write(out: str | Path, items: list[dict], kalshi: list[dict], poly: list[dict], about: dict) -> Path:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    store(out / 'rules.sqlite', kalshi, poly)
    doc = {'about': about, 'items': items,
           'kalshi': {k['ticker']: {f: k[f] for f in ('series', 'event', 'event_title', 'title', 'sub', 'rules', 'url')} for k in kalshi},
           'polymarket': {str(p['id']): {f: p[f] for f in ('cid', 'question', 'label', 'event', 'event_title', 'rules', 'url')} for p in poly}}
    (out / 'fed_items.json').write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding='utf-8')
    return out / 'fed_items.json'


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--contracts', required=True, help="the data set's contracts.jsonl")
    ap.add_argument('--out', default=None, help='directory for fed_items.json and rules.sqlite')
    ap.add_argument('--events', type=int, default=2, help='Polymarket events per Kalshi market (default 2)')
    ap.add_argument('--pairs', default=None, help='the hand-written pair list, to check the candidate step')
    ap.add_argument('--repo', default=None, help='the team repository, when this file is run from outside it')
    ap.add_argument('--probe', action='store_true', help='write nothing: print the report for 1, 2 and 3 events, '
                                                         'with and without the rules text in the ranking')
    a = ap.parse_args(argv)
    kalshi, poly = load(a.contracts)
    pairs = pair_list(a.pairs, poly)
    if a.probe:
        out = {}
        for with_rules in (False, True):
            for k in (1, 2, 3):
                r = report(build(kalshi, poly, k, a.repo, with_rules), kalshi, poly, pairs)
                out[f"{k} event(s), ranking on titles{' and rules' if with_rules else ''}"] = {
                    key: r[key] for key in ('candidates_total', 'candidates_per_item', 'items_by_events_shown',
                                            'rules_characters_per_item', 'polymarket_events_never_shown', 'hand_written_pair_list') if key in r}
        out['data'] = {key: r[key] for key in ('kalshi_markets', 'kalshi_series', 'kalshi_events', 'polymarket_markets', 'polymarket_events',
                                               'without_rules_text', 'rules_characters_median', 'rules_characters_max')}
        print(json.dumps(out))
        return out
    if not a.out:
        ap.error('--out is needed (or --probe)')
    items = build(kalshi, poly, a.events, a.repo)
    r = report(items, kalshi, poly, pairs)
    path = write(a.out, items, kalshi, poly, {'contracts': str(a.contracts), 'events_per_kalshi_market': a.events, 'report': r})
    print(json.dumps(r))
    print(path)
    return r


if __name__ == '__main__':
    main()
