#!/usr/bin/env python3
"""The Seeker on the Fed markets, asked for every relation the backtest prices. Needs SEMANTIC_API_KEY or OPENAI_API_KEY.

    python backtest/fed_agent/relations_run.py --contracts /Volumes/T7/data/Fed/contracts.jsonl --model gpt-4.1 \\
        --pairs ../out_b/pairs.json --out out/fed-relations-gpt-4.1

The first Fed run (run.py) asked whether a Kalshi market is the same as, or the opposite of, a
group of Polymarket markets. The backtest (backtest/fed_replay) also prices one market inside
another and groups, so this run asks the agent of backtest/baseline300/agent.py in its
relations mode (see relations.py there, and SYSTEM_REL for what the prompt adds):

  1. blocks.py chooses what each Kalshi market is compared with: the Polymarket events on the same
     subject whose time can be the same, whole events, in messages of at most --pack candidates.
  2. The agent answers every message with the rules of both sides in its input, then again from
     the titles alone (--modes). One repetition. --workers conversations run at a time; every
     finished conversation is cached, so a stopped run resumes and a second start asks only for
     what is missing.
  3. Written to OUT, per way of reading (rules, titles):
       relations_<way>.json       every conversation with every call and every relation
       seeker_pairs_<way>.json    the relations returned without a doubt, as a pair file for
                                  fed_replay/replay.py: "rules_match" is "yes" for a relation that holds on
                                  the sets as written and "unclear" for one that holds only on the grid
     and once: relations_summary.json, relations_export.txt (a compact copy for judging) and
     COMPLETE when every message of every way was answered.

With --pairs FILE (the pair list written by hand from the rules on 2026-12-03) the summary says how
many of its entries the run found, per relation. That list is one reading of the rules, not a
label: it measures what was found again, never an accuracy. How a market settled is never read.

    python backtest/fed_agent/relations_run.py --contracts ... --pairs ... --out out/fed-rel-check --check

--check asks no model and needs no key: it builds the messages and says how many there are, how
long they are and whether the candidates include the markets of the hand-written list.

    python backtest/fed_agent/relations_run.py --contracts ... --pairs ... --model gpt-4.1 --out out/fed-relations-gpt-4.1 --peek

--peek asks no model and needs no key either: it reads what a run in OUT has answered so far (the
run may still be going) and writes the same files for those answers into OUT/peek. It never touches
the files of the run itself. Give it the options of the run, so that it finds the same answers.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'baseline300'))
import agent      # noqa: E402
import llm        # noqa: E402
import relations  # noqa: E402
import blocks     # noqa: E402
import items as fed_items  # noqa: E402

MODES = ('rules', 'titles')
MODE_NAME = {'rules': 'with rules', 'titles': 'titles only'}
# a relation of relations.py as the backtest names it, and as a short word for a pair id
REPLAY = {'equivalent': 'equivalent', 'complement': 'complement', 'kalshi_inside': 'subset', 'polymarket_inside': 'subset',
          'exclusive': 'group', 'exhaustive': 'group', 'cover_yes': 'group', 'cover_no': 'group'}
SHORT = {'equivalent': 'eq', 'complement': 'opp', 'kalshi_inside': 'in', 'polymarket_inside': 'has',
         'exclusive': 'excl', 'exhaustive': 'exh', 'cover_yes': 'coveryes', 'cover_no': 'coverno'}
RATE_LIMIT_WAIT = 20      # seconds a worker waits after the provider's rate limit turned a message down, then twice that


def prompt(mode: str) -> tuple[str, list[dict]]:
    return (agent.SYSTEM_RULES_REL, agent.TOOLS_RULES_REL) if mode == 'rules' else (agent.SYSTEM_REL, agent.TOOLS_REL)


def _rules_file(out: Path) -> sqlite3.Connection:
    return sqlite3.connect((out / 'rules.sqlite').resolve().as_uri() + '?mode=ro', uri=True)   # read, never written


# ---------------------------------------------------------------- the conversations
def one_mode(mode: str, its: list[dict], a: argparse.Namespace, out: Path, into: Path | None = None) -> dict:
    """Every message through agent.converse in relations mode, a.workers at a time. Returns {rows, call}.
    The answers are cached in `out`. With `into` (--peek) nothing is asked: the answers `out` holds so
    far are read, and the files are written to `into`."""
    system, tools = prompt(mode)
    store = _rules_file(into or out) if mode == 'rules' else None
    texts = {i['key']: (agent.stored_rules(store, i) if store is not None else None) for i in its}
    if store is not None:
        store.close()
    parallel = None if a.no_parallel_flag else False
    base = a.base_url.rstrip('/')
    tag = f'{base}|{a.model}|{a.temperature}|{parallel}'
    cache_file = out / f'relations_{mode}.cache.sqlite'
    if into is not None:                       # read what is there; the run that writes it may be going on
        held = {}
        if cache_file.is_file():
            db = sqlite3.connect(cache_file.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)
            held = dict(db.execute('SELECT key, value FROM conversations'))
            db.close()
        cache = None
    else:
        cache = sqlite3.connect(str(cache_file), timeout=30)
        cache.execute('CREATE TABLE IF NOT EXISTS conversations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    rows, todo, cached, stale = {}, [], 0, 0
    for i in its:
        user = json.dumps(agent.record(i, texts[i['key']], True), ensure_ascii=False)
        key = hashlib.sha256(json.dumps([agent.VERSION_REL, mode, tag, system, tools, user, agent.MAX_CALLS, a.first_call]).encode()).hexdigest()
        hit = ((held[key],) if key in held else None) if cache is None else cache.execute('SELECT value FROM conversations WHERE key=?', (key,)).fetchone()
        row = agent.replay(json.loads(hit[0]), i, texts[i['key']], True) if hit else None
        if row is not None:
            rows[i['key']] = row
            cached += 1
        else:
            stale += bool(hit)
            todo.append((key, i))
    todo.sort(key=lambda job: job[0])          # by hash: the first answers are a fair sample of all of them
    if a.limit is not None:
        todo = todo[: max(0, a.limit - cached)]
    if into is not None:
        todo = []
    local, providers, lock, shared = threading.local(), [], threading.Lock(), []
    stop = threading.Event()

    def work(job):
        key, i = job
        if stop.is_set():
            return key, i, None, 'not asked: the run was stopping'
        if not hasattr(local, 'chat'):
            with lock:                         # through Langflow all workers share one run in the scanner
                if shared:
                    provider = shared[0]
                else:
                    provider = agent.provider_for(a, f'fed-relations-{mode}', mode == 'rules', True, max(1, a.max_requests // max(1, a.workers)))
                    providers.append(provider)
                    if a.langflow:
                        shared.append(provider)
            local.chat = agent.Chat(provider, parallel, tools)
        for attempt in range(3):
            try:
                row = agent.converse(i, local.chat, agent.MAX_CALLS, a.first_call, texts[i['key']], True)
                row['at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
                return key, i, row, None
            except SystemExit as exc:          # the key or the model name was refused: the same for every message
                stop.set()
                return key, i, None, f'refused: {exc}'
            except Exception as exc:           # a failed message is recorded, never guessed
                error = f'{type(exc).__name__}: {exc}'[:300]
                if 'HTTP 429' not in error or attempt == 2 or stop.is_set():
                    return key, i, None, error
                time.sleep(RATE_LIMIT_WAIT * (attempt + 1))   # the provider's rate limit: this worker waits, the others go on

    failures, streak, stopped, done = [], 0, None, 0
    if todo:
        with ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
            for fut in as_completed([pool.submit(work, job) for job in todo]):
                key, i, row, error = fut.result()
                done += 1
                if row is not None:
                    cache.execute('INSERT OR REPLACE INTO conversations VALUES (?,?)', (key, json.dumps(row, ensure_ascii=False)))
                    cache.commit()
                    rows[i['key']] = row
                    streak = 0
                else:
                    failures.append({'key': i['key'], 'error': error})
                    streak += 1
                    if error.startswith('refused') or 'budget' in error or streak >= 3 * llm.MAX_STREAK:
                        stopped = stopped or error
                        stop.set()
                if done % 25 == 0:
                    print(f'{MODE_NAME[mode]}: {done}/{len(todo)} asked, {len(failures)} failed', file=sys.stderr, flush=True)
    if cache is not None:
        cache.close()
    for provider in shared:
        provider.finish(f'{done} Fed messages asked through Langflow ({mode}), {len(failures)} failed')
    ordered = []
    for i in its:
        row = rows.get(i['key'])
        if row is not None:
            ordered.append({**row, 'key': i['key'], 'part': i['part'], 'parts': i['parts']})
    times = [r['at'] for r in ordered if r.get('at')]
    call = {'script': agent.VERSION_REL, 'way': mode, 'model': a.model, 'base_url': base, 'temperature': a.temperature,
            'max_calls': agent.MAX_CALLS, 'first_call': a.first_call, 'parallel_tool_calls': parallel, 'workers': a.workers,
            'prompt_sha256': agent._sha(system), 'tools_sha256': agent._sha(tools),
            'messages': len(its), 'answered': len(ordered), 'from_cache': cached, 'stale_cache_entries_asked_again': stale,
            'failures': len(failures), 'failed': failures[:20], 'stopped_early': stopped,
            'requests_this_run': sum(p.calls for p in providers),
            'requests': sum(r['requests'] for r in ordered),
            'prompt_tokens': sum(r.get('prompt_tokens', 0) for r in ordered),
            'completion_tokens': sum(r.get('completion_tokens', 0) for r in ordered),
            'answered_by': dict(Counter(r.get('model') or 'not recorded' for r in ordered)),
            'first_answer_utc': min(times, default=None), 'last_answer_utc': max(times, default=None),
            'ended_as': dict(Counter(r['verdict'] for r in ordered).most_common()),
            'complete': len(ordered) == len(its)}
    (into or out).joinpath(f'relations_{mode}.json').write_text(json.dumps(ordered, indent=1, ensure_ascii=False), encoding='utf-8')
    (into or out).joinpath(f'relations_{mode}.run.json').write_text(json.dumps(call, indent=1), encoding='utf-8')
    return {'rows': ordered, 'call': call}


# ---------------------------------------------------------------- what was found
def found(rows: list[dict]) -> list[dict]:
    """Every relation of the last call of every conversation: {ticker, relation, ids, basis, status}."""
    out = []
    for r in rows:
        for x in r.get('relations') or []:
            out.append({'ticker': r['ticker'], 'relation': x['relation'], 'ids': list(x['polymarket_ids']),
                        'basis': x['basis'], 'status': x['status']})
    return out


def hedges(ticker: str, relation: str, ids: list[int]) -> list[frozenset]:
    """The hedges of a relation as sets of (venue, market, outcome); Polymarket markets by their numeric id."""
    return [frozenset([('KALSHI', ticker, k)] + [('POLYMARKET', int(i), p) for i in ids]) for k, p in relations.HEDGES[relation]]


def pair_id(x: dict) -> str:
    ids = x['ids']
    tail = str(ids[0]) if len(ids) == 1 else f"{len(ids)}x{hashlib.sha1(','.join(map(str, ids)).encode()).hexdigest()[:6]}"
    return f"s-{x['ticker']}-{SHORT[x['relation']]}-{tail}" + ('-grid' if x['basis'] == 'grid' else '')


def pair_file(rels: list[dict], kalshi: list[dict], poly: list[dict], listed: list[dict] | None = None) -> list[dict]:
    """The relations returned without a doubt as pairs for fed_replay/replay.py. Every pair carries
    its hedges; a pair of two markets also names them as a and b ("subset": a inside b)."""
    cid = {p['id']: p['cid'] for p in poly}
    ptitle = {p['id']: p['question'] for p in poly}
    ktitle = {k['ticker']: (k['title'] + (' [' + k['sub'] + ']' if k['sub'] else '')) for k in kalshi}
    by_hedges = {}
    for e in listed or []:
        by_hedges.setdefault(frozenset(e['hedges']), e['pair_id'])
    out, seen = [], set()
    for x in rels:
        if x['status'] != 'returned':
            continue
        pid = pair_id(x)
        if pid in seen:
            continue
        seen.add(pid)
        hs = hedges(x['ticker'], x['relation'], x['ids'])
        k, ps = {'venue': 'KALSHI', 'market_id': x['ticker']}, [{'venue': 'POLYMARKET', 'market_id': cid[i]} for i in x['ids']]
        entry = {'pair_id': pid, 'relation': REPLAY[x['relation']], 'rules_match': 'yes' if x['basis'] == 'exact' else 'unclear',
                 'seeker_relation': x['relation'], 'basis': x['basis'], 'kalshi': x['ticker'], 'polymarket_ids': x['ids'],
                 'listed_as': by_hedges.get(frozenset(hs)),
                 'titles': {'kalshi': ktitle.get(x['ticker']), 'polymarket': {str(i): ptitle.get(i) for i in x['ids']}}}
        if len(x['ids']) == 1 and x['relation'] in ('equivalent', 'complement', 'kalshi_inside'):
            entry.update({'a': k, 'b': ps[0]})
        elif len(x['ids']) == 1 and x['relation'] == 'polymarket_inside':
            entry.update({'a': ps[0], 'b': k})
        entry['hedges'] = [{'legs': [[v, m if v == 'KALSHI' else cid[m], o] for v, m, o in sorted(h, key=lambda leg: (leg[0] != 'KALSHI', str(leg[1])))],
                            'payoff': 1} for h in hs]
        out.append(entry)
    return out


def listed_pairs(path: str | Path | None, poly: list[dict]) -> list[dict]:
    """The hand-written pair list with the hedges of every entry, Polymarket markets by their numeric id:
    [{pair_id, relation, rules_match, hedges: [frozenset of (venue, market, outcome)]}]. [] without a file."""
    if not path or not Path(path).is_file():
        return []
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    number = {p['cid']: p['id'] for p in poly}
    combos = {'equivalent': [('YES', 'NO'), ('NO', 'YES')], 'complement': [('YES', 'YES'), ('NO', 'NO')], 'subset': [('NO', 'YES')]}
    name = lambda v, m: m if v == 'KALSHI' else number.get(m, m)   # noqa: E731
    out = []
    for e in (data.get('pairs') if isinstance(data, dict) else data) or []:
        rel = str(e.get('relation')).lower()
        if e.get('hedges'):
            hs = [frozenset((str(leg[0]).upper(), name(str(leg[0]).upper(), leg[1]), str(leg[2]).upper()) for leg in h['legs']) for h in e['hedges']]
        elif rel in combos and isinstance(e.get('a'), dict) and isinstance(e.get('b'), dict):
            a, b = e['a'], e['b']
            hs = [frozenset([(a['venue'], name(a['venue'], a['market_id']), x), (b['venue'], name(b['venue'], b['market_id']), y)])
                  for x, y in combos[rel]]
        else:
            continue
        out.append({'pair_id': e.get('pair_id'), 'relation': rel, 'rules_match': e.get('rules_match'), 'hedges': hs})
    return out


def against_list(rels: list[dict], listed: list[dict]) -> dict:
    """How much of the hand-written list the run found again. An entry is found when every hedge of it
    is a hedge of a returned relation: on the sets as written ("as written"), or also counting what
    holds on the grid only ("with the grid"). "held" adds the relations a doubt held back."""
    sets = {'as_written': set(), 'with_the_grid': set(), 'held': set()}
    for x in rels:
        for h in hedges(x['ticker'], x['relation'], x['ids']):
            if x['status'] == 'returned':
                sets['with_the_grid'].add(h)
                if x['basis'] == 'exact':
                    sets['as_written'].add(h)
            sets['held'].add(h)
    table = {}
    for e in listed:
        row = table.setdefault(f"{e['relation']}|{e['rules_match']}", {'entries': 0, 'found_as_written': 0, 'found_with_the_grid': 0,
                                                                         'found_or_held_back': 0, 'not_found': []})
        row['entries'] += 1
        got = {k: all(h in s for h in e['hedges']) for k, s in sets.items()}
        row['found_as_written'] += got['as_written']
        row['found_with_the_grid'] += got['with_the_grid']
        row['found_or_held_back'] += got['held']
        if not got['with_the_grid']:
            row['not_found'].append(e['pair_id'])
    known = {h for e in listed for h in e['hedges']}
    outside = Counter()
    for x in rels:
        if x['status'] == 'returned' and not all(h in known for h in hedges(x['ticker'], x['relation'], x['ids'])):
            outside[f"{x['relation']}|{x['basis']}"] += 1
    return {'per_relation': dict(sorted(table.items())), 'returned_relations_not_in_the_list': dict(sorted(outside.items()))}


def summarise(results: dict, its: list[dict], kalshi: list[dict], poly: list[dict], listed: list[dict], about: dict) -> dict:
    out = {**about, 'ways': {}}
    for mode, res in results.items():
        rels = found(res['rows'])
        per_market = {}
        for r in res['rows']:
            per_market.setdefault(r['ticker'], []).append(r['verdict'])
        table = Counter((x['relation'], x['basis'], x['status']) for x in rels)
        out['ways'][mode] = {
            'call': res['call'],
            'conversations_ended_as': dict(Counter(r['verdict'] for r in res['rows']).most_common()),
            'kalshi_markets_asked': len(per_market),
            'kalshi_markets_with_a_returned_relation': len({x['ticker'] for x in rels if x['status'] == 'returned'}),
            'relations': {'returned': sum(x['status'] == 'returned' for x in rels), 'held_back': sum(x['status'] == 'held' for x in rels),
                          'by_relation_basis_status': {'|'.join(k): v for k, v in sorted(table.items())}},
            'pairs_for_the_backtest': dict(Counter(f"{p['relation']}|{p['rules_match']}" for p in pair_file(rels, kalshi, poly))),
            'steps_given': dict(Counter(str(((r.get('trace') or [{}])[-1].get('result', {}).get('_log') or {}).get('step')) for r in res['rows'])),
            'fits_given': dict(Counter(f for r in res['rows']
                                       for f in (((r.get('trace') or [{}])[-1].get('result', {}).get('_log') or {}).get('fits') or {}).values())),
            **({'against_hand_written_list': against_list(rels, listed)} if listed else {}),
        }
    return out


def lines(summary: dict) -> list[str]:
    out = [f"Fed markets, relations run: {summary['kalshi_markets']} Kalshi markets, {summary['kalshi_markets_with_candidates']} of them "
           f"with candidate Polymarket events, in {summary['messages']} messages ({summary['candidates']} candidates in all).", '']
    for mode, m in summary['ways'].items():
        c = m['call']
        out.append(f"{MODE_NAME[mode]}: {c['answered']} of {c['messages']} messages answered, {c['failures']} failed, {c['requests']} requests, "
                   f"{c['prompt_tokens']:,} tokens in and {c['completion_tokens']:,} out" + ('' if c['complete'] else '   NOT COMPLETE'))
        if c['stopped_early']:
            out.append(f"  stopped early: {c['stopped_early']}")
        for error in list(dict.fromkeys(f['error'] for f in c['failed']))[:3]:
            out.append(f"  a message failed with: {error}")
        out.append(f"  conversations ended as {m['conversations_ended_as']}")
        out.append(f"  relations returned {m['relations']['returned']}, held back by a doubt {m['relations']['held_back']}; "
                   f"pairs for the backtest {m['pairs_for_the_backtest']}")
        a = m.get('against_hand_written_list')
        if a:
            out.append('  found again from the hand-written list (one reading of the rules, not a label):')
            out.append(f"  {'relation':<12}{'rules':<9}{'entries':>8}{'as written':>12}{'with grid':>11}{'or held':>9}")
            for key, r in a['per_relation'].items():
                rel, match = key.split('|')
                out.append(f"  {rel:<12}{match:<9}{r['entries']:>8}{r['found_as_written']:>12}{r['found_with_the_grid']:>11}{r['found_or_held_back']:>9}")
            out.append(f"  returned relations that are not in the list: {a['returned_relations_not_in_the_list']}")
        out.append('')
    return out


# ---------------------------------------------------------------- a compact copy for judging
def _set_text(part) -> str:
    if part is None:
        return 'null'
    if isinstance(part, list):
        return ';'.join(map(str, part))
    if not isinstance(part, dict):
        return '?'
    if 'ranges' in part and isinstance(part['ranges'], list):
        return ' u '.join(f"{'' if r.get('lo') is None else r.get('lo')}..{'' if r.get('hi') is None else r.get('hi')}"
                          for r in part['ranges'] if isinstance(r, dict))
    if 'intervals' in part and isinstance(part['intervals'], list):
        return ' u '.join(('[' if r.get('left_closed') else '(') + ('-inf' if r.get('lo') is None else str(r.get('lo'))) + ','
                          + ('inf' if r.get('hi') is None else str(r.get('hi'))) + (']' if r.get('right_closed') else ')')
                          for r in part['intervals'] if isinstance(r, dict))
    if 'values' in part and isinstance(part['values'], list):
        return ';'.join(map(str, part['values']))
    return '?'


def export(results: dict, about: dict) -> str:
    """Every conversation and relation on short lines, each with the first three hex digits of its sha1:
       C way | key | verdict | ids | calls | domain | step | Kalshi set | variable
       S way | key | id | fit | set | doubt kind         (the candidates the last call gave a set)
       R way | ticker | relation | ids | basis | status
    """
    body = [f"FED-REL v1 run={about.get('run_id')} model={about.get('model')} ways={','.join(results)} "
            f"messages={about.get('messages')} candidates={about.get('candidates')}"]
    clean = lambda s: ' '.join(str(s).split()).replace('|', '/')   # noqa: E731
    for mode, res in results.items():
        for r in res['rows']:
            last = (r.get('trace') or [{}])[-1]
            args = last.get('arguments') if isinstance(last.get('arguments'), dict) else {}
            body.append(f"C {mode} | {r['key']} | {r['verdict']} | {','.join(map(str, r.get('ids') or []))} | {r.get('checks')} | "
                        f"{clean(args.get('domain'))} | {clean(args.get('step'))} | {clean(_set_text(args.get('kalshi')))} | "
                        f"{clean(args.get('variable'))[:90]}")
            for c in args.get('candidates') or []:
                if isinstance(c, dict) and c.get('set') is not None:
                    doubt = c.get('doubt') if isinstance(c.get('doubt'), dict) else None
                    body.append(f"S {mode} | {r['key']} | {clean(c.get('id'))} | {clean(c.get('fit'))} | {clean(_set_text(c.get('set')))[:120]} | "
                                f"{clean(doubt.get('kind')) if doubt else ''}")
            for x in r.get('relations') or []:
                body.append(f"R {mode} | {r['ticker']} | {x['relation']} | {','.join(map(str, x['polymarket_ids']))} | {x['basis']} | {x['status']}")
    return '\n'.join(hashlib.sha1(line.encode('utf-8')).hexdigest()[:3] + ' ' + line for line in body) + '\n'


# ---------------------------------------------------------------- without a model
def check(its: list[dict], out: Path, listed: list[dict]) -> dict:
    store = _rules_file(out)
    sizes = {m: [] for m in MODES}
    fixed = {m: len(prompt(m)[0]) + len(json.dumps(prompt(m)[1])) for m in MODES}
    for i in its:
        t = agent.stored_rules(store, i)
        sizes['titles'].append(len(json.dumps(agent.record(i, None, True), ensure_ascii=False)))
        sizes['rules'].append(len(json.dumps(agent.record(i, t, True), ensure_ascii=False)))
    store.close()
    shown = {}
    for i in its:
        shown.setdefault(i['ticker'], set()).update(c['id'] for c in i['candidates'])
    cover = {}
    for e in listed:
        row = cover.setdefault(f"{e['relation']}|{e['rules_match']}", {'entries': 0, 'markets_among_the_candidates': 0})
        row['entries'] += 1
        legs = {leg for h in e['hedges'] for leg in h}
        ks = {m for v, m, _ in legs if v == 'KALSHI'}
        ps = {m for v, m, _ in legs if v == 'POLYMARKET'}
        row['markets_among_the_candidates'] += all(ps <= shown.get(k, set()) for k in ks)
    return {'messages': len(its), 'candidates': sum(len(i['candidates']) for i in its),
            'prompt_and_tool_characters': fixed,
            'message_characters': {m: {'median': median(s), 'max': max(s), 'total': sum(s)} for m, s in sizes.items() if s},
            'rough_input_tokens_of_the_first_requests': {m: round((sum(s) + fixed[m] * len(s)) / 4) for m, s in sizes.items()},
            'hand_written_list_among_the_candidates': dict(sorted(cover.items()))}


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--contracts', required=True, help="the data set's contracts.jsonl")
    ap.add_argument('--model', default=None)
    ap.add_argument('--out', required=True, help='directory')
    ap.add_argument('--pairs', default=None, help='the hand-written pair list, to say how much of it was found again')
    ap.add_argument('--modes', default='rules,titles', help='ways of reading, in the order to run them (default rules,titles)')
    ap.add_argument('--pack', type=int, default=20, help='candidates per message at most; an event is never split (default 20)')
    ap.add_argument('--workers', type=int, default=4, help='conversations at a time (default 4)')
    ap.add_argument('--only', default=None, help='comma-separated Kalshi tickers: only these markets')
    ap.add_argument('--limit', type=int, default=None, help='at most N messages per way, for a smoke test')
    ap.add_argument('--check', action='store_true', help='no model: build and measure the messages only')
    ap.add_argument('--peek', action='store_true', help='no model: what the run in OUT has answered so far, written to OUT/peek')
    ap.add_argument('--base-url', default='https://api.openai.com/v1')
    ap.add_argument('--max-requests', type=int, default=6000, help='per way')
    ap.add_argument('--timeout', type=float, default=180)
    ap.add_argument('--temperature', type=float, default=None)
    ap.add_argument('--first-call', choices=sorted(agent.FIRST), default='forced')
    ap.add_argument('--no-parallel-flag', action='store_true')
    agent.add_langflow_args(ap)
    a = ap.parse_args(argv)
    if a.langflow:
        agent.langflow_args(a, ap)
    modes = [m.strip() for m in a.modes.split(',') if m.strip()]
    if not modes or any(m not in MODES for m in modes):
        ap.error('--modes is a comma-separated list of: rules, titles')
    if not a.check and not a.model:
        ap.error('--model is needed (or --check, or --langflow)')
    if a.check and a.peek:
        ap.error('--check and --peek are two different things')
    out = Path(a.out)
    into = out / 'peek' if a.peek else None
    (into or out).mkdir(parents=True, exist_ok=True)
    kalshi, poly = fed_items.load(a.contracts)
    if a.only:
        want = {t.strip() for t in a.only.split(',')}
        kalshi = [k for k in kalshi if k['ticker'] in want]
    its = blocks.build(kalshi, poly, a.pack)
    fed_items.store((into or out) / 'rules.sqlite', kalshi, poly)
    (into or out).joinpath('relations_items.json').write_text(json.dumps(its, indent=1, ensure_ascii=False), encoding='utf-8')
    listed = listed_pairs(a.pairs, poly)
    run_id = hashlib.sha256(json.dumps([[i['key'], [c['id'] for c in i['candidates']]] for i in its]).encode()).hexdigest()[:12]
    about = {'run_id': run_id, 'model': a.model, 'contracts': str(a.contracts), 'kalshi_markets': len(kalshi), 'polymarket_markets': len(poly),
             'kalshi_markets_with_candidates': len({i['ticker'] for i in its}), 'messages': len(its),
             'candidates': sum(len(i['candidates']) for i in its), 'pack': a.pack,
             'candidates_per_message': {'median': median(len(i['candidates']) for i in its), 'max': max(len(i['candidates']) for i in its)} if its else {},
             'hand_written_list': {'file': a.pairs, 'entries': len(listed)}}
    if a.check:
        rep = {**about, **check(its, into or out, listed)}
        print(json.dumps(rep, indent=1))
        return rep
    results, dest = {}, into or out
    for mode in modes:
        results[mode] = one_mode(mode, its, a, out, into)
        rels = found(results[mode]['rows'])
        (dest / f'seeker_pairs_{mode}.json').write_text(
            json.dumps({'generated_by': 'backtest/fed_agent/relations_run.py', 'way': mode, 'run_id': run_id,
                        'complete': results[mode]['call']['complete'],
                        'pairs': pair_file(rels, kalshi, poly, listed)}, indent=1, ensure_ascii=False), encoding='utf-8')
        summary = summarise(results, its, kalshi, poly, listed, about)
        (dest / 'relations_summary.json').write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding='utf-8')
        (dest / 'relations_export.txt').write_text(export(results, about), encoding='utf-8')
    print('\n'.join(lines(summary)))
    print(dest / 'relations_summary.json')
    if into is not None:                       # a look at a run: its own files and its marker are left alone
        return summary
    complete = all(results[m]['call']['complete'] for m in modes) and a.limit is None and not a.only
    marker = out / 'COMPLETE'
    if complete:
        marker.write_text(datetime.now(timezone.utc).isoformat(timespec='seconds') + '\n', encoding='utf-8')
    elif marker.exists():
        marker.unlink()
    return summary


if __name__ == '__main__':
    main()
