"""The Fed run without data and without a model: the items, the two ways of running, the page.

Every market below is invented, in the layout of the data set's contracts.jsonl. A scripted
stand-in plays the model, so the sets it writes are not readings of anything: the tests are
about what is sent, what is kept, and what the page is given."""
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'baseline300'))
import agent      # noqa: E402
import llm        # noqa: E402
import items      # noqa: E402
import review     # noqa: E402
import run        # noqa: E402
import test_bench as tb  # noqa: E402

SETTLED = {'status': 'finalized', 'result': 'yes', 'settled_at': '2026-06-30T20:26:41Z', 'settlement_value': '1.0000',
           'resolved_to': '3.87', 'final_prices': ['0', '1'], 'resolution_status': 'resolved'}
NASTY = 'Will the Fed say "</script><script>alert(1)</script>" & <b>more</b>?'


def _k(ticker, title, label, event, event_title, series, rules):
    return {'venue': 'KALSHI', 'id': ticker, 'title': title, 'outcome_label': label, 'event_ref': event, 'event_title': event_title,
            'series_ref': series, 'rules': rules, 'url': 'https://kalshi.com/markets/' + series.lower(), **SETTLED}


def _p(cid, number, title, label, event, event_title, rules):
    return {'venue': 'POLYMARKET', 'id': cid, 'market_id': str(number), 'title': title, 'outcome_label': label, 'event_ref': event,
            'event_title': event_title, 'series_ref': None, 'rules': rules, 'url': 'https://polymarket.com/event/' + event, **SETTLED}


def _data(tmp_path):
    """Two Fed meetings on both venues, one Kalshi market with nothing like it, one nasty title."""
    rows = []
    for month, base in (('June', 1000), ('July', 1100)):
        ev = f'KXFEDDECISION-26{month[:3].upper()}'
        for code, what, label in (('H0', 'Hike rates by 0bps', 'Fed maintains rate'), ('C25', 'Cut rates by 25bps', 'Cut 25bps'),
                                  ('C26', 'Cut rates by >25bps', 'Cut >25bps'), ('H25', 'Hike rates by 25bps', 'Hike 25bps')):
            rows.append(_k(f'{ev}-{code}', f'Will the Federal Reserve {what} at their {month} 2026 meeting?', label, ev,
                           f'Fed decision in {month[:3]} 2026?', 'KXFEDDECISION',
                           f'If the Federal Reserve does a {label} at the {month} 2026 meeting, then the market resolves to Yes.'))
        pe = f'fed-decision-in-{month.lower()}'
        for n, (what, label) in enumerate((('decrease interest rates by 50+ bps', '50+ bps decrease'), ('decrease interest rates by 25 bps', '25 bps decrease'),
                                           ('increase interest rates by 25+ bps', '25+ bps increase'))):
            rows.append(_p(f'0x{month.lower()}{n}', base + n, f'Will the Fed {what} after the {month} 2026 meeting?', label, pe, f'Fed decision in {month}?',
                           f'This market resolves by the change in the upper bound of the target range after the {month} 2026 meeting.'))
        rows.append(_p(f'0x{month.lower()}9', base + 9, f'Will there be no change in Fed interest rates after the {month} 2026 meeting?', 'No change', pe,
                       f'Fed decision in {month}?', f'Resolves Yes if the upper bound is unchanged after the {month} 2026 meeting.'))
    rows.append(_k('KXBALANCESHEET-26-T6', 'Will the Fed balance sheet be above $6 trillion at the end of 2026?', 'Above 6T', 'KXBALANCESHEET-26',
                   None, 'KXBALANCESHEET', 'If total assets on the H.4.1 release are above 6 trillion, then the market resolves to Yes.'))
    rows.append(_k('KXFEDSAY-26', NASTY, None, 'KXFEDSAY-26', 'What will the Fed say?', 'KXFEDSAY', 'If the statement contains it, then Yes.'))
    rows.append(_p('0xdoj', 2151684, 'DOJ reopens Powell investigation by May 15?', None, 'doj-reopens-powell-investigation-by',
                   'DOJ reopens Powell investigation by...?', 'Resolves Yes if the Department of Justice reopens it. ' + 'x' * 5000))
    path = tmp_path / 'contracts.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
    pairs = {'generated_by': 'a person, by hand', 'pairs': [
        {'pair_id': 'jun-C25', 'relation': 'equivalent', 'rules_match': 'unclear', 'a': {'venue': 'KALSHI', 'market_id': 'KXFEDDECISION-26JUN-C25'},
         'b': {'venue': 'POLYMARKET', 'market_id': '0xjune1'}},
        {'pair_id': 'jun-H0', 'relation': 'equivalent', 'rules_match': 'yes', 'a': {'venue': 'KALSHI', 'market_id': 'KXFEDDECISION-26JUN-H0'},
         'b': {'venue': 'POLYMARKET', 'market_id': '0xjune9'}},
        {'pair_id': 'jul-H25', 'relation': 'equivalent', 'rules_match': 'unclear', 'a': {'venue': 'KALSHI', 'market_id': 'KXFEDDECISION-26JUL-H25'},
         'b': {'venue': 'POLYMARKET', 'market_id': '0xjuly2'}},
        {'pair_id': 'jul-H0-group', 'relation': 'group', 'rules_match': 'yes',
         'hedges': [{'legs': [['KALSHI', 'KXFEDDECISION-26JUL-H0', 'YES'], ['POLYMARKET', '0xjuly0', 'YES'], ['POLYMARKET', '0xjuly1', 'YES']]}]}]}
    (tmp_path / 'pairs.json').write_text(json.dumps(pairs), encoding='utf-8')
    return path, tmp_path / 'pairs.json'


