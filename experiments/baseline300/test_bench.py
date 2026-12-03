"""Checks that need no data and no model: the set solver, the bucket parser and the plumbing."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402
import llm    # noqa: E402
import run_all  # noqa: E402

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

    stub.last = {'model': 'stub-2026-01-01', 'prompt_tokens': 7, 'completion_tokens': 5}
    rows, failures, info = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'extract', 'stub')
    assert failures == 0 and '999' not in rows[0]['candidates']
    assert bench.solve_one(rows[0])[0] == [3, 4]
    assert info['answered_by'] == {'stub-2026-01-01': 1} and info['answers_from_cache'] == 0
    assert (info['prompt_tokens'], info['completion_tokens']) == (7, 5) and info['first_answer_utc']
    rows2, _, info2 = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'extract', 'stub')   # second run is served by the cache
    assert rows2 == rows and len(calls) == 1
    assert info2['answers_from_cache'] == 1 and info2['answered_by'] == info['answered_by']   # and still knows who answered
    direct, _, _ = llm.run([item], stub, str(tmp_path / 'c.sqlite'), 'direct', 'stub')
    assert direct[0]['ids'] == [3]
    broken, failures, _ = llm.run([item], lambda s, u: 'not json', str(tmp_path / 'd.sqlite'), 'extract', 'stub')
    assert failures == 1 and bench.solve_one(broken[0])[0] == []


def _items(n):
    return [{'ticker': f'K{i}', 'series': 'S', 'title': f'Event {i}?', 'sub': '', 'label': [], 'numeric': False,
             'candidates': [{'id': i, 'question': f'Event {i} happens?'}]} for i in range(n)]


def test_failed_calls_are_asked_again_and_a_dead_provider_stops_the_run(tmp_path):
    state = {'down': True, 'calls': 0}

    def flaky(system, user):
        state['calls'] += 1
        if state['down']:
            raise RuntimeError('provider HTTP 429')
        return json.dumps({'polymarket_markets': []})

    rows, failures, info = llm.run(_items(8), flaky, str(tmp_path / 'c.sqlite'), 'direct', 'stub')
    assert len(rows) == failures == llm.MAX_STREAK and 'in a row failed' in info['stopped_early']   # not 8 futile markets
    state.update(down=False, calls=0)
    rows, failures, info = llm.run(_items(8), flaky, str(tmp_path / 'c.sqlite'), 'direct', 'stub')
    assert (len(rows), failures, state['calls'], info['stopped_early']) == (8, 0, 8, None)          # nothing bad was cached
    assert info['answered_by'] == {'not recorded': 8}

    def spent(system, user):
        raise RuntimeError('request budget exhausted (raise --max-requests to continue)')
    rows, failures, info = llm.run(_items(3), spent, str(tmp_path / 'e.sqlite'), 'direct', 'stub')
    assert rows == [] and failures == 0 and 'budget' in info['stopped_early']                      # a market never asked is not a failure


class _Resp:
    def __init__(self, body): self.body = json.dumps(body).encode()
    def read(self, n=-1): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _provider(monkeypatch, script, budget=10):
    """A Provider whose HTTP layer plays `script`: each entry is a response body or an exception."""
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    monkeypatch.setattr(llm.time, 'sleep', lambda s: sleeps.append(s))
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append(req)
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return _Resp(step)
    monkeypatch.setattr(llm, 'urlopen', fake_urlopen)
    return llm.Provider('gpt-test', 'https://example.invalid/v1', 5, budget, None, True), sent


sleeps = []
ANSWER = {'model': 'gpt-test-2025-04-14', 'usage': {'prompt_tokens': 11, 'completion_tokens': 3},
          'choices': [{'message': {'content': '{"ok": 1}'}}]}


def _http(code, headers=None):
    from urllib.error import HTTPError
    return HTTPError('https://example.invalid/v1/chat/completions', code, 'x', headers or {}, None)


def test_provider_retries_then_records_the_model_that_answered(monkeypatch):
    del sleeps[:]
    p, sent = _provider(monkeypatch, [_http(429, {'Retry-After': '7'}), ConnectionResetError(), ANSWER])
    assert p('sys', 'user') == '{"ok": 1}' and p.calls == 3 and sleeps == [7.0, 4]
    assert p.last == {'model': 'gpt-test-2025-04-14', 'prompt_tokens': 11, 'completion_tokens': 3}
    body = json.loads(sent[-1].data)
    assert body['model'] == 'gpt-test' and body['response_format'] == {'type': 'json_object'} and 'temperature' not in body
    assert sent[-1].full_url == 'https://example.invalid/v1/chat/completions'
    assert sent[-1].get_header('Authorization') == 'Bearer test-key-not-real'


def test_provider_gives_up_stops_on_a_refused_key_and_respects_the_budget(monkeypatch):
    import pytest
    del sleeps[:]
    p, _ = _provider(monkeypatch, [_http(500)] * 4)
    with pytest.raises(RuntimeError, match='provider HTTP 500'):
        p('sys', 'user')
    assert p.calls == 4 and sleeps == [1, 4, 16]
    p, _ = _provider(monkeypatch, [_http(400)])                 # a bad request is not retried
    with pytest.raises(RuntimeError, match='provider HTTP 400'):
        p('sys', 'user')
    for code in (401, 403, 404):                                # the same for every market: stop the run
        p, _ = _provider(monkeypatch, [_http(code)])
        with pytest.raises(SystemExit) as stop:
            p('sys', 'user')
        assert 'test-key-not-real' not in str(stop.value)
    p, _ = _provider(monkeypatch, [_http(503), ANSWER], budget=1)
    with pytest.raises(RuntimeError, match='budget'):
        p('sys', 'user')
    monkeypatch.delenv('OPENAI_API_KEY'); monkeypatch.delenv('SEMANTIC_API_KEY', raising=False)
    with pytest.raises(SystemExit):
        llm.Provider('gpt-test', 'https://example.invalid/v1', 5, 1, None, False)
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    with pytest.raises(SystemExit):
        llm.Provider('gpt-test', 'http://example.invalid/v1', 5, 1, None, False)


def test_cli_writes_the_run_record(monkeypatch, tmp_path):
    past = tmp_path / 'past' / 'data'
    past.mkdir(parents=True)
    (past / 'MarketMatchCheck_sample_labeled.json').write_text(json.dumps(
        [{'ticker.kalshi': 'K0', 'markets': [{'id.polym': 5}]}]))
    (past / 'CandidateMatchesAll.json').write_text(json.dumps(
        [{'ticker.kalshi': 'K0', 'series_ticker.kalshi': 'S', 'title.kalshi': 'Event?', 'yes_sub_title.kalshi': '',
          'markets.polym': [{'id.polym': 5, 'question.polym': 'Event happens?'}]}]))
    answer = dict(ANSWER, choices=[{'message': {'content': json.dumps({'polymarket_markets': [{'id': 5, 'title': 't'}]})}}])
    _provider(monkeypatch, [answer])
    out = tmp_path / 'direct.json'
    monkeypatch.setattr(sys, 'argv', ['llm.py', 'direct', '--past-repo', str(tmp_path / 'past'), '--model', 'gpt-test',
                                      '--base-url', 'https://example.invalid/v1', '--out', str(out)])
    llm.main()
    assert json.loads(out.read_text()) == {'K0': {'ids': [5], 'reason': 'model answer'}}
    rec = json.loads((tmp_path / 'direct.run.json').read_text())
    assert rec['answered_by'] == {'gpt-test-2025-04-14': 1} and rec['failures'] == 0 and rec['markets'] == rec['of'] == 1
    assert rec['model'] == 'gpt-test' and rec['temperature'] is None and rec['requests_this_run'] == 1
    assert 'test-key-not-real' not in json.dumps(rec)
    assert bench.score({'K0': [5]}, bench.load(tmp_path / 'past'))['all']['correct'] == 1


def _past(tmp_path):
    """A stand-in for the past project's repository: three markets, one of them numeric."""
    data = tmp_path / 'past' / 'data'
    data.mkdir(parents=True)
    cands = [
        {'ticker.kalshi': 'KRT-95', 'series_ticker.kalshi': 'KRT', 'title.kalshi': 'X Rotten Tomatoes score Above 95?',
         'yes_sub_title.kalshi': 'Above 95', 'markets.polym': [
             {'id.polym': 3, 'question.polym': '"X" Rotten Tomatoes score is between 96 and 97?'},
             {'id.polym': 4, 'question.polym': '"X" Rotten Tomatoes score is 98 or above?'},
             {'id.polym': 5, 'question.polym': '"X" Rotten Tomatoes score is between 90 and 95?'}]},
        {'ticker.kalshi': 'KDELAY', 'series_ticker.kalshi': 'KD', 'title.kalshi': 'Launch delayed?',
         'yes_sub_title.kalshi': '', 'markets.polym': [{'id.polym': 7, 'question.polym': 'Launch on time?'}]},
        {'ticker.kalshi': 'KNONE', 'series_ticker.kalshi': 'KN', 'title.kalshi': 'Who wins?',
         'yes_sub_title.kalshi': 'A', 'markets.polym': [{'id.polym': 9, 'question.polym': 'Will B win?'}]}]
    labels = [{'ticker.kalshi': 'KRT-95', 'markets': [{'id.polym': 3}, {'id.polym': 4}]},
              {'ticker.kalshi': 'KDELAY', 'markets': [{'id.polym': 7}]},
              {'ticker.kalshi': 'KNONE', 'markets': []}]
    (data / 'CandidateMatchesAll.json').write_text(json.dumps(cands))
    (data / 'MarketMatchCheck_sample_labeled.json').write_text(json.dumps(labels))
    (data / 'OpenAIResponses_gpt-4.1.json').write_text(json.dumps([     # 2025: one right, one false match, one right
        {'ticker_kalshi': 'KRT-95', 'polymarket_markets': [{'id': 3}, {'id': 4}, {'id': 5}]},
        {'ticker_kalshi': 'KDELAY', 'polymarket_markets': [{'id': 7}]},
        {'ticker_kalshi': 'KNONE', 'polymarket_markets': []}]))
    return tmp_path / 'past'


