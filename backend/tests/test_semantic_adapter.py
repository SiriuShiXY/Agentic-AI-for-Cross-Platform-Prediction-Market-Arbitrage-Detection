import unittest
from arbscan.semantic_matching.adapter import normalize, to_market

class AdapterTests(unittest.TestCase):
    def test_venue(self):
        x=normalize(dict(venue='kalshi',market_id='a',title='Title',rules_text='Rule',close_time_utc='close',expected_expiration_utc='expiry'))
        self.assertEqual(x['scheduled_close'],'close')
        self.assertEqual(x['expected_expiration'],'expiry')
        self.assertEqual(to_market(x).market_id,'a')
    def test_platform(self):
        x=normalize(dict(platform='polymarket',market_id='b',market_title='Title',resolution_rules='Rule',raw_json='{"resolutionSource":"source"}'))
        self.assertEqual(x['source'],'source')
    def test_missing_rules(self):
        with self.assertRaises(ValueError): normalize(dict(platform='kalshi',market_id='a',title='Title'))
