"""The tool-calling agent without data and without a model: check_sets, the loop and the plumbing.

The markets below are invented. A scripted stand-in plays the model."""
import io
import json
import random
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent  # noqa: E402
import bench  # noqa: E402
import llm    # noqa: E402
import test_bench as tb  # noqa: E402


def market(title, sub, questions, ticker='K', label=(), numeric=False):
    return {'ticker': ticker, 'series': 'S', 'title': title, 'sub': sub, 'label': sorted(label), 'numeric': numeric,
            'candidates': [{'id': i, 'question': q} for i, q in questions.items()]}


def rng(*pairs):
    return {'ranges': [{'lo': lo, 'hi': hi} for lo, hi in pairs]}


def iv(lo, hi, left=True, right=False):
    return {'intervals': [{'lo': lo, 'hi': hi, 'left_closed': left, 'right_closed': right}]}


def call(domain, universe, kalshi, cands, revision=None):
    """A check_sets call. A candidate is a set, None, or (set, doubt)."""
    return {'variable': 'v', 'domain': domain, 'universe': universe, 'kalshi': kalshi, 'revision': revision,
            'candidates': [{'id': i, 'set': c[0] if isinstance(c, tuple) else c, 'doubt': c[1] if isinstance(c, tuple) else None}
                           for i, c in cands.items()]}


SCORE = rng((0, 100))
FILM = market('"X" Rotten Tomatoes score?', 'Above 75', {
    1: 'Will "X" Rotten Tomatoes score be less than 70?', 2: 'Will "X" Rotten Tomatoes score be between 70 and 79?',
    3: 'Will "X" Rotten Tomatoes score be between 80 and 89?', 4: 'Will "X" Rotten Tomatoes score be 90 or higher?'})
BUCKETS = {1: rng((0, 69)), 2: rng((70, 79)), 3: rng((80, 89)), 4: rng((90, 100))}
POST = market('Will Jane Roe be confirmed as Secretary of Energy before 2027?', 'Jane Roe', {
    7: 'Will the President nominate Jane Roe for Energy Secretary?', 8: 'Jane Roe confirmed as Energy Secretary before 2027?'})
EVENT = {'kind': 'event', 'kalshi_words': 'be confirmed as', 'polymarket_words': 'nominate'}
YESNO = {'values': ['yes', 'no']}


def check(args, item=FILM, standing=None):
    out = agent.check_sets(args, item, standing)
    assert set(out) == {'verdict', 'polymarket_ids', 'detail', '_log'} and json.dumps(out)   # the record can be saved
    return out


# ---------------------------------------------------------------- check_sets: the verdicts
def test_a_threshold_inside_a_bucket_is_no_match_and_the_tool_says_what_is_missing():
    out = check(call('integer', SCORE, rng((76, 100)), BUCKETS))
    assert (out['verdict'], out['polymarket_ids']) == ('no_match', [])
    assert out['detail'] == ('No group of candidates equals the Kalshi YES set (76..100) or its complement (0..75). '
                             'Inside YES: 3 and 4 cover 80..100 and miss 76..79. '
                             'Inside NO: 1 covers 0..69 and misses 70..75. Partly in both: 2 (70..79).')


def test_buckets_that_add_up_to_the_threshold_are_the_same_set():
    out = check(call('integer', SCORE, rng((80, 100)), BUCKETS))
    assert (out['verdict'], out['polymarket_ids']) == ('same', [3, 4])
    assert out['detail'] == 'Candidates 3 and 4 together have exactly the Kalshi YES set (80..100).'
    one = check(call('integer', SCORE, rng((90, 100)), BUCKETS))
    assert one['polymarket_ids'] == [4] and one['detail'].startswith('Candidate 4 has exactly')


def test_the_exact_complement_counts_as_in_the_2025_example():
    # "Above 60" against "less than 45" and "between 45 and 60": the opposite side of the same question
    out = check(call('integer', SCORE, rng((61, 100)), {1: rng((0, 44)), 2: rng((45, 60)), 3: None, 4: None}))
    assert (out['verdict'], out['polymarket_ids']) == ('complement', [1, 2])
    assert 'the Kalshi NO set (0..60)' in out['detail']
    off = check(call('integer', SCORE, rng((60, 100)), {1: rng((0, 44)), 2: rng((45, 60)), 3: None, 4: None}))
    assert off['verdict'] == 'no_match' and 'Partly in both: 2 (45..60)' in off['detail']   # one point apart


def test_counts_without_an_upper_limit():
    counts = {1: rng((0, 15)), 2: rng((16, 20)), 3: rng((21, None)), 4: None}
    out = check(call('integer', rng((0, None)), rng((16, None)), counts))
    assert (out['verdict'], out['polymarket_ids']) == ('same', [2, 3]) and '(16 and up)' in out['detail']
    more = check(call('integer', rng((0, None)), rng((17, None)), counts))
    assert more['verdict'] == 'no_match' and 'Inside YES: 3 covers 21 and up and misses 17..20.' in more['detail']
    low = check(call('integer', rng((None, None)), rng((None, 15)), {1: rng((None, 15)), 2: None, 3: None, 4: None}))
    assert low['polymarket_ids'] == [1] and '(15 and below)' in low['detail']


def test_nested_thresholds_return_the_one_equal_market_and_a_gap_in_a_range_list_is_kept():
    out = check(call('integer', SCORE, rng((80, 100)), {1: rng((80, 100)), 2: rng((82, 100)), 3: rng((90, 100)), 4: None}))
    assert (out['verdict'], out['polymarket_ids']) == ('same', [1])
    split = check(call('integer', SCORE, rng((0, 9), (90, 100)), {1: rng((0, 9)), 2: rng((90, 100)), 3: rng((10, 89)), 4: None}))
    assert (split['verdict'], split['polymarket_ids']) == ('same', [1, 2]) and '(0..9 and 90..100)' in split['detail']