MOVES = ['cut 50+', 'cut 25', 'no change', 'hike 25+']
DOUBT = {'kind': 'event', 'kalshi_words': '>25bps', 'polymarket_words': '50+ bps'}


def _plan(ticker, ids):
    """What the stand-in answers for one market: [first message, second message, ...]."""
    base = 1000 if '26JUN' in ticker else 1100
    own = {base: ['cut 50+'], base + 1: ['cut 25'], base + 2: ['hike 25+'], base + 9: ['no change']}

    def call(kalshi, sets, universe=MOVES):
        cands = []
        for i in ids:
            v = sets.get(i)
            cands.append({'id': i, 'set': v[0] if isinstance(v, tuple) else v, 'doubt': v[1] if isinstance(v, tuple) else None})
        return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_1', 'type': 'function', 'function': {
            'name': 'check_sets', 'arguments': json.dumps({'variable': 'the decision', 'domain': 'categorical', 'universe': {'values': universe},
                                                           'kalshi': {'values': kalshi}, 'candidates': cands, 'revision': None})}}]}
    done = {'role': 'assistant', 'content': 'Done.'}
    as_sets = {i: {'values': v} for i, v in own.items()}
    code = ticker.rsplit('-', 1)[-1]
    if ticker.startswith('KXFEDDECISION') and code == 'C25':
        return [call(['cut 25'], as_sets), done]                                         # same: one market
    if ticker.startswith('KXFEDDECISION') and code == 'H0' and base == 1000:
        return [call(['no change'], as_sets), done]                                      # same
    if ticker.startswith('KXFEDDECISION') and code == 'H0':
        return [call(['no change'], {i: s for i, s in as_sets.items() if i != base + 9}), done]   # complement: three markets
    if ticker.startswith('KXFEDDECISION') and code == 'C26':
        return [call(['cut 50+'], {base: ({'values': ['cut 50+']}, DOUBT), base + 1: as_sets[base + 1], base + 2: as_sets[base + 2]}),
                done]                                                                # held back: it fits only with the doubted market
    if ticker.startswith('KXFEDDECISION') and code == 'H25' and base == 1000:
        return [call(['hike 25+'], as_sets, MOVES[:3]), call(['hike 25+'], {}), done]    # invalid, then nothing fits
    return [call(['yes'], {}, ['yes', 'no']), done]                                      # every candidate null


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
                      'text': req.data.decode()})
        return tb._Resp({'model': 'gpt-test-2025-04-14', 'usage': {'prompt_tokens': 100, 'completion_tokens': 20},
                         'choices': [{'message': _plan(ticker, [m['id.polym'] for m in user['markets.polym']])[step]}]})
    monkeypatch.setattr(llm, 'urlopen', fake_urlopen)
    return asked


def _page_data(out):
    html = (out / 'review.html').read_text(encoding='utf-8')
    block = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1)
    return html, json.loads(block)


def _args(tmp_path, *more):
    contracts, pairs = _data(tmp_path)
    return ['--contracts', str(contracts), '--pairs', str(pairs), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
            '--out', str(tmp_path / 'out'), *more]


