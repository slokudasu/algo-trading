import tempfile
import unittest
from pathlib import Path

import test_filters
from nifty import CandleSeries, MINUTE, simulate_indices
from strategy import loss_controls
from paper_history import archive, capture
from compare_exits import compare


class RetestTests(unittest.TestCase):
    def setUp(self):
        fixture = test_filters.FilterTests()
        fixture.setUp()
        self.start = fixture.start
        self.inputs = fixture.full_session(["loss"] * 6)
        for name, (spot, ce, pe, lot) in self.inputs.items():
            series = CandleSeries()
            series.update(spot)
            series.previous_close = 99
            self.inputs[name] = series, ce, pe, lot
            for cycle in range(6):
                t = self.start + (60*cycle+15)*MINUTE
                active = series[t][3] == 120
                if active:
                    series[t] = (114, 116.1, 114, 116)
                close = 120+cycle if active else 112
                series[t+MINUTE] = (110, close+.1, 110, close)
                if active:
                    series[t+MINUTE] = (115, close+.1, 115, close)
                ce[t] = (23, 23.2, 22.9, 23)
                ce[t+MINUTE] = (25, 26.1, 24.9, 26)
                ce[t+2*MINUTE] = (26, 27, 10, 15)
                ce.volume[t+MINUTE] = 100
                ce.quotes[t+MINUTE] = (25.95, 26)

    def run_day(self, minutes=356):
        return simulate_indices(self.inputs, 5, .05, enhanced=True, as_of=self.start+minutes*MINUTE)

    def test_retest_then_three_shared_losses(self):
        self.assertFalse(self.run_day(16)["NIFTY"].trades)
        opened = self.run_day(17)["NIFTY"].trades[0]
        self.assertNotIn("exit", opened)
        self.assertGreaterEqual(opened["score"], 85)
        days = self.run_day()
        self.assertEqual(sum(len(d.trades) for d in days.values()), 3)
        self.assertTrue(all("three losing stops" in d.status for d in days.values()))
        first = days["NIFTY"].trades[0]
        self.assertGreater(first["max_unrealized_loss_inr"], 0)
        self.assertEqual(first["entry"], opened["entry"])
        self.assertEqual(loss_controls(1, first), (2, 30))
        self.assertEqual(loss_controls(2, dict(reason="trailing", net_inr=10)), (0, 0))

    def test_archive_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            archive(Path(folder), self.inputs, 5, .05)
            _, results = compare(Path(folder)/"sessions.csv", daily=True)
            self.assertEqual(len(results["Retest v2"][0].trades), 3)

    def test_quote_gap_peer_and_retest_guards(self):
        t = self.start+16*MINUTE
        spot, ce, _, _ = self.inputs["NIFTY"]
        ce.quotes.clear()
        self.assertFalse(self.run_day(18)["NIFTY"].trades)
        ce.quotes[t] = (24, 26)
        self.assertFalse(self.run_day(18)["NIFTY"].trades)
        ce.quotes[t] = (25.95, 26)
        spot.previous_close = 95
        self.assertFalse(self.run_day(18)["NIFTY"].trades)
        spot.previous_close = 99
        peer = self.inputs["SENSEX"][0]
        peer[t] = (106, 107, 105, 106)
        self.assertFalse(self.run_day(18)["NIFTY"].trades)
        peer[t] = (110, 112, 110, 112)
        spot[t] = (117, 120, 117, 120)
        self.assertFalse(self.run_day(18)["NIFTY"].trades)

    def test_simultaneous_signals_rank_by_score(self):
        t = self.start + 16*MINUTE
        spot, ce, pe, lot = self.inputs["NIFTY"]
        peer = self.inputs["SENSEX"][0]
        peer.update(spot)
        peer.previous_close = 99
        import copy
        better = copy.deepcopy(ce)
        ce.volume[t] = 17
        lot = 2
        self.inputs["NIFTY"] = spot, ce, pe, lot
        self.inputs["SENSEX"] = peer, better, better, lot
        days = self.run_day(18)
        self.assertTrue(days["SENSEX"].trades)
        self.assertFalse(days["NIFTY"].trades)

    def test_mirrored_put_and_trailing_profit(self):
        for spot, ce, pe, lot in self.inputs.values():
            for t, (o, h, low, c) in spot.items():
                spot[t] = (200-o, 200-low, 200-h, 200-c)
            spot.previous_close = 101
            pe[self.start + 17*MINUTE] = (26, 33, 25, 32)
            pe[self.start + 18*MINUTE] = (32, 33, 20, 22)
        trade = self.run_day(20)["NIFTY"].trades[0]
        self.assertEqual(trade["side"], "PE")
        self.assertEqual(trade["reason"], "trailing")
        self.assertGreater(trade["net_inr"], 0)
        self.assertEqual(trade["market_condition"], "bearish")

    def test_quotes_survive_restart_without_backfill(self):
        with tempfile.TemporaryDirectory() as folder:
            series = self.inputs["NIFTY"]
            row = {"strike_price": 100, "call_options": {"market_data": {"bid_price": 25, "ask_price": 25.1}}}
            capture(Path(folder), "NIFTY", "expiry", 100, series, [row], self.start)
            fresh = (series[0], CandleSeries(), CandleSeries(), 10)
            capture(Path(folder), "NIFTY", "expiry", 100, fresh, [], self.start+MINUTE)
            self.assertEqual(fresh[1].quotes[self.start], [25, 25.1])
            self.assertEqual(fresh[2].quotes[self.start], [0, 0])
            self.assertEqual(fresh[1].quotes[self.start+MINUTE], [0, 0])

    def test_rupee_target_and_stop_for_current_lots(self):
        from nifty import rupee_levels
        for lot in (20, 65):
            stop, target = rupee_levels(26.05, lot, 40, .05)
            for outcome in ("target", "stop"):
                spot, ce, pe, _ = self.inputs["NIFTY"]
                self.inputs["NIFTY"] = spot, ce, pe, lot
                ce.volume[self.start + 16*MINUTE] = 500
                ce[self.start + 17*MINUTE] = ((26, target, 26, target) if outcome == "target"
                                               else (26, 26, stop, stop))
                days = simulate_indices(self.inputs, 40, .05, enhanced=True, rupee_exits=True,
                                        as_of=self.start+18*MINUTE)
                trade = days["NIFTY"].trades[0]
                self.assertEqual(trade["reason"], outcome)
                self.assertLessEqual(trade["planned_loss"], 500)
                self.assertGreater(trade["planned_loss"], 500-lot*.05)
                self.assertGreaterEqual(trade["planned_gain"], 700)
                self.assertLess(trade["planned_gain"], 700+lot*.05)
                self.assertEqual(trade["net_inr"], trade["planned_gain"] if outcome=="target" else -trade["planned_loss"])

    def test_rupee_target_does_not_extend_when_stop_trails(self):
        spot, ce, pe, _ = self.inputs["NIFTY"]
        self.inputs["NIFTY"] = spot, ce, pe, 65
        ce.volume[self.start + 16*MINUTE] = 500
        ce[self.start + 17*MINUTE] = (26, 34, 26, 34)
        d = simulate_indices(self.inputs, 40, .05, enhanced=True, rupee_exits=True,
                             as_of=self.start+18*MINUTE)["NIFTY"]
        trade = d.trades[0]
        self.assertGreater(trade["active_stop"], trade["stop"])
        self.assertEqual(trade["target"], trade["initial_target"])
        self.assertFalse(trade["target_changes"])
