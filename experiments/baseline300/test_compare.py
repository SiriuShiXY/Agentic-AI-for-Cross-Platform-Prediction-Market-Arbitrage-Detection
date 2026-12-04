"""The comparison table (compare.py), built from finished agent.py runs. No data, no model.

The runs are the stand-in runs of the other tests: three invented markets, a scripted model."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent    # noqa: E402
import compare  # noqa: E402
import run_all  # noqa: E402
import test_agent_rules as tr  # noqa: E402
import test_bench as tb        # noqa: E402

ROWS = ['always "no match"', '2025 agent, stored gpt-4.1 answers', '2025 prompt, rerun', 'ours before (one doubt, no match)',
        'ours before, doubts ignored (diagnostic)', 'agent, titles only', 'agent, titles only, doubts ignored (diagnostic)',
        'agent, with rules', 'agent, with rules, doubts ignored (diagnostic)']


@pytest.fixture
def runs(monkeypatch, tmp_path, capsys):
    """An earlier run_all.py run, then the agent titles-only and with rules, two repetitions each."""
    past = tb._past(tmp_path)
    base = ['--past-repo', str(past), '--model', 'gpt-test', '--base-url', 'https://example.invalid/v1', '--runs', '2']
    tb._model(monkeypatch, {'KRT-95': [3, 4, 5], 'KDELAY': [7], 'KNONE': [9]})
    run_all.main(base + ['--out', str(tmp_path / 'earlier')])
    tr._model(monkeypatch)
    tr.rules_file(tmp_path / 'rules.sqlite',
                  {'KRT-95': {'rules_primary': 'If the Rotten Tomatoes score of X is above 95 on Aug 15, 2025, then the market resolves to Yes.'},
                   'KDELAY': {'rules_primary': 'Resolves to Yes if the launch takes place after June 30, 2026.'}},
                  {3: tr.poly('between 96 and 97'), 4: tr.poly('98 or above'), 5: tr.poly('between 90 and 95'),
                   7: {'description': 'Resolves to Yes if the launch takes place by December 31, 2026.'}})
    titles, rules = tmp_path / 'titles', tmp_path / 'rules'
    earlier = ['--compare', str(tmp_path / 'earlier')]
    for limit in ([], ['--limit', '1']):
        agent.main(base + earlier + limit + ['--out', str(titles)])
        agent.main(base + earlier + limit + ['--out', str(rules), '--rules', str(tmp_path / 'rules.sqlite'), '--titles-run', str(titles)])
    capsys.readouterr()
    return titles, rules


def test_the_table_lines_up_every_row_of_one_repetition(runs, capsys):
    titles, rules = runs
    before = sorted(str(p) for d in runs for p in d.rglob('*'))
    c = compare.main(['--titles', str(titles), '--rules', str(rules)])
    assert [r['row'] for r in c['rows']] == ROWS and c['repetition'] == 1 and (c['markets'], c['limit']) == (3, None)
    by = {r['row']: r for r in c['rows']}
    assert by['always "no match"'] == {'row': 'always "no match"', 'all': [1, 3], 'ordinary': [1, 2], 'numeric': [0, 1],
                                       'false_matches': [0, 1], 'matches_found': [0, 2], 'returned_empty': 3, 'abstained': None}
    stored = by['2025 agent, stored gpt-4.1 answers']       # right on the delay and on the empty label, three buckets for two
    assert (stored['all'], stored['numeric'], stored['false_matches'], stored['matches_found']) == ([2, 3], [0, 1], [0, 1], [1, 2])
    rerun = by['2025 prompt, rerun']                        # this time it also answered the market without a match
    assert (rerun['all'], rerun['false_matches'], rerun['matches_found'], rerun['returned_empty']) == ([1, 3], [1, 1], [1, 2], 0)
    assert by['ours before (one doubt, no match)']['all'] == [2, 3]
    for name, directory, files in (('agent, titles only', titles, 'agent'), ('agent, with rules', rules, 'agent_rules')):
        first = json.loads((directory / f'{files}_results.json').read_text())['runs'][0]
        table, ended = first['agent']['table'], first['verdicts']['all']
        assert by[name]['all'] == [table['all']['correct'], 3] and by[name]['numeric'] == [table['numeric']['correct'], 1]
        assert by[name]['returned_empty'] == table['all']['returned_empty']
        assert by[name]['abstained'] == sum(n for v, n in ended.items() if v not in ('same', 'complement', 'no_match'))
        ignored = by[name + ', doubts ignored (diagnostic)']
        assert ignored['all'] == [first['agent_doubts_ignored']['table']['all']['correct'], 3] and ignored['abstained'] is None
        info = c['runs'][name]
        assert info['ended_as'] == first['verdicts'] and info['runs_complete'] == [1, 2] and info['failures'] == 0
        assert info['correct_per_repetition']['all'] == [table['all']['correct']] * 2
        assert {'2025 agent, stored answers', '2025 prompt, rerun', 'ours before', 'ours before, doubts ignored'} <= set(info['against'])
    assert by['agent, titles only']['abstained'] == 1 and by['agent, with rules']['abstained'] == 0    # the doubted delay; null with rules
    with_rules = c['runs']['agent, with rules']
    assert with_rules['against']['agent, titles only'] == {'both': 2, 'agent_only': 0, 'other_only': 0, 'neither': 1, 'mcnemar_exact_p': None}
    assert with_rules['rules_file'] == 'rules.sqlite' and with_rules['rules']['labelled_markets_given_null_with_both_rules']['n'] == 1
    assert 'rules' not in c['runs']['agent, titles only'] and 'agent, titles only' not in c['runs']['agent, titles only']['against']

    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == '----- comparison: paste from here -----' and printed[-1] == '----- to here -----'
    assert json.loads(printed[-2]) == c                                                  # the same data on one line, for a record
    assert '| row | all | ordinary | numeric | false matches | matches found | returned empty | abstained |' in printed
    assert '| always "no match" | 1/3 33.3% | 1/2 50.0% | 0/1 0.0% | 0 of 1 | 0 of 2 | 3 |  |' in printed
    assert '| row | reported | right | precision | recall | F1 |' in printed
    assert '| always "no match" | 0 | 0 |  | 0.0% | 0.0% |' in printed
    assert '| 2025 agent, stored gpt-4.1 answers | 2 | 1 | 50.0% | 50.0% | 50.0% |' in printed
    assert any(line.startswith('  ended as: all ') for line in printed) and any('exact McNemar p' in line for line in printed)
    assert any('labelled markets given null with both rules in hand: 1' in line for line in printed)
    assert sorted(str(p) for d in runs for p in d.rglob('*')) == before                  # the runs are only read


def test_one_run_alone_another_repetition_and_a_smoke_test(runs, capsys):
    titles, rules = runs
    alone = compare.main(['--rules', str(rules)])
    assert [r['row'] for r in alone['rows']] == ROWS[:5] + ['agent, titles only (as read by the run with rules)'] + ROWS[7:]
    assert list(alone['runs']) == ['agent, with rules']
    assert [r['row'] for r in compare.main(['--titles', str(titles)])['rows']] == ROWS[:7]
    second = compare.main(['--titles', str(titles), '--rules', str(rules), '--run', '2'])
    assert second['repetition'] == 2 and [r['row'] for r in second['rows']] == ROWS
    third = compare.main(['--titles', str(titles), '--run', '3'])                        # only two repetitions were made
    assert [r['row'] for r in third['rows']] == ROWS[:2] and third['runs']['agent, titles only']['missing'] == 'repetition 3 is not in the file'
    capsys.readouterr()
    smoke = compare.main(['--titles', str(titles), '--rules', str(rules), '--limit', '1'])
    assert (smoke['markets'], smoke['limit']) == (1, 1) and smoke['rows'][0]['all'] == [0, 1]
    assert 'a smoke test on the first 1 markets, not a result' in capsys.readouterr().out


def test_what_cannot_be_compared_is_refused(runs, tmp_path):
    titles, rules = runs
    with pytest.raises(SystemExit, match='name a finished run'):
        compare.main([])
    with pytest.raises(SystemExit, match='has that run finished'):
        compare.main(['--titles', str(tmp_path / 'nowhere')])
    with pytest.raises(SystemExit, match='has that run finished'):
        compare.main(['--titles', str(rules)])                                           # a run with rules is not a titles-only run
    whole, part = compare.load(str(titles), 'agent'), compare.load(str(rules), 'agent_rules', 1)
    with pytest.raises(SystemExit, match='not on the same markets'):
        compare.compare(whole, part)
    incomplete = json.loads(json.dumps(whole))
    incomplete['runs'][0]['complete'] = False
    assert compare.compare(incomplete, None)['rows'][5]['row'] == 'agent, titles only (INCOMPLETE, not a result)'
