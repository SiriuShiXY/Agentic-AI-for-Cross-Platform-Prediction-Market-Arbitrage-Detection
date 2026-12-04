#!/usr/bin/env python3
"""Which Polymarket markets a Kalshi market is compared with in the relations run. No model, no network.

The first Fed run showed each Kalshi market the two Polymarket events nearest by TF-IDF. That is
enough for "the same question", but a one-sided relation ties markets whose wording differs: a
decision at one meeting and "a cut by that meeting", a level after a meeting and "the rate reaches
4.25% before 2027". Of the hand-written list's 100 one-sided pairs, 43 were among those candidates.

Here a Polymarket event is a candidate when it is about the same subject and the two markets can
be about the same time:
    subject  key words of the titles (policy rate, Treasury yield of one maturity, dissent, ...)
    time     each market is a moment ("after the June 2026 meeting", "on June 30") or a window
             ("by ...", "before 2027", "in 2026", "Apr-Jul"). Two moments must be the same month;
             a moment must lie in the window; two windows must overlap.
Whole events are shown, because a group needs all buckets of its event, and the events of one
Kalshi market are packed into messages of at most --pack candidates (an event is never split).
Only titles, event titles and outcome labels are read, plus the rules text for the year of a
month that a Polymarket title names without one. How a market settled is not read.
"""
from __future__ import annotations

import re
from collections import Counter

MONTHS = {m: n for n, names in enumerate(
    ('jan january', 'feb february', 'mar march', 'apr april', 'may', 'jun june', 'jul july', 'aug august',
     'sep sept september', 'oct october', 'nov november', 'dec december'), 1) for m in names.split()}
_MONTH = r'(?P<m>' + '|'.join(sorted(MONTHS, key=len, reverse=True)) + r')\b\.?'
DATE = re.compile(_MONTH + r'(?:\s+\d{1,2}(?:st|nd|rd|th)?)?(?:\s*[-–]\s*\d{1,2})?,?(?:\s+(?P<y>20\d\d))?', re.I)
YEAR = re.compile(r'\b(20\d\d)\b')
QUARTER = re.compile(r'\bQ([1-4])\s+(20\d\d)\b', re.I)
RANGE = re.compile(_MONTH.replace('?P<m>', '?P<a>') + r'\s*[-–]\s*(?:' + _MONTH.replace('?P<m>', '?P<x>') + r'\s*[-–]\s*)?'
                   + _MONTH.replace('?P<m>', '?P<b>'), re.I)
# "by June", "before 2027", "by...?", "in 2026", "hit", "the next three decisions": a window. "by 25bps" is not a date.
_WHEN = r'(?:the\s+)?(?:end\s+of\s+)?(?:' + '|'.join(sorted(MONTHS, key=len, reverse=True)) + r'|20\d\d|q[1-4]\b|\.\.\.|…)'
WINDOW = re.compile(r'\b(?:by|before|until|through|prior to)\s+' + _WHEN
                    + r'|\bthis year\b|\bat any\b|\b(?:hit|hits|reach|reaches|dip|dips)\b|\bnext three\b|\bin 20\d\d\b', re.I)
TICKER_DATE = re.compile(r'-(\d\d)(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d\d)?(?:-|$)')
TICKER_YEAR = re.compile(r'-(?:EO)?(\d\d|20\d\d)(?:-|$)')

SUBJECTS = {
    'policy rate': r'fed(eral)? funds|\bfed rates?\b|interest rates?|rate (cut|hike|change)s?|(cut|hike|raise|lower)s? rates'
                   r'|rates hit|fed decisions?|federal reserve (cut|hike)|upper bound|\bbps\b|basis points|pause',
    'emergency': r'emergency',
    'treasury yield': r'treasury|\bust\b|t-?bill',
    'dissent': r'dissent',
    'balance sheet': r'balance sheet',
    'dot plot': r'dot plot',
    'sofr': r'\bsofr\b',
    'fed chair': r'powell|warsh|fed chair|fed board',
}
TENOR = re.compile(r'\(?\b(\d{1,2})\s*-?\s*(y|yr|year|m|mo|month)\b', re.I)


