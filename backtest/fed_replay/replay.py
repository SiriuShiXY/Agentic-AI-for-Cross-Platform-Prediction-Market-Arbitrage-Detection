#!/usr/bin/env python3
"""Replay recorded order books and count arbitrage episodes at executable prices.

What is measured
----------------
A hedge is a set of legs (venue, market, outcome), one contract each, that pays at least
`payoff` dollars however the event settles. Every time the recorded ask ladder of a leg changes,
the replay walks the ladders with arbscan.payoff.core, pays the venue fees and looks for the size
q with the highest net profit = payoff * q - cost - fees. The hedge is "in arbitrage" at that
moment if this profit is above `min_profit` (default: above zero).

An episode is a maximal stretch of time in which one hedge stays in arbitrage. Episodes of the
same hedge less than `merge_ms` apart are merged. An episode ends when a book change removes the
profit, when the recording of one of its venues stops (a gap), or when the data ends. The
headline count is the number of episodes that last at least `min_ms`.

The same episode logic runs on naive prices (last trade, or mid) for the comparison count.

Assumptions: both legs fill at the displayed asks with no latency; a book is carried forward
until its next recorded change; durations are lower bounds when an episode ends at a gap or at
the end of the data, and they cannot be finer than the recording interval.

Usage
-----
  python backtest/fed_replay/replay.py run --db kalshi.sqlite --db polymarket.sqlite \\
      --pairs pairs.json --fees fees.json --out out/
  python backtest/fed_replay/replay.py run ... --prices trades.csv --price-label "last trade"

Formats are described in README.md next to this file.
"""
from __future__ import annotations

import argparse
import csv
import heapq
import json
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import reduce
from itertools import groupby
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'demo' / 'backend' / 'src'))
from arbscan.payoff import core  # noqa: E402

D = Decimal
ZERO, ONE = D(0), D(1)
UP, ROW, DOWN = 0, 1, 2                      # order of events that share a timestamp
OPPOSITE = {'YES': 'NO', 'NO': 'YES'}
BINS = (1, 5, 15, 60, 300, 900, 3600)        # duration histogram edges, seconds
Key = tuple                                  # (venue, market_id, outcome)


# ------------------------------------------------------------------ hedges
@dataclass(frozen=True)
class Hedge:
    pair_id: str
    relation: str
    name: str
    legs: tuple                # of Key
    payoff: Decimal = ONE      # the least the legs pay together, per contract of each


def _key(leg, outcome=None) -> Key:
    if isinstance(leg, dict):
        return (str(leg['venue']).upper(), str(leg['market_id']), str(outcome or leg['outcome']).upper())
    venue, market, out = leg
    return (str(venue).upper(), str(market), str(out).upper())


def hedges_from_pairs(pairs: Iterable[dict]) -> list:
    """Turn a pair list into the hedges to watch.

    A pair names two markets, a and b, and how their YES sets relate:
      equivalent  a = b         ->  YES a + NO b,   NO a + YES b
      complement  a = not b     ->  YES a + YES b,  NO a + NO b
      subset      a inside b    ->  NO a + YES b               (pays 1 or 2, never 0)
    Any other relation (one market against a group of buckets, for example) lists its hedges:
      "hedges": [{"legs": [[venue, market_id, outcome], ...], "payoff": 1}]
    """
    combos = {'equivalent': [('YES', 'NO'), ('NO', 'YES')],
              'complement': [('YES', 'YES'), ('NO', 'NO')],
              'subset': [('NO', 'YES')]}
    out = []
    for p in pairs:
        pid, rel = str(p['pair_id']), str(p['relation']).lower()
        if p.get('hedges'):
            specs = [(tuple(_key(leg) for leg in h['legs']), D(str(h.get('payoff', 1)))) for h in p['hedges']]
        elif rel in combos:
            specs = [((_key(p['a'], x), _key(p['b'], y)), ONE) for x, y in combos[rel]]
        else:
            raise ValueError(f'{pid}: relation {rel!r} needs explicit hedges')
        for legs, payoff in specs:
            if len(legs) < 2 or len(set(legs)) != len(legs) or payoff <= 0:
                raise ValueError(f'{pid}: bad hedge {legs}')
            if any(o not in OPPOSITE for _, _, o in legs):
                raise ValueError(f'{pid}: outcome must be YES or NO')
            out.append(Hedge(pid, rel, ' + '.join(f'{o}@{v}:{m}' for v, m, o in legs), legs, payoff))
    seen = [(h.pair_id, h.name) for h in out]
    if len(set(seen)) != len(seen):
        raise ValueError('the same hedge is listed twice')
    return out