def test_continuous_sets_keep_open_and_closed_ends_apart():
    item = market('Approval above 15%?', '', {1: '10% to 14.9%', 2: '15% to 19.9%', 3: '20% or more'})
    universe = iv('0', '100', True, True)
    cands = {1: iv('10', '15'), 2: iv('15', '20'), 3: iv('20', '100', True, True)}
    at_least = check(call('continuous', universe, iv('15', '100', True, True), cands), item)
    assert (at_least['verdict'], at_least['polymarket_ids']) == ('same', [2, 3]) and '([15, 100])' in at_least['detail']
    above = check(call('continuous', universe, iv('15', '100', False, True), cands), item)     # 15 itself is not included
    assert above['verdict'] == 'no_match' and 'Inside YES: 3 covers [20, 100] and misses (15, 20).' in above['detail']
    assert 'Partly in both: 2 ([15, 20))' in above['detail']
    decimal = check(call('continuous', universe, iv('14.5', '100', True, True), cands), item)
    assert 'Inside YES: 2 and 3 cover [15, 100] and miss [14.5, 15).' in decimal['detail']
    open_end = check(call('continuous', iv('0', None), iv('20', None), {1: None, 2: None, 3: iv('20', None)}), item)
    assert open_end['polymarket_ids'] == [3] and '([20, inf))' in open_end['detail']


def test_named_outcomes_other_and_yes_no():
    oscars = market('Best Picture winner?', 'Anora', {1: 'Will Anora win Best Picture?', 2: 'Will The Brutalist win Best Picture?',
                                                      3: 'Will another movie win Best Picture?'})
    u = {'values': ['Anora', 'The Brutalist', 'other']}
    out = check(call('categorical', u, {'values': ['anora ']}, {1: {'values': ['Anora']}, 2: {'values': ['The Brutalist']},
                                                               3: {'values': ['other']}}), oscars)
    assert (out['verdict'], out['polymarket_ids']) == ('same', [1])            # spelling: case and spaces do not count
    field = check(call('categorical', u, {'values': ['The Brutalist', 'other']},
                       {1: {'values': ['Anora']}, 2: {'values': ['The Brutalist']}, 3: None}), oscars)
    assert (field['verdict'], field['polymarket_ids']) == ('complement', [1])
    assert 'the Kalshi NO set (Anora)' in field['detail']
    short = check(call('categorical', u, {'values': ['The Brutalist', 'other']}, {1: None, 2: {'values': ['The Brutalist']}, 3: None}), oscars)
    assert short['verdict'] == 'no_match' and 'Inside YES: 2 covers The Brutalist and misses other.' in short['detail']
    launch = market('Launch delayed?', '', {7: 'Launch on time?'})
    opp = check(call('categorical', ['yes', 'no'], ['YES'], {7: ['no']}), launch)   # the bare list the prompt writes
    assert (opp['verdict'], opp['polymarket_ids']) == ('complement', [7])
    none = check(call('categorical', YESNO, {'values': ['yes']}, {7: None}), launch)
    assert none['verdict'] == 'no_match' and none['detail'].startswith('Every Polymarket market is null')


def test_a_union_that_is_not_a_partition_is_reported():
    out = check(call('integer', SCORE, rng((70, 100)), {1: rng((70, 80)), 2: rng((80, 90)), 3: rng((90, 100)), 4: rng((0, 69))}))
    assert (out['verdict'], out['polymarket_ids']) == ('same', [1, 2, 3])
    assert 'Note that 1 and 2 both contain 80. Note that 2 and 3 both contain 90.' in out['detail']
    assert out['_log']['overlaps'] == [[1, 2], [2, 3]] and out['_log']['same_set'] == []
    twins = check(call('categorical', YESNO, {'values': ['yes']}, {7: {'values': ['yes']}, 8: {'values': ['yes']}}), POST)
    assert twins['polymarket_ids'] == [7, 8] and 'Note' not in twins['detail'] and twins['_log']['same_set'] == [[7, 8]]


def test_the_decision_is_the_one_bench_solve_one_makes():
    names = {'same YES set': 'same', 'exact complement': 'complement', 'no subset is equivalent': 'no_match'}
    rnd, seen = random.Random(20261203), set()
    for _ in range(150):
        top = rnd.randint(8, 30)
        cuts = sorted(rnd.sample(range(1, top + 1), rnd.randint(1, 4)))
        edges = [0] + cuts + [top + 1]
        parts = {n + 1: (lo, hi - 1) for n, (lo, hi) in enumerate(zip(edges, edges[1:]))}            # a partition into buckets
        if rnd.random() < 0.5:
            parts[len(parts) + 1] = (rnd.choice(cuts), top)                                         # plus a threshold market
        if rnd.random() < 0.3:
            del parts[rnd.choice(sorted(parts))]                                                    # or a bucket is missing
        x = min(top, max(1, rnd.choice(cuts) + rnd.choice((-1, 0, 0, 1))))
        k = (x, top) if rnd.random() < 0.6 else (0, x - 1)
        ids, why = bench.solve_one({'ticker': 'T', 'domain': 'finite', 'universe': list(range(top + 1)), 'uncertainties': [],
                                    'kalshi': {'values': list(range(k[0], k[1] + 1))},
                                    'candidates': {str(i): {'values': list(range(lo, hi + 1))} for i, (lo, hi) in parts.items()}})
        out = agent.check_sets(call('integer', rng((0, top)), rng(k), {i: rng(p) for i, p in parts.items()}),
                               market('t', '', {i: 'q' for i in parts}))
        assert (out['verdict'], out['polymarket_ids']) == (names[why], ids), (k, parts)
        seen.add(out['verdict'])
    assert seen == {'same', 'complement', 'no_match'}


