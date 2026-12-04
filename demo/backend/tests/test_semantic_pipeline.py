import unittest, json
from arbscan.semantic_matching import Market, parse_with, candidates, metrics
from test_semantic_logic import parsed
class PipelineTests(unittest.TestCase):
    def test_retry(self):
        m=Market('kalshi','k','Synthetic score','Synthetic rule')
        p=parsed([90]); p['evidence_quotes']=['Synthetic rule']
        responses=iter(['bad json',json.dumps(p)])
        self.assertEqual(parse_with(lambda prompt:next(responses))(m)['values'],[90])
    def test_false_quote(self):
        m=Market('kalshi','k','Score','actual rule')
        p=parsed([90]); p['evidence_quotes']=['invented quote']
        with self.assertRaises(ValueError): parse_with(lambda prompt:json.dumps(p))(m)
    def test_candidates(self):
        a={'title':'Bitcoin price December'}; b={'title':'Bitcoin price December'}; c={'title':'unrelated movie'}
        self.assertEqual(list(candidates([a],[c,b],1))[0][1],b)
    def test_metrics(self):
        r=metrics([{'expected':'EQUIVALENT','predicted':'NEEDS_REVIEW'},{'expected':'NON_EQUIVALENT','predicted':'EQUIVALENT'}])
        self.assertEqual((r['fp'],r['fn'],r['precision'],r['recall']),(1,1,0,0))