# ------------------------------------------------------------------ quotes
def ladder(raw) -> list:
    """[[price, size], ...] in any order -> ascending [(Decimal, Decimal)], empty levels dropped."""
    return core.clean_asks(raw or [], 'asks')[0]


def best_size(ladders, fee_fns, payoff=ONE, min_qty=ZERO) -> Optional[dict]:
    """The best size for buying one contract of every leg; None when no size is worth quoting.

    ladders: per leg, ascending [(price, size)]. fee_fns: per leg, fee(fills) -> Decimal.
    Net profit is checked at every cumulative-depth breakpoint, as arbscan.payoff.core does.
    The result can still be a loss once fees are paid: the caller checks net_profit.
    """
    if any(not lad for lad in ladders):
        return None
    if sum(lad[0][0] for lad in ladders) >= payoff:      # fees only add cost
        return None
    legs = range(len(ladders))
    q_max = min(sum((size for _, size in lad), ZERO) for lad in ladders)
    cuts = set()
    for lad in ladders:
        acc = ZERO
        for _, size in lad:
            acc += size
            if acc > q_max:
                break
            cuts.add(acc)
    if ZERO < min_qty <= q_max:
        cuts.add(min_qty)

    # The ladders are walked once. Between two neighbouring cuts every leg stays inside one level.
    level = [0 for _ in legs]                            # the level the next unit of each leg comes from
    left = [lad[0][1] for lad in ladders]                # units not yet taken at that level
    cost = [ZERO for _ in legs]
    fills = [[] for _ in legs]                           # per leg [[price, taken], ...], one entry per level
    best, prev = None, ZERO
    for q in sorted(cuts):
        # Units beyond `prev` cost at least this much per hedge; once that reaches the payoff,
        # no larger size can do better.
        if sum(ladders[i][level[i]][0] for i in legs) >= payoff:
            break
        step = q - prev
        for i in legs:
            price = ladders[i][level[i]][0]
            if len(fills[i]) == level[i] + 1:
                fills[i][-1][1] += step
            else:
                fills[i].append([price, step])
            cost[i] += price * step
            left[i] -= step
            if left[i] == 0 and level[i] + 1 < len(ladders[i]):
                level[i] += 1
                left[i] = ladders[i][level[i]][1]
        prev = q
        if q < min_qty:
            continue
        taken = [[(price, size) for price, size in fl] for fl in fills]
        fees = [fn(fl) for fn, fl in zip(fee_fns, taken)]
        spent = sum(cost, ZERO)
        net = payoff * q - spent - sum(fees, ZERO)
        if best is None or net > best['net_profit']:
            best = {'q': q, 'net_profit': net, 'outlay': spent + sum(fees, ZERO),
                    'gross_profit': payoff * q - spent,
                    'avg_prices': [c / q for c in cost], 'fees': fees,
                    'levels_used': [len(fl) for fl in taken], 'fills': taken}
    return best


UNREADABLE = (ValueError, TypeError, IndexError, KeyError, ArithmeticError)     # core.DataError is a ValueError


def glance(raw: str):
    """(levels as parsed JSON, best ask as a float or None when there is nothing to buy).

    A quick look in floats, so that a book far from any arbitrage never reaches the exact Decimal
    arithmetic. It applies the checks of core.clean_asks (price in 0..1, size not negative) and
    raises one of UNREADABLE when they fail."""
    levels, best = json.loads(raw), None
    for lv in levels:
        price, size = float(lv[0]), float(lv[1])
        if not 0 <= price <= 1 or not size >= 0:         # also catches NaN
            raise ValueError('price outside 0..1 or negative size')
        if size > 0 and (best is None or price < best):
            best = price
    return levels, best