# ---------------------------------------------------------------- check_sets: doubts
def test_a_match_that_needs_a_doubted_market_is_held_back():
    out = check(call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, EVENT), 8: None}), POST)
    assert (out['verdict'], out['polymarket_ids']) == ('needs_rules', [])
    assert out['detail'] == ('Candidate 7 has exactly the Kalshi YES set (yes), but only if 7 means the same as the Kalshi market '
                             '(event: "be confirmed as" against "nominate"). The titles do not settle that, so the match is held back.')
    assert out['_log']['held_back_by'] == [7] and out['_log']['if_doubts_ignored'] == {'verdict': 'same', 'polymarket_ids': [7]}
    assert out['_log']['doubts'] == {'7': EVENT}


def test_a_match_that_stands_without_the_doubted_market_is_returned():
    out = check(call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, EVENT), 8: {'values': ['yes']}}), POST)
    assert (out['verdict'], out['polymarket_ids']) == ('same', [8])
    assert out['_log']['if_doubts_ignored'] == {'verdict': 'same', 'polymarket_ids': [7, 8]} and out['_log']['held_back_by'] == []
    # a doubt on a market that no match needs changes nothing
    idle = check(call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['no']}, EVENT), 8: {'values': ['yes']}}), POST)
    assert (idle['verdict'], idle['polymarket_ids']) == ('same', [8])
    nothing = check(call('integer', SCORE, rng((76, 100)), {**BUCKETS, 2: (rng((70, 79)), {
        'kind': 'source', 'kalshi_words': 'score?', 'polymarket_words': 'score be between'})}))
    assert nothing['verdict'] == 'no_match'
    # held back on the complement side too
    opp = check(call('categorical', YESNO, {'values': ['no']}, {7: ({'values': ['yes']}, EVENT), 8: None}), POST)
    assert opp['verdict'] == 'needs_rules' and opp['_log']['if_doubts_ignored'] == {'verdict': 'complement', 'polymarket_ids': [7]}


def test_a_doubt_must_quote_differing_words_of_both_titles():
    def doubt(**change):
        return check(call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, {**EVENT, **change}), 8: None}), POST)
    assert doubt(kalshi_words='BE  Confirmed as')['verdict'] == 'needs_rules'          # case and spacing do not count
    assert doubt(kalshi_words='Jane Roe')['verdict'] == 'needs_rules'                  # the sub-title is part of the Kalshi text
    made_up = doubt(kalshi_words='be sworn in as')
    assert made_up['verdict'] == 'invalid' and "'be sworn in as', which is not in the Kalshi title" in made_up['detail']
    assert "'appoint', which is not in this market's title" in doubt(polymarket_words='appoint')['detail']
    assert 'the same words' in doubt(kalshi_words='Jane Roe', polymarket_words='jane roe')['detail']
    assert doubt(kind='boundary')['verdict'] == 'invalid' and doubt(kalshi_words='')['verdict'] == 'invalid'
    curly = market('Will “X” win – by June?', '', {1: 'Will "X" win before July?'})
    ok = check(call('categorical', YESNO, ['yes'], {1: (['yes'], {'kind': 'deadline', 'kalshi_words': '- by June',
                                                                  'polymarket_words': 'before July'})}), curly)
    assert ok['verdict'] == 'needs_rules'                                              # quote and dash style do not count
    ignored = check(call('categorical', YESNO, ['yes'], {7: (None, EVENT), 8: ['yes']}), POST)
    assert ignored['verdict'] == 'same' and ignored['_log']['doubts'] == {}            # a null market has nothing to doubt


def test_a_doubt_cannot_be_dropped_to_free_the_match():
    args = call('categorical', YESNO, {'values': ['yes']}, {7: {'values': ['yes']}, 8: None})
    assert check(args, POST)['verdict'] == 'same'
    out = check(args, POST, standing={7: EVENT})
    assert out['verdict'] == 'needs_rules' and out['_log']['doubts_kept_by_code'] == [7]
    assert out['detail'].endswith('The doubt on 7 from your earlier call still stands.')
    gone = check(call('categorical', YESNO, {'values': ['yes']}, {7: None, 8: None}), POST, standing={7: EVENT})
    assert gone['verdict'] == 'no_match'                                               # giving the market null is allowed


