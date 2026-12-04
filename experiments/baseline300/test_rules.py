"""Fetching the rules, without the network: a stand-in answers for the two venues."""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rules  # noqa: E402
import test_bench as tb  # noqa: E402

ITEMS = [
    {'ticker': 'KRT-95', 'sub': 'Above 95', 'title': 'X Rotten Tomatoes score Above 95?', 'label': [3, 4],
     'candidates': [{'id': 3, 'question': '"X" score between 96 and 97?'}, {'id': 4, 'question': '"X" score 98 or above?'}]},
    {'ticker': 'KLIVE-26', 'sub': 'Yes', 'title': 'Launch in 2026?', 'label': [],
     'candidates': [{'id': 4, 'question': '"X" score 98 or above?'}, {'id': 9, 'question': 'Launch by June?'}]},
    {'ticker': 'KGONE', 'sub': '', 'title': 'Gone?', 'label': [7], 'candidates': [{'id': 7, 'question': 'Gone too?'}]}]
K, G = 'https://k.invalid/v2', 'https://g.invalid'


def venue(state):
    """Answers like the two APIs. state['down'] makes the Gamma API fail; state['asked'] lists the URLs."""
    kalshi = {'historical/markets/KRT-95': {'market': {'ticker': 'KRT-95', 'yes_sub_title': 'Above 95', 'rules_primary': 'Pays if the score is above 95.',
                                                       'rules_secondary': '', 'status': 'finalized', 'result': 'no', 'yes_bid_dollars': '0.0100'}},
              'markets/KLIVE-26': {'market': {'ticker': 'KLIVE-26', 'yes_sub_title': 'Launch', 'rules_primary': 'Pays if launched in 2026.',
                                              'rules_secondary': 'Delays do not count.', 'status': 'active', 'result': ''}}}
    gamma = {'3': {'id': '3', 'question': '"X" score between 96 and 97?', 'description': 'Resolves to Yes if the score is 96 or 97.',
                   'closed': True, 'outcomePrices': '["0", "1"]', 'bestBid': 0.1},
             '4': {'id': '4', 'question': '"X" score 98 or above?', 'description': '', 'closed': True},
             '9': {'id': '9', 'question': 'Launch by June 30?', 'description': 'Resolves to Yes if launched by June 30.',
                   'resolutionSource': 'the company', 'endDate': '2026-06-30T00:00:00Z', 'closed': False}}

    def get(url):
        state.setdefault('asked', []).append(url)
        if url.startswith(G):
            if state.get('down'):
                return 503, None
            body = gamma.get(url.rsplit('/', 1)[1])
        else:
            body = kalshi.get(url[len(K) + 1:])
        return (200, body) if body else (404, None)
    return get


