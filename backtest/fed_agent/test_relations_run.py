"""The relations run without data and without a model: which markets are compared, what is sent, what is written.

Every market below is invented, in the layout of the data set's contracts.jsonl. A scripted stand-in
plays the model, so the sets it writes are not readings of anything."""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'baseline300'))
sys.path.insert(0, str(HERE.parent / 'fed_replay'))
import agent          # noqa: E402
import llm            # noqa: E402
import blocks         # noqa: E402
import relations_run as rr  # noqa: E402
import replay as R    # noqa: E402
import test_bench as tb  # noqa: E402
from test_fed import _k, _p  # noqa: E402

MOVES = ['cut 50+', 'cut 25', 'no change', 'hike 25+']
DOUBT = {'kind': 'event', 'kalshi_words': '>25bps', 'polymarket_words': '50+ bps'}


def _data(tmp_path):
    """Two meetings on both venues, a level after the June meeting, "a cut by" and "rates hit" on Polymarket."""
    rows = []
    for month, base in (('June', 1000), ('July', 1100)):
        ev = f'KXFEDDECISION-26{month[:3].upper()}'
        for code, what, label in (('H0', 'Hike rates by 0bps', 'Fed maintains rate'), ('C25', 'Cut rates by 25bps', 'Cut 25bps'),
                                  ('C26', 'Cut rates by >25bps', 'Cut >25bps'), ('H25', 'Hike rates by 25bps', 'Hike 25bps')):
            rows.append(_k(f'{ev}-{code}', f'Will the Federal Reserve {what} at their {month} 2026 meeting?', label, ev,
                           f'Fed decision in {month[:3]} 2026?', 'KXFEDDECISION', f'Resolves Yes on a {label} at the {month} 2026 meeting.'))
        pe = f'fed-decision-in-{month.lower()}'
        for n, (what, label) in ((0, ('decrease interest rates by 50+ bps', '50+ bps decrease')), (1, ('decrease interest rates by 25 bps', '25 bps decrease')),
                                 (2, ('increase interest rates by 25+ bps', '25+ bps increase')), (9, ('make no change to interest rates', 'No change'))):
            rows.append(_p(f'0x{month.lower()}{n}', base + n, f'Will the Fed {what} after the {month} 2026 meeting?', label, pe, f'Fed decision in {month}?',
                           f'Resolves by the change in the upper bound after the {month} 2026 meeting.'))
    rows.append(_k('KXFED-26JUN-T4.00', "Will the upper bound of the federal funds rate be above 4.00% following the Fed's June 2026 meeting?",
                   'Above 4.00%', 'KXFED-26JUN', 'Fed funds rate after Jun 2026 meeting?', 'KXFED', 'Resolves Yes if the upper bound is above 4.00%.'))
    rows.append(_k('KXBALANCESHEET-26-T6', 'Will the Fed balance sheet be above $6 trillion at the end of 2026?', 'Above 6T', 'KXBALANCESHEET-26',
                   None, 'KXBALANCESHEET', 'Resolves Yes if total assets are above 6 trillion.'))
    for n, month in ((1200, 'June'), (1201, 'July')):
        rows.append(_p(f'0xby{n}', n, f'Fed rate cut by {month} 2026 meeting?', month, 'fed-rate-cut-by', 'Fed rate cut by...?',
                       f'Resolves Yes if the upper bound is lowered at any meeting up to the {month} 2026 meeting.'))
    rows.append(_p('0xhit', 1300, 'Will the upper bound of the target federal funds rate hit 4.25% or higher before 2027?', '4.25%',
                   'what-will-fed-rates-hit', 'What will Fed rates hit before 2027?', 'Resolves Yes if the upper bound is 4.25% or higher at any time before 2027.'))
    path = tmp_path / 'contracts.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
    k, p = 'KALSHI', 'POLYMARKET'
    pairs = {'generated_by': 'a person, by hand', 'pairs': [
        {'pair_id': 'jun-C25', 'relation': 'equivalent', 'rules_match': 'yes', 'a': {'venue': k, 'market_id': 'KXFEDDECISION-26JUN-C25'},
         'b': {'venue': p, 'market_id': '0xjune1'}},
        {'pair_id': 'jun-C25-in-cutby', 'relation': 'subset', 'rules_match': 'yes', 'a': {'venue': k, 'market_id': 'KXFEDDECISION-26JUN-C25'},
         'b': {'venue': p, 'market_id': '0xby1200'}},
        {'pair_id': 'jun-T4.00-in-hit', 'relation': 'subset', 'rules_match': 'unclear', 'a': {'venue': k, 'market_id': 'KXFED-26JUN-T4.00'},
         'b': {'venue': p, 'market_id': '0xhit'}},
        {'pair_id': 'jul-H0-group', 'relation': 'group', 'rules_match': 'yes',
         'hedges': [{'legs': [[k, 'KXFEDDECISION-26JUL-H0', 'YES'], [p, '0xjuly0', 'YES'], [p, '0xjuly1', 'YES'], [p, '0xjuly2', 'YES']]}]},
        {'pair_id': 'jun-C26', 'relation': 'equivalent', 'rules_match': 'unclear', 'a': {'venue': k, 'market_id': 'KXFEDDECISION-26JUN-C26'},
         'b': {'venue': p, 'market_id': '0xjune0'}},
        {'pair_id': 'jul-C25', 'relation': 'equivalent', 'rules_match': 'yes', 'a': {'venue': k, 'market_id': 'KXFEDDECISION-26JUL-C25'},
         'b': {'venue': p, 'market_id': '0xjuly1'}}]}
    (tmp_path / 'pairs.json').write_text(json.dumps(pairs), encoding='utf-8')
    return path, tmp_path / 'pairs.json'