# ---------------------------------------------------------------- check_sets: input that breaks a rule
@pytest.mark.parametrize('args, says', [
    ('not an object', 'the arguments must be one JSON object'),
    ({k: v for k, v in call('integer', SCORE, rng((76, 100)), BUCKETS).items() if k != 'kalshi'}, '"kalshi" is missing'),
    (call('finite', SCORE, rng((76, 100)), BUCKETS), '"domain" must be "integer", "continuous" or "categorical"'),
    ({**call('integer', SCORE, rng((76, 100)), BUCKETS), 'candidates': {'1': None}}, '"candidates" is a list'),
    (call('integer', {'values': [1]}, rng((76, 100)), BUCKETS), 'universe: in the integer domain a set is written {"ranges"'),
    (call('integer', rng(), rng((76, 100)), BUCKETS), 'universe: it is empty'),
    (call('integer', SCORE, rng((100, 76)), BUCKETS), 'kalshi: the range 100..76 is reversed'),
    (call('integer', SCORE, {'ranges': [{'lo': 75.5, 'hi': 100}]}, BUCKETS), 'decimals need the continuous domain'),
    (call('integer', SCORE, rng((96, 110)), BUCKETS), 'kalshi: 101..110 is outside the universe'),
    (call('integer', SCORE, rng(), BUCKETS), 'kalshi: the YES set is empty'),
    (call('integer', SCORE, rng((0, 100)), BUCKETS), 'kalshi: the YES set is the whole universe'),
    (call('integer', SCORE, rng((76, 100)), {**BUCKETS, 4: rng((90, 120))}), 'candidate 4: 101..120 is outside the universe'),
    (call('integer', SCORE, rng((76, 100)), {**BUCKETS, 9: None}), "'9' is not the id of a Polymarket market in the input"),
    (call('integer', SCORE, rng((76, 100)), {1: BUCKETS[1], 2: BUCKETS[2], 3: BUCKETS[3]}), 'no entry for 4: give every Polymarket market a set or null'),
    (call('integer', SCORE, rng((76, 100)), {**BUCKETS, 4: {'values': ['90+']}}), 'candidate 4: in the integer domain a set is written'),
    (call('continuous', iv('0', '100'), iv('15', None), {**{i: None for i in BUCKETS}, 1: iv('abc', '5')}), 'candidate 1: an interval is written'),
    (call('categorical', {'values': ['yes', 'Yes ']}, ['yes'], {i: None for i in BUCKETS}), "universe: 'Yes ' is listed twice"),
    (call('categorical', YESNO, ['maybe'], {i: None for i in BUCKETS}), "kalshi: 'maybe' is not in the universe"),
])
def test_input_that_breaks_a_rule_is_named(args, says):
    out = check(args)
    assert (out['verdict'], out['polymarket_ids']) == ('invalid', []) and says in out['detail']
    assert out['detail'].startswith('Fix this and call check_sets again: ')


def test_every_problem_is_listed_at_once_and_small_slips_are_not_problems():
    args = call('integer', SCORE, rng((100, 76)), {1: BUCKETS[1], 2: rng((70, 79.5)), 3: BUCKETS[3]})
    args['candidates'].append({'id': 3, 'set': None, 'doubt': None})
    out = check(args)
    assert out['verdict'] == 'invalid' and out['_log']['problems'] == [
        'kalshi: the range 100..76 is reversed',
        'candidate 2: in the integer domain "lo" and "hi" are whole numbers or null; decimals need the continuous domain',
        'candidate 3 is listed twice', 'no entry for 4: give every Polymarket market a set or null']
    assert out['detail'].count('(') >= 4 and '(4) no entry for 4' in out['detail']
    lenient = call('integer', SCORE, {'ranges': [{'lo': '76', 'hi': 100.0}]}, {**BUCKETS, 2: rng()})
    lenient['candidates'][0]['id'] = '1'                                               # an id or a bound written as text
    ok = check(lenient)
    assert ok['verdict'] == 'no_match' and '2 has an empty set and is treated as null' in ok['detail']


def test_no_kalshi_set_is_an_abstention_not_an_error():
    out = check({**call('integer', SCORE, None, BUCKETS), 'universe': 'whatever'})
    assert (out['verdict'], out['polymarket_ids'], out['_log']['cause']) == ('needs_rules', [], 'no Kalshi set')


# ---------------------------------------------------------------- the conversation
def tool_call(args, cid='call_1', name='check_sets'):
    return {'id': cid, 'type': 'function', 'function': {'name': name, 'arguments': args if isinstance(args, str) else json.dumps(args)}}


def calls(*tool_calls):
    return {'role': 'assistant', 'content': None, 'tool_calls': list(tool_calls), 'refusal': None}


def says(text):
    return {'role': 'assistant', 'content': text}


class Script:
    """Plays the model: returns the listed messages in turn and keeps what it was sent."""
    last = {'model': 'stub-2026', 'prompt_tokens': 10, 'completion_tokens': 2}

    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    def __call__(self, messages, tool_choice):
        self.seen.append((json.loads(json.dumps(messages)), tool_choice))
        return self.steps.pop(0)


SAME = call('integer', SCORE, rng((80, 100)), BUCKETS)
NONE = call('integer', SCORE, rng((76, 100)), BUCKETS)


def test_one_call_and_a_closing_sentence():
    model = Script(calls(tool_call(SAME)), says('Candidates 3 and 4 match.'))
    row = agent.converse(FILM, model)
    assert (row['verdict'], row['ids'], row['checks'], row['requests'], row['nudged']) == ('same', [3, 4], 1, 2, False)
    assert (row['model'], row['prompt_tokens'], row['completion_tokens']) == ('stub-2026', 20, 4)
    assert row['trace'][0]['arguments'] == SAME and row['text'] == 'Candidates 3 and 4 match.'
    (first, choice1), (second, choice2) = model.seen
    assert choice1 == {'type': 'function', 'function': {'name': 'check_sets'}} and choice2 == 'auto'
    assert [m['role'] for m in first] == ['system', 'user'] and first[0]['content'] == agent.SYSTEM
    assert json.loads(first[1]['content']) == llm.record(FILM)                         # the same message as llm.py sends
    assert [m['role'] for m in second] == ['system', 'user', 'assistant', 'tool']
    assert second[2] == {'role': 'assistant', 'content': None, 'tool_calls': [tool_call(SAME)]}   # nothing else is sent back
    assert second[3]['tool_call_id'] == 'call_1'
    assert json.loads(second[3]['content']) == {'verdict': 'same', 'polymarket_ids': [3, 4],
                                                'detail': 'Candidates 3 and 4 together have exactly the Kalshi YES set (80..100).'}


