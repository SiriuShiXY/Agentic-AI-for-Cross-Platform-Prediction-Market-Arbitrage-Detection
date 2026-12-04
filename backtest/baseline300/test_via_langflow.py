"""Asking the Seeker flow in Langflow: the row is built from the calls the scanner's tool kept, as converse() builds it."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent  # noqa: E402
from test_agent import BUCKETS, FILM, rng  # noqa: E402


class FakeFlow:
    """Stands where via_langflow.Provider stands: runs check_sets itself, as the scanner's API would."""

    base, model, temperature, calls = 'http://langflow', 'langflow:test-model', None, 0

    def __init__(self, args_list):
        self.args_list, self.asked, self.last = args_list, [], {'prompt_tokens': 11, 'completion_tokens': 3}

    def converse(self, item, record, texts, rel):
        self.asked.append((item['ticker'], record, texts, rel))
        calls, standing = [], {}
        for args in self.args_list:
            result = agent.check_sets(args, item, standing, texts, rel)
            standing = {**standing, **agent._doubts(result)}
            calls.append({'arguments': args, 'result': result})
        return {'key': item['ticker'] + '#1', 'run': 'r1', 'calls': calls, 'text': 'done'}


def _call(kalshi, cands):
    return {'variable': 'RT score of X', 'domain': 'integer', 'universe': rng((0, 100)), 'kalshi': kalshi,
            'candidates': [{'id': i, 'set': b, 'doubt': None} for i, b in cands.items()], 'revision': None}


def test_a_flow_conversation_becomes_the_same_row():
    wrong = _call(rng((75, 100)), BUCKETS)             # "above 75" misread as 75 and up: no match
    right = _call(rng((80, 100)), BUCKETS)
    flow = FakeFlow([wrong, {**right, 'revision': 'above 75 means 76 and up; the buckets give 80 and up'}])
    row = agent.converse(FILM, agent.Chat(flow), agent.MAX_CALLS, 'langflow')
    direct = agent._row(FILM, [{'arguments': a, 'result': agent.check_sets(a, FILM, {})} for a in flow.args_list], None, False,
                        requests=1, nudged=False, text='done', model=flow.model, prompt_tokens=11, completion_tokens=3)
    assert {k: v for k, v in row.items() if k != 'via'} == direct
    assert row['checks'] == 2 and row['via'] == {'langflow': 'http://langflow', 'run': 'r1', 'key': 'X#1'.replace('X', FILM['ticker'])}
    assert flow.asked[0][1] == agent.record(FILM) and flow.asked[0][3] is False
    assert agent.replay(json.loads(json.dumps(row)), FILM) is not None   # a cached flow row is replayed like any other