def _plan(ticker, ids):
    """What the stand-in answers for one message: [first answer, second answer]."""
    base = 1000 if '26JUN' in ticker else 1100
    own = {base: ['cut 50+'], base + 1: ['cut 25'], base + 2: ['hike 25+'], base + 9: ['no change']}

    def call(kalshi, sets, domain='categorical', universe=None, step=None):
        cands = []
        for i in ids:
            v = sets.get(i)
            cands.append({'id': i, 'set': v[0] if v else None, 'fit': v[1] if v else 'exact', 'doubt': v[2] if v and len(v) > 2 else None})
        return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_1', 'type': 'function', 'function': {
            'name': 'check_sets', 'arguments': json.dumps({'variable': 'the decision', 'domain': domain, 'universe': universe or {'values': MOVES},
                                                           'step': step, 'kalshi': kalshi, 'candidates': cands, 'revision': None})}}]}
    done = {'role': 'assistant', 'content': 'Done.'}
    exact = {i: ({'values': v}, 'exact') for i, v in own.items() if i in ids}
    code = ticker.rsplit('-', 1)[-1]
    here = base in ids                                    # the message that shows this meeting's Polymarket event
    cuts = ({'values': ['cut 50+', 'cut 25']}, 'at_least')
    if ticker == 'KXFED-26JUN-T4.00' and 1300 in ids:     # a level after the meeting, inside "hit 4.25 or higher" on the grid only
        reach = {'intervals': [{'lo': '4.25', 'hi': None, 'left_closed': True, 'right_closed': False}]}
        return [call({'intervals': [{'lo': '4.00', 'hi': None, 'left_closed': False, 'right_closed': False}]}, {1300: (reach, 'at_least')},
                     'continuous', {'intervals': [{'lo': '0', 'hi': None, 'left_closed': True, 'right_closed': False}]}, '0.25'), done]
    if ticker.startswith('KXFEDDECISION') and code == 'C25' and base == 1000:
        if here:
            return [call({'values': ['cut 25']}, exact), done]                                        # same: one market
        return [call({'values': ['cut 25']}, {1200: cuts, 1201: cuts}), done]                          # inside "a cut by"
    if ticker.startswith('KXFEDDECISION') and code == 'H0' and here:
        if base == 1000:
            return [call({'values': ['no change']}, exact), done]                                     # same
        return [call({'values': ['no change']}, {i: s for i, s in exact.items() if i != base + 9}), done]   # the other three together
    if ticker.startswith('KXFEDDECISION') and code == 'C26' and base == 1000 and here:
        return [call({'values': ['cut 50+']}, {**exact, base: ({'values': ['cut 50+']}, 'exact', DOUBT)}), done]   # the same market is doubted
    if ticker.startswith('KXFEDDECISION') and code == 'H25' and base == 1000 and here:
        return [call({'values': ['hike 25+']}, exact), done]                                          # same, not in the list
    return [call({'values': ['yes']}, {}, universe={'values': ['yes', 'no']}), done]                  # every candidate null


