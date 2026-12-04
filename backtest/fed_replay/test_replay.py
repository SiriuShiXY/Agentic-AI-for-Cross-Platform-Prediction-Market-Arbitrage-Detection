"""Tests for the replay. Synthetic books only, except one check on the Kalshi sample in the repo."""
import csv
import heapq
import json
import sqlite3
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay as R  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
K, P = 'KALSHI', 'POLYMARKET'
NO_FEES = {K: {'type': 'none'}, P: {'type': 'none'}}
KALSHI_FEE = {K: {'type': 'quadratic', 'params': {'multiplier': 1}}, P: {'type': 'none'}}
PAIR = [{'pair_id': 'cut', 'relation': 'equivalent', 'a': {'venue': K, 'market_id': 'k'}, 'b': {'venue': P, 'market_id': 'p'}}]
YES_NO = 'YES@KALSHI:k + NO@POLYMARKET:p'


def book(ts, venue, market, outcome, *levels):
    return (ts, R.ROW, (venue, market, outcome), [list(lv) for lv in levels])


def episodes(events, pairs=PAIR, fees=NO_FEES, intervals=None, merge_ms=1000, **kw):
    hedges = R.hedges_from_pairs(pairs)
    events = sorted(list(events) + list(R.alive_events(intervals or {})), key=lambda e: e[0])
    quote = R.executable_quote(R.fee_functions(fees, hedges), **kw)
    return R.merge(R.run(events, hedges, quote, gated=intervals or {}), merge_ms)


# ---------------------------------------------------------------- hedges
def test_relations_give_the_right_legs():
    def names(relation):
        return [h.name for h in R.hedges_from_pairs([{**PAIR[0], 'relation': relation}])]
    assert names('equivalent') == [YES_NO, 'NO@KALSHI:k + YES@POLYMARKET:p']
    assert names('complement') == ['YES@KALSHI:k + YES@POLYMARKET:p', 'NO@KALSHI:k + NO@POLYMARKET:p']
    assert names('subset') == ['NO@KALSHI:k + YES@POLYMARKET:p']        # a inside b: one direction only


def test_group_hedges_are_listed_explicitly():
    group = {'pair_id': 'g', 'relation': 'group',
             'hedges': [{'legs': [[K, 'k', 'NO'], [P, 'p1', 'YES'], [P, 'p2', 'YES']], 'payoff': 1}]}
    (h,) = R.hedges_from_pairs([group])
    assert len(h.legs) == 3 and h.payoff == 1
    with pytest.raises(ValueError):
        R.hedges_from_pairs([{'pair_id': 'g', 'relation': 'group', 'a': {}, 'b': {}}])
    with pytest.raises(ValueError):
        R.hedges_from_pairs(PAIR + PAIR)


# ---------------------------------------------------------------- sizing, by hand
A = [['0.40', '100'], ['0.45', '100']]
B = [['0.50', '150'], ['0.56', '100']]


def size(a, b, fees=NO_FEES, **kw):
    hedges = R.hedges_from_pairs(PAIR)
    fns = R.fee_functions(fees, hedges)
    return R.best_size([R.ladder(a), R.ladder(b)], [fns[k] for k in hedges[0].legs], **kw)


def test_size_stops_where_the_next_unit_costs_more_than_it_pays():
    # first 100 pairs cost 0.90, the next 50 cost 0.95, after that 1.01
    q = size(A, B)
    assert (q['q'], q['net_profit'], q['outlay']) == (D(150), D('12.50'), D('137.50'))
    assert q['avg_prices'][1] == D('0.50') and q['levels_used'] == [2, 1]


def test_kalshi_fee_is_charged_on_the_walked_prices_and_rounded_up():
    # 0.07 * (100 * 0.40 * 0.60 + 50 * 0.45 * 0.55) = 2.54625 -> 2.55
    q = size(A, B, KALSHI_FEE)
    assert q['fees'] == [D('2.55'), D(0)] and q['net_profit'] == D('9.95')


def test_fees_can_remove_a_thin_edge():
    # 10 pairs at 0.49 + 0.50: 0.10 before fees, Kalshi fee 0.07 * 10 * 0.49 * 0.51 = 0.17493 -> 0.18
    assert size([['0.49', '10']], [['0.50', '10']], KALSHI_FEE)['net_profit'] == D('-0.08')
    assert episodes([book(0, K, 'k', 'YES', ['0.49', '10']), book(0, P, 'p', 'NO', ['0.50', '10'])], fees=KALSHI_FEE) == []


