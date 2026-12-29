import unittest
from copy import deepcopy

import test_rolling
from gann_paper import (EXPERIMENT, HISTORY, MINUTE, LocalOnly, dashboard,
                        paper_history, paper_mode, strategies)


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.case = test_rolling.RollingTests()
        self.case.setUp()
        for spot, *_ in self.case.inputs.values():
            for t, bar in spot.items():
                spot[t] = tuple(p+2 for p in bar)
            spot.previous_close += 2
            # Close through 115.56, then retest on the next minute.
            spot[self.case.start+15*MINUTE] = (116, 122.1, 115, 122)

    def test_closed_retest_and_volume_gate(self):
        with paper_mode(("NIFTY",)):
            def run(minutes):
                return self.case.replay(strategies=(EXPERIMENT,), paced=True,
                                        as_of=self.case.start + minutes*MINUTE)
            self.assertFalse(run(15))
            trade, = run(17)
            self.assertEqual(trade["setup"], EXPERIMENT)
            self.assertEqual(trade["breakout_level"], 115.56)
            self.assertEqual(trade["entry_bar"], self.case.start+16*MINUTE)
            self.case.inputs["NIFTY"][1].volume[self.case.start+15*MINUTE] = 0
            self.assertFalse(run(17))

    def test_sensex_uses_own_levels_and_volume(self):
        stamp = self.case.start + 15*MINUTE
        self.case.inputs["SENSEX"] = deepcopy(self.case.inputs["SENSEX"])
        self.case.inputs["NIFTY"][1].volume[stamp] = 0
        with paper_mode():
            def run():
                return self.case.replay(strategies=(EXPERIMENT,), paced=True,
                                        as_of=stamp+2*MINUTE)
            trade, = run()
            self.assertIn("SENSEX Gann", trade["entry_reason"])
            self.case.inputs["SENSEX"][1].volume[stamp] = 0
            self.assertFalse(run())

    def test_independent_spot_levels(self):
        start = self.case.start
        spot = self.case.inputs["SENSEX"][0]
        for i in range(16):
            price = 81935 if i < 14 else 81944
            spot[start+i*MINUTE] = (price, price+1, 81938 if i == 15 else price-1, price)
        with paper_mode():
            for name, level in (("NIFTY",115.56), ("SENSEX",81939.06)):
                event, = strategies.events(EXPERIMENT, self.case.inputs, name, start, 15, {}, set(), {})
                self.assertEqual(event["boundary"], level)
                self.assertEqual(event["side"], "CE")

    def test_isolation_and_unchanged_core(self):
        original = dashboard.STRATEGIES, strategies.events, paper_history.ROOT, dashboard.WhatsAppAlerts
        with paper_mode():
            self.assertEqual(dashboard.STRATEGIES, original[0]+(EXPERIMENT,))
            self.assertIs(dashboard.WhatsAppAlerts, LocalOnly)
            self.assertEqual(paper_history.ROOT, HISTORY)
            self.assertFalse(strategies.events(EXPERIMENT, self.case.inputs, "CRUDEOILM",
                                               self.case.start, 15, {}, set(), {}))
        self.assertEqual(original, (dashboard.STRATEGIES, strategies.events,
                                    paper_history.ROOT, dashboard.WhatsAppAlerts))
        self.assertNotIn(EXPERIMENT, strategies.PROFILES)

    def test_shared_daily_cap(self):
        self.case.make_session(interval=20, count=18)
        for spot, *_ in self.case.inputs.values():
            for t, bar in spot.items():
                shift = 2*((t-self.case.start)//MINUTE//20)
                spot[t] = tuple(p+shift for p in bar)
        with paper_mode():
            trades = self.case.replay(strategies=dashboard.STRATEGIES, paced=True)
        self.assertEqual([t["signal_no"] for t in trades], list(range(1, 11)))
        self.assertTrue(all(a["exit_bar"] < b["entry_bar"] for a,b in zip(trades, trades[1:])))
