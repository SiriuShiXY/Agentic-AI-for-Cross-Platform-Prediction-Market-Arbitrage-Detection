#!/usr/bin/env python3
"""The agent's answers on the Fed markets as a page to judge by hand. No model, no network.

review.write() is called by run.py. It writes, into the run's directory,
    review.html    one card per Kalshi market: the market and its rules, what the agent answered
                   from the titles and what it answered with the rules, the Polymarket markets
                   it returned or held back with their rules, and buttons to mark each answer
                   right, wrong or unsure. The page counts the marks (accuracy, and precision of
                   the returned matches), keeps them in the browser, and can save them to a file.
    review.csv     the same answers as a table, one line per market and way of running
    summary.json   the counts that need no judging

There are no labels for these markets. Nothing here says whether an answer is right: a person
does, on the page. The hand-written pair list (--pairs) appears on the page as a collapsed
reference and in summary.json as a count of where the agent and the list differ. It is one
reading of the rules that no person has checked, and it is never used as a label.
"""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODES = ('titles', 'rules')
MODE_NAME = {'titles': 'titles only', 'rules': 'with rules'}
MATCH = ('same', 'complement')
HELD = ('needs_rules', 'needs_review')
KINDS = ('same', 'complement', 'no_match', 'held back', 'other')
SAME_AS = ('equivalent', 'complement')          # relations of the hand-written list that the agent can return
ORDER = {'match': 0, 'held back': 1, 'other': 2, 'no_match': 3}


def kind(verdict: str) -> str:
    return verdict if verdict in MATCH or verdict == 'no_match' else 'held back' if verdict in HELD else 'other'


def answer(row: dict) -> dict:
    """One row of agent.json as the page shows it: the verdict, the markets returned, what a held
    back match would have been and why it was held, the tool's own words, and the sets the model
    wrote in its last call."""
    trace = row.get('trace') or []
    last = trace[-1] if trace else {}
    result = last.get('result') or {}
    log = result.get('_log') or {}
    args = last.get('arguments') if isinstance(last.get('arguments'), dict) else {}
    out = {'verdict': row['verdict'], 'kind': kind(row['verdict']), 'ids': sorted(row.get('ids') or []),
           'detail': result.get('detail') or '', 'checks': row.get('checks', 0), 'requests': row.get('requests', 0),
           'path': [c['result']['verdict'] for c in trace], 'text': row.get('text') or '', 'model': row.get('model'),
           'at': row.get('at'), 'basis': row.get('basis'), 'error': row.get('error'),
           'twins': log.get('same_set') or []}      # pairs of markets in the answer that were given the very same set
    if row['verdict'] in HELD:
        ignored = log.get('if_doubts_ignored') or {}
        out['held'] = {'cause': log.get('cause'), 'would_be': ignored.get('verdict'), 'ids': sorted(ignored.get('polymarket_ids') or []),
                       'by': sorted(log.get('held_back_by') or []),
                       'doubts': {str(i): log['doubts'][str(i)] for i in log.get('held_back_by') or [] if str(i) in (log.get('doubts') or {})}}
    cands = args.get('candidates') if isinstance(args.get('candidates'), list) else []
    out['sets'] = {'variable': args.get('variable'), 'domain': args.get('domain'), 'universe': args.get('universe'),
                   'kalshi': args.get('kalshi'), 'kalshi_shown': log.get('kalshi'), 'revision': args.get('revision'),
                   'candidates': [{'id': c.get('id'), 'set': c.get('set'), 'doubt': c.get('doubt')} for c in cands if isinstance(c, dict)]}
    return out


def same_answer(a: dict | None, b: dict | None) -> bool:
    """Both ways of running returned the same thing, and held the same thing back: one judgement
    covers both."""
    if not (a and b) or a['kind'] != b['kind'] or a['ids'] != b['ids']:
        return False
    held = lambda x: ((x.get('held') or {}).get('would_be'), (x.get('held') or {}).get('ids'))   # noqa: E731
    return held(a) == held(b)


def listed(ticker: str, shown: set[int], pairs: list[dict]) -> list[dict]:
    """The entries of the hand-written list that name this Kalshi market."""
    return [{'pair_id': e['pair_id'], 'relation': e['relation'], 'rules_match': e['rules_match'], 'polymarket': e['polymarket'],
             'among_candidates': bool(e['polymarket']) and set(e['polymarket']) <= shown}
            for e in pairs if ticker in e['kalshi']]


