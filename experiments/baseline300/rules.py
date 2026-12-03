#!/usr/bin/env python3
"""Fetch the resolution rules of the benchmark's markets from the two venues, and say what came back.

The 2025 benchmark files carry titles only. This reads the rules text of the 300 Kalshi markets
and of their candidate Polymarket markets (1,148 distinct ones) from the venues' public APIs into
one local SQLite file. No key, read-only, and nothing is written but that file. A rules-reading
variant of the agent can then run offline, and again later on exactly the same text.

    python experiments/baseline300/rules.py --past-repo ../past --out ../out_a/rules.sqlite --limit 10   # a try: the first 10 items
    python experiments/baseline300/rules.py --past-repo ../past --out ../out_a/rules.sqlite              # all, about 1,450 requests

Kalshi      GET /historical/markets/{ticker} (markets settled before the venue's cutoff), and if
            that is not found GET /markets/{ticker}. Text: rules_primary, rules_secondary.
Polymarket  GET /markets/{id} on the Gamma API. Text: description, resolutionSource.

A market already stored is not asked again, so a stopped run resumes; one that failed is asked
again. The report at the end counts what was found, how long the rules are, and whether the
titles that came back are the benchmark's titles (the check that an id still names the same
market). The stored record also keeps how each market settled. That is for checking labels
later and is never part of the text a model is given (see `text`).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from statistics import median
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402

KALSHI = 'https://external-api.kalshi.com/trade-api/v2'
GAMMA = 'https://gamma-api.polymarket.com'
KEEP = {'kalshi': ('ticker', 'event_ticker', 'title', 'subtitle', 'yes_sub_title', 'no_sub_title', 'rules_primary',
                   'rules_secondary', 'early_close_condition', 'market_type', 'strike_type', 'floor_strike', 'cap_strike',
                   'functional_strike', 'open_time', 'close_time', 'expiration_time', 'latest_expiration_time',
                   'can_close_early', 'status', 'result', 'expiration_value', 'settlement_ts'),
        'polymarket': ('id', 'question', 'description', 'resolutionSource', 'slug', 'conditionId', 'startDate', 'endDate',
                       'closedTime', 'closed', 'archived', 'umaResolutionStatus', 'outcomes', 'outcomePrices')}
RULES = {'kalshi': ('rules_primary', 'rules_secondary'), 'polymarket': ('description',)}
# What a model may be shown. How a market settled (result, outcomePrices, ...) is not in it.
SHOWN = {'kalshi': ('title', 'yes_sub_title', 'rules_primary', 'rules_secondary', 'early_close_condition', 'close_time'),
         'polymarket': ('question', 'description', 'resolutionSource', 'endDate')}


def http_get(url: str, timeout: float = 30.0, tries: int = 5) -> tuple[int, object]:
    """(status, parsed JSON or None). 429, 5xx and dropped connections are retried; 404 is an answer."""
    code = 0
    for attempt in range(tries):
        wait = min(30.0, 2.0 ** attempt)
        try:
            req = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0 (compatible; rules-reader)'})
            with urlopen(req, timeout=timeout) as resp:
                return 200, json.loads(resp.read(8_000_000))
        except HTTPError as e:
            code = e.code
            if code not in (408, 429, 500, 502, 503, 504):
                return code, None
            after = (e.headers.get('Retry-After') or '') if e.headers else ''
            if after.replace('.', '', 1).isdigit():
                wait = min(60.0, max(1.0, float(after)))
        except (OSError, HTTPException, ValueError):   # refused, reset, timed out, cut off, not JSON
            code = 0
        if attempt < tries - 1:
            time.sleep(wait)
    return code, None


def wanted(items: list[dict]) -> dict[str, list[str]]:
    """The markets whose rules the benchmark items need, per venue, in a stable order."""
    return {'kalshi': sorted({i['ticker'] for i in items}),
            'polymarket': [str(n) for n in sorted({c['id'] for i in items for c in i['candidates']})]}


def lookup(venue: str, key: str, get, kalshi: str = KALSHI, gamma: str = GAMMA) -> tuple[str, str | None, dict | None]:
    """(status, source, record) for one market. status is 'ok', 'not found' or 'error <code>'."""
    name = quote(str(key), safe='')
    places = ([('historical', f'{kalshi}/historical/markets/{name}'), ('live', f'{kalshi}/markets/{name}')]
              if venue == 'kalshi' else [('gamma', f'{gamma}/markets/{name}')])
    status = 'not found'
    for source, url in places:
        code, data = get(url)
        market = data.get('market') if venue == 'kalshi' and isinstance(data, dict) else data
        if code == 200 and isinstance(market, dict):
            return 'ok', source, {k: market[k] for k in KEEP[venue] if k in market}
        if code != 404:
            status = f'error {code}'           # keep asking the other place, but do not call it "not found"
    return status, None, None


def _kind(status: str | None) -> str:
    return 'not asked' if status is None else 'error' if status.startswith('error') else status


def fetch(targets: dict[str, list[str]], db: sqlite3.Connection, get=http_get, pause: float = 0.15,
          budget: int = 5000, **urls) -> dict:
    """Ask for every market not stored yet (or stored as an error). Returns counts of this run."""
    db.execute('CREATE TABLE IF NOT EXISTS rules (venue TEXT, id TEXT, status TEXT, source TEXT, fetched_at TEXT, '
               'body TEXT, PRIMARY KEY (venue, id))')
    done, asked, counted = Counter(), 0, [0]

    def counting(url):
        counted[0] += 1
        time.sleep(pause)
        return get(url)

    for venue, keys in targets.items():
        for n, key in enumerate(keys, 1):
            row = db.execute('SELECT status FROM rules WHERE venue=? AND id=?', (venue, key)).fetchone()
            if row and not row[0].startswith('error'):
                done['already stored'] += 1
                continue
            if counted[0] >= budget:
                done['not asked: request budget spent'] += 1
                continue
            status, source, record = lookup(venue, key, counting, **urls)
            db.execute('INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?)',
                       (venue, key, status, source, datetime.now(timezone.utc).isoformat(timespec='seconds'),
                        json.dumps(record, ensure_ascii=False) if record else None))
            db.commit()
            asked += 1
            done[f'{venue}: {_kind(status)}'] += 1
            if n % 100 == 0:
                print(f'{venue} {n}/{len(keys)}', file=sys.stderr)
    return {'asked': asked, 'requests': counted[0], **dict(done)}


def stored(db: sqlite3.Connection, venue: str, key) -> dict | None:
    row = db.execute("SELECT body FROM rules WHERE venue=? AND id=? AND status='ok'", (venue, str(key))).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def text(db: sqlite3.Connection, venue: str, key) -> dict | None:
    """The fields of a stored market that a model may read: its terms, never how it settled."""
    record = stored(db, venue, key)
    return {k: record[k] for k in SHOWN[venue] if record.get(k) not in (None, '')} if record else None


def _plain(t) -> str:
    return ' '.join(str(t or '').replace('’', "'").replace('“', '"').replace('”', '"').casefold().split())


def report(items: list[dict], db: sqlite3.Connection) -> dict:
    """Coverage of the stored rules for these items."""
    targets = wanted(items)
    out: dict = {'items': len(items)}
    have = {}
    for venue, keys in targets.items():
        rows = {k: db.execute('SELECT status, source, body FROM rules WHERE venue=? AND id=?', (venue, k)).fetchone() for k in keys}
        status = Counter(_kind(r[0] if r else None) for r in rows.values())
        records = {k: json.loads(r[2]) for k, r in rows.items() if r and r[0] == 'ok' and r[2]}
        lengths = {k: sum(len(str(rec.get(f) or '')) for f in RULES[venue]) for k, rec in records.items()}
        have[venue] = {k for k, n in lengths.items() if n > 0}
        out[venue] = {'wanted': len(keys), **dict(status), 'with_rules_text': len(have[venue]),
                      'rules_characters_median': int(median(lengths.values())) if lengths else None,
                      'source': dict(Counter(r[1] for r in rows.values() if r and r[0] == 'ok'))}
        if venue == 'kalshi':
            out[venue]['status_at_the_venue'] = dict(Counter(str(rec.get('status')) for rec in records.values()))
            names = {i['ticker']: i for i in items}
            same = {k: _plain(rec.get('yes_sub_title')) == _plain(names[k]['sub']) for k, rec in records.items()}
            differ = [k for k, ok in same.items() if not ok]
            out[venue]['yes_sub_title_equals_the_benchmark'] = sum(same.values())
            out[venue]['yes_sub_title_differs'] = {'n': len(differ), 'examples': [
                {'ticker': k, 'benchmark': names[k]['sub'][:80], 'venue': str(records[k].get('yes_sub_title'))[:80]} for k in differ[:5]]}
        else:
            out[venue]['closed_at_the_venue'] = dict(Counter(str(rec.get('closed')) for rec in records.values()))
            names = {str(c['id']): c['question'] for i in items for c in i['candidates']}
            same = {k: _plain(rec.get('question')) == _plain(names[k]) for k, rec in records.items()}
            differ = [k for k, ok in same.items() if not ok]
            out[venue]['question_equals_the_benchmark'] = sum(same.values())
            out[venue]['question_differs'] = {'n': len(differ), 'examples': [
                {'id': k, 'benchmark': names[k][:80], 'venue': str(records[k].get('question'))[:80]} for k in differ[:5]]}
    full = [i for i in items if i['ticker'] in have['kalshi'] and all(str(c['id']) in have['polymarket'] for c in i['candidates'])]
    labelled = [i for i in items if i['label']]
    out['items_with_rules_for_kalshi_and_every_candidate'] = len(full)
    out['items_with_a_labelled_match'] = {'n': len(labelled), 'rules_for_kalshi_and_every_labelled_market': sum(
        i['ticker'] in have['kalshi'] and all(str(x) in have['polymarket'] for x in i['label']) for i in labelled)}
    return out


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--past-repo', required=True)
    ap.add_argument('--out', required=True, help='SQLite file for the rules (created if missing)')
    ap.add_argument('--limit', type=int, default=None, help='the first N benchmark items only, for a try')
    ap.add_argument('--pause', type=float, default=0.15, help='seconds between requests')
    ap.add_argument('--max-requests', type=int, default=5000)
    ap.add_argument('--report-only', action='store_true', help='no requests: report what the file holds')
    ap.add_argument('--kalshi-url', default=KALSHI)
    ap.add_argument('--gamma-url', default=GAMMA)
    a = ap.parse_args(argv)
    items = bench.load(a.past_repo)[: a.limit]
    db = sqlite3.connect(a.out)
    db.execute('CREATE TABLE IF NOT EXISTS rules (venue TEXT, id TEXT, status TEXT, source TEXT, fetched_at TEXT, '
               'body TEXT, PRIMARY KEY (venue, id))')
    run = None if a.report_only else fetch(wanted(items), db, http_get, a.pause, a.max_requests,
                                           kalshi=a.kalshi_url.rstrip('/'), gamma=a.gamma_url.rstrip('/'))
    result = {'this_run': run, **report(items, db)}
    print('----- rules report: paste from here -----')
    print(json.dumps(result, ensure_ascii=False))
    print('----- to here -----')
    return result


if __name__ == '__main__':
    main()