def test_no_quote_without_depth_or_edge():
    assert size([], B) is None
    assert size([['0.50', '10']], [['0.50', '10']]) is None
    assert size(A, B, min_qty=D(500)) is None
    assert size(A, B, min_qty=D(120))['q'] == D(150)


def test_early_stop_never_misses_the_best_breakpoint():
    import random
    rng = random.Random(4011)
    hedges = R.hedges_from_pairs(PAIR)
    for fees in (NO_FEES, KALSHI_FEE, {K: KALSHI_FEE[K], P: {'type': 'polymarket', 'params': {'rate': '0.05', 'exponent': 1}}}):
        fns = [R.fee_functions(fees, hedges)[k] for k in hedges[0].legs]
        for _ in range(300):
            lads = []
            for _leg in range(2):
                price, levels = rng.randint(20, 55), []
                for _lv in range(rng.randint(1, 6)):
                    levels.append([str(D(price) / 100), str(rng.randint(1, 400))])
                    price += rng.randint(1, 6)
                lads.append(R.ladder(levels))
            got = R.best_size(lads, fns)
            # exhaustive: every cumulative-depth breakpoint up to the thinner leg
            depth = min(sum(sz for _, sz in lad) for lad in lads)
            cuts, best = set(), None
            for lad in lads:
                acc = D(0)
                for _, sz in lad:
                    acc += sz
                    if acc <= depth:
                        cuts.add(acc)
            for q in sorted(cuts | {depth}):
                walks = [R.core.walk_book(lad, q) for lad in lads]
                net = q - sum(w.cost for w in walks) - sum(fn(w.fills) for fn, w in zip(fns, walks))
                if best is None or net > best:
                    best = net
            if lads[0][0][0] + lads[1][0][0] >= 1:
                assert got is None
            elif best > 0:
                assert got is not None and got['net_profit'] == best
            else:
                assert got is None or got['net_profit'] <= 0


def _walk_from_scratch(ladders, fee_fns, payoff=D(1), min_qty=D(0)):
    """The sizing rule written the slow, obvious way: every breakpoint is walked from the top of the book."""
    if any(not lad for lad in ladders) or sum(lad[0][0] for lad in ladders) >= payoff:
        return None
    cums = [[sum((s for _, s in lad[:n + 1]), D(0)) for n in range(len(lad))] for lad in ladders]
    q_max = min(c[-1] for c in cums)
    cuts = {c for cum in cums for c in cum if c <= q_max} | ({min_qty} if 0 < min_qty <= q_max else set())
    next_price = lambda i, taken: next(price for (price, _), c in zip(ladders[i], cums[i]) if c > taken)
    best, prev = None, D(0)
    for q in sorted(cuts):
        if sum(next_price(i, prev) for i in range(len(ladders))) >= payoff:
            break
        prev = q
        if q < min_qty:
            continue
        walks = [R.core.walk_book(lad, q) for lad in ladders]
        fees = [fn(w.fills) for fn, w in zip(fee_fns, walks)]
        cost = sum((w.cost for w in walks), D(0))
        net = payoff * q - cost - sum(fees, D(0))
        if best is None or net > best['net_profit']:
            best = {'q': q, 'net_profit': net, 'outlay': cost + sum(fees, D(0)), 'gross_profit': payoff * q - cost,
                    'avg_prices': [w.cost / q for w in walks], 'fees': fees,
                    'levels_used': [len(w.fills) for w in walks], 'fills': [w.fills for w in walks]}
    return best


def test_single_walk_gives_exactly_what_walking_from_scratch_gives():
    import random
    rng = random.Random(2026)
    group = [{'pair_id': 'g', 'relation': 'group', 'hedges': [{'legs': [[K, 'k', 'NO'], [P, 'p1', 'YES'], [P, 'p2', 'YES']], 'payoff': 1}]}]
    poly = {'type': 'polymarket', 'params': {'rate': '0.05', 'exponent': 1}}
    seen = {'quotes': 0, 'none': 0, 'deep': 0}
    for pairs, payoffs in ((PAIR, (D(1),)), (group, (D(1), D(2)))):
        hedge = R.hedges_from_pairs(pairs)[0]
        for fees in (NO_FEES, KALSHI_FEE, {K: KALSHI_FEE[K], P: poly}):
            fns = [R.fee_functions(fees, [hedge])[k] for k in hedge.legs]
            for _ in range(250):
                lads = []
                for _leg in hedge.legs:
                    price, levels = rng.randint(5, 45), []
                    for _lv in range(rng.randint(1, 12)):
                        levels.append([str(D(price) / 100), rng.choice(['7', '25.50', '100', '100.00', '333'])])   # repeated sizes: shared breakpoints
                        price += rng.randint(0, 5)                                                              # and repeated prices
                    lads.append(R.ladder(levels))
                for payoff in payoffs:
                    for min_qty in (D(0), D(60), D('112.5')):
                        got, want = R.best_size(lads, fns, payoff, min_qty), _walk_from_scratch(lads, fns, payoff, min_qty)
                        assert got == want
                        seen['none' if got is None else 'quotes'] += 1
                        seen['deep'] += bool(got and max(got['levels_used']) >= 4)
    assert seen['quotes'] > 1000 and seen['none'] > 100 and seen['deep'] > 100