def _model(monkeypatch, down=()):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    monkeypatch.delenv('SEMANTIC_API_KEY', raising=False)
    monkeypatch.setattr(llm.time, 'sleep', lambda s: None)
    asked = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data)
        user = json.loads(body['messages'][1]['content'])
        ticker = user['ticker.kalshi']
        if ticker in down:
            raise tb._http(503)
        step = sum(m['role'] == 'assistant' for m in body['messages'])
        asked.append({'ticker': ticker, 'step': step, 'rules': 'rules.kalshi' in user, 'system': body['messages'][0]['content'], 'user': user,
                      'tools': body['tools'], 'text': req.data.decode()})
        return tb._Resp({'model': 'gpt-test-2025-04-14', 'usage': {'prompt_tokens': 100, 'completion_tokens': 20},
                         'choices': [{'message': _plan(ticker, [m['id.polym'] for m in user['markets.polym']])[step]}]})
    monkeypatch.setattr(llm, 'urlopen', fake_urlopen)
    return asked


def _args(tmp_path, *more):
    contracts, pairs = _data(tmp_path)
    return ['--contracts', str(contracts), '--pairs', str(pairs), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
            '--out', str(tmp_path / 'out'), '--pack', '5', *more]


# ---------------------------------------------------------------- which markets are compared
def test_subjects_and_times_read_from_titles():
    ym = lambda y, m: y * 12 + m - 1   # noqa: E731
    assert blocks.subjects('Will the Federal Reserve Cut rates by 25bps at their June 2026 meeting?') == {'policy rate'}
    assert blocks.subjects('Will the 10-year Treasury yield close above 4.50% on June 30, 2026?') == {'treasury yield 10y'}
    assert blocks.subjects('Will the 2-year Treasury yield hit 4.6% in 2026?') == {'treasury yield 2y'}
    assert blocks.subjects('How many dissents at the June 2026 Fed meeting?') == {'dissent'}
    assert blocks.subjects('Will it rain in Paris?') == set()
    assert blocks.scope('Will the Federal Reserve Cut rates by 25bps at their June 2026 meeting?') == {'kind': 'moment', 'lo': ym(2026, 6), 'hi': ym(2026, 6)}
    assert blocks.scope('Fed rate cut by June 2026 meeting?') == {'kind': 'window', 'lo': None, 'hi': ym(2026, 6)}
    assert blocks.scope('Will the upper bound hit 4.25% or higher before 2027?') == {'kind': 'window', 'lo': None, 'hi': ym(2026, 12)}
    assert blocks.scope('How many Fed rate cuts in 2026?') == {'kind': 'window', 'lo': ym(2026, 1), 'hi': ym(2026, 12)}
    assert blocks.scope('Will the Fed cut rates in Q3 2026?') == {'kind': 'window', 'lo': ym(2026, 7), 'hi': ym(2026, 9)}
    assert blocks.scope('Fed decisions (Apr-Jun-Jul)', '', 'the April, June and July 2026 meetings') == {'kind': 'window', 'lo': ym(2026, 4), 'hi': ym(2026, 7)}
    assert blocks.scope('Will the Fed cut rates by 25bps?') is None                      # "by 25bps" is not a date, "may" is not a month
    assert blocks.scope('The Fed may cut rates', 'KXFEDDECISION-26SEP-C25') == {'kind': 'moment', 'lo': ym(2026, 9), 'hi': ym(2026, 9)}
    assert blocks.scope('Will the Fed cut rates in July?', '', 'after the meeting of July 28-29, 2026')['hi'] == ym(2026, 7)
    assert blocks.scope('Will the Fed cut rates in July?', '', '', 2026)['hi'] == ym(2026, 7)   # the year most titles name, as a last resort