def test_the_code_decides_not_the_closing_sentence():
    row = agent.converse(FILM, Script(calls(tool_call(NONE)), says('I am sure candidates 2, 3 and 4 are equivalent.')))
    assert (row['verdict'], row['ids']) == ('no_match', [])


def test_an_invalid_call_is_fixed_and_the_last_call_decides():
    broken = call('integer', SCORE, rng((80, 100)), {1: BUCKETS[1], 2: BUCKETS[2], 3: BUCKETS[3]})
    model = Script(calls(tool_call(broken)), calls(tool_call({**SAME, 'revision': 'added candidate 4'}, 'call_2')), says('Done.'))
    row = agent.converse(FILM, model)
    assert (row['verdict'], row['ids'], row['checks'], row['requests']) == ('same', [3, 4], 2, 3)
    assert [c['result']['verdict'] for c in row['trace']] == ['invalid', 'same']
    assert 'no entry for 4' in json.loads(model.seen[1][0][3]['content'])['detail']    # the model was told what to fix
    garbled = agent.converse(FILM, Script(calls(tool_call('{"variable": ')), says('Sorry.')))
    assert garbled['verdict'] == 'invalid' and garbled['ids'] == [] and garbled['trace'][0]['unparsed'] == '{"variable": '
    assert 'not valid JSON' in garbled['trace'][0]['result']['detail']


def test_three_calls_and_no_fourth_request():
    model = Script(calls(tool_call(NONE, 'a')), calls(tool_call(NONE, 'b')), calls(tool_call(SAME, 'c')), says('never asked'))
    row = agent.converse(FILM, model)
    assert (row['verdict'], row['ids'], row['checks'], row['requests']) == ('same', [3, 4], 3, 3) and len(model.steps) == 1
    # two calls in one message: both are answered, the extra one beyond the limit is not run
    model = Script(calls(tool_call(NONE, 'a')), calls(tool_call(NONE, 'b'), tool_call(NONE, 'c'), tool_call(SAME, 'd')))
    row = agent.converse(FILM, model, max_calls=3)
    assert (row['verdict'], row['checks'], row['requests']) == ('no_match', 3, 2)
    model = Script(calls(tool_call(NONE, 'a'), tool_call(SAME, 'b')), says('Done.'))
    row = agent.converse(FILM, model, max_calls=1)
    assert (row['verdict'], row['checks']) == ('no_match', 1)


def test_a_model_that_never_calls_the_tool_gives_no_answer():
    model = Script(says('They match.'), says('Candidates 3 and 4.'))
    row = agent.converse(FILM, model, first='auto')
    assert (row['verdict'], row['ids'], row['checks'], row['requests'], row['nudged']) == ('no_call', [], 0, 2, True)
    assert model.seen[0][1] == 'auto' and model.seen[1][0][-1] == {'role': 'user', 'content': agent.NUDGE}
    reminded = agent.converse(FILM, Script(says('They match.'), calls(tool_call(SAME)), says('Done.')), first='auto')
    assert (reminded['verdict'], reminded['nudged'], reminded['requests']) == ('same', True, 3)
    other = Script(calls(tool_call(SAME, 'a', 'web_search')), calls(tool_call(SAME, 'b')), says('Done.'))
    row = agent.converse(FILM, other)
    assert (row['verdict'], row['checks'], row['requests']) == ('same', 1, 3)
    assert 'no such tool' in other.seen[1][0][3]['content'] and other.seen[1][1] == {'type': 'function', 'function': {'name': 'check_sets'}}
    stuck = Script(*[calls(tool_call(SAME, str(n), 'web_search')) for n in range(9)])
    assert agent.converse(FILM, stuck)['requests'] == agent.MAX_CALLS + 2              # and it ends


def test_a_dropped_doubt_stays_across_calls():
    doubted = call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, EVENT), 8: None})
    dropped = call('categorical', YESNO, {'values': ['yes']}, {7: {'values': ['yes']}, 8: None}, revision='they mean the same')
    row = agent.converse(POST, Script(calls(tool_call(doubted)), calls(tool_call(dropped, 'call_2')), says('Done.')))
    assert (row['verdict'], row['ids']) == ('needs_rules', [])
    assert [c['result']['verdict'] for c in row['trace']] == ['needs_rules', 'needs_rules']
    stats = agent.loop_stats([row], [POST])
    assert stats['markets_where_the_code_kept_a_dropped_doubt'] == 1 and stats['held_back_by'] == {'event': 1}
    # a doubt raised in a call that was invalid for another reason counts too
    bad = {**doubted, 'candidates': doubted['candidates'][:1]}
    row = agent.converse(POST, Script(calls(tool_call(bad)), calls(tool_call(dropped, 'call_2')), says('Done.')))
    assert [c['result']['verdict'] for c in row['trace']] == ['invalid', 'needs_rules']


# ---------------------------------------------------------------- scoring the conversations
def _row(ticker, *results, ids=None):
    last = results[-1]
    return {'ticker': ticker, 'verdict': last['verdict'], 'ids': last['polymarket_ids'] if ids is None else ids,
            'checks': len(results), 'requests': len(results) + 1, 'trace': [{'arguments': {}, 'result': r} for r in results]}


