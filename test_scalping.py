import unittest

import test_strategy
from nifty import CandleSeries, MINUTE, simulate_indices
from scalping import triggers


class ScalpingTests(unittest.TestCase):
    def setUp(self):
        case = test_strategy.RetestTests()
        case.setUp()
        self.start = case.start
        self.inputs = {name: (s, ce, pe, 20) for name, (s, ce, pe, _) in case.inputs.items()}
        self.times = [self.start + i*MINUTE for i in range(22)]
        self.spot = dict.fromkeys(self.times, (100, 101, 99, 100))
        self.option = CandleSeries()
        self.option.update(self.spot)
        self.option.volume = dict.fromkeys(self.times, 100)

    def signals(self, side="CE"):
        return triggers(self.spot, self.option, self.times, side)

    def test_cross_and_burst(self):
        self.assertFalse(self.signals())
        self.spot[self.times[-1]] = (100, 105, 100, 104)
        self.option.volume[self.times[-1]] = 250
        self.assertEqual(self.signals(), ["ema", "burst"])
        self.assertFalse(self.signals("PE"))
        self.spot[self.times[-1]] = (100, 100, 95, 96)
        self.assertEqual(self.signals("PE"), ["ema", "burst"])

    def test_pullback_needs_reclaim_and_continuation(self):
        self.option[self.times[-3]] = (101, 103, 100, 102)
        self.option[self.times[-2]] = (100, 102, 99, 101)
        self.assertNotIn("vwap", self.signals())
        self.option[self.times[-1]] = (101, 104, 101, 103)
        self.assertIn("vwap", self.signals())

    def test_sweep_needs_confirmation(self):
        self.spot[self.times[-2]] = (99.5, 100.5, 97, 100)
        self.assertNotIn("sweep", self.signals())
        self.spot[self.times[-1]] = (100, 103, 100, 102)
        self.assertIn("sweep", self.signals())

    def replay(self, minutes):
        days = simulate_indices(self.inputs, 40, .05, scalp="all", hold_minutes=minutes)
        self.assertLessEqual(sum(len(d.trades) for d in days.values()), 5)
        return days["NIFTY"].trades[0]

    def test_timeouts_and_risk(self):
        ce = self.inputs["NIFTY"][1]
        for k in range(17, 21):
            ce[self.start+k*MINUTE] = (26, 27, 25, 26)
        for minutes in (1, 2, 3):
            trade = self.replay(minutes)
            self.assertIn("burst", trade["setups"])
            self.assertEqual(trade["reason"], "timeout")
            self.assertEqual(trade["exit_bar"]-trade["entry_bar"], minutes*MINUTE)
            self.assertLessEqual(trade["planned_loss"], 500)
            self.assertGreaterEqual(trade["planned_gain"], 700)
            self.assertLess(trade["net_inr"], 0)

    def test_stop_before_target_on_ambiguous_bar(self):
        ce = self.inputs["NIFTY"][1]
        ce[self.start+17*MINUTE] = (26, 80, 1, 26)
        self.assertEqual(self.replay(3)["reason"], "stop")
        ce[self.start+17*MINUTE] = (26, 80, 25, 26)
        self.assertEqual(self.replay(3)["reason"], "target")

    def test_losing_timeout_counts_for_scalp_cooldown(self):
        from strategy import loss_controls
        trade = dict(reason="timeout", net_inr=-42)
        self.assertEqual(loss_controls(1, trade, count_timeouts=True), (2, 30))
        self.assertEqual(loss_controls(1, trade), (0, 0))

    def test_invalid_timeout(self):
        with self.assertRaises(ValueError):
            self.replay(4)
