import unittest
from datetime import datetime
from rolling import Setup
from smart_replay import Experiment, MINUTE, quality, regime


class SmartReplayTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 24, 9, 15)
        self.times = [self.start + k*MINUTE for k in range(110)]
        self.up = {t: (k, k+0.5, k-0.5, k) for k, t in enumerate(self.times)}
        self.down = {t: (200-k, 201-k, 199-k, 200-k) for k, t in enumerate(self.times)}
        self.meta = dict(relative_volume=2, bid=100, ask=101)
        self.args = [self.up, self.up, self.down, self.start, 104, "CE",
                     Setup("CE", 100, 15, "retest", 100), self.meta]

    def test_combined(self):
        self.assertIsNone(Experiment("combined").screen(*self.args))
        self.assertEqual(self.meta["quality_score"], 100)
        self.args[0] = self.down
        self.args[5] = "PE"
        self.assertIsNone(Experiment("combined").screen(*self.args))
        self.assertEqual(self.meta["market_regime"], "down")

    def test_missing_opposite(self):
        del self.down[self.times[104]]
        self.assertTrue(Experiment("premium").screen(*self.args))
        self.assertEqual(self.meta["quality_score"], 90)
        self.assertIsNone(Experiment("baseline").screen(*self.args))

    def test_completed_only(self):
        self.args[4] = 103
        self.assertEqual(quality(*self.args)[1]["trend"], 0)
        self.args[4] = 104
        before = quality(*self.args)
        self.up[self.times[109]] = (1, 1, 1, 1)
        self.assertEqual(quality(*self.args), before)

    def test_chop_and_spike(self):
        bars = [(1, 2, 1, 1)] * 16
        self.assertEqual(regime(bars), "sideways")
        bars[-1] = (1, 10, 1, 10)
        self.assertEqual(regime(bars), "volatile")
