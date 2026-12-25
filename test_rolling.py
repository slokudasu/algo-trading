import tempfile
import unittest
from pathlib import Path

import test_filters
from nifty import CandleSeries, MINUTE, Session, WINDOWS, simulate_indices
from paper_history import rolling_start
from rolling import classify, scan_windows
from upstox_dashboard import render_windows


class RollingTests(unittest.TestCase):
    def setUp(self):
        self.make_session()

    def make_session(self, interval=36, count=10):
        fixture = test_filters.FilterTests()
        fixture.setUp()
        self.start = fixture.start
        self.inputs = fixture.full_session(["win"], interval=interval)
        for name, (spot, ce, pe, _) in self.inputs.items():
            index = CandleSeries()
            index.update(spot)
            index.previous_close = 99
            for i in range(count):
                stamp = self.start + (interval*i + 15)*MINUTE
                ce.quotes[stamp] = (25.95, 26)
                ce.volume[stamp] = 500
                # A continuous reversal through the trailing stop after the rally.
                ce[stamp + 2*MINUTE] = (45, 46, 21, 21)
                if index[stamp][3] != 120:
                    index[stamp] = (111, 113, 110, 112)
            self.inputs[name] = index, ce, pe, 65

    def replay(self, **kwargs):
        days = simulate_indices(self.inputs, 40, .05, rolling=True, **kwargs)
        return sorted([t for d in days.values() for t in d.trades], key=lambda t: t["signal_no"])

    def test_winner_runs_past_initial_target(self):
        self.make_session(count=1)
        for _, ce, _, _ in self.inputs.values():
            ce[self.start + 16*MINUTE] = (26, 74, 25, 72)
            ce[self.start + 17*MINUTE] = (72, 73, 21, 21)
        trade, = self.replay(paced=True)
        self.assertEqual(trade["reason"], "trailing")
        self.assertGreater(trade["net_inr"], 1200)

    def test_alternatives_are_offline_only(self):
        with self.assertRaises(ValueError):
            self.replay(independent_replay=True, as_of=self.start+16*MINUTE)
        alternatives = simulate_indices(self.inputs, 40, .05, rolling=True, independent_replay=True)
        trades = [t for d in alternatives.values() for t in d.trades]
        self.assertTrue(trades)
        self.assertTrue(all("signal_no" not in t for t in trades))
        self.assertEqual(len(self.replay()), 10)

    def test_premium_and_stop_risk_have_independent_limits(self):
        self.make_session(count=1)
        series = {id(ce):ce for _,ce,_,_ in self.inputs.values()}
        def shift(amount):
            for ce in series.values():
                for k in ce:
                    ce[k] = tuple(x+amount for x in ce[k])
                for k in ce.quotes:
                    ce.quotes[k] = tuple(x+amount for x in ce.quotes[k])
        shift(100)
        trade, = self.replay()
        self.assertGreater(trade["exposure_inr"],5000)
        self.assertLessEqual(trade["exposure_inr"],10000)
        self.assertTrue(700 <= trade["planned_loss"] <= 1000)
        self.assertEqual(trade["ending_inr"],100_000+trade["net_inr"])
        self.assertFalse(self.replay(daily_loss=trade["planned_loss"]-.01))
        self.assertTrue(self.replay(daily_loss=trade["planned_loss"]))
        self.assertFalse(self.replay(capital=8000))
        shift(30)
        expanded, = self.replay()
        self.assertTrue(10_000 < expanded["exposure_inr"] <= 12_000)
        shift(30)
        self.assertFalse(self.replay())

    def test_ten_distinct_confirmations_without_retests(self):
        trades = self.replay()
        self.assertEqual([t["window"] for t in trades], list(range(10)))
        self.assertTrue(all(t["reason"] == "trailing" and t["setup"] == "momentum" for t in trades))
        self.assertTrue(all(700 <= t["planned_loss"] <= 1000 for t in trades))
        for a, b in zip(trades, trades[1:]):
            self.assertLess(a["exit_bar"], b["entry_bar"])
        self.assertFalse(self.replay(as_of=self.start+15*MINUTE))
        live = self.replay(as_of=self.start+16*MINUTE)
        self.assertEqual(live[0]["entry_bar"], trades[0]["entry_bar"])
        self.assertNotIn("exit", live[0])

    def test_daily_cap_without_waiting_for_next_window(self):
        # Fourteen distinct qualifying moves, including two in the same window.
        self.make_session(interval=25, count=14)
        for index, *_ in self.inputs.values():
            for stamp, candle in index.items():
                shift = 2 * ((stamp-self.start)//MINUTE//25)
                index[stamp] = tuple(x+shift for x in candle)
        trades = self.replay()
        self.assertEqual([t["signal_no"] for t in trades], list(range(1, 11)))
        self.assertEqual(trades[-1]["window"], 6)
        self.assertEqual(trades[1]["window"], trades[2]["window"])
        self.assertTrue(all(a["exit_bar"] < b["entry_bar"] for a,b in zip(trades, trades[1:])))
        self.assertEqual(len(self.replay(as_of=trades[-1]["entry_bar"])), 10)

    def test_daily_budget_still_applies_without_streak_halt(self):
        option = self.inputs["NIFTY"][1]
        for i in range(10):
            option[self.start+(36*i+16)*MINUTE] = (26, 27, 10, 15)
        # Five stops fit the existing INR 5,000 budget. A sixth would exceed it.
        self.assertEqual([t["reason"] for t in self.replay()], ["stop"] * 5)
        self.assertEqual(len(self.replay(daily_loss=10000)), 10)
        option.quotes.clear()
        self.assertFalse(self.replay())

    def test_late_start_never_invents_old_trades(self):
        first = self.start+100*MINUTE
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(rolling_start(Path(folder), first), first)
            self.assertEqual(rolling_start(Path(folder), first+5*MINUTE), first)
        trades = self.replay(active_from=first)
        self.assertTrue(trades)
        self.assertTrue(all(t["entry_bar"] > first for t in trades))

    def test_rolling_levels_and_reversal(self):
        for length in (5, 10, 15):
            history = [(100, 101, 99, 100)]*15
            if length < 15:
                history[-length-1] = (100, 106, 99, 100)
            raw, setup, _ = classify(history, (100, 105, 100, 104), 22)
            self.assertEqual(raw.period, length)
            self.assertEqual(setup.kind, "momentum")
        history = [(x, x+1, x-1, x) for x in [110,109,108,107,106,105,104,103,102,101,100,99,98,99,100]]
        _, setup, _ = classify(history, (100,105,100,105), 30)
        self.assertEqual(setup.kind, "reversal")
        mirror = [(200-o,200-l,200-h,200-c) for o,h,l,c in history]
        _, setup, _ = classify(mirror, (100,100,95,95), 30)
        self.assertEqual((setup.side, setup.kind), ("PE", "reversal"))
        _, setup, _ = classify(mirror, (100,100,93,93), 31)
        self.assertEqual(setup.side, "PE")

    def test_weak_break_waits_and_does_not_cross_window(self):
        history = [(100,101,99,100)]*15
        _, direct, pending = classify(history, (101,104,100,102), 35)
        self.assertIsNone(direct)
        self.assertIsNotNone(pending)
        _, retest, _ = classify(history[1:]+[(101,104,100,102)], (101,103,100,102), 36,pending)
        self.assertEqual(retest.kind, "retest")
        bars = {self.start+i*MINUTE:history[0] for i in range(37)}
        bars[self.start+35*MINUTE] = (101,104,100,102)
        bars[self.start+36*MINUTE] = (101,103,100,102)
        signals, watches = scan_windows(bars, self.start, WINDOWS, 37, Session())
        self.assertNotIn(36, signals)
        self.assertNotIn(36, watches)

    def test_new_momentum_overrides_pending_retest(self):
        history = [(100, 101, 99, 100)]*15
        weak = (101, 104, 100, 102)
        _, _, pending = classify(history, weak, 23)
        raw, signal, waiting = classify(history[1:] + [weak], (101, 107, 100, 107), 24, pending)
        self.assertEqual((signal.kind, signal.level, signal.minute), ("momentum", 104, 24))
        self.assertIsNone(waiting)

    def test_no_opening_reset_and_consecutive_ten_minute_breaks(self):
        bars = {self.start+i*MINUTE: (100, 101, 99, 100) for i in range(15)}
        for i in range(15, 42):
            price = 100 + (i-15)*3
            bars[self.start+i*MINUTE] = (price,price+3,price,price+3)
        day = Session()
        signals, _ = scan_windows(bars, self.start, WINDOWS, 42, day)
        self.assertIn(36, signals)
        self.assertEqual(signals[36][0].level, bars[self.start+35*MINUTE][1])
        self.assertEqual(day.ten_minute_breaks.count((0, "CE")), 21)
        self.assertEqual(day.ten_minute_breaks.count((1, "CE")), 6)
        self.assertEqual(len(day.breakouts), 27)

    def test_failed_break_does_not_lock_out_next_setup(self):
        history = [(100,101,99,100)]*15
        weak = (100,105,100,102)
        _, _, pending = classify(history, weak, 16)
        _, _, waiting = classify(history[1:]+[weak], history[0], 17, pending)
        self.assertIsNone(waiting)
        _, setup, _ = classify(history[2:]+[weak,history[0]], (100,108,99,108), 18, waiting)
        self.assertEqual(setup.kind, "momentum")

    def test_swing_requires_both_neighbours_and_expires_after_break(self):
        from strategy import swing_levels
        history = [(v-1, v, v-2, v-1) for v in (99,101,105,102,100,103)]
        self.assertEqual(list(swing_levels(history, 1)), [105])
        self.assertFalse(list(swing_levels(history+[(104,108,103,107)], 1)))
        mirrored = [(200-o,200-l,200-h,200-c) for o,h,l,c in history]
        self.assertEqual(list(swing_levels(mirrored, -1)), [95])

    def test_dashboard_distinguishes_option_checks_from_entries(self):
        self.inputs["NIFTY"][1].quotes.clear()
        days = simulate_indices(self.inputs, 40, .05, rolling=True, as_of=self.start+17*MINUTE)
        self.assertEqual(days["NIFTY"].option_checks, [(0, "CE")])
        self.assertFalse(days["NIFTY"].trades)
        html = render_windows(days, self.start+17*MINUTE)
        self.assertIn("Option checks", html)
        self.assertIn("10m", html)
        self.assertIn("0 signals", html)

    def test_card_counts_both_indices_in_one_window(self):
        a,b = self.replay()[:2]
        b["window"] = a["window"]
        days = {"SENSEX": Session(trades=[b]), "NIFTY": Session(trades=[a])}
        markup = render_windows(days, self.start + 80*MINUTE)
        self.assertIn("2 signals", markup)
        self.assertIn("#2 SENSEX", markup)
