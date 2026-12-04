import unittest
import json
from datetime import datetime, timezone
from arbscan.semantic_matching import Market, parse_with, verify_pair, semantic_match, normalize, metrics
from arbscan.contracts import NormalizedMarket
from test_semantic_logic import parsed

class HardeningTests(unittest.TestCase):
    def test_bad_uncertainties(self):
        p=parsed([90]); p['uncertainties']=None; p['evidence_quotes']=['rule']
        with self.assertRaises(ValueError): parse_with(lambda _:json.dumps(p))(Market('kalshi','k','title','rule'))
    def test_numeric_injection(self):
        p=parsed([]); p.update(domain='continuous', intervals=[dict(lo='sqrt(2)',hi=10,left_closed=True,right_closed=True)],domain_intervals=[])
        m=Market('kalshi','k','title','rule'); n=Market('polymarket','p','title','rule')
        self.assertEqual(verify_pair(m,n,lambda _:p,True)['status'],'uncertain')
    def test_unlabeled(self):
        with self.assertRaises(ValueError): metrics([dict(expected='',predicted='EQUIVALENT')])
    def test_condition_id(self):
        x=normalize(dict(platform='polymarket',market_id='123',market_title='title',resolution_rules='rule',raw_json={'conditionId':'0xabc'}))
        self.assertEqual(x['external_id'],'0xabc')
    def test_team_contract(self):
        def market(venue,id):
            return NormalizedMarket(venue=venue,external_id=id,title='test',status='OPEN',close_at=datetime.now(timezone.utc),outcome_tokens={'YES':'yes','NO':'no'},quote_currency='USD',data_origin='SYNTHETIC',rules=dict(raw_rules='rule',captured_at=datetime.now(timezone.utc),data_origin='SYNTHETIC'))
        a,b=market('KALSHI','k'),market('POLYMARKET','p')
        p=parsed([90]); p['evidence_quotes']=['rule']
        v,d=semantic_match(a,b,lambda _:json.dumps(p),'test-model')
        self.assertEqual(v.verdict.value,'NEEDS_REVIEW')
        with self.assertRaises(ValueError): semantic_match(a,b,lambda _:json.dumps(p),'test-model',rules_confirmed=True)
        reviewed=[dict(external_id=m.external_id,rule_hash=m.rules.rule_hash,extraction=p) for m in (a,b)]
        v,d=semantic_match(a,b,None,'test-model',rules_confirmed=True,reviewed=reviewed)
        self.assertEqual(v.verdict.value,'EQUIVALENT')
        reviewed[0]['rule_hash']='stale'
        with self.assertRaises(ValueError): semantic_match(a,b,None,'test-model',rules_confirmed=True,reviewed=reviewed)