def _model(monkeypatch, direct_answers, down=lambda: False):
    """Replaces the HTTP layer: set descriptions for `extract`, `direct_answers[ticker]` for the 2025 prompt."""
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key-not-real')
    monkeypatch.setattr(llm.time, 'sleep', lambda s: None)
    sets = {'KRT-95': {'variable': 'score', 'domain': 'finite', 'universe': SCORE, 'kalshi': {'values': list(range(96, 101))},
                       'candidates': {'3': {'values': [96, 97]}, '4': {'values': [98, 99, 100]}, '5': {'values': list(range(90, 96))}},
                       'uncertainties': []},
            'KDELAY': {'variable': 'launch', 'domain': 'finite', 'universe': ['on time', 'delayed'], 'kalshi': {'values': ['delayed']},
                       'candidates': {'7': {'values': ['on time']}}, 'uncertainties': ['"delayed" has no stated deadline']},
            'KNONE': {'variable': 'winner', 'domain': 'finite', 'universe': ['A', 'B', 'other'], 'kalshi': {'values': ['A']},
                      'candidates': {'9': {'values': ['B']}}, 'uncertainties': []}}
    asked = []

    def fake_urlopen(req, timeout=None):
        if down():
            raise _http(503)
        body = json.loads(req.data)
        ticker = json.loads(body['messages'][1]['content'])['ticker.kalshi']
        extract = 'never decide' in body['messages'][0]['content']
        asked.append(('extract' if extract else 'direct', ticker))
        content = sets[ticker] if extract else {'polymarket_markets': [{'id': i, 'title': ''} for i in direct_answers[ticker]]}
        return _Resp({'model': 'gpt-test-2025-04-14', 'usage': {'prompt_tokens': 10, 'completion_tokens': 2},
                      'choices': [{'message': {'content': json.dumps(content)}}]})
    monkeypatch.setattr(llm, 'urlopen', fake_urlopen)
    return asked