def test_the_quick_look_in_floats_never_changes_an_answer():
    import random
    rng = random.Random(99)
    group = [{'pair_id': 'g', 'relation': 'group', 'hedges': [{'legs': [[K, 'k', 'NO'], [P, 'p1', 'YES'], [P, 'p2', 'YES']], 'payoff': 2}]}]
    opened = 0
    for pairs in (PAIR, group):
        hedge = R.hedges_from_pairs(pairs)[0]
        for fees in (NO_FEES, KALSHI_FEE):
            fns = R.fee_functions(fees, [hedge])
            quick, slow = R.executable_quote(fns), R.executable_quote(fns, quick_look=False)
            for _ in range(1500):
                # best asks that add up to the payoff, or miss it by a hair on either side
                first = [rng.randint(1, 9000) for _ in hedge.legs[:-1]]
                total = int(hedge.payoff) * 10000 + rng.choice([-30, -1, 0, 0, 1, 30])
                first.append(total - sum(first))
                if not all(0 < x < 10000 for x in first):
                    continue
                books = []
                for x in first:
                    levels = [[f'{x / 10000:.4f}', rng.choice(['0', '5', '40.00'])], [f'{min(9999, x + 7) / 10000:.4f}', '12']]
                    if levels[0][1] == '0':                    # an empty best level: the next one is the real best
                        levels[1][0] = levels[0][0]
                    rng.shuffle(levels)                        # the order in the text must not matter
                    books.append(json.dumps(levels))
                a, b = quick(hedge, books), slow(hedge, books)
                assert a == b and slow(hedge, [json.loads(x) for x in books]) == b
                opened += b is not None
    assert opened > 300


def test_an_unreadable_book_is_counted_and_treated_as_empty():
    hedge = R.hedges_from_pairs(PAIR)[0]
    quote = R.executable_quote(R.fee_functions(NO_FEES, [hedge]))
    good = '[["0.40", "10"]]'
    assert quote(hedge, [good, '[["0.50", "10"]]'])['q'] == 10
    bad_books = ('not json', '[["1.40", "10"]]', '[["0.40", "-3"]]', '[["0.40"]]', '[["nan", "1"]]', '{"a": 1}', '7',
                 '[["0.95", "10"], ["1.40", "1"]]',          # far from any arbitrage, and still noticed
                 7, [['0.40', '-3']])                        # the same for ladders given as lists
    for bad in bad_books:
        assert quote(hedge, [good, bad]) is None
    assert quote.unreadable == len(bad_books)
    assert quote(hedge, [good, None]) is None and quote(hedge, [good, '[]']) is None and quote(hedge, [good, '[["0.5", "0"]]']) is None
    assert quote.unreadable == len(bad_books)                # an empty book is not an error
    slow = R.executable_quote(R.fee_functions(NO_FEES, [hedge]), quick_look=False)
    assert all(slow(hedge, [good, bad]) is None for bad in bad_books) and slow.unreadable == len(bad_books)


def test_missing_fee_entry_is_an_error():
    with pytest.raises(R.core.DataError):
        R.fee_functions({K: {'type': 'none'}}, R.hedges_from_pairs(PAIR))


def test_market_fee_entry_wins_over_the_venue():
    fees = {K: {'type': 'none'}, P: {'type': 'none'},
            'markets': {'POLYMARKET:p': {'type': 'polymarket', 'params': {'rate': '0.02', 'exponent': 1}}}}
    q = size([['0.40', '100']], [['0.50', '100']], fees)
    assert q['fees'] == [D(0), D('0.02') * 100 * D('0.25')]            # 0.02 * q * p * (1 - p)


# ---------------------------------------------------------------- episodes
def flow(*changes):
    """Kalshi YES ask stays at 0.40 x 100; the Polymarket NO ask follows `changes` = (ts, price)."""
    return [book(0, K, 'k', 'YES', ['0.40', '100']), book(0, K, 'k', 'NO', ['0.62', '100']),
            book(0, P, 'p', 'YES', ['0.41', '100'])] + [book(ts, P, 'p', 'NO', [price, '100']) for ts, price in changes]


