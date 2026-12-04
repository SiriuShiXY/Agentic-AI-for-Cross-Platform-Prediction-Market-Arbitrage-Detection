"""Named outcomes (Cut / Hold / Hike) in the set check.

Before this test existed, two different named outcomes made every set operation undecidable,
so the checker answered "uncertain" instead of proving or rejecting a relation.
"""
import unittest

from arbscan.semantic_matching.logic import Market, show, sets, verify_group, verify_pair

FOMC = ['Cut', 'Hold', 'Hike']


def m(platform, market_id):
    return Market(platform, market_id, 'Synthetic FOMC decision', 'Synthetic rules; one of cut, hold, hike.')


def parsed(values, universe=FOMC):
    return dict(variable='synthetic FOMC decision', unit='outcome', domain='finite', source='synthetic source',
                observation_time='synthetic time', rounding='none', exceptions=[], payout_rule='binary',
                values=list(values), universe=list(universe), uncertainties=[])


def run(left, right, confirmed=True):
    """left and right map market ids to their YES outcomes."""
    data = {k: parsed(v) for k, v in {**left, **right}.items()}
    return verify_group([m('kalshi', k) for k in left], [m('polymarket', k) for k in right],
                        lambda x: data[x.market_id], confirmed)


class CategoricalTests(unittest.TestCase):
    def test_same_outcome_is_equivalent(self):
        r = run({'k': ['Cut']}, {'p': ['Cut']})
        self.assertEqual(r['status'], 'verified')
        self.assertIn('equivalence', r['relationships'])

    def test_different_outcomes_are_rejected_as_equivalent(self):
        r = run({'k': ['Cut']}, {'p': ['Hold']})
        self.assertEqual(r['status'], 'verified')          # a relation was proved: they cannot both pay
        self.assertEqual(r['relationships'], ['mutual_exclusivity'])
        self.assertIn('category:Cut', r['counterexamples']['equivalence'])
        self.assertIn('category:Hold', r['counterexamples']['equivalence'])
        self.assertEqual(r['counterexamples']['exhaustiveness'], '{category:Hike}')

    def test_complement(self):
        r = run({'k': ['Cut']}, {'p': ['Hold', 'Hike']})
        self.assertEqual(r['status'], 'verified')
        for name in ('complement', 'mutual_exclusivity', 'exhaustiveness', 'partition'):
            self.assertIn(name, r['relationships'])
        self.assertNotIn('equivalence', r['relationships'])

    def test_subset(self):
        r = run({'k': ['Cut']}, {'p': ['Cut', 'Hold']})
        self.assertIn('inclusion_left_in_right', r['relationships'])
        self.assertNotIn('inclusion_right_in_left', r['relationships'])
        self.assertEqual(r['counterexamples']['inclusion_right_in_left'], '{category:Hold}')

    def test_one_market_against_a_group(self):
        r = run({'k': ['Cut', 'Hold']}, {'p1': ['Cut'], 'p2': ['Hold']})
        self.assertIn('equivalence', r['relationships'])
        self.assertIn('union_left_equals_right_members', r['relationships'])
        self.assertEqual(r['group_overlap']['right'], 'EmptySet')

    def test_overlapping_group_is_reported(self):
        r = run({'k': ['Cut', 'Hold']}, {'p1': ['Cut', 'Hold'], 'p2': ['Hold']})
        self.assertEqual(r['group_overlap']['right'], '{category:Hold}')

    def test_names_are_compared_exactly(self):
        # Normalising spelling is the extraction step's job; the checker does not guess.
        k, p = m('kalshi', 'k'), m('polymarket', 'p')
        data = {'k': parsed(['Cut']), 'p': parsed(['cut'], ['cut', 'Hold', 'Hike'])}
        r = verify_pair(k, p, lambda x: data[x.market_id], True)
        self.assertEqual(r['status'], 'uncertain')
        self.assertEqual(r['reason'], 'invalid or incompatible outcome universe')

    def test_unreviewed_rules_stay_uncertain(self):
        self.assertEqual(run({'k': ['Cut']}, {'p': ['Hold', 'Hike']}, confirmed=False)['status'], 'uncertain')

    def test_names_and_numbers_do_not_collide(self):
        a, u = sets(dict(domain='finite', values=['67', 67], universe=['67', 67, 'C']))
        self.assertEqual(len(a), 2)
        self.assertEqual(len(u), 3)

    def test_names_print_readably(self):
        a, _ = sets(dict(domain='finite', values=['25 bps cut', 'Höld', ''], universe=['25 bps cut', 'Höld', '']))
        self.assertEqual(sorted(show(a).strip('{}').split(', ')), ['category:', 'category:25 bps cut', 'category:Höld'])


if __name__ == '__main__':
    unittest.main()
