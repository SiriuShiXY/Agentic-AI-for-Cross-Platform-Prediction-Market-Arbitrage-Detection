"""The relations mode of agent.py: check_sets with a step and a fit per candidate. No model, no network."""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent      # noqa: E402
import relations  # noqa: E402


def item(*cands, title='Will the upper bound be above 4.25% following the June meeting?', sub='Above 4.25%'):
    return {'ticker': 'K-1', 'series': 'K', 'title': title, 'sub': sub,
            'candidates': [{'id': i, 'question': q, 'event': e, 'event_title': e} for i, q, e in cands]}


def iv(lo, hi, lc=False, rc=False):
    return {'intervals': [{'lo': lo, 'hi': hi, 'left_closed': lc, 'right_closed': rc}]}


def rg(lo, hi):
    return {'ranges': [{'lo': lo, 'hi': hi}]}


def call(domain, universe, kalshi, cands, step=None):
    return {'variable': 'v', 'domain': domain, 'universe': universe, 'step': step, 'kalshi': kalshi, 'revision': None,
            'candidates': [{'id': i, 'set': b, 'fit': fit, 'doubt': d} for i, b, fit, d in cands]}


def rels(result, status='returned'):
    return {(r['relation'], tuple(r['polymarket_ids']), r['basis']) for r in result['relations'] if r['status'] == status}


# ---------------------------------------------------------------- the prompts
def test_the_approved_prompts_and_tool_are_untouched():
    assert hashlib.sha256(agent.SYSTEM.encode()).hexdigest().startswith('a43468e0')
    assert hashlib.sha256(agent.SYSTEM_RULES.encode()).hexdigest().startswith('63ca5f8e')
    assert 'fit' not in str(agent.TOOLS) and 'step' not in agent.TOOLS[0]['function']['parameters']['properties']


def test_the_relations_prompt_is_the_approved_one_with_the_listed_changes():
    for base, new, with_rules in ((agent.SYSTEM, agent.SYSTEM_REL, False), (agent.SYSTEM_RULES, agent.SYSTEM_RULES_REL, True)):
        text = base
        for _what, old, repl, where in agent.REL_CHANGES:
            if where == 'both' or with_rules:
                assert text.count(old) == 1
                text = text.replace(old, repl)
        assert text == new
        back = new
        for _what, old, repl, where in reversed(agent.REL_CHANGES):
            if where == 'both' or with_rules:
                back = back.replace(repl, old)
        assert back == base
    props = agent.TOOLS_REL[0]['function']['parameters']['properties']
    assert props['candidates']['items']['properties']['fit']['enum'] == ['exact', 'at_least', 'at_most']
    assert 'step' in agent.TOOLS_REL[0]['function']['parameters']['required']
    assert 'needs_review' in agent.TOOLS_RULES_REL[0]['function']['description']


def test_the_message_names_the_event_of_each_candidate_only_in_relations_mode():
    it = item((1, 'q1', 'Event A'), (2, 'q2', 'Event B'))
    assert 'event.polym' not in agent.record(it)['markets.polym'][0]
    assert [m['event.polym'] for m in agent.record(it, None, True)['markets.polym']] == ['Event A', 'Event B']


# ---------------------------------------------------------------- one-sided markets
def test_a_level_after_a_meeting_against_levels_reached_before_a_date():
    """Above 4.25 after June: inside "reach 4.25 or higher" for certain, inside "reach 4.5 or higher"
    only if the rate moves in quarter points; "fall to 4.25 or lower" completes it."""
    it = item((1, 'reach 4.0% or higher before 2027?', 'hit'), (2, 'reach 4.25% or higher before 2027?', 'hit'),
              (3, 'reach 4.5% or higher before 2027?', 'hit'), (4, 'fall to 4.25% or lower before 2027?', 'hit'),
              (5, 'fall to 4.0% or lower before 2027?', 'hit'))
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None),
                              [(1, iv('4.0', None, True), 'at_least', None), (2, iv('4.25', None, True), 'at_least', None),
                               (3, iv('4.5', None, True), 'at_least', None), (4, iv('0', '4.25', True, True), 'at_least', None),
                               (5, iv('0', '4.0', True, True), 'at_least', None)], '0.25'), it, None, None, True)
    assert r['verdict'] == 'related' and r['polymarket_ids'] == []
    assert rels(r) == {('kalshi_inside', (2,), 'exact'), ('exhaustive', (4,), 'exact'), ('kalshi_inside', (3,), 'grid')}
    assert 'NO Kalshi + YES 2' in r['detail'] and 'multiples of 0.25 only' in r['detail']