def test_two_moments_need_the_same_month_and_a_window_must_reach_the_moment():
    june, july = blocks.scope('at the June 2026 meeting'), blocks.scope('at the July 2026 meeting')
    by_june, in_2026, before_2027 = blocks.scope('by June 2026'), blocks.scope('in 2026'), blocks.scope('before 2027')
    assert blocks.together(june, june) and not blocks.together(june, july)
    assert blocks.together(june, by_june) and not blocks.together(july, by_june)        # a moment after the window has closed
    assert blocks.together(july, in_2026) and blocks.together(july, before_2027) and blocks.together(by_june, in_2026)
    assert not blocks.together(blocks.scope('in 2027'), by_june)
    assert blocks.together(None, june)                                                 # an unknown time fits everything


def test_the_candidates_are_whole_events_on_the_same_subject_and_time(tmp_path):
    contracts, _ = _data(tmp_path)
    kalshi, poly = rr.fed_items.load(contracts)
    its = blocks.build(kalshi, poly, 5)
    by = {}
    for i in its:
        by.setdefault(i['ticker'], []).append(i)
    assert 'KXBALANCESHEET-26-T6' not in by                                            # nothing on Polymarket is about it: no message
    june = by['KXFEDDECISION-26JUN-C25']
    assert [i['key'] for i in june] == ['KXFEDDECISION-26JUN-C25#1', 'KXFEDDECISION-26JUN-C25#2'] and june[0]['parts'] == 2
    assert [c['id'] for c in june[0]['candidates']] == [1000, 1001, 1002, 1009]         # its own meeting, never the July one
    assert [c['id'] for c in june[1]['candidates']] == [1200, 1201, 1300]               # "a cut by", whole, and "rates hit"
    assert june[1]['candidates'][0]['event_title'] == 'Fed rate cut by...?'
    july = [c['id'] for i in by['KXFEDDECISION-26JUL-H0'] for c in i['candidates']]
    assert july == [1100, 1101, 1102, 1109, 1200, 1201, 1300]                           # the event is shown whole: "by June" comes with "by July"
    assert all(len(i['candidates']) <= 5 for i in its)
    one = blocks.build(kalshi, poly, 20)
    assert len(one) == 9 and all(i['parts'] == 1 for i in one)
    assert {c['id'] for i in blocks.build(kalshi, poly, 1) if i['ticker'] == 'KXFED-26JUN-T4.00' for c in i['candidates']} == \
        {1000, 1001, 1002, 1009, 1200, 1201, 1300}                                      # an event larger than the pack is a message of its own


# ---------------------------------------------------------------- the run
def test_check_needs_no_key_and_asks_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('SEMANTIC_API_KEY', raising=False)
    monkeypatch.setattr(llm, 'urlopen', lambda *a, **k: pytest.fail('a request was made'))
    rep = rr.main(_args(tmp_path, '--check')[:-1] + ['--check'])
    assert rep['messages'] == 18 and rep['kalshi_markets_with_candidates'] == 9 and rep['candidates'] == 63
    assert rep['hand_written_list']['entries'] == 6
    assert all(r['markets_among_the_candidates'] == r['entries'] for r in rep['hand_written_list_among_the_candidates'].values())
    assert rep['message_characters']['rules']['total'] > rep['message_characters']['titles']['total']
    with pytest.raises(SystemExit):
        rr.main(_args(tmp_path))                                                       # a real run without a key stops at once


