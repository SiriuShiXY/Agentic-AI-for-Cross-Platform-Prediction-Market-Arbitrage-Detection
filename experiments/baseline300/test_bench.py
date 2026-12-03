"""Checks that need no data and no model: the set solver, the bucket parser and the plumbing."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402
import llm    # noqa: E402

SCORE = list(range(101))


def ex(kalshi, cands, notes=()):
    return {'ticker': 'T', 'domain': 'finite', 'universe': SCORE, 'kalshi': {'values': kalshi},
            'candidates': {str(i): ({'values': v} if v is not None else None) for i, v in cands.items()},
            'uncertainties': list(notes)}


def test_union_of_buckets_equals_threshold():
    ids, why = bench.solve_one(ex(list(range(96, 101)), {1: list(range(0, 90)), 2: list(range(90, 96)),
                                                          3: [96, 97], 4: [98, 99, 100]}))
    assert ids == [3, 4] and why == 'same YES set'


def test_misaligned_boundary_is_not_a_match():
    # "Above 80" is 81..100; buckets 80-89 and 90+ cover 80..100. One point apart is not equivalent.
    ids, _ = bench.solve_one(ex(list(range(81, 101)), {1: list(range(0, 80)), 2: list(range(80, 90)), 3: list(range(90, 101))}))
    assert ids == []


def test_exact_complement_counts_when_no_same_set():
    ids, why = bench.solve_one({'ticker': 'T', 'domain': 'finite', 'universe': ['on time', 'delayed'],
                                'kalshi': {'values': ['delayed']}, 'candidates': {'7': {'values': ['on time']}},
                                'uncertainties': []})
    assert ids == [7] and why == 'exact complement'


def test_nested_thresholds_return_the_single_equal_market():
    ids, _ = bench.solve_one(ex(list(range(80, 101)), {1: list(range(80, 101)), 2: list(range(82, 101)), 3: list(range(90, 101))}))
    assert ids == [1]


def test_uncertainty_or_bad_input_abstains():
    assert bench.solve_one(ex([1], {1: [1]}, notes=['boundary undefined']))[0] == []
    assert bench.solve_one({'ticker': 'T', 'domain': 'finite', 'universe': SCORE, 'kalshi': None, 'candidates': {}})[0] == []
    assert bench.solve_one(ex([200], {1: [200]}))[0] == []          # outside the outcome space


def test_bucket_wording():
    p = bench.parse_bucket
    assert p('"Borderlands 4" Metascore 80–89') == list(range(80, 90))
    assert p('"Borderlands 4" Metascore <60') == list(range(0, 60))
    assert p('"Borderlands 4" Metascore 90+') == list(range(90, 101))
    assert p('Will "F1" Rotten Tomatoes score be between 60–69?') == list(range(60, 70))
    assert p('"Weapons" Rotten Tomatoes score is 95%+?') == list(range(95, 101))
    assert p('Will "Roofman" (2025) score at least 80 on the Rotten Tomatoes Tomatometer?') == list(range(80, 101))
    assert p('Will "Smurfs" Rotten Tomatoes score be more than 60?') == list(range(61, 101))
    assert p('score Above 95') == list(range(96, 101))
    assert p('Who wins?') is None


def test_shared_edge_is_flagged_but_nested_is_not():
    item = {'ticker': 'T', 'title': 'X Rotten Tomatoes score Above 70?', 'sub': 'Above 70', 'candidates': [
        {'id': 1, 'question': 'Will "X" Rotten Tomatoes score be between 60 and 70?'},
        {'id': 2, 'question': 'Will "X" Rotten Tomatoes score be between 70 and 80?'}]}
    assert bench.numeric_extraction(item)['uncertainties']
    item['candidates'] = [{'id': 1, 'question': 'Will "X" (2025) score at least 80 on the Rotten Tomatoes Tomatometer?'},
                          {'id': 2, 'question': 'Will "X" (2025) score at least 90 on the Rotten Tomatoes Tomatometer?'}]
    assert not bench.numeric_extraction(item)['uncertainties']


def test_metric_counts_exact_sets_only():
    items = [{'ticker': 'A', 'label': [1, 2], 'numeric': True}, {'ticker': 'B', 'label': [], 'numeric': False}]
    t = bench.score({'A': [2, 1], 'B': [9]}, items)
    assert t['all']['correct'] == 1 and t['numeric']['accuracy'] == 1.0 and t['ordinary']['accuracy'] == 0.0


def test_model_plumbing_with_a_stub(tmp_path):
    item = {'ticker': 'K', 'series': 'S', 'title': 'X Rotten Tomatoes score Above 95?', 'sub': 'Above 95',
            'candidates': [{'id': 3, 'question': '"X" Rotten Tomatoes score is between 96 and 97?'},
                           {'id': 4, 'question': '"X" Rotten Tomatoes score is 98 or above?'}], 'label': [3, 4], 'numeric': True}
    calls = []

    def stub(system, user):
        calls.append(user)
        if 'never decide' in system:
            return '```json\n' + json.dumps({k: v for k, v in bench.numeric_extraction(item).items() if k != 'ticker'}
                                            | {'candidates': {'3': {'values': [96, 97]}, '4': {'values': [98, 99, 100]},
                                                              '999': {'values': [1]}}}) + '\n```'
        return json.dumps({'polymarket_markets': [{'id': 3, 'title': 'a'}, {'id': 999, 'title': 'invented'}]})

    rows, failures = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'extract', 'stub')
    assert failures == 0 and '999' not in rows[0]['candidates']
    assert bench.solve_one(rows[0])[0] == [3, 4]
    rows2, _ = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'extract', 'stub')   # second run is served by the cache
    assert rows2 == rows and len(calls) == 1
    direct, _ = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'direct', 'stub')
    assert direct[0]['ids'] == [3]
    broken, failures = llm.run([item], lambda s, u: 'not json', str(tmp_path / 'd.sqlite'), 'extract', 'stub')
    assert failures == 1 and bench.solve_one(broken[0])[0] == []