def test_at_most_gives_inside_kalshi_and_cannot_both_be_yes():
    it = item((1, 'Hike by the June meeting?', 'by'), (2, 'No hike in 2026?', 'count'),
              title='Will the Fed hike by December 31, 2026?', sub='Before 2027')
    r = agent.check_sets(call('categorical', ['yes', 'no'], {'values': ['yes']},
                              [(1, {'values': ['yes']}, 'at_most', None), (2, {'values': ['no']}, 'at_most', None)]), it, None, None, True)
    assert r['verdict'] == 'related'
    assert rels(r) == {('polymarket_inside', (1,), 'exact'), ('exclusive', (2,), 'exact')}


def test_an_at_least_set_cannot_make_a_match_and_no_tie_is_no_match():
    it = item((1, 'reach 4.25% or higher before 2027?', 'hit'))
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None, True),
                              [(1, iv('4.25', None, True), 'at_least', None)]), it, None, None, True)
    assert r['verdict'] == 'related' and rels(r) == {('kalshi_inside', (1,), 'exact')}
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None, True),
                              [(1, iv('5', None, True), 'at_least', None)]), it, None, None, True)
    assert r['verdict'] == 'no_match' and r['relations'] == []


# ---------------------------------------------------------------- the step
DECISION = [(11, '50+ bps decrease after June?', 'dec'), (12, '25 bps decrease after June?', 'dec'), (13, 'No change after June?', 'dec'),
            (14, '25 bps increase after June?', 'dec'), (15, '50+ bps increase after June?', 'dec')]


def decision(kalshi, step):
    """Change in basis points; Polymarket rounds a cut of 1 to 24 up to its 25 bucket."""
    return call('integer', rg(None, None), kalshi,
                [(11, rg(None, -26), 'exact', None), (12, rg(-25, -1), 'exact', None), (13, rg(0, 0), 'exact', None),
                 (14, rg(1, 25), 'exact', None), (15, rg(26, None), 'exact', None)], step)


def test_a_bucket_that_rounds_is_wider_exactly_and_the_same_on_the_grid():
    it = item(*DECISION, title='Will the Fed cut by 25bps in June?', sub='Cut 25bps')
    r = agent.check_sets(decision(rg(-25, -25), None), it, None, None, True)
    assert r['verdict'] == 'related' and rels(r) == {('kalshi_inside', (12,), 'exact')}
    r = agent.check_sets(decision(rg(-25, -25), 25), it, None, None, True)
    assert r['verdict'] == 'same' and r['polymarket_ids'] == [12] and 'multiples of 25' in r['detail']
    assert rels(r) == {('kalshi_inside', (12,), 'exact'), ('equivalent', (12,), 'grid')}
    assert r['_log']['match_basis'] == 'grid' and r['_log']['step'] == '25'


def test_more_than_25_is_50_or_more_on_the_grid():
    it = item(*DECISION, title='Will the Fed cut by >25bps in June?', sub='Cut >25bps')
    args = decision(rg(None, -26), 25)
    args['candidates'][0]['set'] = rg(None, -50)             # "50+ bps" written as 50 or more
    args['candidates'][1]['set'] = rg(-49, -1)
    r = agent.check_sets(args, it, None, None, True)
    assert r['verdict'] == 'same' and r['polymarket_ids'] == [11]
    assert ('polymarket_inside', (11,), 'exact') in rels(r) and ('equivalent', (11,), 'grid') in rels(r)


def test_without_relations_mode_the_step_is_not_read():
    it = item(*DECISION, title='Will the Fed cut by 25bps in June?', sub='Cut 25bps')
    r = agent.check_sets(decision(rg(-25, -25), 25), it)
    assert r['verdict'] == 'no_match' and 'relations' not in r


# ---------------------------------------------------------------- groups
BUCKETS = [(21, 'upper bound 3.25% at the end of 2026?', 'end'), (22, 'upper bound 3.5% at the end of 2026?', 'end'),
           (23, 'upper bound 3.75% at the end of 2026?', 'end'), (24, 'upper bound 4.0% or higher at the end of 2026?', 'end'),
           (25, 'upper bound 3.0% or lower at the end of 2026?', 'end')]