def test_run_all_scores_both_methods_and_reports_their_spread(monkeypatch, tmp_path, capsys):
    past = _past(tmp_path)
    asked = _model(monkeypatch, {'KRT-95': [3, 4, 5], 'KDELAY': [7], 'KNONE': [9]})
    args = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
            '--out', str(tmp_path / 'out'), '--runs', '2']
    res = json.loads(run_all.main(args).read_text())
    assert len(asked) == 12 and res['runs_complete'] == [1, 2] and res['failures'] == 0     # 3 markets x 2 methods x 2 repetitions
    assert res['answered_by'] == {'gpt-test-2025-04-14': 12} and res['prompt_tokens'] == 120 and res['json_mode'] is True
    ours, direct = res['summary']['ours'], res['summary']['direct']
    # ours: the numeric union is found, the stated uncertainty abstains on KDELAY, KNONE is rightly empty
    assert ours['all']['correct_per_run'] == [2, 2] and ours['numeric']['accuracy_run1'] == 1.0
    assert ours['ordinary']['correct_per_run'] == [1, 1] and ours['all']['false_matches_per_run'] == [0, 0]
    assert res['runs'][0]['ours']['decided'] == {'same YES set': 1, 'abstain': 1, 'no subset is equivalent': 1}
    assert res['summary']['ours_ignoring_uncertainties']['all']['correct_per_run'] == [3, 3]   # the complement counts once allowed
    # the 2025 prompt: a false extra bucket and a false match
    assert direct['all']['correct_per_run'] == [1, 1] and direct['all']['false_matches_per_run'] == [1, 1]
    assert direct['all']['accuracy_min'] == direct['all']['accuracy_max'] == 1 / 3
    assert res['ours_vs_direct_run1']['all'] == {'both': 0, 'ours_only': 2, 'direct_only': 1, 'neither': 0, 'mcnemar_exact_p': 1.0}
    assert res['reference']['stored_2025_gpt-4.1']['all']['correct'] == 2 and res['reference']['always_no_match']['all']['correct'] == 1
    assert (tmp_path / 'out/run2/predictions_ours.json').exists() and (tmp_path / 'out/run1/direct.run.json').exists()
    assert 'test-key-not-real' not in (tmp_path / 'out/results.json').read_text()

    before = len(asked)                                     # a second launch is answered from the caches
    res2 = json.loads(run_all.main(args).read_text())
    assert len(asked) == before and res2['summary'] == res['summary']
    limited = run_all.main(args + ['--limit', '1'])         # a smoke test never overwrites the result file
    assert limited.name == 'results_limit1.json' and json.loads(limited.read_text())['summary']['ours']['ordinary']['accuracy_run1'] is None
    capsys.readouterr()


