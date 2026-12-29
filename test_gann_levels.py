import unittest
from datetime import datetime

from gann_levels import GannResearch, compute_candle_gann_levels, confirmations
from nifty import IST, MINUTE


class GannTests(unittest.TestCase):
    start = datetime(2026, 12, 24, 9, 15, tzinfo=IST)

    def bars(self, closes):
        return {self.start+i*MINUTE: (c, c+2, c-2, c) for i, c in enumerate(closes)}

    def test_reference_and_cycle_boundary(self):
        report = compute_candle_gann_levels(25299, 25183)
        self.assertEqual(report["low_angle"], 259.47)
        self.assertEqual(report["midpoint_angle"], 292.35)
        self.assertEqual(report["high_angle"], 325.19)
        prices = [v["price"] for v in report["levels"]]
        self.assertEqual(prices.count(25360.56), 1)
        self.assertIn(25201.56, prices)
        with self.assertRaises(ValueError):
            compute_candle_gann_levels(5, 10)

    def test_break_then_retest_once(self):
        spot = self.bars([25200]*5+[25206,25203,25203])
        self.assertEqual(list(confirmations(spot, self.start)), [(6, "CE", 25201.56)])
        put = self.bars([25204]*5+[25198,25200])
        self.assertEqual(list(confirmations(put, self.start)), [(6, "PE", 25201.56)])
        del spot[self.start+5*MINUTE]
        self.assertEqual(list(confirmations(spot, self.start)), [])

    def test_wait_for_five_minute_close(self):
        spot = self.bars([25200]*5+[25206]*5+[25203]*5)
        self.assertEqual(list(confirmations(spot, self.start, 5)), [(14,"CE",25201.56)])
        del spot[self.start+14*MINUTE]
        self.assertEqual(list(confirmations(spot, self.start, 5)), [])

    def test_expiry_and_index_isolation(self):
        spot = self.bars([25200]*5+[25206]*6+[25203])
        self.assertEqual(list(confirmations(spot, self.start)), [])
        rule = GannResearch(spot, [(20, "CE", 25201.56)], 1)
        self.assertFalse(rule.fade(dict(spot), self.start, 20))
        self.assertEqual(rule.fade(spot, self.start, 20)[0][0], "CE")
        strict = GannResearch(spot, [(20, "CE", 25201.56)], 1, strict=True)
        self.assertTrue(strict.screen(spot, None, None, self.start, 20, "PE", None, {}))
        self.assertIsNone(strict.screen(spot, None, None, self.start, 20, "CE", None, {}))