def subjects(text: str) -> set[str]:
    """The subjects a market is about. A Treasury market also names its maturity ('treasury yield 10y')."""
    out = set()
    for name, pattern in SUBJECTS.items():
        if re.search(pattern, text, re.I):
            if name == 'treasury yield':
                t = TENOR.search(text)
                out.add(f'treasury yield {t.group(1)}{t.group(2)[0].lower()}' if t else name)
            else:
                out.add(name)
    return out


def _ym(year: int, month: int) -> int:
    return year * 12 + month - 1


def scope(text: str, ticker: str = '', more: str = '', default_year: int | None = None) -> dict | None:
    """When a market is about: {'kind': 'moment' | 'window', 'lo': first month or None, 'hi': last month},
    months counted as year * 12 + month. None when the text names no time. `more` (the rules text)
    only supplies the year of a month the title names without one; `default_year` is the last resort."""
    months = []
    for m in DATE.finditer(text):
        mon, year = MONTHS[m.group('m').lower().rstrip('.')], m.group('y')
        if mon == 5 and m.group('m') == 'may' and not year:      # the verb "may", not the month
            continue
        months.append((mon, int(year) if year else None))
    years = [int(y) for y in YEAR.findall(text)]
    if any(y is None for _, y in months):
        named = {mon: int(y) for mon, y in ((MONTHS[m.group('m').lower().rstrip('.')], m.group('y')) for m in DATE.finditer(more)) if y}
        common = Counter(int(y) for y in YEAR.findall(more)).most_common(1)
        months = [(mon, y or (years[-1] if years else None) or named.get(mon) or (common[0][0] if common else default_year))
                  for mon, y in months]
    points = [_ym(y, mon) for mon, y in months if y]
    quarters = [(int(y), int(q)) for q, y in QUARTER.findall(text)]
    if quarters and not points:                # "in Q3 2026": the three months of the quarter
        y, q = max(quarters)
        return {'kind': 'window', 'lo': None if WINDOW.search(text) else _ym(y, q * 3 - 2), 'hi': _ym(y, q * 3)}
    points += [_ym(y, q * 3) for y, q in quarters]
    if re.search(r'\bend of (20\d\d)\b', text, re.I):
        points.append(_ym(int(re.search(r'\bend of (20\d\d)\b', text, re.I).group(1)), 12))
    window = bool(WINDOW.search(text))
    rng = RANGE.search(text)
    if rng and points:
        year = max(points) // 12
        first, last = MONTHS[rng.group('a').lower().rstrip('.')], MONTHS[rng.group('b').lower().rstrip('.')]
        return {'kind': 'window', 'lo': _ym(year, first), 'hi': _ym(year, last)}
    if rng and years:
        first, last = MONTHS[rng.group('a').lower().rstrip('.')], MONTHS[rng.group('b').lower().rstrip('.')]
        return {'kind': 'window', 'lo': _ym(years[-1], first), 'hi': _ym(years[-1], last)}
    before = re.search(r'\bbefore (20\d\d)\b', text, re.I)
    if before and not points:
        return {'kind': 'window', 'lo': None, 'hi': _ym(int(before.group(1)) - 1, 12)}
    if not points and years:                   # "in 2026", "this year ... 2026"
        return {'kind': 'window', 'lo': _ym(years[-1], 1) if re.search(r'\bin 20\d\d\b', text, re.I) else None, 'hi': _ym(years[-1], 12)}
    if not points:
        t = TICKER_DATE.search(ticker)
        if t:
            points = [_ym(2000 + int(t.group(1)), MONTHS[t.group(2).lower()])]
        else:
            y = TICKER_YEAR.search(ticker)
            if y:
                year = int(y.group(1)) if len(y.group(1)) == 4 else 2000 + int(y.group(1))
                return {'kind': 'window', 'lo': None, 'hi': _ym(year, 12)}
    if not points:
        return None
    if window:
        return {'kind': 'window', 'lo': None, 'hi': max(points)}
    return {'kind': 'moment', 'lo': max(points), 'hi': max(points)}


