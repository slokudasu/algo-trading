import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_rolling
from live_quotes import ExitTape
from nifty import MINUTE, protected_profit
from strike_scan import StrikeScan


class DynamicExitTests(unittest.TestCase):
    def setUp(self):
        self.case = test_rolling.RollingTests()
        self.case.make_session(count=1)
        self.entry = self.case.start + 16*MINUTE

    def prices(self, values):
        for _, ce, _, _ in self.case.inputs.values():
            for i, value in enumerate(values):
                opened = value if i else 26
                ce[self.entry+i*MINUTE] = (opened,max(opened,value)+.05,min(opened,value)-.05,value)

    def run_to(self, n):
        return self.case.replay(as_of=self.entry+n*MINUTE, dynamic_exits=True)[0]

    def test_strong_trend_exits_at_scheduled_review(self):
        self.prices([26+i*.25 for i in range(12)])
        self.assertNotIn("exit", self.run_to(9))
        trade = self.run_to(11)
        self.assertEqual(trade["exit_bar"], self.entry+10*MINUTE)
        self.assertEqual(trade["reason"], "timeout")
        self.assertAlmostEqual(trade["exit"], 28.45)

    def test_flat_does_not_extend(self):
        self.prices([26]*11)
        self.assertEqual(self.run_to(10)["exit_bar"],self.entry+10*MINUTE)

    def test_reversal_at_next_open(self):
        self.prices([28,27,26,25])
        self.assertNotIn("exit", self.run_to(2))
        trade = self.run_to(3)
        self.assertEqual(trade["reason"],"reversal")
        self.assertAlmostEqual(trade["exit"],24.95)

    def test_trail_locks_profit_and_honors_gap(self):
        self.prices([38,37,27])
        stop = self.run_to(1)["active_stop"]
        self.assertGreater(stop,26.05)
        trade = self.run_to(3)
        self.assertEqual(trade["reason"],"trailing")
        self.assertAlmostEqual(trade["exit"],26.95)

    def test_net_activation_after_costs(self):
        self.prices([33,35,38,39])
        first = self.run_to(1)
        self.assertEqual(first["active_stop"], first["stop"])
        second = self.run_to(2)
        net = (second["active_stop"] - second["entry"] - .05)*65 - 40
        self.assertTrue(0 <= net < 3.25)
        third = self.run_to(3)
        self.assertGreaterEqual((third["active_stop"] - third["entry"] - .05)*65 - 40, 350)

    def test_peak_floors_and_volatility(self):
        self.assertIsNone(protected_profit(499.99, 100))
        for peak, floor in [(500,0), (699.99,0), (700,350), (1000,600),
                            (1200,850), (1500,1100), (2000,1500), (3000,2400)]:
            self.assertEqual(protected_profit(peak, 1000), floor)
        self.assertGreater(protected_profit(900, 50), protected_profit(900, 400))

    def test_baseline_close_at_session_end(self):
        self.prices([26.9+i*.01 for i in range(359)])
        trade = self.case.replay(dynamic_exits=True, baseline_exits=True)[0]
        self.assertTrue(trade["session_close"])
        self.assertEqual(trade["exit_bar"].strftime("%H:%M"), "15:30")

    def test_first_tick_latched_and_replayed(self):
        tape = ExitTape()
        market = SimpleNamespace(flow=SimpleNamespace(tape=tape))
        identity = "NIFTY",self.entry-MINUTE,"CE",25000
        start = int(self.entry.timestamp()*1000)
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder),market,self.entry.date())
            scan.folder.mkdir()
            scan.dynamic_keys[identity] = "option"
            read = scan.tick_reader(identity,self.entry)
            self.assertEqual(read(self.entry,20,30),(None,None))
            with patch("live_quotes.time.time",return_value=(start+3000)/1000):
                tape.push("option",start,start-10000,15)
                tape.push("option",start+500,start+500,25)
                tape.push("option",start+1000,start+1000,31)
                tape.push("option",start+2000,start+2000,18)
            self.assertEqual(read(self.entry,20,30),(None,None))
            read = scan.tick_reader(identity,self.entry+MINUTE)
            self.assertEqual(read(self.entry,20,30),(31,start+1000))
            tape.reset()
            replay = scan.tick_reader(identity,self.entry+2*MINUTE)
            self.assertEqual(replay(self.entry,20,30),(31,start+1000))

    def test_open_trade_exits_on_tick_before_candle_closes(self):
        self.prices([26,26])
        stamp = self.entry-MINUTE
        ms = int(self.entry.timestamp()*1000)
        tape = ExitTape()
        market = SimpleNamespace(flow=SimpleNamespace(tape=tape))
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder),market,self.entry.date())
            scan.folder.mkdir()
            for name in self.case.inputs:
                scan.dynamic_keys[name,stamp,"CE",25000] = name
            scan.choices = lambda name,t,side: [(25000,self.case.inputs[name][1],65)]
            scan.watch_strike = lambda *args: 25000
            def result(seconds):
                return self.case.replay(as_of=self.entry+seconds*MINUTE/60,scan=scan)[0]
            self.assertNotIn("exit",result(1))
            with patch("live_quotes.time.time",return_value=(ms+3000)/1000):
                for name in self.case.inputs:
                    tape.push(name,ms+2000,ms+2000,38)
                    tape.push(name,ms+3000,ms+3000,18)
            self.assertEqual(result(4)["reason"],"target")
            self.assertEqual(result(60)["reason"],"target")