# ---------------------------------------------------------------- the items
def test_items_carry_the_terms_and_never_how_a_market_settled(tmp_path):
    contracts, pairs = _data(tmp_path)
    kalshi, poly = items.load(contracts)
    assert (len(kalshi), len(poly)) == (10, 9) and poly[0]['id'] == 1000 and type(poly[0]['id']) is int
    its = items.build(kalshi, poly, 2)
    by = {i['ticker']: i for i in its}
    june = by['KXFEDDECISION-26JUN-C25']
    assert june['events_shown'][0]['event'] == 'fed-decision-in-june' and june['events_shown'][0]['by'] == 'titles and rules'
    assert [c['id'] for c in june['candidates']][:4] == [1000, 1001, 1002, 1009] and len(june['candidates']) == 8   # whole events
    assert set(june) >= set(items.MODEL_FIELDS)
    path = items.write(tmp_path / 'o', its, kalshi, poly, {})
    text = path.read_text(encoding='utf-8')
    for word in ('settlement_value', 'resolved_to', 'final_prices', 'settled_at', '3.87', 'finalized'):
        assert word not in text
    db = sqlite3.connect(tmp_path / 'o' / 'rules.sqlite')
    assert db.execute('SELECT count(*) FROM rules').fetchone()[0] == 19
    assert not any(w in body for (body,) in db.execute('SELECT body FROM rules') for w in ('settlement_value', 'resolved_to', '3.87'))
    shown = agent.stored_rules(db, june)                    # agent.py reads the file as it reads the benchmark's
    assert shown['kalshi'] == {'rules_primary': 'If the Federal Reserve does a Cut 25bps at the June 2026 meeting, then the market resolves to Yes.'}
    assert set(shown) == {'kalshi', 1000, 1001, 1002, 1009, 1100, 1101, 1102, 1109} and 'unchanged' in shown[1009]['description']


def test_the_candidate_step_is_checked_against_the_hand_written_list_only(tmp_path):
    contracts, pairs = _data(tmp_path)
    kalshi, poly = items.load(contracts)
    listed = items.pair_list(pairs, poly)
    assert listed[0] == {'pair_id': 'jun-C25', 'relation': 'equivalent', 'rules_match': 'unclear', 'kalshi': ['KXFEDDECISION-26JUN-C25'], 'polymarket': [1001]}
    assert listed[3]['polymarket'] == [1100, 1101]
    its = items.build(kalshi, poly, 2)
    assert items.coverage(its, listed)['all'] == [4, 4] and items.missed(its, listed, poly) == []
    one = items.build(kalshi, poly, 1)
    assert all(len(i['events_shown']) == 1 for i in one)
    more = items.build(kalshi, poly, 1, None, 1)            # one more event from the ranking on titles alone, never the same twice
    assert all(len({e['event'] for e in i['events_shown']}) == len(i['events_shown']) <= 2 for i in more)
    assert any(e['by'] == 'titles' for i in more for e in i['events_shown'])


# ---------------------------------------------------------------- the run
def test_check_needs_no_key_and_asks_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('SEMANTIC_API_KEY', raising=False)
    monkeypatch.setattr(llm, 'urlopen', lambda *a, **k: pytest.fail('a request was made'))
    contracts, pairs = _data(tmp_path)
    out = tmp_path / 'out'
    rep = run.main(['--contracts', str(contracts), '--pairs', str(pairs), '--out', str(out), '--check'])['check']
    assert rep['markets'] == 10 and rep['markets_with_no_or_odd_candidates'] == []
    assert rep['rules_missing_from_the_input'] == {'kalshi_markets': 0, 'candidates': 0, 'fields_cut': 0}
    assert rep['message_characters']['rules']['total'] > rep['message_characters']['titles']['total']
    html, doc = _page_data(out)
    assert doc['run']['modes'] == [] and len(doc['items']) == 10 and not (out / 'COMPLETE').exists()
    with pytest.raises(SystemExit):
        run.main(['--contracts', str(contracts), '--out', str(out)])                    # a run needs --model
    capsys.readouterr()