def test_three_readings_of_the_same_conversations():
    same = check(SAME)
    held = check(call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, EVENT), 8: None}), POST)
    bad = check('x')
    rows = [_row('A', bad, same), _row('B', held), _row('C', check(NONE), same),
            {'ticker': 'D', 'verdict': 'error', 'ids': [], 'checks': 0, 'requests': 0, 'trace': [], 'error': 'RuntimeError: provider HTTP 500'},
            {'ticker': 'E', 'verdict': 'no_call', 'ids': [], 'checks': 0, 'requests': 2, 'trace': []}]
    out = agent.answers(rows)
    assert {t: v['ids'] for t, v in out['agent'].items()} == {'A': [3, 4], 'B': [], 'C': [3, 4], 'D': [], 'E': []}
    assert {t: v['ids'] for t, v in out['agent_first_call'].items()} == {'A': [], 'B': [], 'C': [], 'D': [], 'E': []}
    assert {t: v['ids'] for t, v in out['agent_doubts_ignored'].items()} == {'A': [3, 4], 'B': [7], 'C': [3, 4], 'D': [], 'E': []}
    assert out['agent']['D']['reason'] == 'error: RuntimeError: provider HTTP 500' and out['agent']['B']['reason'] == 'needs_rules'
    assert out['agent_doubts_ignored']['B']['reason'] == 'same, doubts ignored'
    items = [{'ticker': t, 'label': l, 'numeric': t == 'A'} for t, l in (('A', [3, 4]), ('B', [7]), ('C', []), ('D', []), ('E', []))]
    stats = agent.loop_stats(rows, items)
    assert stats['check_sets_calls_per_market'] == {'0': 2, '1': 1, '2': 2}
    assert stats['verdict_paths'] == {'invalid > same': 1, 'needs_rules': 1, 'no_match > same': 1, 'error': 1, 'no_call': 1}
    assert stats['called_again_after_a_verdict'] == 1                                  # fixing an invalid call is not a revision
    assert stats['a_revision_made_a_match'] == {'n': 1, 'exactly_right': 0, 'markets': [
        {'ticker': 'C', 'path': 'no_match > same', 'exactly_right': False}]}
    assert stats['a_revision_dropped_a_match']['n'] == 0 and stats['markets_with_a_doubt_in_the_last_call'] == 1
    assert agent.verdicts(rows, items) == {'all': {'same': 2, 'needs_rules': 1, 'error': 1, 'no_call': 1},
                                           'ordinary': {'needs_rules': 1, 'same': 1, 'error': 1, 'no_call': 1}, 'numeric': {'same': 1}}
    table = bench.score({t: v['ids'] for t, v in out['agent'].items()}, items)
    assert agent.returned(table)['all'] == {'returned': 2, 'exact': 1, 'precision': 0.5, 'false_matches': 1, 'wrong_set': 0}
    assert agent.returned(bench.score({}, items))['all']['precision'] is None


def test_run_caches_whole_conversations_and_asks_failed_markets_again(tmp_path):
    items = [market(f'Event {i}?', '', {i: f'Event {i} happens?'}, ticker=f'K{i}') for i in range(8)]
    state = {'down': True, 'requests': 0}

    def model(messages, tool_choice):
        state['requests'] += 1
        if state['down']:
            raise RuntimeError('provider HTTP 429')
        if messages[-1]['role'] == 'tool':
            return says('Done.')
        i = json.loads(messages[1]['content'])['markets.polym'][0]['id.polym']
        return calls(tool_call(call('categorical', YESNO, ['yes'], {i: ['yes']})))

    cache = str(tmp_path / 'c.sqlite')
    rows, failures, info = agent.run(items, model, cache, 'stub')
    assert len(rows) == failures == llm.MAX_STREAK and 'in a row failed' in info['stopped_early']     # not 8 futile markets
    assert all(r['verdict'] == 'error' for r in rows) and info['requests'] == 0
    state.update(down=False, requests=0)
    rows, failures, info = agent.run(items, model, cache, 'stub')
    assert (len(rows), failures, state['requests'], info['stopped_early']) == (8, 0, 16, None)       # nothing bad was cached
    assert [r['ids'] for r in rows] == [[i] for i in range(8)] and info['requests'] == 16 and info['first_answer_utc']
    again, _, info2 = agent.run(items, model, cache, 'stub')
    assert again == rows and state['requests'] == 16 and info2['conversations_from_cache'] == 8      # a second launch is free
    agent.run(items[:1], model, cache, 'another model')
    assert state['requests'] == 18                                                                   # another setup is another cache entry

    def spent(messages, tool_choice):
        raise RuntimeError('request budget exhausted (raise --max-requests to continue)')
    rows, failures, info = agent.run(items[:3], spent, str(tmp_path / 'e.sqlite'), 'stub')
    assert rows == [] and failures == 0 and 'budget' in info['stopped_early']                        # a market never asked is not a failure


def test_a_cached_conversation_is_scored_with_the_code_as_it_is_now(tmp_path, monkeypatch):
    doubted = call('categorical', YESNO, {'values': ['yes']}, {7: ({'values': ['yes']}, EVENT), 8: None})
    dropped = call('categorical', YESNO, {'values': ['yes']}, {7: {'values': ['yes']}, 8: None})
    played = []

    def model(messages, tool_choice):
        played.append(tool_choice)
        step = sum(m['role'] == 'assistant' for m in messages)
        return [calls(tool_call('{"variable": ')), calls(tool_call(doubted, 'b')), calls(tool_call(dropped, 'c'))][step]

    cache = str(tmp_path / 'c.sqlite')
    rows, _, _ = agent.run([POST], model, cache, 'stub')
    assert [c['result']['verdict'] for c in rows[0]['trace']] == ['invalid', 'needs_rules', 'needs_rules'] and len(played) == 3
    again, _, info = agent.run([POST], model, cache, 'stub')                     # replayed: unparsable call, doubt kept
    assert again == rows and len(played) == 3 and (info['conversations_from_cache'], info['stale_cache_entries_asked_again']) == (1, 0)
    assert agent.replay(json.loads(json.dumps(rows[0])), POST) == rows[0]
    # the tool now words a verdict differently: the stored conversation was held with other code and is asked again
    real = agent.check_sets
    monkeypatch.setattr(agent, 'check_sets', lambda *a: {**real(*a), 'detail': 'reworded'})
    fresh, _, info = agent.run([POST], model, cache, 'stub')
    assert len(played) == 6 and (info['conversations_from_cache'], info['stale_cache_entries_asked_again']) == (0, 1)
    assert fresh[0]['trace'][1]['result']['detail'] == 'reworded' and fresh[0]['verdict'] == 'needs_rules'