def together(a: dict | None, b: dict | None) -> bool:
    """Can two markets be about the same time? An unknown time fits everything."""
    if a is None or b is None:
        return True
    lo = max(x['lo'] for x in (a, b) if x['lo'] is not None) if any(x['lo'] is not None for x in (a, b)) else None
    hi = min(a['hi'], b['hi'])
    return lo is None or lo <= hi


def kalshi_view(k: dict, default_year: int | None = None) -> dict:
    text = ' '.join(x for x in (k['title'], k.get('event_title') or '', k.get('sub') or '') if x)
    return {'subjects': subjects(text), 'scope': scope(text, k['ticker'], '', default_year)}


def poly_view(p: dict, default_year: int | None = None) -> dict:
    text = ' '.join(x for x in (p['question'], p.get('event_title') or '', p.get('label') or '') if x)
    when = scope(text, '', p.get('rules') or '', default_year)
    if when is None and p.get('rules'):        # a title without any time: nothing after the last date its rules name
        last = [_ym(int(m.group('y')), MONTHS[m.group('m').lower().rstrip('.')]) for m in DATE.finditer(p['rules']) if m.group('y')]
        when = {'kind': 'window', 'lo': None, 'hi': max(last)} if last else None
    return {'subjects': subjects(text), 'scope': when}


def common_year(kalshi: list[dict], poly: list[dict]) -> int | None:
    """The year most titles name: the year of a month that neither a title nor its rules give a year."""
    years = Counter(int(y) for text in [k['title'] + ' ' + (k.get('event_title') or '') for k in kalshi]
                    + [p['question'] + ' ' + (p.get('event_title') or '') for p in poly] for y in YEAR.findall(text))
    return years.most_common(1)[0][0] if years else None


def events_for(kalshi: list[dict], poly: list[dict]) -> dict[str, list[str]]:
    """For each Kalshi ticker, the Polymarket events to compare it with, in the order of the events' first market."""
    year = common_year(kalshi, poly)
    views = {p['id']: poly_view(p, year) for p in poly}
    order, by_event = [], {}
    for p in sorted(poly, key=lambda p: p['id']):
        if p['event'] not in by_event:
            order.append(p['event'])
        by_event.setdefault(p['event'], []).append(p)
    out = {}
    for k in kalshi:
        v = kalshi_view(k, year)
        out[k['ticker']] = [e for e in order
                            if any(v['subjects'] & views[p['id']]['subjects'] and together(v['scope'], views[p['id']]['scope'])
                                   for p in by_event[e])]
    return out


def build(kalshi: list[dict], poly: list[dict], pack: int = 20) -> list[dict]:
    """The items of the relations run: one per message. A Kalshi market has as many items as it takes
    to show its events with at most `pack` candidates each ('part' counts them from 1; an event
    larger than `pack` is a message of its own). A Kalshi market without any candidate event has
    no item. The fields are those of items.build, plus the event title of each candidate."""
    chosen = events_for(kalshi, poly)
    by_event: dict[str, list[dict]] = {}
    for p in sorted(poly, key=lambda p: p['id']):
        by_event.setdefault(p['event'], []).append(p)
    items = []
    for k in kalshi:
        parts, cur = [], []
        for e in chosen[k['ticker']]:
            if cur and sum(len(by_event[x]) for x in cur) + len(by_event[e]) > pack:
                parts.append(cur)
                cur = []
            cur.append(e)
        if cur:
            parts.append(cur)
        for n, events in enumerate(parts, 1):
            cands = [{'id': p['id'], 'question': p['question'], 'event': p['event'], 'event_title': p['event_title']}
                     for e in events for p in by_event[e]]
            items.append({'ticker': k['ticker'], 'series': k['series'], 'title': k['title'], 'sub': k['sub'], 'candidates': cands,
                          'event': k['event'], 'event_title': k['event_title'], 'url': k.get('url') or '',
                          'part': n, 'parts': len(parts), 'key': f"{k['ticker']}#{n}", 'events_shown': events})
    return items