def test_buckets_that_round_cover_the_no_side_exactly_and_the_yes_side_on_the_grid():
    """Kalshi: above 3.50. The buckets round to the nearest quarter point. Up to 3.50 they cover the
    Kalshi NO side whatever happens; above 3.50 they are the Kalshi YES side only on the grid."""
    it = item(*BUCKETS, title='Will the upper bound be above 3.50% following the Dec meeting?', sub='Above 3.50%')
    r = agent.check_sets(call('continuous', iv(None, None), iv('3.5', None),
                              [(21, iv('3.125', '3.375', True), 'exact', None), (22, iv('3.375', '3.625', True), 'exact', None),
                               (23, iv('3.625', '3.875', True), 'exact', None), (24, iv('3.875', None, True), 'exact', None),
                               (25, iv(None, '3.125'), 'exact', None)], '0.25'), it, None, None, True)
    assert r['verdict'] == 'same' and r['polymarket_ids'] == [23, 24] and r['_log']['match_basis'] == 'grid'
    assert rels(r) == {('cover_no', (21, 22, 25), 'exact'), ('cover_yes', (22, 23, 24), 'exact'), ('cover_yes', (23, 24), 'grid')}


def test_buckets_written_as_points_match_only_on_the_grid():
    it = item(*BUCKETS, title='Will the upper bound be above 3.50% following the Dec meeting?', sub='Above 3.50%')
    pt = lambda x: iv(x, x, True, True)   # noqa: E731
    r = agent.check_sets(call('continuous', iv(None, None), iv('3.5', None),
                              [(21, pt('3.25'), 'exact', None), (22, pt('3.5'), 'exact', None), (23, pt('3.75'), 'exact', None),
                               (24, iv('4', None, True), 'exact', None), (25, iv(None, '3', False, True), 'exact', None)], '0.25'),
                         it, None, None, True)
    assert r['verdict'] == 'same' and r['polymarket_ids'] == [23, 24]
    # as written, a single point bucket lies inside a side: true, and all that holds off the grid
    assert rels(r) == {('cover_yes', (23, 24), 'grid'), ('cover_no', (21, 22, 25), 'grid'),
                       ('polymarket_inside', (23,), 'exact'), ('polymarket_inside', (24,), 'exact'),
                       ('exclusive', (21,), 'exact'), ('exclusive', (22,), 'exact'), ('exclusive', (25,), 'exact')}
    none = agent.check_sets(call('continuous', iv(None, None), iv('3.5', None),
                                 [(21, pt('3.25'), 'exact', None), (22, pt('3.5'), 'exact', None), (23, pt('3.75'), 'exact', None),
                                  (24, iv('4', None, True), 'exact', None), (25, iv(None, '3', False, True), 'exact', None)], None),
                            it, None, None, True)
    assert none['verdict'] == 'related' and {r['basis'] for r in none['relations']} == {'exact'} and len(none['relations']) == 5


def test_a_partition_does_not_list_every_other_bucket():
    """Kalshi equals one bucket: the other buckets cannot be YES with it, but that follows from the match."""
    it = item(*DECISION, title='Will the Fed hold in June?', sub='No change')
    r = agent.check_sets(decision(rg(0, 0), 25), it, None, None, True)
    assert r['verdict'] == 'same' and rels(r) == {('equivalent', (13,), 'exact')}


def test_nested_thresholds_keep_the_tightest_per_event_only():
    it = item((1, 'hit 4.5% before 2027?', 'high'), (2, 'hit 4.6% before 2027?', 'high'), (3, 'hit 4.6% by June?', 'other'),
              title='Will the 10Y yield be above 4.70% on June 30?', sub='Above 4.70%')
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.7', None),
                              [(1, iv('4.5', None, True), 'at_least', None), (2, iv('4.6', None, True), 'at_least', None),
                               (3, iv('4.5', None, True), 'at_least', None)]), it, None, None, True)
    assert rels(r) == {('kalshi_inside', (2,), 'exact'), ('kalshi_inside', (3,), 'exact')}