def executable_quote(fee_fns: dict, *, min_profit=ZERO, min_qty=ZERO, keep_levels: int = 5,
                     quick_look: bool = True) -> Callable:
    """quote(hedge, values) for ask ladders. fee_fns maps each leg key to its fee function.

    A value is a ladder [[price, size], ...] or its JSON text. Text is looked at in floats first:
    when the best asks of the legs add up to more than the payoff (by more than 1e-9) there is no
    arbitrage and nothing else is computed. quick_look=False skips that shortcut; the answers are
    the same. A book that cannot be read is counted in quote.unreadable and treated as empty.
    Each quote keeps the first keep_levels levels of every leg's ladder, for the case write-up.
    """
    cache: dict = {}                                     # ladder text -> [best ask as float, exact ladder, parsed JSON]

    def exact(levels):
        try:
            return ladder(levels)
        except UNREADABLE:
            quote.unreadable += 1                        # no book: nothing can be bought on this leg
            return []

    def look(raw):
        if not isinstance(raw, str):
            lad = exact(raw)
            return [float(lad[0][0]) if lad else None, lad, None]
        entry = cache.get(raw)
        if entry is None:
            if len(cache) > 4096:                        # only the current book of each leg is asked for again
                cache.clear()
            try:
                levels, best = glance(raw)
                entry = [best, None, levels]
            except UNREADABLE:
                quote.unreadable += 1
                entry = [None, [], None]
            cache[raw] = entry
        return entry

    def quote(h: Hedge, values: list) -> Optional[dict]:
        entries = [look(v) for v in values]
        if any(e[0] is None for e in entries):           # an empty or unreadable book on some leg
            return None
        if quick_look and sum(e[0] for e in entries) > float(h.payoff) + 1e-9:
            return None
        for e in entries:
            if e[1] is None:
                e[1] = exact(e[2])
        ladders = [e[1] for e in entries]
        q = best_size(ladders, [fee_fns[k] for k in h.legs], h.payoff, min_qty)
        if q is None or q['net_profit'] <= min_profit:
            return None
        q['ladders'] = [lad[:keep_levels] for lad in ladders]
        return q

    quote.unreadable = 0                                 # books that could not be read (each distinct text once per cache fill)
    return quote


def naive_quote(fee_fns: dict, *, min_profit=ZERO) -> Callable:
    """quote(hedge, values) for single prices (last trade or mid), for one contract of each leg.

    The edge is payoff - sum(prices) - sum(fees on one contract), with fees not rounded up, which
    is how a scanner that ignores depth would compute it.
    """
    def quote(h: Hedge, values: list) -> Optional[dict]:
        prices = [core.to_dec(v, 'price') for v in values]
        fees = [fee_fns[k]([(p, ONE)]) for k, p in zip(h.legs, prices)]
        net = h.payoff - sum(prices, ZERO) - sum(fees, ZERO)
        if net <= min_profit:
            return None
        return {'q': ONE, 'net_profit': net, 'outlay': sum(prices, ZERO) + sum(fees, ZERO),
                'gross_profit': h.payoff - sum(prices, ZERO), 'avg_prices': prices, 'fees': fees,
                'levels_used': [1] * len(prices)}
    return quote


def fee_functions(fees: dict, hedges, *, rounded=True) -> dict:
    """Fee function per leg key.

    fees: {"KALSHI": {"type": "quadratic", "params": {...}}, "POLYMARKET": {"type": "none"},
           "markets": {"POLYMARKET:<market_id>": {...}}}   a market entry wins over its venue.
    A venue without a fee entry is an error: unknown fees are never treated as zero.
    rounded=False drops the round-up-to-the-cent step (used for the naive per-contract edge).
    """
    per_market = fees.get('markets') or {}
    out = {}
    for h in hedges:
        for venue, market, outcome in h.legs:
            spec = per_market.get(f'{venue}:{market}') or fees.get(venue)
            if spec is None:
                raise core.DataError(f'no fee entry for {venue} (market {market})')
            if not rounded and core.FEE_TYPE_ALIASES.get(spec.get('type')) == 'quadratic':
                spec = {**spec, 'params': {**(spec.get('params') or {}), 'rounding': 'none'}}
            out[(venue, market, outcome)] = core.make_fee_fn(spec)
    return out


# ------------------------------------------------------------------ episodes
@dataclass
class Episode:
    hedge: Hedge
    start_ms: int
    first: dict                 # quote when the episode opened
    best: dict                  # quote with the highest net profit seen during the episode
    best_ms: int
    end_ms: Optional[int] = None
    end_reason: str = ''        # book_change | feed_gap | data_end
    n_quotes: int = 1
    n_merged: int = 1

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