def test_one_episode_from_open_to_close():
    (e,) = episodes(flow((0, '0.65'), (1000, '0.55'), (4000, '0.50'), (6000, '0.61')))
    assert (e.hedge.name, e.start_ms, e.end_ms, e.end_reason) == (YES_NO, 1000, 6000, 'book_change')
    assert e.first['net_profit'] == D('5.00') and e.best['net_profit'] == D('10.00') and e.best_ms == 4000
    assert e.n_quotes == 2


def test_flicker_shorter_than_a_second_is_merged():
    eps = episodes(flow((0, '0.65'), (1000, '0.55'), (1400, '0.65'), (1900, '0.55'), (5000, '0.65')))
    assert [(e.start_ms, e.end_ms, e.n_merged) for e in eps] == [(1000, 5000, 2)]
    eps = episodes(flow((0, '0.65'), (1000, '0.55'), (1400, '0.65'), (2400, '0.55'), (5000, '0.65')))
    assert [(e.start_ms, e.end_ms) for e in eps] == [(1000, 1400), (2400, 5000)]       # exactly 1 s apart: kept apart


def test_rows_with_the_same_timestamp_are_applied_together():
    # Kalshi turns cheap and Polymarket turns dear in the same millisecond: never an arbitrage.
    events = [book(0, K, 'k', 'YES', ['0.60', '100']), book(0, P, 'p', 'NO', ['0.55', '100']),
              book(1000, K, 'k', 'YES', ['0.40', '100']), book(1000, P, 'p', 'NO', ['0.70', '100'])]
    assert episodes(events) == []


def test_recording_gap_closes_the_episode_and_it_is_not_merged_across():
    spans = {K: [(0, 20000)], P: [(0, 3000), (10000, 20000)]}
    eps = episodes(flow((0, '0.65'), (1000, '0.55')), intervals=spans)
    assert [(e.start_ms, e.end_ms, e.end_reason) for e in eps] == [(1000, 3000, 'feed_gap'), (10000, 20000, 'data_end')]


def test_nothing_is_quoted_before_every_leg_has_a_book_or_while_a_venue_is_down():
    spans = {K: [(5000, 9000)], P: [(0, 9000)]}
    eps = episodes([book(0, P, 'p', 'NO', ['0.55', '100']), book(2000, K, 'k', 'YES', ['0.40', '100'])], intervals=spans)
    assert [(e.start_ms, e.end_ms, e.end_reason) for e in eps] == [(5000, 9000, 'data_end')]
    assert episodes([book(0, P, 'p', 'NO', ['0.55', '100'])]) == []


def test_subset_pays_in_one_direction_only():
    pair = [{**PAIR[0], 'relation': 'subset'}]
    cheap_other_way = [book(0, K, 'k', 'YES', ['0.30', '10']), book(0, P, 'p', 'NO', ['0.30', '10']),
                       book(0, K, 'k', 'NO', ['0.80', '10']), book(0, P, 'p', 'YES', ['0.80', '10'])]
    assert episodes(cheap_other_way, pairs=pair) == []
    right_way = [book(0, K, 'k', 'NO', ['0.55', '10']), book(0, P, 'p', 'YES', ['0.40', '10']), book(3000, P, 'p', 'YES', ['0.50', '10'])]
    (e,) = episodes(right_way, pairs=pair)
    assert e.hedge.name == 'NO@KALSHI:k + YES@POLYMARKET:p' and e.duration_ms == 3000


def test_group_hedge_with_three_legs():
    group = [{'pair_id': 'g', 'relation': 'group',
              'hedges': [{'legs': [[K, 'k', 'NO'], [P, 'p1', 'YES'], [P, 'p2', 'YES']], 'payoff': 1}]}]
    events = [book(0, K, 'k', 'NO', ['0.30', '50']), book(0, P, 'p1', 'YES', ['0.40', '80']),
              book(0, P, 'p2', 'YES', ['0.25', '20'], ['0.35', '100']), book(2000, P, 'p1', 'YES', ['0.50', '80'])]
    (e,) = episodes(events, pairs=group)
    # 20 units at 0.30 + 0.40 + 0.25 = 0.95; the next unit would cost 1.05
    assert (e.first['q'], e.first['net_profit'], e.duration_ms) == (D(20), D('1.00'), 2000)