def test_both_ways_the_pair_file_and_what_was_found_again(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch)
    summary = rr.main(_args(tmp_path))
    out = tmp_path / 'out'
    assert (out / 'COMPLETE').exists()
    # what was sent: the relations prompt and tool, the rules only in the first way, never how a market settled
    assert {a['system'] for a in asked if a['rules']} == {agent.SYSTEM_RULES_REL} and {a['system'] for a in asked if not a['rules']} == {agent.SYSTEM_REL}
    assert all('fit' in json.dumps(a['tools']) and 'event.polym' in a['user']['markets.polym'][0] for a in asked)
    assert sum(a['rules'] and a['step'] == 0 for a in asked) == 18 and sum(not a['rules'] and a['step'] == 0 for a in asked) == 18
    assert not any(w in a['text'] for a in asked for w in ('finalized', 'settled_at', 'resolved_to', 'final_prices', '3.87'))
    for way in ('rules', 'titles'):
        m = summary['ways'][way]
        assert m['call']['complete'] and m['call']['answered'] == 18 and m['call']['failures'] == 0
        assert m['call']['prompt_sha256'] == agent._sha(rr.prompt(way)[0])
        assert m['conversations_ended_as'] == {'no_match': 11, 'same': 3, 'complement': 2, 'related': 2}
        assert m['relations']['returned'] == 14 and m['relations']['held_back'] == 1
        assert m['relations']['by_relation_basis_status'] == {
            'equivalent|exact|returned': 3, 'equivalent|exact|held': 1, 'kalshi_inside|exact|returned': 2, 'kalshi_inside|grid|returned': 1,
            'exclusive|exact|returned': 6, 'cover_no|exact|returned': 2}
        assert m['steps_given'] == {'None': 17, '0.25': 1} and m['fits_given'] == {'exact': 19, 'at_least': 3}
        table = m['against_hand_written_list']['per_relation']
        assert table['equivalent|yes'] == {'entries': 2, 'found_as_written': 1, 'found_with_the_grid': 1, 'found_or_held_back': 1, 'not_found': ['jul-C25']}
        assert table['subset|yes']['found_as_written'] == 1 and table['group|yes']['found_as_written'] == 1
        assert table['subset|unclear'] == {'entries': 1, 'found_as_written': 0, 'found_with_the_grid': 1, 'found_or_held_back': 1, 'not_found': []}
        assert table['equivalent|unclear'] == {'entries': 1, 'found_as_written': 0, 'found_with_the_grid': 0, 'found_or_held_back': 1, 'not_found': ['jun-C26']}
        assert m['against_hand_written_list']['returned_relations_not_in_the_list'] == {
            'cover_no|exact': 1, 'equivalent|exact': 2, 'exclusive|exact': 6, 'kalshi_inside|exact': 1}
    # the pair file is what the backtest reads
    doc = json.loads((out / 'seeker_pairs_rules.json').read_text())
    pairs = {p['pair_id']: p for p in doc['pairs']}
    assert len(pairs) == 14 and Counter_(p['relation'] + '|' + p['rules_match'] for p in doc['pairs']) == \
        {'equivalent|yes': 3, 'subset|yes': 2, 'subset|unclear': 1, 'group|yes': 8}
    same = pairs['s-KXFEDDECISION-26JUN-C25-eq-1001']
    assert same['a'] == {'venue': 'KALSHI', 'market_id': 'KXFEDDECISION-26JUN-C25'} and same['b'] == {'venue': 'POLYMARKET', 'market_id': '0xjune1'}
    assert same['listed_as'] == 'jun-C25' and len(same['hedges']) == 2
    inside = pairs['s-KXFEDDECISION-26JUN-C25-in-1200']
    assert inside['relation'] == 'subset' and inside['a']['venue'] == 'KALSHI' and inside['listed_as'] == 'jun-C25-in-cutby'
    assert inside['hedges'] == [{'legs': [['KALSHI', 'KXFEDDECISION-26JUN-C25', 'NO'], ['POLYMARKET', '0xby1200', 'YES']], 'payoff': 1}]
    grid = pairs['s-KXFED-26JUN-T4.00-in-1300-grid']
    assert grid['rules_match'] == 'unclear' and grid['basis'] == 'grid' and grid['listed_as'] == 'jun-T4.00-in-hit'
    group = next(p for p in doc['pairs'] if p['seeker_relation'] == 'cover_no' and p['kalshi'] == 'KXFEDDECISION-26JUL-H0')
    assert group['relation'] == 'group' and group['listed_as'] == 'jul-H0-group' and 'a' not in group
    assert group['hedges'][0]['legs'] == [['KALSHI', 'KXFEDDECISION-26JUL-H0', 'YES'], ['POLYMARKET', '0xjuly0', 'YES'],
                                         ['POLYMARKET', '0xjuly1', 'YES'], ['POLYMARKET', '0xjuly2', 'YES']]
    apart = pairs['s-KXFEDDECISION-26JUL-H0-excl-1100']                                 # "no change" and "50+ bps decrease" cannot both be YES
    assert apart['relation'] == 'group' and apart['listed_as'] is None
    assert apart['hedges'] == [{'legs': [['KALSHI', 'KXFEDDECISION-26JUL-H0', 'NO'], ['POLYMARKET', '0xjuly0', 'NO']], 'payoff': 1}]
    assert 's-KXFEDDECISION-26JUN-C26-eq-1000' not in pairs                             # held back by a doubt: not a pair
    assert pairs['s-KXFEDDECISION-26JUN-C26-excl-1001']['titles']['polymarket'] == {'1001': 'Will the Fed decrease interest rates by 25 bps after the June 2026 meeting?'}
    hedges = R.hedges_from_pairs(doc['pairs'])
    assert len(hedges) == 3 * 2 + 3 + 8 and all(h.payoff == 1 for h in hedges)
    assert len(R.hedges_from_pairs([p for p in doc['pairs'] if p['rules_match'] == 'yes'])) == 16
    # the compact copy: every line carries the start of its own checksum
    import hashlib
    export = (out / 'relations_export.txt').read_text().splitlines()
    assert all(line[:3] == hashlib.sha1(line[4:].encode()).hexdigest()[:3] for line in export)
    assert any(line[4:] == 'R rules | KXFEDDECISION-26JUN-C25 | equivalent | 1001 | exact | returned' for line in export)
    assert any(line[4:].startswith('S titles | KXFED-26JUN-T4.00#2 | 1300 | at_least | [4.25,inf)') for line in export)
    assert any(line[4:].startswith('C rules | KXFED-26JUN-T4.00#2 | related |  | 1 | continuous | 0.25 | (4.00,inf)') for line in export)
    printed = capsys.readouterr().out
    assert 'found again from the hand-written list' in printed and 'not a label' in printed
    # a second start asks nothing
    asked.clear()
    again = rr.main(_args(tmp_path))
    assert not asked and again['ways']['rules']['call']['from_cache'] == 18 and again['ways']['rules']['call']['requests_this_run'] == 0
    assert json.loads((out / 'seeker_pairs_rules.json').read_text())['pairs'] == doc['pairs']