def run(events: Iterable, hedges: list, quote: Callable, *, gated: Iterable = ()) -> list:
    """Find the episodes of every hedge.

    events, sorted by time: (ts_ms, UP, venue, None)      the venue is being recorded from ts on
                            (ts_ms, DOWN, venue, reason)  ... and no longer after ts
                            (ts_ms, ROW, key, value)      the value of one leg from ts on
    gated: venues that send UP / DOWN events. Any other venue counts as recorded throughout.
    quote(hedge, values) returns a dict with net_profit when the hedge is in arbitrage, else None.
    """
    by_key, by_venue = defaultdict(list), defaultdict(list)
    for i, h in enumerate(hedges):
        for key in set(h.legs):
            by_key[key].append(i)
        for venue in {k[0] for k in h.legs}:
            by_venue[venue].append(i)
    gated = set(gated)
    alive = {v: v not in gated for v in by_venue}
    values: dict = {}
    open_eps: dict = {}
    done: list = []
    last_ts = None

    def close(i, ts, reason):
        ep = open_eps.pop(i)
        ep.end_ms, ep.end_reason = ts, reason
        done.append(ep)

    for ts, group in groupby(events, key=lambda e: e[0]):
        if last_ts is not None and ts < last_ts:
            raise ValueError(f'events are not sorted by time: {ts} after {last_ts}')
        last_ts = ts
        group = sorted(group, key=lambda e: e[1])
        touched = set()
        for _, kind, a, b in group:
            if kind == UP:
                if a in alive:
                    alive[a] = True
                    touched.update(by_venue[a])
            elif kind == ROW:
                if a in by_key:
                    values[a] = b
                    touched.update(by_key[a])
        for i in sorted(touched):
            h = hedges[i]
            if not all(alive[k[0]] for k in h.legs) or any(k not in values for k in h.legs):
                continue
            q = quote(h, [values[k] for k in h.legs])
            ep = open_eps.get(i)
            if q is None:
                if ep is not None:
                    close(i, ts, 'book_change')
            elif ep is None:
                open_eps[i] = Episode(h, ts, q, q, ts)
            else:
                ep.n_quotes += 1
                if q['net_profit'] > ep.best['net_profit']:
                    ep.best, ep.best_ms = q, ts
        for _, kind, a, b in group:
            if kind == DOWN and a in alive:
                alive[a] = False
                for i in by_venue[a]:
                    if i in open_eps:
                        close(i, ts, b or 'feed_gap')
    for i in list(open_eps):
        close(i, last_ts, 'data_end')
    return done


def merge(episodes: list, merge_ms: int = 1000) -> list:
    """Join episodes of the same hedge that are less than merge_ms apart."""
    groups = defaultdict(list)
    for e in episodes:
        groups[(e.hedge.pair_id, e.hedge.name)].append(e)
    out = []
    for eps in groups.values():
        eps.sort(key=lambda e: e.start_ms)
        cur = eps[0]
        for e in eps[1:]:
            if cur.end_reason == 'book_change' and e.start_ms - cur.end_ms < merge_ms:
                better = e.best['net_profit'] > cur.best['net_profit']
                cur = Episode(cur.hedge, cur.start_ms, cur.first, e.best if better else cur.best,
                              e.best_ms if better else cur.best_ms, e.end_ms, e.end_reason,
                              cur.n_quotes + e.n_quotes, cur.n_merged + e.n_merged)
            else:
                out.append(cur)
                cur = e
        out.append(cur)
    return sorted(out, key=lambda e: (e.start_ms, e.hedge.pair_id, e.hedge.name))