def test_both_ways_of_running_the_page_and_a_second_start(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch)
    args = _args(tmp_path)
    out = tmp_path / 'out'
    summary = run.main(args)
    assert len(asked) == 2 * (9 * 2 + 3)                    # nine markets take two requests, the corrected one three; twice
    titles, rules = summary['modes']['titles'], summary['modes']['rules']
    assert titles['answers'] == {'same': 3, 'complement': 1, 'no_match': 4, 'held back': 2, 'other': 0} and titles['complete']
    assert titles['verdicts']['needs_rules'] == 2 and rules['verdicts']['needs_review'] == 2     # the rules of both sides were in the input
    assert rules['answers'] == titles['answers'] and titles['requests'] == 21 and titles['answered_by'] == {'gpt-test-2025-04-14': 10}
    assert titles['check_sets_calls_per_market'] == {'1': 9, '2': 1} and titles['matches_of_several_markets'] == 1
    assert summary['both'] == {'markets': 10, 'same_answer': 10, 'match_in_both': 4, 'match_in_either': 4, 'held_in_either': 2, 'from_to': {}}
    assert summary['against_hand_written_list']['titles'] == {
        'listed_same_or_opposite': 3, 'returned_the_listed_market': 2, 'returned_another_set': 0, 'held_back': 0, 'returned_nothing': 1,
        'not_among_the_candidates': 0, 'matches_returned': 4, 'matches_not_in_the_list': 2}
    summary = json.loads(json.dumps(summary))               # as it is written
    assert (out / 'COMPLETE').exists() and json.loads((out / 'summary.json').read_text()) == summary

    # what was sent: the same prompt and tool as on the benchmark; rules only in the second way; never a settlement
    first = [a for a in asked if not a['rules']]
    assert len(first) == 21 and all(a['system'] == agent.SYSTEM for a in first) and all(a['system'] == agent.SYSTEM_RULES for a in asked[21:])
    with_rules = next(a for a in asked if a['rules'] and a['ticker'] == 'KXFEDDECISION-26JUN-C25')
    assert with_rules['user']['rules.kalshi'] == {'rules_primary': 'If the Federal Reserve does a Cut 25bps at the June 2026 meeting, then the market resolves to Yes.'}
    assert all(m['rules.polym'] and m['rules.polym']['description'] for m in with_rules['user']['markets.polym'])
    assert set(first[0]['user']) == {'series_ticker.kalshi', 'ticker.kalshi', 'title.kalshi', 'yes_sub_title.kalshi', 'markets.polym'}
    assert set(first[0]['user']['markets.polym'][0]) == {'id.polym', 'question.polym'}
    for a in asked:
        assert not any(w in a['text'] for w in ('settlement_value', 'resolved_to', 'final_prices', '3.87', 'finalized'))

    # the page: matches first, one judgement where both ways agree, the list only as a reference
    html, doc = _page_data(out)
    assert [x['group'] for x in doc['items']] == ['match'] * 4 + ['held back'] * 2 + ['no_match'] * 4
    assert doc['run']['modes'] == ['titles', 'rules'] and doc['run']['has_pair_list'] and all(x['same_answer'] for x in doc['items'])
    by = {x['ticker']: x for x in doc['items']}
    c25 = by['KXFEDDECISION-26JUN-C25']
    assert c25['answers']['titles']['ids'] == [1001] and c25['against_list'] == {'titles': 'agrees', 'rules': 'agrees'}
    assert c25['listed'] == [{'pair_id': 'jun-C25', 'relation': 'equivalent', 'rules_match': 'unclear', 'polymarket': [1001], 'among_candidates': True}]
    held = by['KXFEDDECISION-26JUN-C26']['answers']
    assert held['titles']['held'] == {'cause': None, 'would_be': 'same', 'ids': [1000], 'by': [1000], 'doubts': {'1000': DOUBT}}
    assert held['rules']['verdict'] == 'needs_review' and held['rules']['kind'] == 'held back' and held['rules']['ids'] == []
    comp = by['KXFEDDECISION-26JUL-H0']
    assert comp['answers']['titles']['verdict'] == 'complement' and comp['answers']['titles']['ids'] == [1100, 1101, 1102]
    assert comp['against_list']['titles'] == 'not listed'   # the list has it in a group only: for a person to look at
    assert by['KXFEDDECISION-26JUN-H25']['answers']['titles']['path'] == ['invalid', 'no_match']
    assert by['KXFEDDECISION-26JUL-H25']['against_list']['titles'] == 'nothing'
    assert doc['kalshi']['KXFEDSAY-26']['title'] == NASTY and '</script><script>' not in html and '<b>more' not in html
    assert doc['summary'] == summary and 'rules' in doc['poly']['1009'] and len(doc['poly']) == 9
    lines = (out / 'review.csv').read_text(encoding='utf-8-sig').splitlines()
    assert lines[0].startswith('ticker,series,kalshi_title') and len(lines) == 1 + 2 * 10
    for file in out.iterdir():
        if file.suffix in ('.json', '.html', '.csv'):
            text = file.read_text(encoding='utf-8')
            assert 'test-key-not-real' not in text
            assert not any(w in text for w in ('settlement_value', 'resolved_to', 'final_prices', '3.87'))
    printed = capsys.readouterr().out
    assert '----- Fed run: summary -----' in printed and 'not a label' in printed and str(out / 'review.html') in printed

    before = len(asked)                                     # a second start is answered from the cache
    again = run.main(args)
    assert len(asked) == before and again['modes']['titles']['answers'] == titles['answers'] and (out / 'COMPLETE').exists()
    assert _page_data(out)[1]['run']['id'] == doc['run']['id']                          # so the marks in the browser stay with the page
    only = run.main(args + ['--only', 'titles', '--limit', '3'])                        # a try never claims to be the run
    assert list(only['modes']) == ['titles'] and only['markets'] == 3 and not (out / 'COMPLETE').exists()
    capsys.readouterr()


