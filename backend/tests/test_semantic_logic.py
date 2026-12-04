import unittest
from arbscan.semantic_matching.logic import Market, verify_pair, verify_group

def m(p,i): return Market(p,i,'Synthetic score contract','Synthetic rules; integer score 0 to 100.')
def parsed(values):
    return dict(variable='synthetic film score',unit='points',domain='finite',source='synthetic source',observation_time='synthetic time',rounding='none',exceptions=[],payout_rule='binary',values=list(values),universe=list(range(101)),uncertainties=[])
class Tests(unittest.TestCase):
    def test_union(self):
        a,b,c=m('kalshi','a'),m('polymarket','b'),m('polymarket','c')
        data={'a':parsed(range(90,101)),'b':parsed(range(90,95)),'c':parsed(range(95,101))}
        r=verify_group([a],[b,c],lambda x:data[x.market_id],True)
        self.assertEqual(r['status'],'verified'); self.assertIn('equivalence',r['relationships']); self.assertEqual(r['group_overlap']['right'],'EmptySet')
    def test_gap(self):
        a,b=m('kalshi','a'),m('polymarket','b'); data={'a':parsed([90,91]),'b':parsed([91])}
        r=verify_pair(a,b,lambda x:data[x.market_id],True)
        self.assertNotIn('equivalence',r['relationships']); self.assertIn('90',r['counterexamples']['equivalence'])
    def test_review(self):
        a,b=m('kalshi','a'),m('polymarket','b')
        self.assertEqual(verify_pair(a,b,lambda x:parsed([90]))['status'],'uncertain')
    def test_mismatch(self):
        a,b=m('kalshi','a'),m('polymarket','b'); q=parsed([90]); q['source']='different'
        self.assertEqual(verify_pair(a,b,lambda x:q if x==b else parsed([90]),True)['status'],'uncertain')
    def test_continuous_boundary(self):
        a,b=m('kalshi','a'),m('polymarket','b')
        def p(x):
            q=parsed([]); q['domain']='continuous'; q['domain_intervals']=[dict(lo=0,hi=100,left_closed=True,right_closed=True)]; q['intervals']=[dict(lo=90,hi=100,left_closed=x==a,right_closed=True)]; return q
        r=verify_pair(a,b,p,True); self.assertEqual(r['counterexamples']['equivalence'],'{90}')
if __name__=='__main__': unittest.main()