def against_list(ans: dict | None, entries: list[dict]) -> str | None:
    """Where one answer stands against the hand-written list. None when there is nothing to
    compare: no answer, or neither a returned match nor a listed same-or-opposite market.
        agrees             a match made only of markets the list holds to be the same or the opposite
        other set          a match with a market the list does not hold to be the same or the opposite
        not listed         a match for a Kalshi market the list has no same-or-opposite market for
        held back          the list has one, the agent held its answer back
        nothing            the list has one among the candidates, the agent returned nothing
        not a candidate    the list has one, but the candidate step did not show it
    """
    if ans is None:
        return None
    same = {m for e in entries if e['relation'] in SAME_AS for m in e['polymarket']}
    shown = {m for e in entries if e['relation'] in SAME_AS and e['among_candidates'] for m in e['polymarket']}
    if ans['kind'] in MATCH:
        return 'not listed' if not same else 'agrees' if set(ans['ids']) <= same else 'other set'
    if not same:
        return None
    return 'held back' if ans['kind'] == 'held back' else 'nothing' if shown else 'not a candidate'


def build(its: list[dict], kalshi: list[dict], poly: list[dict], rows: dict[str, list[dict]], pairs: list[dict], about: dict) -> dict:
    """Everything the page needs, as one JSON document."""
    modes = [m for m in MODES if m in rows]
    by_ticker = {m: {r['ticker']: r for r in rows[m]} for m in modes}
    k_by = {k['ticker']: k for k in kalshi}
    items = []
    for i in its:
        ans = {m: answer(by_ticker[m][i['ticker']]) if i['ticker'] in by_ticker[m] else None for m in modes}
        shown = {c['id'] for c in i['candidates']}
        entries = listed(i['ticker'], shown, pairs)
        got = [a for a in ans.values() if a]
        group = ('match' if any(a['kind'] in MATCH for a in got) else 'held back' if any(a['kind'] == 'held back' for a in got)
                 else 'other' if any(a['kind'] == 'other' for a in got) or not got else 'no_match')
        items.append({'ticker': i['ticker'], 'series': i['series'], 'group': group,
                      'events_shown': i['events_shown'], 'candidates': [c['id'] for c in i['candidates']],
                      'answers': ans, 'same_answer': len(modes) == 2 and same_answer(ans[modes[0]], ans[modes[1]]),
                      'listed': entries, 'against_list': {m: against_list(ans[m], entries) for m in modes}})
    items.sort(key=lambda x: (ORDER[x['group']], x['series'], x['ticker']))
    used = {i['ticker'] for i in its}
    run_id = hashlib.sha256(json.dumps([about.get('model'), [[x['ticker'], {m: (a or {}).get('at') for m, a in x['answers'].items()}] for x in items]],
                                       sort_keys=True).encode()).hexdigest()[:12]
    return {'run': {'id': run_id, 'modes': modes, 'model': about.get('model'), 'limit': about.get('limit'),
                    'events_per_kalshi_market': about.get('events_per_kalshi_market'),
                    'written_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'answered_by': {m: (about.get('calls') or {}).get(m, {}).get('answered_by') for m in modes},
                    'has_pair_list': bool(pairs)},
            'kalshi': {t: {f: k_by[t][f] for f in ('series', 'event', 'event_title', 'title', 'sub', 'rules', 'url')} for t in sorted(used)},
            'poly': {str(p['id']): {f: p[f] for f in ('question', 'label', 'event', 'event_title', 'rules', 'url')} for p in poly},
            'items': items}


