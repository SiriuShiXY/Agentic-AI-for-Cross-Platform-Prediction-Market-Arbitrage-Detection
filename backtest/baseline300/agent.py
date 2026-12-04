#!/usr/bin/env python3
"""The matcher as a tool-calling agent on the 2025 benchmark. Needs SEMANTIC_API_KEY or OPENAI_API_KEY.

    python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --out out/agent-gpt-4.1

For each Kalshi market the model gets the titles (the same message as llm.py sends) and one tool,
check_sets. It writes the Kalshi market and every Polymarket market as a set of outcomes and calls
the tool. The tool is code in this file: it checks the input and decides by set arithmetic (sympy)
whether a group of the Polymarket markets has the same YES set, the exact complement, or neither,
and says why. The model may correct a misreading and call again, at most MAX_CALLS times. The
answer is the verdict of the last call, never the model's own words.

Against `llm.py extract` + `bench.solve_one`, three things change. The set check is a tool the
model calls and reads. How to read "above", "at least" and a shared bucket edge is fixed in the
prompt, so it is no longer a doubt. And a doubt holds a match back only if it is one of four
kinds, quotes the differing words of both titles (the code looks the quotes up) and the match
needs that market. The set arithmetic itself is bench.solve_one's.

Writes OUT/run<k>/agent.json (every call and every verdict of every market), the predictions of
three readings of the same conversations, and OUT/agent_results.json:
    agent                 the method: the verdict of the last check_sets call
    agent_first_call      the verdict of the first call, to show what calling again adds
    agent_doubts_ignored  a diagnostic, never the headline: matches held back by a doubt are returned
Conversations are cached per market and repetition: a stopped run resumes without paying twice,
and a market whose calls failed is asked again. The key is read from the environment and is never
written anywhere. Reporting rule, fixed before the run: repetition 1 is the reported number, the
others give the run-to-run range. This is a new method: report it next to the earlier rows.

    python backtest/baseline300/agent.py --past-repo ../past --model gpt-4.1 --rules out/rules.sqlite --out out/agent-rules-gpt-4.1

With --rules FILE (the file rules.py writes) the message also carries the stored resolution rules
of the Kalshi market and of each Polymarket market, null where none is stored, and the prompt
gains the section RULES: the model reads the rules before it writes a set and judges from the two
rules itself whether a Polymarket market means the same as the Kalshi market. There is still one
tool and no second stage. A market without rules is judged from its title. A match held back
although the model had the rules of both sides ends as "needs_review" (a person has to look),
not "needs_rules". The files are named agent_rules*, and this is one more method: one more row.
Without --rules the run is the titles-only agent, prompt and tool unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench    # noqa: E402  (puts demo/backend/src on the path)
import llm      # noqa: E402
import rules as rulebook  # noqa: E402
import run_all  # noqa: E402

from arbscan.agents.rules_seeker import relations  # noqa: E402,F401

# The prompt, the tool's schema and the tool itself live in the scanner's package, as one copy that
# this script, the Fed experiments and the Seeker flow in Langflow all read
# (demo/backend/src/arbscan/agents/rules_seeker: prompt.py, check.py, relations.py).
from arbscan.agents.rules_seeker.prompt import (  # noqa: E402,F401
    VERSION,
    MAX_CALLS,
    KINDS,
    MATCH,
    SYSTEM,
    VERSION_RULES,
    FIELD_CAP,
    SYSTEM_RULES,
    _RANGE,
    _INTERVAL,
    _set_schema,
    TOOLS,
    FIRST,
    NUDGE,
    _tools_rules,
    TOOLS_RULES,
    VERSION_REL,
    ONE_SIDED,
    REL_CHANGES,
    _system_rel,
    SYSTEM_REL,
    SYSTEM_RULES_REL,
    _tools_rel,
    TOOLS_REL,
    TOOLS_RULES_REL,
    variant,
    call_schema,
    for_langflow,
    FLOW_PROMPT,
)
from arbscan.agents.rules_seeker.check import (  # noqa: E402,F401
    Bad,
    _MARKS,
    HALF,
    KEY,
    SHAPE,
    _plain,
    _listing,
    _num,
    _parts,
    _show,
    _whole,
    _name,
    _set,
    _universe,
    _doubt,
    _cover,
    _decide,
    _step,
    _side,
    _invalid,
    check_sets,
    _check,
)

VARIANTS = ('agent', 'agent_first_call', 'agent_doubts_ignored')

RULE_FIELDS = {'kalshi': ('rules_primary', 'rules_secondary', 'early_close_condition'),
               'polymarket': ('description', 'resolutionSource')}


def stored_rules(db, item: dict) -> dict:
    """The rules of one benchmark market and of its candidates as the model may read them, from the
    file rules.py wrote: {'kalshi': {field: text}, <polymarket id>: {field: text}}, each field cut to
    FIELD_CAP characters. A market that is not stored, or is stored without rules text, is left out:
    it is judged from its title."""
    out = {}
    for key, venue, name in [('kalshi', 'kalshi', item['ticker'])] + [(c['id'], 'polymarket', c['id']) for c in item['candidates']]:
        shown = rulebook.text(db, venue, name) or {}
        if not any(str(shown.get(f) or '').strip() for f in rulebook.RULES[venue]):
            continue
        fields = {f: str(shown[f]).strip() for f in RULE_FIELDS[venue] if str(shown.get(f) or '').strip()}
        out[key] = {f: v if len(v) <= FIELD_CAP else v[:FIELD_CAP] + ' [cut]' for f, v in fields.items()}
    return out


def record(item: dict, texts: dict | None = None, rel: bool = False) -> dict:
    """The user message. Without rules (`texts` is None) it is the record of llm.py, titles only.
    With them, the Kalshi market and every Polymarket market also carry their stored rules, or null.
    In relations mode every Polymarket market also names its event ("event.polym")."""
    base = llm.record(item)
    if rel:
        base = {**base, 'markets.polym': [{**m, 'event.polym': c.get('event_title') or c.get('event') or None}
                                          for m, c in zip(base['markets.polym'], item['candidates'])]}
    if texts is None:
        return base
    markets = [{**m, 'rules.polym': texts.get(c['id'])} for m, c in zip(base['markets.polym'], item['candidates'])]
    return {**{k: v for k, v in base.items() if k != 'markets.polym'}, 'rules.kalshi': texts.get('kalshi'),
            'markets.polym': markets}



# ---------------------------------------------------------------- the conversation
def converse(item: dict, chat, max_calls: int = MAX_CALLS, first: str = 'forced', texts: dict | None = None,
             rel: bool = False) -> dict:
    """One market: the model, the tool, and the verdict of the last check_sets call.

    chat(messages, tool_choice) -> the assistant message as a dict. The first request must call
    check_sets (`first` picks how that is asked for); later ones may call it again or end with a
    sentence. After `max_calls` checks nothing more is asked. Returns the row for agent.json:
    the verdict, the ids ("same" and "complement" only) and every call with its result.
    With `texts` (see stored_rules) the message carries the rules and the prompt is SYSTEM_RULES;
    the loop is the same. With `rel` the prompt is SYSTEM_REL or SYSTEM_RULES_REL, the caller's chat
    carries TOOLS_REL or TOOLS_RULES_REL, and the row also lists the relations of the last call.
    """
    if hasattr(getattr(chat, 'provider', None), 'converse'):   # the Seeker flow in Langflow (via_langflow.py)
        return _converse_langflow(item, chat.provider, texts, rel)
    system = (SYSTEM_REL if texts is None else SYSTEM_RULES_REL) if rel else (SYSTEM if texts is None else SYSTEM_RULES)
    messages = [{'role': 'system', 'content': system},
                {'role': 'user', 'content': json.dumps(record(item, texts, rel), ensure_ascii=False)}]
    trace, standing, requests, nudged, text = [], {}, 0, False, None
    used, models = Counter(), []
    while len(trace) < max_calls and requests < max_calls + 2:
        msg = chat(messages, FIRST[first] if not trace else 'auto')
        requests += 1
        last = getattr(chat, 'last', None) or {}
        used['prompt_tokens'] += last.get('prompt_tokens') or 0
        used['completion_tokens'] += last.get('completion_tokens') or 0
        if last.get('model') and last['model'] not in models:
            models.append(last['model'])
        calls = [{'id': c.get('id'), 'type': 'function',
                  'function': {'name': (c.get('function') or {}).get('name'),
                               'arguments': (c.get('function') or {}).get('arguments') or ''}}
                 for c in (msg.get('tool_calls') or []) if isinstance(c, dict)]
        messages.append({'role': 'assistant', 'content': msg.get('content'), **({'tool_calls': calls} if calls else {})})
        if not calls:
            text = msg.get('content')
            if trace or nudged:
                break
            nudged = True
            messages.append({'role': 'user', 'content': NUDGE})
            continue
        for c in calls:                        # every call gets an answer, or the next request is refused
            if c['function']['name'] != 'check_sets':
                shown = {'error': 'There is no such tool. The only tool is check_sets.'}
            elif len(trace) >= max_calls:
                shown = {'error': f'Not run: check_sets may be called at most {max_calls} times. '
                                  f'The verdict of call {max_calls} stands.'}
            else:
                try:
                    args, garbled = json.loads(c['function']['arguments']), None
                except ValueError:
                    args, garbled = None, c['function']['arguments'][:2000]
                result = _GARBLED() if garbled is not None else check_sets(args, item, standing, texts, rel)
                standing = {**standing, **_doubts(result)}
                trace.append({'arguments': args, **({'unparsed': garbled} if garbled is not None else {}), 'result': result})
                shown = {k: v for k, v in result.items() if not k.startswith('_')}
            messages.append({'role': 'tool', 'tool_call_id': c['id'], 'content': json.dumps(shown, ensure_ascii=False)})
    return _row(item, trace, texts, rel, requests=requests, nudged=nudged, text=text, model='+'.join(models) or None, **used)


def _converse_langflow(item: dict, provider, texts: dict | None, rel: bool) -> dict:
    """One market through the Seeker flow in Langflow: the tool there kept every call, so the row is
    built from those calls exactly as converse() builds it from its own."""
    got = provider.converse(item, record(item, texts, rel), texts, rel)
    trace = [{'arguments': c['arguments'], 'result': c['result']} for c in got['calls']]
    used = {'prompt_tokens': provider.last.get('prompt_tokens') or 0, 'completion_tokens': provider.last.get('completion_tokens') or 0}
    row = _row(item, trace, texts, rel, requests=1, nudged=False, text=got['text'], model=provider.model, **used)
    row['via'] = {'langflow': provider.base, 'run': got['run'], 'key': got['key']}
    return row


def _row(item: dict, trace: list[dict], texts: dict | None, rel: bool, *, requests: int, nudged: bool, text: str | None,
         model: str | None, **used) -> dict:
    final = trace[-1]['result'] if trace else {'verdict': 'no_call', 'polymarket_ids': []}
    row = {'ticker': item['ticker'], 'verdict': final['verdict'],
           'ids': final['polymarket_ids'] if final['verdict'] in MATCH else [],
           'checks': len(trace), 'requests': requests, 'nudged': nudged, 'trace': trace,
           'text': (text or '')[:500], 'model': model, **used}
    if rel:
        row['relations'] = final.get('relations') or []
    if texts is not None:                      # what of the rules the model had for this market
        row['basis'] = (final.get('_log') or {}).get('basis') if final['verdict'] in MATCH else None
        row['rules_in_input'] = {'kalshi': bool(texts.get('kalshi')), 'candidates': len(item['candidates']),
                                 'candidates_without_rules': [c['id'] for c in item['candidates'] if not texts.get(c['id'])],
                                 'fields_cut': sum(v.endswith(' [cut]') for fields in texts.values() for v in fields.values())}
    return row


def _GARBLED() -> dict:
    return _invalid(['the arguments were not valid JSON'])


def _doubts(result: dict) -> dict:
    return {int(i): d for i, d in result['_log'].get('doubts', {}).items()}


def replay(row: dict, item: dict, texts: dict | None = None, rel: bool = False) -> dict | None:
    """A stored conversation with every verdict computed again from the stored calls, by check_sets
    as it is now. None when what the model was told would differ: that conversation was held with
    other code, and the market is asked again instead of being scored on a stale verdict."""
    trace, standing = [], {}
    for c in row.get('trace') or []:
        now = _GARBLED() if 'unparsed' in c else check_sets(c['arguments'], item, standing, texts, rel)
        if any(now.get(k) != c['result'].get(k) for k in ('verdict', 'polymarket_ids', 'detail', 'relations')):
            return None
        standing = {**standing, **_doubts(now)}
        trace.append({**c, 'result': now})
    return {**row, 'trace': trace, **({'relations': trace[-1]['result'].get('relations') or []} if rel and trace else {})}


class Chat:
    """llm.Provider.chat with the tool attached. `last` is the usage record of the latest request."""

    def __init__(self, provider: llm.Provider, parallel: bool | None = False, tools: list[dict] | None = None):
        self.provider, self.parallel, self.tools = provider, parallel, TOOLS if tools is None else tools

    def __call__(self, messages: list[dict], tool_choice) -> dict:
        return self.provider.chat(messages, self.tools, tool_choice, self.parallel)

    @property
    def last(self) -> dict:
        return self.provider.last


def run(items: list[dict], chat, cache_path: str, tag: str, max_calls: int = MAX_CALLS,
        first: str = 'forced', store: sqlite3.Connection | None = None) -> tuple[list[dict], int, dict]:
    """converse() over the benchmark, one cached conversation per market. Returns (rows, failures,
    info) like llm.run: a market whose requests failed is recorded as an error and not cached, a
    spent budget or llm.MAX_STREAK failures in a row stop the run. `store` is the file rules.py
    wrote: with it the message carries the rules, and the cache key covers the rules text, so a
    market whose stored rules changed is asked again."""
    db = sqlite3.connect(cache_path)
    db.execute('CREATE TABLE IF NOT EXISTS conversations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    rows, failures, streak, cached, stale, stopped = [], 0, 0, 0, 0, None
    for n, item in enumerate(items, 1):
        texts = None if store is None else stored_rules(store, item)
        user = json.dumps(record(item, texts), ensure_ascii=False)
        key = hashlib.sha256(json.dumps([VERSION, tag, SYSTEM, TOOLS, user, max_calls, first] if texts is None else
                                        [VERSION_RULES, tag, SYSTEM_RULES, TOOLS_RULES, user, max_calls, first]).encode()).hexdigest()
        hit = db.execute('SELECT value FROM conversations WHERE key=?', (key,)).fetchone()
        try:
            row = replay(json.loads(hit[0]), item, texts) if hit else None
            if row is not None:
                cached += 1
            else:
                stale += bool(hit)
                row = converse(item, chat, max_calls, first, texts)
                row['at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
                db.execute('INSERT OR REPLACE INTO conversations VALUES (?,?)', (key, json.dumps(row, ensure_ascii=False)))
                db.commit()
            streak = 0
            rows.append(row)
        except Exception as exc:               # a failed market is recorded, never guessed
            failures += 1
            rows.append({'ticker': item['ticker'], 'verdict': 'error', 'ids': [], 'checks': 0, 'requests': 0,
                         'trace': [], 'error': f'{type(exc).__name__}: {exc}'[:300]})
            if isinstance(exc, RuntimeError) and 'budget' in str(exc):
                rows.pop(); failures -= 1      # this market was never answered
                stopped = f'{exc}, after {n - 1} of {len(items)} markets'
            elif isinstance(exc, RuntimeError) and str(exc).startswith('provider'):
                streak += 1
                if streak >= llm.MAX_STREAK:
                    stopped = f'{streak} markets in a row failed ({exc}), after {n} of {len(items)} markets'
            if stopped:
                print('stopped: ' + stopped, file=sys.stderr)
                break
        if n % 25 == 0:
            print(f'{n}/{len(items)}', file=sys.stderr)
    done = [r for r in rows if r['verdict'] != 'error']
    times = [r['at'] for r in done if r.get('at')]
    info = {'answered_by': dict(Counter(r.get('model') or 'not recorded' for r in done)),
            'conversations_from_cache': cached, 'stale_cache_entries_asked_again': stale,
            'requests': sum(r['requests'] for r in done),
            'prompt_tokens': sum(r.get('prompt_tokens', 0) for r in done),
            'completion_tokens': sum(r.get('completion_tokens', 0) for r in done),
            'first_answer_utc': min(times, default=None), 'last_answer_utc': max(times, default=None),
            'stopped_early': stopped}
    return rows, failures, info


# ---------------------------------------------------------------- scoring
def answers(rows: list[dict]) -> dict[str, dict]:
    """Three readings of the same conversations, each {ticker: {ids, reason}} (see VARIANTS)."""
    out: dict[str, dict] = {v: {} for v in VARIANTS}
    for r in rows:
        t, trace = r['ticker'], r.get('trace') or []
        mine = {'ids': r['ids'], 'reason': r['verdict'] + (': ' + r['error'] if r.get('error') else '')}
        first = trace[0]['result'] if trace else None
        ignored = (trace[-1]['result'].get('_log') or {}).get('if_doubts_ignored') if trace else None
        out['agent'][t] = mine
        out['agent_first_call'][t] = {'ids': first['polymarket_ids'], 'reason': first['verdict']} if first else mine
        out['agent_doubts_ignored'][t] = ({'ids': ignored['polymarket_ids'], 'reason': ignored['verdict'] + ', doubts ignored'}
                                          if ignored else mine)
    return out


def returned(table: dict) -> dict:
    """From a score table: matches returned, how many are exactly the labelled set, false matches."""
    out = {}
    for g, r in table.items():
        n, exact = r['n'] - r['returned_empty'], r['label_has_match']['correct']
        out[g] = {'returned': n, 'exact': exact, 'precision': exact / n if n else None,
                  'false_matches': r['label_empty']['n'] - r['label_empty']['correct'],
                  'wrong_set': n - exact - (r['label_empty']['n'] - r['label_empty']['correct'])}
    return out


def verdicts(rows: list[dict], items: list[dict]) -> dict:
    """How each market ended, per group."""
    numeric = {i['ticker']: i['numeric'] for i in items}
    out = {g: Counter() for g in run_all.GROUPS}
    for r in rows:
        for g in ('all', 'numeric' if numeric[r['ticker']] else 'ordinary'):
            out[g][r['verdict']] += 1
    return {g: dict(c.most_common()) for g, c in out.items()}


def loop_stats(rows: list[dict], items: list[dict]) -> dict:
    """What the conversations did: calls per market, verdict paths, doubts, revisions to audit.
    When the input carried the rules, also what of the rules it had (rules_stats)."""
    label = {i['ticker']: i['label'] for i in items}
    paths, checks, held, review = Counter(), Counter(), Counter(), Counter()
    with_doubt = kept = revised = 0
    made, lost = [], []
    for r in rows:
        trace = r.get('trace') or []
        path = [c['result']['verdict'] for c in trace]
        checks[len(trace)] += 1
        paths[' > '.join(path) or r['verdict']] += 1
        if not trace:
            continue
        log = trace[-1]['result'].get('_log') or {}
        with_doubt += bool(log.get('doubts'))
        kept += any((c['result'].get('_log') or {}).get('doubts_kept_by_code') for c in trace)
        if r['verdict'] in ('needs_rules', 'needs_review'):
            cause = log.get('cause') or '+'.join(sorted({log['doubts'][str(i)]['kind'] for i in log['held_back_by']}))
            (held if r['verdict'] == 'needs_rules' else review)[cause] += 1
        real = [v for v in path[:-1] if v != 'invalid']      # verdicts the model saw and then called again
        if real:
            revised += 1
            right = sorted(r['ids']) == label[r['ticker']]
            if r['verdict'] in MATCH and real[0] not in MATCH:
                made.append({'ticker': r['ticker'], 'path': ' > '.join(path), 'exactly_right': right})
            if r['verdict'] not in MATCH and real[0] in MATCH:
                lost.append({'ticker': r['ticker'], 'path': ' > '.join(path), 'exactly_right': right})
    out = {'check_sets_calls_per_market': {str(k): v for k, v in sorted(checks.items())},
           'verdict_paths': dict(paths.most_common()),
           'markets_with_a_doubt_in_the_last_call': with_doubt, 'held_back_by': dict(held.most_common()),
           'markets_where_the_code_kept_a_dropped_doubt': kept,
           'called_again_after_a_verdict': revised,
           'a_revision_made_a_match': {'n': len(made), 'exactly_right': sum(m['exactly_right'] for m in made), 'markets': made[:50]},
           'a_revision_dropped_a_match': {'n': len(lost), 'exactly_right': sum(m['exactly_right'] for m in lost), 'markets': lost[:50]}}
    stage = rules_stats(rows, items)
    if stage is not None:
        out.update({'held_for_review_by': dict(review.most_common()), 'rules': stage})
    return out


def rules_stats(rows: list[dict], items: list[dict]) -> dict | None:
    """When the input carried the rules: how much of the rules the model had, what the returned
    matches rest on, and the labelled markets it gave null although it had the rules of both
    sides. The labels were made from titles, so those are for a person to read: either the rules
    do differ, or the model misread them. None for a titles-only run."""
    if not any('rules_in_input' in r for r in rows):
        return None
    label = {i['ticker']: i['label'] for i in items}
    have = Counter({k: 0 for k in ('kalshi_markets', 'kalshi_markets_with_rules', 'candidates', 'candidates_with_rules',
                                   'markets_with_rules_for_kalshi_and_every_candidate', 'markets_without_any_rules',
                                   'rules_fields_cut_to_fit')})
    basis = {b: {'n': 0, 'exactly_right': 0} for b in ('rules', 'mixed', 'titles')}
    dropped = []
    for r in rows:
        info = r.get('rules_in_input')
        if not info:
            continue                           # a market whose requests failed
        without = set(info['candidates_without_rules'])
        have['kalshi_markets'] += 1
        have['kalshi_markets_with_rules'] += info['kalshi']
        have['candidates'] += info['candidates']
        have['candidates_with_rules'] += info['candidates'] - len(without)
        have['markets_with_rules_for_kalshi_and_every_candidate'] += info['kalshi'] and not without
        have['markets_without_any_rules'] += not info['kalshi'] and len(without) == info['candidates']
        have['rules_fields_cut_to_fit'] += info.get('fields_cut', 0)
        if r['verdict'] in MATCH:
            b = basis[r.get('basis') or 'titles']
            b['n'] += 1
            b['exactly_right'] += sorted(r['ids']) == label[r['ticker']]
        args = r['trace'][-1]['arguments'] if r.get('trace') else None
        listed = args.get('candidates') if isinstance(args, dict) else None
        for c in listed if info['kalshi'] and isinstance(listed, list) else []:
            cid = c.get('id') if isinstance(c, dict) else None
            cid = int(cid) if isinstance(cid, float) and cid.is_integer() or isinstance(cid, str) and cid.strip().isdigit() else cid
            if type(cid) is int and c.get('set') is None and cid in label[r['ticker']] and cid not in without:
                dropped.append({'ticker': r['ticker'], 'id': cid})
    return {'rules_in_the_input': dict(have), 'matches_by_basis': basis,
            'labelled_markets_given_null_with_both_rules': {'n': len(dropped), 'markets': dropped[:50]}}


def versus(mine: dict, other: dict, items: list[dict]) -> dict:
    """run_all.paired with neutral names: who is exactly right where, and the exact McNemar p."""
    return {g: {k.replace('ours', 'agent').replace('direct', 'other'): v for k, v in cells.items()}
            for g, cells in run_all.paired(mine, other, items).items()}


def earlier(compare: str | None, k: int, items: list[dict], titles: str | None = None) -> dict[str, dict]:
    """Repetition k of a finished run_all.py directory (`compare`) and of a finished titles-only run
    of this script (`titles`), as {name: {ticker: ids}}, when it covers `items`."""
    out = {}
    for name, where, file in (('prompt_2025_rerun', compare, 'direct.json'), ('ours_strict', compare, 'predictions_ours.json'),
                              ('ours_doubts_ignored', compare, 'predictions_ours_ignoring_uncertainties.json'),
                              ('agent_titles_only', titles, 'predictions_agent.json')):
        path = Path(where) / f'run{k}' / file if where else None
        if path and path.exists():
            preds = run_all._ids(json.loads(path.read_text(encoding='utf-8')))
            if all(i['ticker'] in preds for i in items):
                out[name] = preds
    return out


def _short(x, cap: int = 10):
    """A copy in which every list under a key "markets" is cut to `cap` entries."""
    if isinstance(x, dict):
        return {k: v[:cap] if k == 'markets' and isinstance(v, list) else _short(v, cap) for k, v in x.items()}
    return x


def headline(result: dict) -> dict:
    """The part of the result file to paste back: the scores per repetition and repetition 1 in
    detail, without the conversations."""
    keys = ('script', 'model', 'answered_by', 'markets', 'limit', 'runs_complete', 'failures', 'requests', 'prompt_tokens',
            'completion_tokens', 'first_answer_utc', 'last_answer_utc', 'first_call', 'prompt_sha256', 'tools_sha256')
    out = {k: result[k] for k in keys}
    if result.get('rules_file'):
        out['rules_file'] = result['rules_file']
    if not result['summary']:
        return out
    per_run = ('correct_per_run', 'false_matches_per_run', 'true_matches_per_run', 'returned_empty_per_run')
    out['n'] = {g: result['summary']['agent'][g]['n'] for g in run_all.GROUPS}
    out['rows'] = {name: {g: {k: table[g][k] for k in per_run} for g in run_all.GROUPS} for name, table in result['summary'].items()}
    out['reference_correct'] = {name: {g: table[g]['correct'] for g in run_all.GROUPS} for name, table in result['reference'].items()}
    first = next((r for r in result['runs'] if r['run'] == 1 and r['complete']), None)
    if first:
        out['run1'] = {'matches': {name: first[name]['matches'] for name in VARIANTS}, 'ended_as': first['verdicts'],
                       'loop': _short(first['loop']),
                       'earlier_runs_correct': {name: {g: table[g]['correct'] for g in run_all.GROUPS} for name, table in first['others'].items()},
                       'agent_versus': first['agent_versus']}
    return out


def _sha(x) -> str:
    return hashlib.sha256((x if isinstance(x, str) else json.dumps(x, sort_keys=True)).encode()).hexdigest()


def mode(store) -> dict:
    """What differs between the two ways to run: titles only, or with the rules in the input (--rules)."""
    if store is None:
        return {'script': VERSION, 'files': 'agent', 'system': SYSTEM, 'tools': TOOLS,
                'method': 'the model calls check_sets; the verdict of its last call is the answer'}
    return {'script': VERSION_RULES, 'files': 'agent_rules', 'system': SYSTEM_RULES, 'tools': TOOLS_RULES,
            'method': 'the input carries the stored rules and the model judges them by the prompt; it calls check_sets, '
                      'and the verdict of its last call is the answer'}


def add_langflow_args(ap: argparse.ArgumentParser) -> None:
    """--langflow: ask the Seeker flow in Langflow (via_langflow.py) instead of the model's API."""
    ap.add_argument('--langflow', default=None, metavar='URL',
                    help="ask the Seeker flow in Langflow at URL (e.g. http://127.0.0.1:7862) instead of the model's API; "
                         'needs LANGFLOW_API_KEY and the scanner API (--scanner-api). The model is the one set in the flow')
    ap.add_argument('--scanner-api', default='http://127.0.0.1:8000', metavar='URL',
                    help="the scanner's API, which runs check_sets for the flow (default http://127.0.0.1:8000)")