def test_case_write_up_shows_the_levels_taken_and_the_book():
    events = [book(0, K, 'k', 'YES', *A), book(0, P, 'p', 'NO', *B), book(0, K, 'k', 'NO', ['0.70', '5']), book(0, P, 'p', 'YES', ['0.60', '5']),
              book(9000, P, 'p', 'NO', ['0.70', '5'])]
    (c,) = R.cases(episodes(events, fees=KALSHI_FEE))
    assert (c['hedge'], c['size'], c['net_profit'], c['outlay'], c['duration_s']) == (YES_NO, '150', '9.95', '140.05', 9.0)
    k, p = c['legs']
    assert k['levels_taken'] == [['0.4', '100'], ['0.45', '50']] and k['fee'] == '2.55' and k['cost'] == '62.5'
    assert p['levels_taken'] == [['0.5', '150']] and p['asks_shown'] == [['0.5', '150'], ['0.56', '100']]
    assert R.cases(episodes(events), min_ms=10_000) == []


def test_min_profit_threshold():
    events = flow((0, '0.65'), (1000, '0.55'), (4000, '0.65'))
    assert len(episodes(events)) == 1
    assert episodes(events, min_profit=D('5.00')) == []                 # 5.00 is not above 5.00


def test_unsorted_events_are_refused():
    hedges = R.hedges_from_pairs(PAIR)
    with pytest.raises(ValueError):
        R.run([book(5, K, 'k', 'YES', ['0.4', '1']), book(1, P, 'p', 'NO', ['0.4', '1'])], hedges,
              R.executable_quote(R.fee_functions(NO_FEES, hedges)))


# ---------------------------------------------------------------- summary
def test_summary_counts_and_bins():
    day = 86_400_000
    changes = [(0, '0.65'), (1000, '0.55'), (1500, '0.65'),                    # 0.5 s: below the headline
               (10_000, '0.55'), (13_000, '0.65'),                               # 3 s
               (day + 20_000, '0.50'), (day + 90_000, '0.65')]                  # 70 s, next day, 10 cents
    s = R.summarize(episodes(flow(*changes)))
    assert (s['n_all'], s['n_shorter'], s['n']) == (3, 1, 2)
    assert s['duration_histogram'] == {'1-5s': 1, '5-15s': 0, '15-60s': 0, '60-300s': 1, '300-900s': 0, '900-3600s': 0, '3600s+': 0}
    assert s['per_utc_day'] == {'1970-01-01': 1, '1970-01-02': 1}
    assert s['by_relation'] == {'equivalent': 2}
    assert s['median_net_cents_per_contract_at_start'] == pytest.approx(7.5)    # 5 and 10 cents
    assert s['duration_s']['median'] == pytest.approx(36.5) and s['duration_s']['max'] == 70


def test_spans_and_union():
    assert R.spans_from_times([0, 1000, 2000, 70_000, 71_000], 60_000) == [(0, 2000), (70_000, 71_000)]
    assert R.union([(5, 9), (0, 3), (3, 4), (8, 12)]) == [(0, 4), (5, 12)]
    assert R.overlap([(0, 10), (20, 30), (40, 50)], [(5, 25), (28, 45)]) == [(5, 10), (20, 25), (28, 30), (40, 45)]
    assert R.overlap([(0, 10)], [(10, 20)]) == [] and R.overlap([], [(0, 1)]) == []


# ---------------------------------------------------------------- naive prices
def test_naive_prices_ignore_depth_and_use_the_latest_print_on_either_side(tmp_path):
    f = tmp_path / 'trades.csv'
    f.write_text('ts_ms,venue,market_id,outcome,price\n'
                 '0,KALSHI,k,YES,0.40\n0,POLYMARKET,p,YES,0.45\n'          # NO p is 0.55: edge 5 cents
                 '4000,POLYMARKET,p,NO,0.59\n'                              # 1 cent left, less than the fee
                 '9000,OTHER,x,YES,0.10\n', encoding='utf-8')
    hedges = R.hedges_from_pairs(PAIR)
    rows = R.read_prices_csv(f, {k for h in hedges for k in h.legs})
    assert len(rows) == 6                                                    # three prints, each sets both outcomes
    eps = R.merge(R.run(rows, hedges, R.naive_quote(R.fee_functions(KALSHI_FEE, hedges, rounded=False))))
    (e,) = eps
    assert (e.hedge.name, e.start_ms, e.end_ms) == (YES_NO, 0, 4000)
    assert e.first['net_profit'] == D('0.05') - D('0.07') * D('0.40') * D('0.60')     # fee on one contract, not rounded up