def test_run_all_marks_a_broken_run_as_incomplete_and_resumes(monkeypatch, tmp_path, capsys):
    past = _past(tmp_path)
    state = {'down': True}
    asked = _model(monkeypatch, {'KRT-95': [3, 4], 'KDELAY': [7], 'KNONE': []}, down=lambda: state['down'])
    monkeypatch.setattr(llm, 'MAX_STREAK', 2)
    args = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
            '--out', str(tmp_path / 'out'), '--runs', '1']
    res = json.loads(run_all.main(args).read_text())
    assert res['runs_complete'] == [] and res['summary'] is None and res['ours_vs_direct_run1'] is None and not asked
    assert 'in a row failed' in res['runs'][0]['calls']['extract']['stopped_early']
    assert 'Run the same command again' in capsys.readouterr().err
    state['down'] = False
    res = json.loads(run_all.main(args).read_text())
    assert res['runs_complete'] == [1] and res['failures'] == 0 and len(asked) == 6
    assert res['summary']['direct']['all']['correct_per_run'] == [3]


def test_abstain_breakdown_lines_the_strict_rule_up_with_the_same_extractions_without_it(monkeypatch, tmp_path, capsys):
    import abstain_breakdown
    past = _past(tmp_path)
    asked = _model(monkeypatch, {'KRT-95': [3, 4], 'KDELAY': [7], 'KNONE': []})
    out = tmp_path / 'out'
    run_all.main(['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1',
                  '--out', str(out), '--runs', '2'])
    before = len(asked)
    res = abstain_breakdown.main(['--past-repo', str(past), '--out', str(out)])
    assert len(asked) == before                                    # no model call
    assert res['run'] == 1 and res['runs_found'] == [1, 2] and res['markets'] == 3
    assert res['decided'] == {'same YES set': 1, 'abstain': 1, 'no subset is equivalent': 1}
    assert res['abstain_by_cause'] == {abstain_breakdown.LISTED: 1}
    f = res['flagged']
    assert f['n'] == 1 and f['by_group'] == {'ordinary': [1, 2], 'numeric': [0, 1]}
    assert f['by_label'] == {'with match': [1, 2], 'without match': [0, 1]} and f['doubts_per_market'] == {1: 1}
    # KDELAY: once the doubt is ignored the complement is found, which is the label
    assert f['if_ignored'] == {'label with match': {'exactly right': 1}, 'label without match': {}, 'decided': {'exact complement': 1}}
    assert res['stability'] == {'flagged in 2 of 2 repetitions': 1, 'flagged in 1 of 2 repetitions': 0, 'flagged in 0 of 2 repetitions': 2}
    assert res['topics'] == {'timing or deadline': [1, 1]}
    assert res['sample'] == [{'ticker': 'KDELAY', 'kalshi': 'Launch delayed?', 'polymarket_markets': 1, 'numeric': False,
                              'label_has_match': True, 'doubts': ['"delayed" has no stated deadline'], 'if_ignored': 'exactly right'}]
    assert json.loads((out / 'abstain_doubts_run1.json').read_text()) == res['sample']
    assert json.loads((out / 'abstain_breakdown.json').read_text())['flagged']['n'] == 1
    capsys.readouterr()


def test_abstain_breakdown_names_the_other_causes_and_outcomes():
    import abstain_breakdown as ab
    assert ab.cause({'uncertainties': []}, 'same YES set') is None
    assert ab.cause({'uncertainties': ['x']}, 'abstain: x') == ab.LISTED
    assert ab.cause({'uncertainties': ['model call or JSON failed'], 'error': 'RuntimeError: provider'}, 'abstain: model call or JSON failed') \
        == 'the model call or its JSON failed'
    assert ab.cause({'uncertainties': []}, 'abstain: no Kalshi set') == 'no Kalshi set in the extraction'
    assert ab.cause({'uncertainties': []}, 'abstain: candidate 7 outside the outcome space') == 'a set outside the stated outcome space'
    assert ab.cause({'uncertainties': []}, 'abstain: KeyError: 3') == 'the extraction could not be turned into sets'
    assert [ab.if_ignored([1, 2], x) for x in ([1, 2], [1], [])] == ['exactly right', 'wrong set', 'still no answer']
    assert [ab.if_ignored([], x) for x in ([4], [])] == ['false match', 'no answer, which is right']