# ---------------------------------------------------------------- the provider and the command
def test_provider_sends_the_tool_and_reports_why_a_request_was_refused(monkeypatch):
    p, sent = tb._provider(monkeypatch, [dict(tb.ANSWER, choices=[{'message': calls(tool_call(SAME))}])])
    msg = agent.Chat(p)([{'role': 'user', 'content': 'x'}], agent.FIRST['forced'])
    assert msg['tool_calls'][0]['function']['name'] == 'check_sets' and p.last['model'] == 'gpt-test-2025-04-14'
    body = json.loads(sent[-1].data)
    assert body['tools'] == agent.TOOLS and body['tool_choice'] == agent.FIRST['forced'] and body['parallel_tool_calls'] is False
    assert 'response_format' not in body and 'temperature' not in body and body['messages'] == [{'role': 'user', 'content': 'x'}]
    p, sent = tb._provider(monkeypatch, [dict(tb.ANSWER, choices=[{'message': says('hi')}])])
    agent.Chat(p, parallel=None)([{'role': 'user', 'content': 'x'}], 'auto')
    assert 'parallel_tool_calls' not in json.loads(sent[-1].data)
    refusal = io.BytesIO(json.dumps({'error': {'message': "Unknown parameter: 'parallel_tool_calls' (key test-key-not-real)"}}).encode())
    p, _ = tb._provider(monkeypatch, [HTTPError('https://example.invalid/v1/chat/completions', 400, 'x', {}, refusal)])
    with pytest.raises(RuntimeError, match="provider HTTP 400: Unknown parameter: 'parallel_tool_calls'") as stop:
        p.chat([{'role': 'user', 'content': 'x'}], agent.TOOLS)
    assert 'test-key-not-real' not in str(stop.value) and p.calls == 1                               # not retried, key not echoed


PLAN = {     # what the stand-in model does per market, one entry per request
    'KRT-95': [calls(tool_call(call('integer', SCORE, rng((96, 100)), {3: rng((96, 97)), 4: rng((98, 100)), 5: rng((90, 95))}))),
               says('Candidates 3 and 4.')],
    'KDELAY': [calls(tool_call(call('categorical', ['on time', 'delayed'], ['delayed'], {7: (['on time'], {
        'kind': 'event', 'kalshi_words': 'delayed', 'polymarket_words': 'on time'})}))), says('Held back.')],
    'KNONE': [calls(tool_call(call('categorical', ['A', 'B', 'other'], ['A'], {}))),
              calls(tool_call(call('categorical', ['A', 'B', 'other'], ['A'], {9: ['B']}, revision='added 9'), 'call_2')),
              says('No match.')]}


def _model(monkeypatch, down=lambda: False):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    monkeypatch.setattr(llm.time, 'sleep', lambda s: None)
    asked = []

    def fake_urlopen(req, timeout=None):
        if down():
            raise tb._http(503)
        body = json.loads(req.data)
        ticker = json.loads(body['messages'][1]['content'])['ticker.kalshi']
        step = sum(m['role'] == 'assistant' for m in body['messages'])
        asked.append((ticker, step, body.get('tool_choice'), body.get('parallel_tool_calls'), 'response_format' in body))
        return tb._Resp({'model': 'gpt-test-2025-04-14', 'usage': {'prompt_tokens': 10, 'completion_tokens': 2},
                         'choices': [{'message': PLAN[ticker][step]}]})
    monkeypatch.setattr(llm, 'urlopen', fake_urlopen)
    return asked


