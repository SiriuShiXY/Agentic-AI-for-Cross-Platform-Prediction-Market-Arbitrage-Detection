#!/usr/bin/env python3
"""The matching agent on the Fed markets, titles only and with the rules, and a page to judge by hand.
Needs SEMANTIC_API_KEY or OPENAI_API_KEY.

    python backtest/fed_agent/run.py --contracts /Volumes/T7/data/Fed/contracts.jsonl --model gpt-4.1 --out out/fed-agent-gpt-4.1

One command, three steps:
  1. items.py turns the data set's contracts.jsonl into one item per Kalshi contract (see there
     for how the Polymarket candidates of an item are chosen).
  2. The agent of backtest/baseline300/agent.py answers every item twice, once from the titles
     and once with the rules text of both sides in its input. Prompt, tool and loop are that
     file's, unchanged; one repetition each. Conversations are cached per market, so a stopped
     run resumes and a second start asks only for what is missing.
  3. review.py writes OUT/review.html (and review.csv, summary.json): every market with both
     answers, the rules, and buttons to mark each answer right or wrong. The page counts the
     marks. It is written again after each way of running, so it exists as soon as the first
     one has finished.

There are no labels for these markets, so nothing here computes an accuracy: a person does, on
the page. The key is read from the environment and is never written anywhere. OUT/COMPLETE is
written when both ways of running answered every market.

    python backtest/fed_agent/run.py --contracts ... --out out/fed-check --check

--check asks no model and needs no key. It builds the items and the rules file, builds the two
messages every market would be sent, says how long they are and whether every market has its
rules in the input, and writes the page without answers.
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'baseline300'))
import agent    # noqa: E402
import items as fed_items  # noqa: E402
import review   # noqa: E402

MODES = review.MODES


def _rules_file(out: Path) -> sqlite3.Connection:
    return sqlite3.connect((out / 'rules.sqlite').resolve().as_uri() + '?mode=ro', uri=True)   # read, never written


def one_mode(name: str, its: list[dict], a: argparse.Namespace, out: Path) -> dict:
    """Every item through agent.run, titles only or with the rules. Writes the conversations and
    returns {rows, call}: the rows of agent.json and what was asked of whom."""
    store = _rules_file(out) if name == 'rules' else None
    m = agent.mode(store)
    provider = agent.provider_for(a, f'fed-history-{name}', store is not None, False)
    parallel = None if a.no_parallel_flag else False
    rows, failures, info = agent.run(its, agent.Chat(provider, parallel, m['tools']), str(out / f"{m['files']}.cache.sqlite"),
                                     f'{provider.base}|{provider.model}|{provider.temperature}|{parallel}', agent.MAX_CALLS, a.first_call, store)
    call = {'script': m['script'], 'method': m['method'], 'model': a.model, 'base_url': provider.base, 'temperature': a.temperature,
            'max_calls': agent.MAX_CALLS, 'first_call': a.first_call, 'parallel_tool_calls': parallel,
            'prompt_sha256': agent._sha(m['system']), 'tools_sha256': agent._sha(m['tools']), 'markets': len(rows), 'of': len(its),
            'failures': failures, 'requests_this_run': provider.calls, **info,
            'ended_as': dict(Counter(r['verdict'] for r in rows).most_common()),
            'complete': len(rows) == len(its) and not failures and not info['stopped_early']}
    if hasattr(provider, 'finish'):
        provider.finish(f'{len(rows)} of {len(its)} Fed items asked through Langflow ({name})')
    (out / f"{m['files']}.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding='utf-8')
    (out / f"{m['files']}.run.json").write_text(json.dumps(call, indent=1), encoding='utf-8')
    if store is not None:
        store.close()
    return {'rows': rows, 'call': call}


def check(its: list[dict], out: Path) -> dict:
    """Without a model: the two messages every market would be sent, their length, and whether
    the Kalshi market and every candidate have their rules in the input of the rules run."""
    store = _rules_file(out)
    fixed = {name: len(m['system']) + len(json.dumps(m['tools'])) for name, m in (('titles', agent.mode(None)), ('rules', agent.mode(store)))}
    sizes: dict[str, list[int]] = {'titles': [], 'rules': []}
    without = {'kalshi_markets': 0, 'candidates': 0, 'fields_cut': 0}
    odd = []
    for i in its:
        ids = [c['id'] for c in i['candidates']]
        if not ids or len(set(ids)) != len(ids) or not all(type(x) is int for x in ids):
            odd.append(i['ticker'])
        texts = agent.stored_rules(store, i)
        sizes['titles'].append(len(json.dumps(agent.record(i), ensure_ascii=False)))
        sizes['rules'].append(len(json.dumps(agent.record(i, texts), ensure_ascii=False)))
        without['kalshi_markets'] += 'kalshi' not in texts
        without['candidates'] += sum(x not in texts for x in ids)
        without['fields_cut'] += sum(v.endswith(' [cut]') for fields in texts.values() for v in fields.values())
    store.close()
    return {'markets': len(its), 'candidates': sum(len(i['candidates']) for i in its),
            'markets_with_no_or_odd_candidates': odd, 'rules_missing_from_the_input': without,
            'prompt_and_tool_characters': fixed,
            'message_characters': {n: {'median': median(s), 'max': max(s), 'total': sum(s)} for n, s in sizes.items() if s},
            'rough_input_tokens_of_the_first_requests': {n: round((sum(s) + fixed[n] * len(s)) / 4) for n, s in sizes.items()}}


def lines(summary: dict) -> list[str]:
    """The run as a few lines to print."""
    d = summary['data']
    out = [f"Fed markets: {summary['markets']} Kalshi markets against {d['polymarket_markets']} Polymarket markets in {d['polymarket_events']} events. "
           f"Each Kalshi market is shown the markets of its {summary['events_per_kalshi_market']} nearest Polymarket events "
           f"(median {d['candidates_per_item']['median']:g} candidates, at most {d['candidates_per_item']['max']}).", '']
    out.append(f"{'':<14}" + ''.join(f'{k:>12}' for k in review.KINDS) + f"{'answered':>10}{'requests':>10}{'failed':>8}")
    for name in MODES:
        if name in summary['modes']:
            m = summary['modes'][name]
            out.append(f"{review.MODE_NAME[name]:<14}" + ''.join(f"{m['answers'][k]:>12}" for k in review.KINDS)
                       + f"{m['answered']:>10}{m['requests'] or 0:>10}{m['failures']:>8}" + ('' if m['complete'] else '   NOT COMPLETE'))
    both = summary.get('both')
    if both:
        out += ['', f"Same answer in both ways of running: {both['same_answer']} of {both['markets']}. "
                    f"A match in both: {both['match_in_both']}; in at least one: {both['match_in_either']}; "
                    f"held back in at least one: {both['held_in_either']}."]
        if both['from_to']:
            out.append('Where they differ (titles only > with rules): ' + ', '.join(f'{k}: {v}' for k, v in both['from_to'].items()) + '.')
    for name, c in (summary.get('against_hand_written_list') or {}).items():
        out.append(f"{review.MODE_NAME[name]}, against the hand-written pair list (one reading of the rules, not a label): "
                   f"{c['listed_same_or_opposite']} markets are listed there as the same as or the opposite of a Polymarket market; "
                   f"the agent returned the listed market for {c['returned_the_listed_market']}, another set for {c['returned_another_set']}, "
                   f"held back {c['held_back']}, returned nothing for {c['returned_nothing']}, and for {c['not_among_the_candidates']} "
                   f"the listed market was not among the candidates. "
                   f"Of its {c['matches_returned']} matches, {c['matches_not_in_the_list']} are not in the list as the same or the opposite.")
    return out


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--contracts', required=True, help="the data set's contracts.jsonl")
    ap.add_argument('--model', default=None)
    ap.add_argument('--out', required=True, help='directory')
    ap.add_argument('--check', action='store_true', help='no model and no key: build the items, the messages and the page without answers')
    ap.add_argument('--events', type=int, default=2, help='Polymarket events shown per Kalshi market, ranked on titles and rules (default 2)')
    ap.add_argument('--title-events', type=int, default=0, help='more events per Kalshi market from the ranking on titles alone (default 0)')
    ap.add_argument('--pairs', default=None, help='the hand-written pair list: shown on the page as a reference and counted against, never used as a label')
    ap.add_argument('--only', choices=MODES, default=None, help='run one way only (default: both)')
    ap.add_argument('--limit', type=int, default=None, help='first N Kalshi markets only, for a try')
    ap.add_argument('--base-url', default='https://api.openai.com/v1')
    ap.add_argument('--max-requests', type=int, default=2500, help='per way of running; a market takes 2 to 5 requests')
    ap.add_argument('--timeout', type=float, default=180)
    ap.add_argument('--temperature', type=float, default=None, help="default: the provider's own default, as on the benchmark")
    ap.add_argument('--first-call', choices=sorted(agent.FIRST), default='forced')
    ap.add_argument('--no-parallel-flag', action='store_true', help='do not send parallel_tool_calls=false')
    ap.add_argument('--repo', default=None, help='the team repository, when this file is run from outside it')
    agent.add_langflow_args(ap)
    a = ap.parse_args(argv)
    if a.langflow:
        agent.langflow_args(a, ap)
    if not a.check and not a.model:
        ap.error('--model is needed (or --check, or --langflow)')
    out = Path(a.out)
    kalshi, poly = fed_items.load(a.contracts)
    pairs = fed_items.pair_list(a.pairs, poly)
    its = fed_items.build(kalshi, poly, a.events, a.repo, a.title_events)
    data = fed_items.report(its, kalshi, poly, pairs)
    fed_items.write(out, its, kalshi, poly, {'contracts': str(a.contracts), 'events_per_kalshi_market': a.events,
                                             'title_events_per_kalshi_market': a.title_events, 'report': data})
    its = its[: a.limit]
    about = {'model': a.model, 'events_per_kalshi_market': a.events + a.title_events, 'limit': a.limit, 'data': data, 'calls': {}}
    print(f"{len(its)} Kalshi markets, {data['polymarket_markets']} Polymarket markets, median {data['candidates_per_item']['median']:g} candidates per market", flush=True)
    if a.check:
        report = {'check': check(its, out), 'data': data}
        review.write(out, its, kalshi, poly, {}, pairs, about)
        print(json.dumps(report))
        print(out / 'review.html')
        return report
    names = MODES if a.only is None else (a.only,)
    marker = out / 'COMPLETE'
    if marker.exists():
        marker.unlink()
    rows: dict[str, list[dict]] = {}
    summary: dict = {}
    for name in names:
        print(f'--- {review.MODE_NAME[name]} ---', flush=True)
        done = one_mode(name, its, a, out)
        rows[name], about['calls'][name] = done['rows'], done['call']
        summary = review.write(out, its, kalshi, poly, rows, pairs, about)     # the page exists after the first way of running
        print(f"  ended as {done['call']['ended_as']}; {done['call']['failures']} failed; page written", flush=True)
    print('----- Fed run: summary -----')
    print('\n'.join(lines(summary)))
    print('----- end of summary -----')
    calls = about['calls'].values()
    failed = sum(c['failures'] for c in calls)
    stopped = [c['stopped_early'] for c in calls if c['stopped_early']]
    if all(c['complete'] for c in calls):
        if a.only is None and a.limit is None:
            marker.write_text(datetime.now(timezone.utc).isoformat(timespec='seconds') + '\n', encoding='utf-8')
    else:
        print(f"NOT COMPLETE: {failed} market(s) failed{'; stopped early: ' + '; '.join(stopped) if stopped else ''}. "
              'Run the same command again: only the missing markets are asked for.', file=sys.stderr)
    print(out / 'review.html')
    return summary


if __name__ == '__main__':
    main()