def test_a_failed_message_leaves_the_run_incomplete_and_is_asked_again(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch, down={'KXFEDDECISION-26JUN-C25'})
    summary = rr.main(_args(tmp_path, '--modes', 'rules', '--workers', '2'))
    call = summary['ways']['rules']['call']
    assert not call['complete'] and call['failures'] == 2 and call['answered'] == 16 and not (tmp_path / 'out' / 'COMPLETE').exists()
    assert {f['key'] for f in call['failed']} == {'KXFEDDECISION-26JUN-C25#1', 'KXFEDDECISION-26JUN-C25#2'}
    assert 'NOT COMPLETE' in capsys.readouterr().out
    asked = _model(monkeypatch)
    summary = rr.main(_args(tmp_path, '--modes', 'rules'))
    assert {a['ticker'] for a in asked} == {'KXFEDDECISION-26JUN-C25'} and summary['ways']['rules']['call']['complete']
    assert (tmp_path / 'out' / 'COMPLETE').exists()


def test_a_refused_key_stops_the_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    monkeypatch.setattr(llm.time, 'sleep', lambda s: None)
    seen = []

    def refused(req, timeout=None):
        seen.append(1)
        raise tb._http(401)
    monkeypatch.setattr(llm, 'urlopen', refused)
    summary = rr.main(_args(tmp_path, '--modes', 'rules', '--workers', '2'))
    call = summary['ways']['rules']['call']
    assert call['answered'] == 0 and 'refused' in call['stopped_early'] and len(seen) <= 4
    assert 'was refused' in capsys.readouterr().out                                    # what the run script looks for before it tries again
    assert 'test-key-not-real' not in json.dumps(summary)