def test_a_print_on_one_side_can_open_the_other_direction(tmp_path):
    f = tmp_path / 'trades.csv'
    f.write_text('ts_ms,venue,market_id,outcome,price\n0,KALSHI,k,YES,0.40\n0,POLYMARKET,p,NO,0.70\n5000,POLYMARKET,p,NO,0.50\n',
                 encoding='utf-8')
    hedges = R.hedges_from_pairs(PAIR)
    rows = R.read_prices_csv(f, {k for h in hedges for k in h.legs})
    eps = R.merge(R.run(rows, hedges, R.naive_quote(R.fee_functions(NO_FEES, hedges))))
    # NO k is 0.60 and YES p is 0.30 from the NO print: 10 cents until NO p trades at 0.50, which opens the first direction.
    assert [(e.hedge.name, e.start_ms, e.end_ms, e.end_reason) for e in eps] == [
        ('NO@KALSHI:k + YES@POLYMARKET:p', 0, 5000, 'book_change'), (YES_NO, 5000, 5000, 'data_end')]
    strict = R.read_prices_csv(f, {k for h in hedges for k in h.legs}, derive_opposite=False)
    assert len(strict) == 3 and [e.hedge.name for e in R.run(strict, hedges, R.naive_quote(R.fee_functions(NO_FEES, hedges)))] == [YES_NO]


# ---------------------------------------------------------------- recorder databases, end to end
DDL = '''
create table orderbook_ticks (id integer primary key, venue text, market_id text, outcome text, source text,
    round_ts_ms integer, recv_ts_ms integer, source_ts_ms integer, best_bid real, best_bid_size real, best_ask real,
    best_ask_size real, n_bid_levels integer, n_ask_levels integer, bids text, asks text, book_hash text);
create table poll_rounds (id integer primary key, source text, round_ts_ms integer, started_ms integer,
    finished_ms integer, n_markets integer, n_books integer, n_changed_rows integer, n_requests integer,
    skipped_ticks integer, error text);
'''


def make_db(path, venue, source, ticks, rounds=()):
    con = sqlite3.connect(path)
    con.executescript(DDL)
    for ts, market, outcome, asks in ticks:
        con.execute('insert into orderbook_ticks (venue, market_id, outcome, source, recv_ts_ms, n_bid_levels, n_ask_levels, bids, asks, book_hash) '
                    'values (?,?,?,?,?,0,?,?,?,?)', (venue, market, outcome, source, ts, len(asks), '[]', json.dumps(asks), 'h'))
    for finished, error in rounds:
        con.execute('insert into poll_rounds (source, round_ts_ms, started_ms, finished_ms, n_markets, n_books, n_changed_rows, n_requests, skipped_ticks, error) '
                    'values (?,?,?,?,1,1,0,1,0,?)', (source, finished, finished, finished, error))
    con.commit()
    con.close()