def test_rules_are_fetched_stored_and_not_asked_twice(tmp_path):
    db = sqlite3.connect(tmp_path / 'r.sqlite')
    state = {'down': True}
    targets = rules.wanted(ITEMS)
    assert targets == {'kalshi': ['KGONE', 'KLIVE-26', 'KRT-95'], 'polymarket': ['3', '4', '7', '9']}
    run = rules.fetch(targets, db, venue(state), pause=0, kalshi=K, gamma=G)
    assert run == {'asked': 7, 'requests': 9, 'kalshi: not found': 1, 'kalshi: ok': 2, 'polymarket: error': 4}
    # historical first, the live endpoint only when the market is not there
    assert state['asked'][:5] == [f'{K}/historical/markets/KGONE', f'{K}/markets/KGONE', f'{K}/historical/markets/KLIVE-26',
                                  f'{K}/markets/KLIVE-26', f'{K}/historical/markets/KRT-95']
    assert db.execute("SELECT source FROM rules WHERE id='KLIVE-26'").fetchone() == ('live',)
    state.update(down=False, asked=[])
    run = rules.fetch(targets, db, venue(state), pause=0, kalshi=K, gamma=G)        # only what failed is asked again
    assert run == {'asked': 4, 'requests': 4, 'already stored': 3, 'polymarket: ok': 3, 'polymarket: not found': 1}
    assert all(u.startswith(G) for u in state['asked'])
    state['asked'] = []
    assert rules.fetch(targets, db, venue(state), pause=0, kalshi=K, gamma=G) == {'asked': 0, 'requests': 0, 'already stored': 7}
    assert state['asked'] == []                                                    # a market that is not there stays not there
    spent = rules.fetch({'kalshi': ['A', 'B']}, db, venue(state), pause=0, budget=1, kalshi=K, gamma=G)
    assert spent == {'asked': 1, 'requests': 2, 'kalshi: not found': 1, 'not asked: request budget spent': 1}

    kept = rules.stored(db, 'kalshi', 'KRT-95')
    assert kept['result'] == 'no' and 'yes_bid_dollars' not in kept               # prices are not kept
    assert rules.stored(db, 'polymarket', 7) is None and rules.stored(db, 'kalshi', 'KGONE') is None
    # what a model may read: the terms, never how the market settled
    assert rules.text(db, 'kalshi', 'KRT-95') == {'yes_sub_title': 'Above 95', 'rules_primary': 'Pays if the score is above 95.'}
    assert rules.text(db, 'polymarket', 3) == {'question': '"X" score between 96 and 97?', 'description': 'Resolves to Yes if the score is 96 or 97.'}
    assert rules.text(db, 'polymarket', 9)['endDate'] == '2026-06-30T00:00:00Z' and rules.text(db, 'polymarket', 7) is None

    rep = rules.report(ITEMS, db)
    assert rep['kalshi'] == {
        'wanted': 3, 'ok': 2, 'not found': 1, 'with_rules_text': 2, 'rules_characters_median': 37,
        'source': {'live': 1, 'historical': 1}, 'status_at_the_venue': {'active': 1, 'finalized': 1},
        'yes_sub_title_equals_the_benchmark': 1,
        'yes_sub_title_differs': {'n': 1, 'examples': [{'ticker': 'KLIVE-26', 'benchmark': 'Yes', 'venue': 'Launch'}]}}
    assert rep['polymarket']['with_rules_text'] == 2 and rep['polymarket']['ok'] == 3 and rep['polymarket']['not found'] == 1
    assert rep['polymarket']['question_differs'] == {'n': 1, 'examples': [{'id': '9', 'benchmark': 'Launch by June?', 'venue': 'Launch by June 30?'}]}
    assert rep['polymarket']['closed_at_the_venue'] == {'True': 2, 'False': 1}
    assert rep['items_with_rules_for_kalshi_and_every_candidate'] == 0             # candidate 4 has no rules text
    assert rep['items_with_a_labelled_match'] == {'n': 2, 'rules_for_kalshi_and_every_labelled_market': 0}
    assert rules.report(ITEMS[:1], sqlite3.connect(tmp_path / 'r.sqlite'))['polymarket']['wanted'] == 2


def test_http_get_retries_what_may_pass_and_returns_what_will_not(monkeypatch):
    sleeps = []
    monkeypatch.setattr(rules.time, 'sleep', lambda s: sleeps.append(s))
    script = [tb._http(429, {'Retry-After': '3'}), ConnectionResetError(), tb._Resp({'market': {'ticker': 'T'}})]
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append(req)
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step
    monkeypatch.setattr(rules, 'urlopen', fake_urlopen)
    assert rules.http_get('https://k.invalid/v2/markets/T') == (200, {'market': {'ticker': 'T'}}) and sleeps == [3.0, 2.0]
    assert 'python' not in sent[0].get_header('User-agent').lower() and sent[0].get_header('Authorization') is None
    script[:] = [tb._http(404)]
    assert rules.http_get('https://k.invalid/x') == (404, None)
    script[:] = [tb._http(500)] * 2
    assert rules.http_get('https://k.invalid/x', tries=2) == (500, None)


def test_the_command_reports_what_it_stored(monkeypatch, tmp_path, capsys):
    past = tb._past(tmp_path)
    state = {}
    get = venue(state)
    monkeypatch.setattr(rules, 'http_get', lambda url, *a, **k: get(url))
    out = rules.main(['--past-repo', str(past), '--out', str(tmp_path / 'r.sqlite'), '--pause', '0', '--limit', '1',
                      '--kalshi-url', K + '/', '--gamma-url', G])
    assert out['items'] == 1 and out['this_run']['asked'] == 4 and out['kalshi']['ok'] == 1 and out['polymarket']['wanted'] == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[0].startswith('----- rules report') and json.loads(printed[1])['kalshi']['wanted'] == 1
    again = rules.main(['--past-repo', str(past), '--out', str(tmp_path / 'r.sqlite'), '--report-only'])
    assert again['this_run'] is None and again['items'] == 3 and again['kalshi']['not asked'] == 2
    capsys.readouterr()