# ---------------------------------------------------------------- doubts, input checks, the conversation
def test_a_doubt_holds_a_relation_back():
    it = item((2, 'reach 4.25% or higher before 2027?', 'hit'))
    d = {'kind': 'source', 'kalshi_words': 'upper bound', 'polymarket_words': 'reach'}
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None), [(2, iv('4.25', None, True), 'at_least', d)]),
                         it, None, None, True)
    assert r['verdict'] == 'needs_rules' and rels(r) == set() and rels(r, 'held') == {('kalshi_inside', (2,), 'exact')}
    assert r['_log']['held_back_by'] == [2]
    texts = {'kalshi': {'rules_primary': 'the upper bound'}, 2: {'description': 'reach the level'}}
    r = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None), [(2, iv('4.25', None, True), 'at_least', d)]),
                         it, None, texts, True)
    assert r['verdict'] == 'needs_review'


def test_bad_step_and_bad_fit_are_invalid():
    it = item((2, 'reach 4.25% or higher before 2027?', 'hit'))
    ok = [(2, iv('4.25', None, True), 'at_least', None)]
    assert agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None), ok, 'quarter'), it, None, None, True)['verdict'] == 'invalid'
    assert agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None), ok, 0), it, None, None, True)['verdict'] == 'invalid'
    assert agent.check_sets(call('integer', rg(0, None), rg(1, None), [(2, rg(2, None), 'at_least', None)], '0.5'), it, None, None, True)['verdict'] == 'invalid'
    bad = agent.check_sets(call('continuous', iv('0', None, True), iv('4.25', None), [(2, iv('4.25', None, True), 'roughly', None)]),
                           it, None, None, True)
    assert bad['verdict'] == 'invalid' and '"fit"' in bad['detail']
    missing = call('continuous', iv('0', None, True), iv('4.25', None), ok)
    del missing['candidates'][0]['fit'], missing['step']       # both default: exact, no step
    r = agent.check_sets(missing, it, None, None, True)       # read as exact, "4.25 or more" contains "above 4.25"
    assert r['verdict'] == 'related' and rels(r) == {('kalshi_inside', (2,), 'exact')} and r['_log']['step'] is None


def test_no_point_on_the_grid():
    import sympy as s
    q = s.Rational(1, 4)
    assert relations.no_point(s.Interval(s.Rational(7, 2), s.Rational(15, 4), True, True), q)
    assert not relations.no_point(s.Interval(s.Rational(7, 2), s.Rational(15, 4), True, False), q)
    assert not relations.no_point(s.Interval(3, s.oo, True, True), q)
    assert relations.no_point(s.EmptySet, q) and relations.no_point(s.EmptySet)
    assert not relations.no_point(s.FiniteSet(s.Rational(1, 2)), q) and relations.no_point(s.FiniteSet(s.Rational(1, 3)), q)


def test_the_conversation_uses_the_relations_prompt_and_replays():
    it = item((2, 'reach 4.25% or higher before 2027?', 'Hit before 2027'))
    args = call('continuous', iv('0', None, True), iv('4.25', None), [(2, iv('4.25', None, True), 'at_least', None)], '0.25')
    seen = []

    def chat(messages, tool_choice):
        seen.append([m['content'] for m in messages if m['role'] in ('system', 'user')])
        if len(seen) == 1:
            import json
            return {'content': None, 'tool_calls': [{'id': 'c1', 'function': {'name': 'check_sets', 'arguments': json.dumps(args)}}]}
        return {'content': 'Related.'}

    row = agent.converse(it, chat, rel=True)
    assert seen[0][0] == agent.SYSTEM_REL and '"event.polym": "Hit before 2027"' in seen[0][1]
    assert row['verdict'] == 'related' and row['ids'] == []
    assert [(r['relation'], r['polymarket_ids'], r['basis']) for r in row['relations']] == [('kalshi_inside', [2], 'exact')]
    assert agent.replay(row, it, None, True)['relations'] == row['relations']
    assert agent.replay(row, it, None, False) is None           # the same call without the mode says something else


def test_hedges_of_every_relation():
    assert relations.legs('equivalent', [7]) == [[['kalshi', None, 'NO'], ['polymarket', 7, 'YES']], [['kalshi', None, 'YES'], ['polymarket', 7, 'NO']]]
    assert relations.legs('cover_no', [7, 8]) == [[['kalshi', None, 'YES'], ['polymarket', 7, 'YES'], ['polymarket', 8, 'YES']]]
    assert relations.legs('exclusive', [7]) == [[['kalshi', None, 'NO'], ['polymarket', 7, 'NO']]]