def test_command_line_end_to_end(tmp_path, capsys):
    t0 = 1_796_000_000_000
    make_db(tmp_path / 'k.sqlite', K, 'kalshi_rest',
            [(t0, 'k', 'YES', [['0.4000', '100.00']]), (t0, 'k', 'NO', [['0.6200', '100.00']]), (t0, 'other', 'YES', [['0.0100', '5']])],
            rounds=[(t0 + i * 1000, None) for i in range(31)] + [(t0 + 200_000, 'timeout')])
    make_db(tmp_path / 'p.sqlite', P, 'pmxt_ws',
            [(t0 + 500, 'p', 'YES', [['0.41', '100']]), (t0 + 500, 'p', 'NO', [['0.65', '100']]),
             (t0 + 5000, 'p', 'NO', [['0.55', '100']]), (t0 + 12_000, 'p', 'NO', [['0.66', '100']]),
             (t0 + 20_000, 'p', 'NO', [['0.55', '100']]), (t0 + 50_000, 'q', 'YES', [['0.30', '10']]),   # q keeps the feed alive
             (t0 + 90_000, 'p', 'NO', [['0.70', '100']])])
    (tmp_path / 'pairs.json').write_text(json.dumps({'pairs': PAIR}), encoding='utf-8')
    (tmp_path / 'fees.json').write_text(json.dumps(KALSHI_FEE), encoding='utf-8')
    (tmp_path / 'trades.csv').write_text(f'ts_ms,venue,market_id,outcome,price\n{t0},KALSHI,k,YES,0.40\n{t0 + 1000},POLYMARKET,p,YES,0.50\n'
                                         f'{t0 + 9000},POLYMARKET,p,YES,0.41\n', encoding='utf-8')
    out = tmp_path / 'out'
    R.main(['run', '--db', str(tmp_path / 'k.sqlite'), '--db', str(tmp_path / 'p.sqlite'), '--pairs', str(tmp_path / 'pairs.json'),
            '--fees', str(tmp_path / 'fees.json'), '--out', str(out), '--prices', str(tmp_path / 'trades.csv')])
    s = json.loads((out / 'summary.json').read_text())
    rows = list(csv.DictReader(open(out / 'episodes_executable.csv')))
    # Kalshi was polled without error until t0 + 30 s; the failed round at 200 s does not count.
    assert s['recorded_utc']['KALSHI'] == [[R._iso(t0), R._iso(t0 + 30_000)]]
    assert s['sources'][0]['gaps_from'] == {'KALSHI': 'poll_rounds'} and s['sources'][1]['gaps_from'] == {'POLYMARKET': 'rows of any market'}
    assert s['recorded_utc']['POLYMARKET'] == [[R._iso(t0 + 500), R._iso(t0 + 90_000)]]
    assert s['hours_recorded'] == {'KALSHI': 0.008, 'POLYMARKET': 0.025, 'all venues at once': 0.008}    # 30 s, 89.5 s, 29.5 s
    assert s['sources'][0]['median_round_interval_ms'] == {'KALSHI': 1000.0}
    assert s['markets_in_pairs'] == {'KALSHI': 1, 'POLYMARKET': 1}
    # 5 s to 12 s closes on a book change; 20 s to 30 s is cut when the Kalshi recording stops.
    assert [(int(r['start_ms']) - t0, int(r['end_ms']) - t0, r['end_reason']) for r in rows] == [(5000, 12_000, 'book_change'), (20_000, 30_000, 'data_end')]
    # 100 pairs at 0.40 + 0.55; Kalshi fee 0.07 * 100 * 0.24 = 1.68
    assert rows[0]['first_net_profit'] == '3.32' and rows[0]['first_fees'] == '1.68|0'
    assert s['executable']['n'] == 2 and s['executable']['n_open_at_gap_or_end'] == 1
    # last trades: 0.40 + 0.50 from 1 s, until Polymarket YES prints 0.41 (NO 0.59) at 9 s
    naive = list(csv.DictReader(open(out / 'episodes_naive.csv')))
    assert [(int(r['start_ms']) - t0, int(r['end_ms']) - t0, r['first_q']) for r in naive] == [(1000, 9000, '1')]
    assert s['naive']['n'] == 1 and s['naive']['prices'] == 'last trade'
    assert 'episodes of at least 1 s' in capsys.readouterr().out
    top = json.loads((out / 'cases.json').read_text())
    assert [c['net_profit'] for c in top] == ['3.32', '3.32'] and top[0]['legs'][0]['asks_shown'] == [['0.4', '100']]


def test_index_scans_give_the_same_rows_as_one_sorted_query(tmp_path):
    import random
    rng = random.Random(7)
    ticks = [(1000 + rng.randrange(0, 5000, 250), rng.choice(['a', 'b', 'c', 'unwatched']), rng.choice(['YES', 'NO']),
              [[f'0.{rng.randrange(10, 90)}', str(rng.randrange(1, 50))]]) for _ in range(400)]     # many equal timestamps
    keys = {(P, m, o) for m in 'abc' for o in ('YES', 'NO')} - {(P, 'c', 'NO')} | {(K, 'a', 'YES')}
    make_db(tmp_path / 'plain.sqlite', P, 'pmxt_ws', ticks)
    make_db(tmp_path / 'indexed.sqlite', P, 'pmxt_ws', ticks)
    con = sqlite3.connect(tmp_path / 'indexed.sqlite')
    con.execute('create index ix_ticks_market_time on orderbook_ticks (market_id, outcome, recv_ts_ms)')
    con.commit(); con.close()
    plain, spans, info = R.read_ticks_db(tmp_path / 'plain.sqlite', keys)
    fast, spans2, info2 = R.read_ticks_db(tmp_path / 'indexed.sqlite', keys)
    assert (info['read'], info2['read']) == ('one query sorted by time', 'one index scan per book, merged by time')
    plain, fast = [e for e in plain if e[2] in keys], list(fast)       # the sorted query also returns the unwatched outcome of c
    assert len(fast) > 200 and spans == spans2 and all(e[2] in keys for e in fast)
    assert [e[0] for e in fast] == sorted(e[0] for e in fast)
    last_book = lambda events: {(ts, key): asks for ts, _, key, asks in events}      # per key and time, the row written last wins
    assert last_book(plain) == last_book(fast) and sorted(map(str, plain)) == sorted(map(str, fast))