# ------------------------------------------------------------------ summary and output
def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _quantile(xs: list, q: float) -> Optional[float]:
    if not xs:
        return None
    xs = sorted(xs)
    pos = (len(xs) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def _median(xs: list) -> Optional[float]:
    return float(statistics.median(xs)) if xs else None


def histogram(seconds: list) -> dict:
    labels = [f'{a}-{b}s' for a, b in zip(BINS, BINS[1:])] + [f'{BINS[-1]}s+']
    counts = dict.fromkeys(labels, 0)
    for s in seconds:
        for a, b, label in zip(BINS, BINS[1:] + (float('inf'),), labels):
            if a <= s < b:
                counts[label] += 1
                break
    return counts


def summarize(episodes: list, *, min_ms: int = 1000) -> dict:
    """Counts and medians. Everything except n_all and n_shorter is about episodes >= min_ms."""
    head = [e for e in episodes if e.duration_ms >= min_ms]
    secs = [e.duration_ms / 1000 for e in head]

    def count(key):
        out = defaultdict(int)
        for e in head:
            out[key(e)] += 1
        return dict(sorted(out.items()))

    def per_contract(q):
        return float(q['net_profit'] / q['q'] * 100)

    return {
        'min_duration_s': min_ms / 1000,
        'n_all': len(episodes),
        'n_shorter': len(episodes) - len(head),
        'n': len(head),
        'n_open_at_gap_or_end': sum(e.end_reason != 'book_change' for e in head),
        'by_relation': count(lambda e: e.hedge.relation),
        'by_pair': count(lambda e: e.hedge.pair_id),
        'by_end_reason': count(lambda e: e.end_reason),
        'per_utc_day': count(lambda e: _iso(e.start_ms)[:10]),
        'duration_s': {name: _quantile(secs, q) for name, q in
                       (('p10', .1), ('p25', .25), ('median', .5), ('p75', .75), ('p90', .9), ('max', 1))},
        'duration_histogram': histogram(secs),
        'median_net_cents_per_contract_at_start': _median([per_contract(e.first) for e in head]),
        'median_net_cents_per_contract_at_best': _median([per_contract(e.best) for e in head]),
        'median_size_contracts_at_start': _median([float(e.first['q']) for e in head]),
        'median_outlay_usd_at_start': _median([float(e.first['outlay']) for e in head]),
        'median_outlay_usd_at_best': _median([float(e.best['outlay']) for e in head]),
        'median_net_profit_usd_at_start': _median([float(e.first['net_profit']) for e in head]),
        'median_net_profit_usd_at_best': _median([float(e.best['net_profit']) for e in head]),
        'n_best_net_profit_at_least_1_usd': sum(e.best['net_profit'] >= 1 for e in head),
    }


FIELDS = ['pair_id', 'relation', 'hedge', 'start_utc', 'end_utc', 'start_ms', 'end_ms', 'duration_s',
          'end_reason', 'n_quotes', 'n_merged', 'best_utc']
QUOTE_FIELDS = ['q', 'net_profit', 'net_cents_per_contract', 'outlay', 'gross_profit', 'avg_prices', 'fees', 'levels_used']


def _num(x) -> str:
    """A Decimal as plain text: at most 6 decimals, no trailing zeros, no exponent."""
    return format(D(x).quantize(D('0.000001')).normalize(), 'f')


def write_csv(path, episodes: list) -> None:
    def flat(prefix, q):
        return {f'{prefix}_q': _num(q['q']), f'{prefix}_net_profit': _num(q['net_profit']),
                f'{prefix}_net_cents_per_contract': _num(q['net_profit'] / q['q'] * 100),
                f'{prefix}_outlay': _num(q['outlay']), f'{prefix}_gross_profit': _num(q['gross_profit']),
                f'{prefix}_avg_prices': '|'.join(_num(x) for x in q['avg_prices']),
                f'{prefix}_fees': '|'.join(_num(x) for x in q['fees']),
                f'{prefix}_levels_used': '|'.join(str(x) for x in q['levels_used'])}
    cols = FIELDS + [f'{p}_{f}' for p in ('first', 'best') for f in QUOTE_FIELDS]
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for e in episodes:
            w.writerow({'pair_id': e.hedge.pair_id, 'relation': e.hedge.relation, 'hedge': e.hedge.name,
                        'start_utc': _iso(e.start_ms), 'end_utc': _iso(e.end_ms), 'start_ms': e.start_ms,
                        'end_ms': e.end_ms, 'duration_s': e.duration_ms / 1000, 'end_reason': e.end_reason,
                        'n_quotes': e.n_quotes, 'n_merged': e.n_merged, 'best_utc': _iso(e.best_ms),
                        **flat('first', e.first), **flat('best', e.best)})


def cases(episodes: list, *, top: int = 5, min_ms: int = 1000) -> list:
    """The episodes with the highest net profit, with the books they were taken from."""
    head = sorted((e for e in episodes if e.duration_ms >= min_ms), key=lambda e: -e.best['net_profit'])[:top]
    out = []
    for e in head:
        q = e.best
        legs = []
        for n, (venue, market, outcome) in enumerate(e.hedge.legs):
            fills = q.get('fills', [[]] * len(e.hedge.legs))[n]
            legs.append({'venue': venue, 'market_id': market, 'outcome': outcome,
                         'avg_price': _num(q['avg_prices'][n]), 'fee': _num(q['fees'][n]),
                         'cost': _num(sum((p * s for p, s in fills), ZERO)),
                         'levels_taken': [[_num(p), _num(s)] for p, s in fills],
                         'asks_shown': [[_num(p), _num(s)] for p, s in q.get('ladders', [[]] * len(e.hedge.legs))[n]]})
        out.append({'pair_id': e.hedge.pair_id, 'relation': e.hedge.relation, 'hedge': e.hedge.name,
                    'payoff_per_contract': _num(e.hedge.payoff),
                    'start_utc': _iso(e.start_ms), 'end_utc': _iso(e.end_ms), 'duration_s': e.duration_ms / 1000,
                    'end_reason': e.end_reason, 'at_utc': _iso(e.best_ms), 'size': _num(q['q']),
                    'net_profit': _num(q['net_profit']), 'net_cents_per_contract': _num(q['net_profit'] / q['q'] * 100),
                    'outlay': _num(q['outlay']), 'gross_profit': _num(q['gross_profit']), 'legs': legs})
    return out


# ------------------------------------------------------------------ inputs
def union(spans: Iterable) -> list:
    """Overlapping or touching (start, end) stretches joined, sorted."""
    out: list = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def overlap(a: Iterable, b: Iterable) -> list:
    """The stretches that lie in both lists of (start, end) stretches."""
    a, b, out, i, j = union(a), union(b), [], 0, 0
    while i < len(a) and j < len(b):
        start, end = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if start < end:
            out.append((start, end))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def alive_events(intervals: dict) -> Iterator:
    """{venue: [(start_ms, end_ms), ...]} -> UP / DOWN events. The last DOWN of a venue is its data end."""
    for venue, spans in intervals.items():
        spans = union(spans)
        for n, (start, end) in enumerate(spans):
            yield (start, UP, venue, None)
            yield (end, DOWN, venue, 'data_end' if n == len(spans) - 1 else 'feed_gap')


def spans_from_times(times: Iterable, max_gap_ms: int) -> list:
    """Sorted observation times -> [(start, end)] stretches with no silence longer than max_gap_ms."""
    spans, start, prev = [], None, None
    for t in times:
        if start is None:
            start = t
        elif t - prev > max_gap_ms:
            spans.append((start, prev))
            start = t
        prev = t
    if start is not None:
        spans.append((start, prev))
    return spans


def read_ticks_db(path, keys, *, max_gap_ms: int = 60000, ts_col: str = 'recv_ts_ms'):
    """Read one recorder database in the team's orderbook_ticks layout (collectors/kalshi/docs/live_schema.md).

    Returns (rows, intervals, info): rows is a time-sorted iterator of ROW events for the wanted
    keys; intervals says when each venue in the file was being recorded. For a polled source that
    comes from poll_rounds (rounds without an error). A push feed has no rounds: any row of any of
    its markets shows that the recorder was alive, so it counts as recorded from one row to the
    next unless they are more than max_gap_ms apart. Without this, the last book before an outage
    would be carried through it and could look like an arbitrage against the venue that kept moving.
    """
    if ts_col not in ('recv_ts_ms', 'source_ts_ms', 'round_ts_ms'):
        raise ValueError('ts_col must be recv_ts_ms, source_ts_ms or round_ts_ms')
    con = sqlite3.connect(f'file:{Path(path).resolve()}?mode=ro', uri=True)
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    venues = dict(con.execute('select source, max(venue) from orderbook_ticks group by source').fetchall())
    intervals, info = {}, {'path': str(path), 'venues': sorted(set(venues.values())), 'gaps_from': {}}
    for source, venue in venues.items():
        times = []
        if 'poll_rounds' in tables:
            times = [r[0] for r in con.execute(
                'select finished_ms from poll_rounds where source = ? and error is null order by finished_ms', (source,))]
        if times:
            spans, origin = spans_from_times(times, max_gap_ms), 'poll_rounds'
            steps = [b - a for a, b in zip(times, times[1:])]
            info.setdefault('median_round_interval_ms', {})[venue] = _median(steps)
        else:
            seen = con.execute(f'select distinct {ts_col} from orderbook_ticks where source = ? and {ts_col} is not null '
                               f'order by 1', (source,))
            spans, origin = spans_from_times((r[0] for r in seen), max_gap_ms), 'rows of any market'
        intervals.setdefault(venue, []).extend(spans)
        info['gaps_from'][venue] = origin
    if 'feed_events' in tables:                 # the recorder's own log, shown so that outages can be cross-checked
        info['feed_events'] = {}
        for source, event, n in con.execute('select source, event, count(*) from feed_events group by 1, 2'):
            info['feed_events'].setdefault(source, {})[event] = n
    wanted = defaultdict(set)
    for venue, market, outcome in keys:
        if venue in intervals:
            wanted[venue].add(market)
    info['markets_recorded'] = dict(con.execute('select venue, count(distinct market_id) from orderbook_ticks group by venue').fetchall())

    indexed = any([r[0] for r in con.execute('select name from pragma_index_info(?) order by seqno', (name,))][:3]
                  == ['market_id', 'outcome', ts_col]
                  for name in [r[1] for r in con.execute("pragma index_list('orderbook_ticks')")])
    info['read'] = 'one index scan per book, merged by time' if indexed else 'one query sorted by time'

    def one_book(venue, market, outcome):       # the recorder's (market_id, outcome, time) index gives these in order
        cur = con.cursor()
        cur.execute(f'select {ts_col}, asks from orderbook_ticks where market_id = ? and outcome = ? and venue = ? '
                    f'and {ts_col} is not null order by {ts_col}, id', (market, outcome, venue))
        for ts, asks in cur:
            yield (ts, ROW, (venue, market, outcome), asks)

    def rows():
        if indexed:                             # nothing is sorted, so the first row arrives at once on a large file
            yield from heapq.merge(*(one_book(*k) for k in sorted(keys) if k[0] in intervals), key=lambda e: e[0])
            return
        for venue, markets in wanted.items():
            con.execute('create temp table if not exists wanted(venue text, market_id text)')
            con.executemany('insert into wanted values (?, ?)', [(venue, m) for m in sorted(markets)])
        cur = con.execute(f'select t.{ts_col}, t.venue, t.market_id, t.outcome, t.asks from orderbook_ticks t '
                          f'join wanted w on w.venue = t.venue and w.market_id = t.market_id '
                          f'where t.{ts_col} is not null order by t.{ts_col}, t.id')
        for ts, venue, market, outcome, asks in cur:
            yield (ts, ROW, (venue, market, outcome), asks)

    return rows(), intervals, info


def read_prices_csv(path, keys, *, derive_opposite: bool = True) -> list:
    """ts_ms,venue,market_id,outcome,price -> time-sorted ROW events.

    With derive_opposite, a print on one outcome also sets the other outcome to 1 - price, so the
    price of a market is its most recent print on either side.
    """
    wanted = {(v, m) for v, m, _ in keys}
    out = []
    with open(path, newline='', encoding='utf-8') as fh:
        for r in csv.DictReader(fh):
            venue, market, outcome = r['venue'].upper(), r['market_id'], r['outcome'].upper()
            if (venue, market) not in wanted:
                continue
            ts, price = int(r['ts_ms']), D(r['price'])
            out.append((ts, ROW, (venue, market, outcome), price))
            if derive_opposite:
                out.append((ts, ROW, (venue, market, OPPOSITE[outcome]), ONE - price))
    out.sort(key=lambda e: e[0])
    return out


def update_stats(rows: Iterable, sink: dict) -> Iterator:
    """Pass time-sorted rows through while counting, per venue, the gaps between the times at which
    any watched book changed: sink[venue][gap_ms] += 1. Only the counts are kept, not the times."""
    last: dict = {}
    for e in rows:
        venue, ts = e[2][0], e[0]
        if venue in last and ts != last[venue]:
            sink[venue][ts - last[venue]] += 1
        else:
            sink[venue]                         # a venue with one change time still gets an entry
        last[venue] = ts
        yield e


def _median_of_counts(counts: dict) -> Optional[float]:
    """Median of a multiset given as {value: how often}."""
    n, seen, middle = sum(counts.values()), 0, []
    for value in sorted(counts):
        middle += [value for k in ((n - 1) // 2, n // 2) if seen <= k < seen + counts[value]]
        seen += counts[value]
    return sum(middle) / 2 if middle else None


# ------------------------------------------------------------------ CLI
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--db', action='append', required=True, help='recorder database (orderbook_ticks layout); repeat per file')
    r.add_argument('--pairs', required=True)
    r.add_argument('--fees', required=True)
    r.add_argument('--out', required=True)
    r.add_argument('--prices', help='CSV ts_ms,venue,market_id,outcome,price for the naive comparison')
    r.add_argument('--price-label', default='last trade')
    r.add_argument('--no-derive-opposite', action='store_true')
    r.add_argument('--ts-col', default='recv_ts_ms')
    r.add_argument('--max-gap-ms', type=int, default=60000)
    r.add_argument('--merge-ms', type=int, default=1000)
    r.add_argument('--min-ms', type=int, default=1000)
    r.add_argument('--min-profit', default='0')
    r.add_argument('--min-qty', default='0')
    r.add_argument('--top', type=int, default=5, help='how many of the most profitable episodes to write up in cases.json')
    a = ap.parse_args(argv)

    pairs = json.loads(Path(a.pairs).read_text(encoding='utf-8'))
    pairs = pairs['pairs'] if isinstance(pairs, dict) else pairs
    fees = json.loads(Path(a.fees).read_text(encoding='utf-8'))
    hedges = hedges_from_pairs(pairs)
    keys = {k for h in hedges for k in h.legs}
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    streams, intervals, sources = [], defaultdict(list), []
    for path in a.db:
        rows, spans, info = read_ticks_db(path, keys, max_gap_ms=a.max_gap_ms, ts_col=a.ts_col)
        streams.append(rows)
        sources.append(info)
        for venue, s in spans.items():
            intervals[venue].extend(s)
    missing = {k[0] for k in keys} - set(intervals)
    if missing:
        raise SystemExit(f'no database holds venue(s) {sorted(missing)}')
    change_gaps = defaultdict(Counter)
    books = update_stats(heapq.merge(*streams, key=lambda e: e[0]), change_gaps)
    events = heapq.merge(books, sorted(alive_events(intervals), key=lambda e: e[0]), key=lambda e: e[0])
    quote = executable_quote(fee_functions(fees, hedges), min_profit=D(a.min_profit), min_qty=D(a.min_qty))
    episodes = merge(run(events, hedges, quote, gated=intervals), a.merge_ms)
    write_csv(out / 'episodes_executable.csv', episodes)
    (out / 'cases.json').write_text(json.dumps(cases(episodes, top=a.top, min_ms=a.min_ms), indent=1), encoding='utf-8')

    summary = {
        'what': 'arbitrage episodes at executable asks, net of fees',
        'settings': {'merge_ms': a.merge_ms, 'min_ms': a.min_ms, 'max_gap_ms': a.max_gap_ms, 'min_profit': a.min_profit,
                     'min_qty': a.min_qty, 'ts_col': a.ts_col, 'fees': fees},
        'pairs': len(pairs), 'hedges': len(hedges),
        'markets_in_pairs': {v: len({m for vv, m, _ in keys if vv == v}) for v in sorted({k[0] for k in keys})},
        'sources': sources,
        'recorded_utc': {v: [[_iso(s), _iso(e)] for s, e in union(spans)] for v, spans in intervals.items()},
        'hours_recorded': {**{v: round(sum(e - s for s, e in union(spans)) / 3.6e6, 3) for v, spans in intervals.items()},
                           'all venues at once': round(sum(e - s for s, e in reduce(overlap, intervals.values())) / 3.6e6, 3)},
        'window_utc': [_iso(max(min(s for s, _ in sp) for sp in intervals.values())),
                       _iso(min(max(e for _, e in sp) for sp in intervals.values()))],
        'median_ms_between_watched_book_changes': {v: _median_of_counts(c) for v, c in change_gaps.items()},
        'unreadable_books': quote.unreadable,
        'executable': summarize(episodes, min_ms=a.min_ms),
    }
    if a.prices:
        price_rows = read_prices_csv(a.prices, keys, derive_opposite=not a.no_derive_opposite)
        events = heapq.merge(price_rows, sorted(alive_events(intervals), key=lambda e: e[0]), key=lambda e: e[0])
        naive = merge(run(events, hedges, naive_quote(fee_functions(fees, hedges, rounded=False), min_profit=D(a.min_profit)),
                          gated=intervals), a.merge_ms)
        write_csv(out / 'episodes_naive.csv', naive)
        summary['naive'] = {'prices': a.price_label, 'rows': len(price_rows), **summarize(naive, min_ms=a.min_ms)}
    (out / 'summary.json').write_text(json.dumps(summary, indent=1, default=str), encoding='utf-8')
    ex = summary['executable']
    print(f"{ex['n']} episodes of at least {a.min_ms / 1000:g} s at executable asks "
          f"({ex['n_all']} before the duration filter); written to {out}")
    if a.prices:
        print(f"{summary['naive']['n']} episodes at {a.price_label} prices")


if __name__ == '__main__':
    main()