def summarise(doc: dict, about: dict) -> dict:
    """The counts that need no judging: how the markets ended in each way of running, how often
    the two agree, and where the answers stand against the hand-written list."""
    modes, items = doc['run']['modes'], doc['items']
    calls = about.get('calls') or {}
    out = {'model': about.get('model'), 'markets': len(items), 'limit': about.get('limit'),
           'events_per_kalshi_market': about.get('events_per_kalshi_market'), 'data': about.get('data'), 'modes': {}}
    for m in modes:
        got = [x['answers'][m] for x in items if x['answers'][m]]
        kinds = Counter(a['kind'] for a in got)
        call = calls.get(m, {})
        out['modes'][m] = {'answered': len(got), 'not_answered': len(items) - len(got),
                           'answers': {k: kinds.get(k, 0) for k in KINDS},
                           'verdicts': dict(Counter(a['verdict'] for a in got).most_common()),
                           'matches_of_several_markets': sum(a['kind'] in MATCH and len(a['ids']) > 1 for a in got),
                           'check_sets_calls_per_market': {str(k): v for k, v in sorted(Counter(a['checks'] for a in got).items())},
                           'requests': call.get('requests'), 'failures': call.get('failures', 0),
                           'prompt_tokens': call.get('prompt_tokens'), 'completion_tokens': call.get('completion_tokens'),
                           'answered_by': call.get('answered_by'), 'first_answer_utc': call.get('first_answer_utc'),
                           'last_answer_utc': call.get('last_answer_utc'), 'stopped_early': call.get('stopped_early'),
                           'complete': bool(call.get('complete'))}
    if len(modes) == 2:
        a, b = modes
        both = [x for x in items if x['answers'][a] and x['answers'][b]]
        out['both'] = {'markets': len(both), 'same_answer': sum(x['same_answer'] for x in both),
                       'match_in_both': sum(all(x['answers'][m]['kind'] in MATCH for m in modes) for x in both),
                       'match_in_either': sum(any(x['answers'][m]['kind'] in MATCH for m in modes) for x in both),
                       'held_in_either': sum(any(x['answers'][m]['kind'] == 'held back' for m in modes) for x in both),
                       'from_to': dict(Counter(f"{x['answers'][a]['kind']} > {x['answers'][b]['kind']}" for x in both
                                               if not x['same_answer']).most_common())}
    if doc['run']['has_pair_list']:
        out['against_hand_written_list'] = {}
        for m in modes:
            got = [x for x in items if x['answers'][m]]
            has = [x for x in got if any(e['relation'] in SAME_AS for e in x['listed'])]
            where = Counter(x['against_list'][m] for x in got)
            matches = [x for x in got if x['answers'][m]['kind'] in MATCH]
            out['against_hand_written_list'][m] = {
                'listed_same_or_opposite': len(has),
                'returned_the_listed_market': sum(x['against_list'][m] == 'agrees' for x in has),
                'returned_another_set': sum(x['against_list'][m] == 'other set' for x in has),
                'held_back': sum(x['against_list'][m] == 'held back' for x in has),
                'returned_nothing': sum(x['against_list'][m] == 'nothing' for x in has),
                'not_among_the_candidates': sum(x['against_list'][m] == 'not a candidate' for x in has),
                'matches_returned': len(matches),
                'matches_not_in_the_list': where.get('not listed', 0) + where.get('other set', 0)}
    return out


def table(doc: dict) -> list[list]:
    """review.csv: one line per market and way of running, with two empty columns to fill in."""
    head = ['ticker', 'series', 'kalshi_title', 'kalshi_outcome', 'way', 'verdict', 'polymarket_ids', 'polymarket_questions',
            'held_back_match', 'held_back_ids', 'doubt', 'tool_said', 'same_answer_both_ways', 'judgement', 'note']
    q = lambda ids: ' | '.join(doc['poly'][str(i)]['question'] for i in ids if str(i) in doc['poly'])   # noqa: E731
    out = [head]
    for x in doc['items']:
        k = doc['kalshi'][x['ticker']]
        for m in doc['run']['modes']:
            a = x['answers'][m]
            if a is None:
                out.append([x['ticker'], x['series'], k['title'], k['sub'], MODE_NAME[m], 'not answered'] + [''] * 9)
                continue
            held = a.get('held') or {}
            doubt = '; '.join(f"{i}: {d['kind']}: \"{d['kalshi_words']}\" against \"{d['polymarket_words']}\"" for i, d in (held.get('doubts') or {}).items())
            out.append([x['ticker'], x['series'], k['title'], k['sub'], MODE_NAME[m], a['verdict'], ' '.join(map(str, a['ids'])), q(a['ids']),
                        held.get('would_be') or '', ' '.join(map(str, held.get('ids') or [])), doubt or (held.get('cause') or ''),
                        a['detail'], 'yes' if x['same_answer'] else 'no', '', ''])
    return out


def page(doc: dict) -> str:
    """page.html with the data in it. The data sits in a JSON script block; every '<', '>' and '&'
    is written as an escape, so no market text can end the block or start a tag."""
    data = json.dumps(doc, ensure_ascii=False, separators=(',', ':'))
    for ch, esc in (('<', '\\u003c'), ('>', '\\u003e'), ('&', '\\u0026'), (' ', '\\u2028'), (' ', '\\u2029')):
        data = data.replace(ch, esc)
    template = (HERE / 'page.html').read_text(encoding='utf-8')
    if template.count('__DATA__') != 1:
        raise SystemExit('page.html must hold the marker __DATA__ exactly once')
    return template.replace('__DATA__', data)


def write(out: str | Path, its: list[dict], kalshi: list[dict], poly: list[dict], rows: dict[str, list[dict]],
          pairs: list[dict], about: dict) -> dict:
    """Writes review.html, review.csv and summary.json into `out`; returns the summary."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    doc = build(its, kalshi, poly, rows, pairs, about)
    summary = summarise(doc, about)
    doc['summary'] = summary
    (out / 'review.html').write_text(page(doc), encoding='utf-8')
    with open(out / 'review.csv', 'w', newline='', encoding='utf-8-sig') as f:
        csv.writer(f).writerows(table(doc))
    (out / 'summary.json').write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding='utf-8')
    return summary