def test_a_failed_market_leaves_the_run_incomplete_and_is_asked_again(monkeypatch, tmp_path, capsys):
    asked = _model(monkeypatch, down={'KXFEDDECISION-26JUL-C25'})
    args = _args(tmp_path)
    out = tmp_path / 'out'
    summary = run.main(args)
    assert summary['modes']['titles']['failures'] == 1 and not summary['modes']['titles']['complete'] and not (out / 'COMPLETE').exists()
    assert summary['modes']['titles']['answers']['other'] == 1 and 'NOT COMPLETE' in capsys.readouterr().err
    html, doc = _page_data(out)                             # the page is there all the same, and says what failed
    failed = next(x for x in doc['items'] if x['ticker'] == 'KXFEDDECISION-26JUL-C25')
    assert failed['answers']['titles']['kind'] == 'other' and 'provider' in failed['answers']['titles']['error'] and failed['group'] == 'other'
    before = len(asked)
    asked2 = _model(monkeypatch)
    summary = run.main(args)
    assert len(asked2) == 4 and {a['ticker'] for a in asked2} == {'KXFEDDECISION-26JUL-C25'} and before == 38   # only the missing market, both ways
    assert summary['modes']['titles']['complete'] and summary['modes']['rules']['complete'] and (out / 'COMPLETE').exists()
    capsys.readouterr()


def test_answers_that_differ_get_two_judgements():
    def row(verdict, ids, would_be=None, held=()):
        log = {'kalshi': 'x', 'doubts': {str(i): DOUBT for i in held}, 'held_back_by': list(held),
               'if_doubts_ignored': {'verdict': would_be or verdict, 'polymarket_ids': list(held) or ids}}
        return {'ticker': 'K', 'verdict': verdict, 'ids': ids, 'checks': 1, 'requests': 2,
                'trace': [{'arguments': {'variable': 'v', 'domain': 'categorical', 'universe': {'values': ['a']}, 'kalshi': {'values': ['a']}, 'candidates': []},
                           'result': {'verdict': verdict, 'polymarket_ids': ids, 'detail': 'd', '_log': log}}]}
    same, other = review.answer(row('same', [1])), review.answer(row('same', [2]))
    twin = row('same', [1, 2])
    twin['trace'][0]['result']['_log']['same_set'] = [[1, 2]]
    assert review.answer(twin)['twins'] == [[1, 2]] and same['twins'] == []          # two markets with the very same set are named
    assert review.same_answer(same, review.answer(row('same', [1]))) and not review.same_answer(same, other)
    assert not review.same_answer(same, review.answer(row('complement', [1]))) and not review.same_answer(same, None)
    held1, held2 = review.answer(row('needs_rules', [], 'same', [1])), review.answer(row('needs_review', [], 'same', [1]))
    assert review.same_answer(held1, held2)                 # needs_rules and needs_review hold the same match back
    assert not review.same_answer(held1, review.answer(row('needs_review', [], 'same', [2])))
    assert [review.kind(v) for v in ('same', 'complement', 'no_match', 'needs_rules', 'needs_review', 'invalid', 'error', 'no_call')] == \
        ['same', 'complement', 'no_match', 'held back', 'held back', 'other', 'other', 'other']
    entries = [{'pair_id': 'p', 'relation': 'equivalent', 'rules_match': 'yes', 'polymarket': [1], 'among_candidates': False}]
    assert review.against_list(review.answer(row('no_match', [])), entries) == 'not a candidate'
    assert review.against_list(same, entries) == 'agrees' and review.against_list(other, entries) == 'other set'
    assert review.against_list(held1, entries) == 'held back' and review.against_list(review.answer(row('no_match', [])), []) is None
    assert review.against_list(None, entries) is None