def langflow_args(a: argparse.Namespace, ap: argparse.ArgumentParser) -> None:
    """After parsing: with --langflow, the cache is kept apart from the direct path's, and no model name is needed."""
    if getattr(a, 'langflow', None):
        a.first_call = 'langflow'
        a.model = a.model or 'langflow'
    elif not a.model:
        ap.error('--model is needed unless --langflow is given')


def provider_for(a: argparse.Namespace, name: str, rules: bool, rel: bool, budget: int | None = None):
    """The model's API (llm.Provider), or the Seeker flow in Langflow when --langflow is given."""
    if getattr(a, 'langflow', None):
        import via_langflow
        return via_langflow.Provider(a.langflow, a.scanner_api, name, rules=rules, rel=rel, source={'script': name})
    return llm.Provider(a.model, a.base_url, a.timeout, budget or a.max_requests, a.temperature, False)


def repetition(k: int, items: list[dict], a: argparse.Namespace, out: Path, store: sqlite3.Connection | None = None) -> dict:
    d = out / f'run{k}'
    d.mkdir(parents=True, exist_ok=True)
    m = mode(store)
    provider = provider_for(a, f"baseline300-{m['files']}-run{k}", store is not None, False)
    parallel = None if a.no_parallel_flag else False
    rows, failures, info = run(items, Chat(provider, parallel, m['tools']), str(d / f"{m['files']}.cache.sqlite"),
                               f'{provider.base}|{provider.model}|{provider.temperature}|{parallel}', MAX_CALLS, a.first_call, store)
    (d / f"{m['files']}.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
    call = {'script': m['script'], 'model': a.model, 'base_url': provider.base, 'temperature': a.temperature,
            'max_calls': MAX_CALLS, **({} if store is None else {'rules_file': Path(a.rules).name}),
            'first_call': a.first_call, 'parallel_tool_calls': parallel,
            'prompt_sha256': _sha(m['system']), 'tools_sha256': _sha(m['tools']), 'markets': len(rows), 'of': len(items),
            'failures': failures, 'requests_this_run': provider.calls, **info, 'out': str(d / f"{m['files']}.json")}
    (d / f"{m['files']}.run.json").write_text(json.dumps(call, indent=1), encoding='utf-8')
    if hasattr(provider, 'finish'):
        provider.finish(f'{len(rows)} of {len(items)} benchmark markets asked through Langflow')
    rec: dict = {'run': k, 'call': call, 'failures': failures,
                 'complete': len(rows) == len(items) and not info['stopped_early']}
    scored = [i for i in items if i['ticker'] in {r['ticker'] for r in rows}]
    preds = answers(rows)
    for name in VARIANTS:
        (d / f"predictions_{name.replace('agent', m['files'], 1)}.json").write_text(json.dumps(preds[name], indent=1), encoding='utf-8')
        table = bench.score(run_all._ids(preds[name]), items)
        rec[name] = {'table': table, 'matches': returned(table)}
        bench.show(f'repetition {k}, {name}' + ('' if rec['complete'] else '  (INCOMPLETE, not a result)'), table)
    mine = run_all._ids(preds['agent'])
    rec['verdicts'] = verdicts(rows, scored)
    rec['loop'] = loop_stats(rows, scored)
    others = {'stored_2025_gpt-4.1': bench.stored(a.past_repo), **earlier(a.compare, k, items, a.titles_run)}
    rec['others'] = {name: bench.score(p, items) for name, p in others.items() if name != 'stored_2025_gpt-4.1'}
    rec['agent_versus'] = {name: versus(mine, p, items) for name, p in others.items()}
    print(f"  ended as {rec['verdicts']['all']}; check_sets calls per market {rec['loop']['check_sets_calls_per_market']}")
    return rec


def main(argv: list[str] | None = None) -> Path:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--past-repo', required=True)
    ap.add_argument('--model', default=None, help='the model, for the direct path (not needed with --langflow)')
    ap.add_argument('--out', required=True, help='directory')
    ap.add_argument('--runs', type=int, default=3, help='repetitions (default 3)')
    ap.add_argument('--base-url', default='https://api.openai.com/v1')
    ap.add_argument('--max-requests', type=int, default=1500, help='per repetition; a market takes 2 to 5 requests')
    ap.add_argument('--timeout', type=float, default=120)
    ap.add_argument('--temperature', type=float, default=None, help="default: the provider's own default, as in 2025")
    ap.add_argument('--limit', type=int, default=None, help='first N markets only, for a smoke test')
    ap.add_argument('--first-call', choices=sorted(FIRST), default='forced',
                    help='how the first request is made to call the tool: tool_choice names check_sets (forced, '
                         'the default), is "required", or is "auto" with one reminder if the model does not call')
    ap.add_argument('--no-parallel-flag', action='store_true',
                    help='do not send parallel_tool_calls=false (for endpoints that refuse the field)')
    ap.add_argument('--compare', default=None,
                    help='the --out directory of a finished run_all.py run: its repetitions are scored on the same '
                         'markets and paired with the agent, repetition by repetition')
    ap.add_argument('--rules', default=None,
                    help='the file rules.py wrote. The message then carries the stored resolution rules and the prompt '
                         'tells the model to judge them; a market without stored rules is judged from its title. Without '
                         'this option the run is the titles-only agent')
    ap.add_argument('--titles-run', default=None,
                    help='the --out directory of a finished titles-only run of this script: its repetitions are scored '
                         'on the same markets and paired with this run, repetition by repetition')
    add_langflow_args(ap)
    a = ap.parse_args(argv)
    langflow_args(a, ap)
    store = None
    if a.rules is not None:
        if not Path(a.rules).is_file():
            ap.error(f'--rules: {a.rules} is not a file (rules.py writes it)')
        store = sqlite3.connect(Path(a.rules).resolve().as_uri() + '?mode=ro', uri=True)   # read, never written
        try:
            store.execute('SELECT venue, id, status, body FROM rules LIMIT 1')
        except sqlite3.Error as exc:
            ap.error(f'--rules: {a.rules} is not a file that rules.py wrote ({exc})')
    m = mode(store)
    items = bench.load(a.past_repo)[: a.limit]
    out = Path(a.out)
    runs = [repetition(k, items, a, out, store) for k in range(1, a.runs + 1)]
    done = [r for r in runs if r['complete']]
    calls = [r['call'] for r in runs]
    times = [c[key] for c in calls for key in ('first_answer_utc', 'last_answer_utc') if c[key]]
    result = {
        'script': m['script'], 'method': m['method'],
        'model': a.model, 'base_url': a.base_url, 'temperature': a.temperature, 'max_calls': MAX_CALLS,
        **({} if store is None else {'rules_file': Path(a.rules).name}),
        'first_call': a.first_call, 'parallel_tool_calls': None if a.no_parallel_flag else False,
        'prompt_sha256': _sha(m['system']), 'tools_sha256': _sha(m['tools']),
        'markets': len(items), 'limit': a.limit, 'runs_requested': a.runs, 'runs_complete': [r['run'] for r in done],
        'failures': sum(r['failures'] for r in runs),
        'answered_by': dict(sum((Counter(c['answered_by']) for c in calls), Counter())),
        'requests': sum(c['requests'] for c in calls),
        'prompt_tokens': sum(c['prompt_tokens'] for c in calls),
        'completion_tokens': sum(c['completion_tokens'] for c in calls),
        'first_answer_utc': min(times, default=None), 'last_answer_utc': max(times, default=None),
        'summary': {v: run_all.spread([r[v]['table'] for r in done]) for v in VARIANTS} if done else None,
        'reference': {'stored_2025_gpt-4.1': bench.score(bench.stored(a.past_repo), items),
                      'always_no_match': bench.score({}, items)},
        'runs': runs,
    }
    path = out / (f"{m['files']}_results.json" if a.limit is None else f"{m['files']}_results_limit{a.limit}.json")
    path.write_text(json.dumps(result, indent=1), encoding='utf-8')
    print('----- agent report: paste from here -----' if store is None else '----- agent with rules report: paste from here -----')
    print(json.dumps(headline(result)))
    print('----- to here -----')
    if len(done) < len(runs) or result['failures']:
        print(f"{len(runs) - len(done)} repetition(s) incomplete, {result['failures']} failed market(s). "
              'Run the same command again: only the missing markets are asked for.', file=sys.stderr)
    print(path)
    return path


if __name__ == '__main__':
    main()