def test_change_gap_median_needs_no_list_of_times():
    from collections import Counter, defaultdict
    sink = defaultdict(Counter)
    rows = [book(ts, P, 'p', 'YES', ('0.5', '1')) for ts in (0, 0, 10, 30, 60, 60, 100)] + [book(5, K, 'k', 'YES', ('0.5', '1'))]
    assert len(list(R.update_stats(sorted(rows, key=lambda e: e[0]), sink))) == 8
    assert dict(sink[P]) == {10: 1, 20: 1, 30: 1, 40: 1} and sink[K] == Counter()
    assert R._median_of_counts(sink[P]) == 25 and R._median_of_counts(sink[K]) is None
    assert R._median_of_counts({5: 3}) == 5 and R._median_of_counts({1: 1, 2: 1, 9: 1}) == 2 and R._median_of_counts({1: 2, 3: 2}) == 2


def test_a_silent_push_feed_counts_as_not_recorded(tmp_path):
    """The feed's last book must not be carried through an outage: silence on every market closes the episode."""
    t0 = 1_796_000_000_000
    asks = lambda price: [[price, '100']]
    make_db(tmp_path / 'k.sqlite', K, 'kalshi_rest', [(t0, 'k', 'YES', asks('0.40')), (t0, 'k', 'NO', asks('0.62'))],
            rounds=[(t0 + i * 1000, None) for i in range(601)])          # polled every second for ten minutes
    make_db(tmp_path / 'p.sqlite', P, 'pmxt_ws',
            [(t0, 'p', 'YES', asks('0.41')), (t0, 'p', 'NO', asks('0.55')),      # 0.40 + 0.55: in arbitrage from the start
             (t0 + 30_000, 'q', 'YES', asks('0.30')),                           # another market: the feed is alive
             (t0 + 40_000, 'q', 'YES', asks('0.31')),                           # the last message before five silent minutes
             (t0 + 340_000, 'q', 'YES', asks('0.32')),                          # the feed is back, p's book unchanged
             (t0 + 350_000, 'p', 'NO', asks('0.70'))])                          # the gap in price is gone
    (tmp_path / 'pairs.json').write_text(json.dumps(PAIR), encoding='utf-8')
    (tmp_path / 'fees.json').write_text(json.dumps(NO_FEES), encoding='utf-8')

    def spells(max_gap_ms):
        out = tmp_path / f'out{max_gap_ms}'
        R.main(['run', '--db', str(tmp_path / 'k.sqlite'), '--db', str(tmp_path / 'p.sqlite'), '--pairs', str(tmp_path / 'pairs.json'),
                '--fees', str(tmp_path / 'fees.json'), '--out', str(out), '--max-gap-ms', str(max_gap_ms)])
        s = json.loads((out / 'summary.json').read_text())
        return ([(int(r['start_ms']) - t0, int(r['end_ms']) - t0, r['end_reason']) for r in csv.DictReader(open(out / 'episodes_executable.csv'))],
                len(s['recorded_utc']['POLYMARKET']), s['hours_recorded']['all venues at once'])

    assert spells(60_000) == ([(0, 40_000, 'feed_gap'), (340_000, 350_000, 'book_change')], 2, round(50_000 / 3.6e6, 3))
    assert spells(600_000) == ([(0, 350_000, 'book_change')], 1, round(350_000 / 3.6e6, 3))    # a looser rule trusts the old book


SAMPLE = REPO / 'collectors/kalshi/samples/live/kalshi_live_5min_20261202T182501.sqlite'


@pytest.mark.skipif(not SAMPLE.exists(), reason='Kalshi sample not in this checkout')
def test_real_kalshi_books_never_sell_yes_and_no_for_less_than_a_dollar():
    con = sqlite3.connect(f'file:{SAMPLE}?mode=ro', uri=True)
    markets = [r[0] for r in con.execute('select distinct market_id from orderbook_ticks order by 1')]
    pairs = [{'pair_id': m, 'relation': 'self', 'hedges': [{'legs': [[K, m, 'YES'], [K, m, 'NO']], 'payoff': 1}]} for m in markets]
    hedges = R.hedges_from_pairs(pairs)
    rows, spans, info = R.read_ticks_db(SAMPLE, {k for h in hedges for k in h.legs})
    events = heapq.merge(rows, sorted(R.alive_events(spans), key=lambda e: e[0]), key=lambda e: e[0])
    assert len(markets) == 97 and info['gaps_from'] == {'KALSHI': 'poll_rounds'}
    assert R.run(events, hedges, R.executable_quote(R.fee_functions({K: {'type': 'none'}}, hedges)), gated=spans) == []