def test_a_limit_is_a_fair_sample_and_never_complete(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch)
    summary = rr.main(_args(tmp_path, '--modes', 'rules', '--limit', '5'))
    assert summary['ways']['rules']['call']['answered'] == 5 and not (tmp_path / 'out' / 'COMPLETE').exists()
    first = {a['ticker'] for a in asked}
    asked.clear()
    rr.main(_args(tmp_path, '--modes', 'rules', '--limit', '5'))
    assert not asked and len(first) >= 2                                               # the same five, from the cache


def Counter_(xs):
    out = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out


def test_a_look_at_a_run_that_is_still_going(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch)
    rr.main(_args(tmp_path, '--modes', 'rules', '--limit', '7'))                       # a run that has answered 7 messages so far
    out = tmp_path / 'out'
    files = lambda: {f.name: f.read_bytes() for f in out.iterdir() if f.is_file()}    # noqa: E731
    before = files()
    asked.clear()
    monkeypatch.delenv('OPENAI_API_KEY')                                               # a look needs no key and asks nothing
    peek = rr.main(_args(tmp_path, '--peek'))
    assert not asked and files() == before
    assert peek['ways']['rules']['call']['answered'] == 7 and peek['ways']['titles']['call']['answered'] == 0
    assert json.loads((out / 'peek' / 'seeker_pairs_rules.json').read_text())['complete'] is False
    assert 'NOT COMPLETE' in capsys.readouterr().out
    # a finished run keeps its marker and its files when it is looked at
    _model(monkeypatch)
    rr.main(_args(tmp_path, '--modes', 'rules'))
    assert (out / 'COMPLETE').exists()
    before = files()
    peek = rr.main(_args(tmp_path, '--peek', '--modes', 'rules'))
    assert files() == before and peek['ways']['rules']['call']['complete']
    assert (out / 'peek' / 'relations_export.txt').read_text() == (out / 'relations_export.txt').read_text()


def test_a_worker_waits_when_the_rate_limit_turns_a_message_down(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    waits, turned_down = [], []
    monkeypatch.setattr(llm.time, 'sleep', waits.append)

    def limited(req, timeout=None):
        user = json.loads(json.loads(req.data)['messages'][1]['content'])
        if user['ticker.kalshi'] == 'KXFEDDECISION-26JUN-H0' and len(turned_down) < 6:   # more than one request's own retries
            turned_down.append(1)
            raise tb._http(429)
        step = sum(m['role'] == 'assistant' for m in json.loads(req.data)['messages'])
        return tb._Resp({'model': 'gpt-test', 'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
                         'choices': [{'message': _plan(user['ticker.kalshi'], [m['id.polym'] for m in user['markets.polym']])[step]}]})
    monkeypatch.setattr(llm, 'urlopen', limited)
    summary = rr.main(_args(tmp_path, '--modes', 'titles', '--workers', '1'))
    call = summary['ways']['titles']['call']
    assert call['complete'] and call['failures'] == 0 and rr.RATE_LIMIT_WAIT in waits