def test_the_command_runs_scores_and_resumes(monkeypatch, tmp_path, capsys):
    past = tb._past(tmp_path)
    asked = _model(monkeypatch)
    out = tmp_path / 'out'
    args = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1', '--out', str(out), '--runs', '2']
    res = json.loads(agent.main(args).read_text())
    assert len(asked) == 14 and res['requests'] == 14 and res['runs_complete'] == [1, 2] and res['failures'] == 0   # 2 + 2 + 3, twice
    assert asked[0][2:] == ({'type': 'function', 'function': {'name': 'check_sets'}}, False, False) and asked[1][2] == 'auto'
    assert res['answered_by'] == {'gpt-test-2025-04-14': 6} and res['prompt_tokens'] == 140 and res['max_calls'] == 3
    assert res['prompt_sha256'] == agent._sha(agent.SYSTEM) and len(res['tools_sha256']) == 64
    s = res['summary']
    # the method: the bucket union is found, the doubted complement is held back, the invalid call is fixed
    assert s['agent']['all']['correct_per_run'] == [2, 2] and s['agent']['all']['false_matches_per_run'] == [0, 0]
    assert s['agent']['numeric']['accuracy_run1'] == 1.0 and s['agent']['ordinary']['correct_per_run'] == [1, 1]
    assert s['agent_first_call']['all']['correct_per_run'] == [2, 2]
    assert s['agent_doubts_ignored']['all']['correct_per_run'] == [3, 3]               # the diagnostic returns the held-back match
    run1 = res['runs'][0]
    assert run1['verdicts'] == {'all': {'same': 1, 'needs_rules': 1, 'no_match': 1},
                                'ordinary': {'needs_rules': 1, 'no_match': 1}, 'numeric': {'same': 1}}
    assert run1['loop']['verdict_paths'] == {'same': 1, 'needs_rules': 1, 'invalid > no_match': 1}
    assert run1['loop']['held_back_by'] == {'event': 1} and run1['loop']['check_sets_calls_per_market'] == {'1': 2, '2': 1}
    assert run1['agent']['matches']['all'] == {'returned': 1, 'exact': 1, 'precision': 1.0, 'false_matches': 0, 'wrong_set': 0}
    # against the answers stored in 2025 (one false extra bucket): each side is alone right once
    assert run1['agent_versus']['stored_2025_gpt-4.1']['all'] == {'both': 1, 'agent_only': 1, 'other_only': 1, 'neither': 0,
                                                                  'mcnemar_exact_p': 1.0}
    assert res['reference']['stored_2025_gpt-4.1']['all']['correct'] == 2 and res['reference']['always_no_match']['all']['correct'] == 1
    trace = json.loads((out / 'run1/agent.json').read_text())
    assert [r['ticker'] for r in trace] == ['KRT-95', 'KDELAY', 'KNONE'] and trace[2]['checks'] == 2 and trace[0]['at']
    assert json.loads((out / 'run2/predictions_agent.json').read_text())['KRT-95'] == {'ids': [3, 4], 'reason': 'same'}
    assert json.loads((out / 'run1/agent.run.json').read_text())['requests_this_run'] == 7
    for file in out.rglob('*.json'):
        assert 'test-key-not-real' not in file.read_text()

    before = len(asked)                                     # a second launch is answered from the cache
    res2 = json.loads(agent.main(args).read_text())
    assert len(asked) == before and res2['summary'] == res['summary'] and res2['runs'][0]['call']['conversations_from_cache'] == 3
    limited = agent.main(args + ['--limit', '1'])           # a smoke test never overwrites the result file
    assert limited.name == 'agent_results_limit1.json' and json.loads(limited.read_text())['markets'] == 1
    agent.main(args + ['--first-call', 'required', '--no-parallel-flag', '--runs', '1'])
    assert asked[-7][2:4] == ('required', None) and len(asked) == before + 7           # another setup is asked afresh
    capsys.readouterr()


def test_the_command_lines_the_agent_up_with_an_earlier_run(monkeypatch, tmp_path, capsys):
    import run_all
    past = tb._past(tmp_path)
    tb._model(monkeypatch, {'KRT-95': [3, 4, 5], 'KDELAY': [7], 'KNONE': [9]})
    base = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1', '--runs', '1']
    run_all.main(base + ['--out', str(tmp_path / 'earlier')])
    _model(monkeypatch)
    res = json.loads(agent.main(base + ['--out', str(tmp_path / 'out'), '--compare', str(tmp_path / 'earlier')]).read_text())
    run1 = res['runs'][0]
    assert set(run1['others']) == {'prompt_2025_rerun', 'ours_strict', 'ours_doubts_ignored'}
    assert run1['others']['prompt_2025_rerun']['all']['correct'] == 1 and run1['others']['ours_strict']['all']['correct'] == 2
    assert run1['agent_versus']['prompt_2025_rerun']['all'] == {'both': 0, 'agent_only': 2, 'other_only': 1, 'neither': 0,
                                                                'mcnemar_exact_p': 1.0}
    assert run1['agent_versus']['ours_strict']['all']['both'] == 2
    assert not list((tmp_path / 'earlier').rglob('*agent*'))                           # the earlier run is only read
    capsys.readouterr()


def test_a_broken_run_is_marked_incomplete_and_resumes(monkeypatch, tmp_path, capsys):
    past = tb._past(tmp_path)
    state = {'down': True}
    asked = _model(monkeypatch, down=lambda: state['down'])
    monkeypatch.setattr(llm, 'MAX_STREAK', 2)
    args = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
            '--out', str(tmp_path / 'out'), '--runs', '1']
    res = json.loads(agent.main(args).read_text())
    assert res['runs_complete'] == [] and res['summary'] is None and not asked and res['failures'] == 2
    assert 'in a row failed' in res['runs'][0]['call']['stopped_early']
    assert 'Run the same command again' in capsys.readouterr().err
    state['down'] = False
    res = json.loads(agent.main(args).read_text())
    assert res['runs_complete'] == [1] and res['failures'] == 0 and len(asked) == 7
    assert res['summary']['agent']['all']['correct_per_run'] == [2]
    capsys.readouterr()


def test_the_prompt_and_the_tool_say_what_the_code_does():
    p = agent.SYSTEM
    assert f'You may call it at most {agent.MAX_CALLS} times.' in p and 'The verdict of your last check_sets call is final.' in p
    for word in ('"same", "complement", "no_match", "needs_rules"', '"invalid"', '"revision"', 'READING RULES', 'DOUBTS') + agent.KINDS:
        assert word in p
    fn = agent.TOOLS[0]['function']
    assert fn['name'] == 'check_sets' and fn['parameters']['required'] == ['variable', 'domain', 'universe', 'kalshi', 'candidates', 'revision']
    doubt = fn['parameters']['properties']['candidates']['items']['properties']['doubt']
    assert doubt['properties']['kind']['enum'] == list(agent.KINDS)
    assert all(v in fn['description'] for v in ('"same"', '"complement"', '"no_match"', '"needs_rules"', '"invalid"'))
    json.dumps(agent.TOOLS)
