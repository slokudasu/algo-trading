import unittest
from nifty import IST, MINUTE, datetime, exit_levels, simulate, simulate_indices


class OpeningRange(unittest.TestCase):
    def test_paced_atr_limit(self):
        from nifty import market_distances, PACED_MAX_ATR
        def bars(width):
            return [(100, 100 + width, 100, 100)] * 6
        self.assertIsNone(market_distances(bars(5)))
        self.assertEqual(market_distances(bars(6), max_atr=PACED_MAX_ATR)[2], 6)
        for width in (0, 6.05):
            self.assertIsNone(market_distances(bars(width), max_atr=PACED_MAX_ATR))

    def setUp(self):
        start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        self.times = [start + i * MINUTE for i in range(356)]
        self.spot = dict.fromkeys(self.times, (100, 101, 99, 100))
        self.option = dict.fromkeys(self.times, (100, 102, 98, 100))

    def replay(self, **kwargs):
        return simulate(self.spot, self.option, self.option, 10, 5, 0, **kwargs).latest

    def test_first_window_monitors_completed_opening_candles(self):
        self.spot[self.times[5]] = (100, 103, 99, 102)
        def at(i):
            return simulate(self.spot, self.option, self.option, 10, 5, 0,
                            enhanced=True, as_of=self.times[i])
        self.assertEqual(at(5).breakouts, [])
        for minute in (6, 14, 15):
            day = at(minute)
            self.assertEqual(day.breakouts, [(0, "CE")])
            self.assertFalse(day.trades)
            self.assertFalse(day.watch)

    def test_inside(self):
        self.assertIsNone(self.replay())

    def test_buy_price_levels(self):
        self.assertEqual(exit_levels(100), (90, 112))
        self.assertEqual(exit_levels(88.35), (78.35, 100.35))
        self.spot[self.times[15]] = (100, 102, 98, 102)
        result = simulate(self.spot, self.option, self.option, 10, 5, .05, fixed=True).latest
        self.assertEqual((result["entry"], result["stop"], result["target"]),
                         (100.05, 90.05, 112.05))

    def test_fixed_premium_levels(self):
        for close, side, high, low, reason, price in [
            (102, "CE", 36.05, 24, "target", 36.05),
            (98, "PE", 25, 14.05, "stop", 14.05),
        ]:
            with self.subTest(side=side):
                self.spot[self.times[15]] = (100, 102, 98, close)
                self.option[self.times[16]] = (24.05, high, low, 24.05)
                result = self.replay(fixed=True)
                self.assertEqual((result["stop"], result["target"]), (14.05, 36.05))
                self.assertEqual((result["side"], result["reason"], result["exit"]),
                                 (side, reason, price))

    def test_nonpositive_stop_skipped(self):
        self.spot[self.times[15]] = (100, 102, 99, 102)
        self.option[self.times[16]] = (8, 9, 7, 8)
        self.assertIn("Skipped", self.replay()["status"])

    def test_call_ambiguous_stop_first(self):
        self.spot[self.times[15]] = (100, 103, 99, 102)
        self.option[self.times[16]] = (100, 120, 85, 105)
        trade = self.replay()
        self.assertEqual(trade["side"], "CE")
        self.assertEqual(trade["entry_bar"], self.times[16])
        self.assertEqual(trade["net_inr"], -85)

    def test_adaptive_levels_use_only_completed_option_candles(self):
        self.spot[self.times[15]] = (100, 102, 98, 98)
        self.option[self.times[16]] = (100, 200, 99, 200)
        for width, levels in [(1, (96, 113)), (3, (94, 115.5)), (4, (92, 118))]:
            for t in self.times[10:16]:
                self.option[t] = (100, 100+width/2, 100-width/2, 100)
            at_entry = self.replay(as_of=self.times[16])
            final = self.replay()
            self.assertEqual(at_entry["side"], "PE")
            self.assertNotIn("exit", at_entry)
            for result in (at_entry, final):
                self.assertEqual((result["stop"], result["target"]), levels)
                self.assertEqual(result["atr"], width)

    def test_skip_on_excess_costs_and_volatility(self):
        self.spot[self.times[15]] = (100, 102, 99, 102)
        costly = simulate(self.spot, self.option, self.option, 10, 30, 0).latest
        self.assertIn('net reward/risk', costly["status"])
        self.option[self.times[10]] = (90, 90, 90, 90)
        self.assertIn('volatile', self.replay()["status"])
        self.option = dict.fromkeys(self.times, (100, 100, 100, 100))
        self.assertIn('flat', self.replay()["status"])
        del self.option[self.times[14]]
        with self.assertRaises(ValueError):
            self.replay()

    def test_put_timeout(self):
        self.spot[self.times[64]] = (100, 101, 97, 98)
        trade = self.replay()
        self.assertEqual(trade["side"], "PE")
        self.assertEqual(trade["exit_bar"], self.times[75])

    def test_gap(self):
        self.spot[self.times[15]] = (100, 103, 99, 102)
        self.option[self.times[17]] = (70, 80, 65, 75)
        self.assertEqual(self.replay()["exit"], 70)

    def test_missing(self):
        del self.spot[self.times[3]]
        with self.assertRaises(ValueError):
            self.replay()

    def test_budget(self):
        self.spot[self.times[15]] = (100, 103, 99, 102)
        args = self.spot, self.option, self.option, 20
        self.assertEqual(simulate(*args, 0, 0).latest["ending_inr"], 10000)
        for fees, slip in [(1, 0), (0, .05)]:
            result = simulate(*args, fees, slip).latest
            self.assertIn("daily loss", result["status"])
            self.assertEqual(result["net_inr"], 0)
        self.assertIn("capital", simulate(*args, 0, 0, capital=1999).latest["status"])

    def test_ten_setups_with_reset_and_no_lookahead(self):
        for n, i in enumerate((15, 26, 50, 86, 122, 158, 194, 230, 266, 302, 344)):
            self.spot[self.times[i]] = (100, 102, 98, 102 if n == 0 or n > 1 and n % 2 == 1 else 98)
            self.option[self.times[i+1]] = (100, 120, 99, 100)
        args = self.spot, self.option, self.option, 10, 5, 0
        session = simulate(*args)
        self.assertEqual([t["side"] for t in session.trades], ["CE","PE"] * 5)
        self.assertEqual(session.net, 10*175)
        self.assertEqual(session.latest["ending_inr"], 10000 + session.net)
        self.assertEqual([t["window"] for t in session.trades], list(range(10)))
        partial = simulate(*args, as_of=self.times[51])
        self.assertEqual(len(partial.trades), 2)
        self.assertEqual(partial.net, 175)
        self.assertNotIn("exit", partial.latest)

    def test_repeated_breakout_and_overlap(self):
        for i in range(15, 65):
            self.spot[self.times[i]] = (100, 103, 99, 102)
        self.spot[self.times[20]] = (100, 101, 99, 100)  # Inside during first trade
        args = self.spot, self.option, self.option, 10, 5, 0
        self.assertEqual(len(simulate(*args).trades), 1)
        self.spot[self.times[30]] = (100, 101, 99, 100)
        self.assertEqual(len(simulate(*args).trades), 1)
        self.assertEqual(len(simulate(*args, morning_only=True).trades), 2)

    def test_session_losses_reduce_remaining_budget(self):
        for i in (15, 75):
            self.spot[self.times[i]] = (100, 102, 99, 102)
        self.option[self.times[16]] = (100, 102, 90, 100)
        session = simulate(self.spot, self.option, self.option, 10, 5, 0, daily_loss=1050)
        self.assertEqual(len(session.trades), 1)
        self.assertEqual(session.losses, 85)
        self.assertIn("daily loss", session.skipped[0]["status"])

    def test_weak_breakout_does_not_qualify(self):
        self.spot[self.times[15]] = (100, 102, 99, 101.1)
        self.assertIsNone(self.replay())

    def test_shared_cap_and_loss_budget(self):
        other = self.spot.copy()
        instruments = {"NIFTY": (self.spot, self.option, self.option, 10),
                       "SENSEX": (other, self.option, self.option, 10)}
        for n, i in enumerate((15, 75, 135, 195, 255)):
            index = self.spot if n % 2 == 0 else other
            index[self.times[i]] = (100, 102, 99, 102)
            self.option[self.times[i+1]] = (100, 101, 90, 100)
        days = simulate_indices(instruments, 5, 0)
        self.assertEqual([len(day.trades) for day in days.values()], [3, 2])
        self.assertEqual(sum(day.losses for day in days.values()), 425)
        days = simulate_indices(instruments, 5, 0, daily_loss=1050)
        self.assertEqual(len(days["NIFTY"].trades), 1)
        self.assertEqual(len(days["SENSEX"].trades), 0)
        self.assertIn("daily loss", days["SENSEX"].latest["status"])

    def test_1526_entry_and_session_close(self):
        from upstox_dashboard import render_windows
        start = self.times[0]
        end = start + 375*MINUTE
        for k in range(356,375):
            self.spot[start+k*MINUTE] = (100,101,99,100)
            self.option[start+k*MINUTE] = (100,102,98,100)
        self.spot[start+371*MINUTE] = (100,102,99,102)
        self.assertIsNone(self.replay())
        self.spot[start+370*MINUTE] = (100,102,99,102)
        self.option[end-MINUTE] = (100,102,98,101)
        live = simulate(self.spot, self.option, self.option, 10, 5, 0, as_of=start+370*MINUTE)
        self.assertFalse(live.trades)
        window = render_windows({"NIFTY":live}, start+370*MINUTE)
        self.assertIn("15:26",window)
        self.assertIn("<b>WATCH</b>",window)
        entry = self.replay(as_of=start+371*MINUTE)
        self.assertEqual(entry["entry_bar"].strftime("%H:%M"), "15:26")
        self.assertNotIn("exit", self.replay(as_of=end-MINUTE))
        closed = self.replay(as_of=end)
        self.assertEqual((closed["reason"], closed["exit_bar"], closed["exit"]), ("timeout", end, 101))
        self.assertEqual(self.replay(),closed)
        self.option[end-MINUTE] = (100,125,98,101)
        self.assertEqual(self.replay(as_of=end)["reason"],"target")

    def test_last_window_and_cutoff(self):
        self.spot[self.times[345]] = (100, 102, 99, 102)
        self.assertIsNone(self.replay())
        self.spot[self.times[344]] = (100, 102, 99, 102)
        self.assertEqual(self.replay()["exit_bar"], self.times[355])
        self.assertIsNone(self.replay(morning_only=True))

    def test_same_window_shared_and_no_repeated_entry(self):
        other = self.spot.copy()
        self.spot[self.times[15]] = (100, 102, 99, 102)
        other[self.times[30]] = (100, 102, 99, 102)
        other[self.times[55]] = (100, 102, 99, 102)
        inputs = {"NIFTY": (self.spot, self.option, self.option, 10),
                  "SENSEX": (other, self.option, self.option, 10)}
        days = simulate_indices(inputs, 5, 0)
        self.assertEqual([t["window"] for t in days["NIFTY"].trades], [0])
        self.assertEqual([t["window"] for t in days["SENSEX"].trades], [1])

    def test_costs_count_toward_risk_cap(self):
        self.spot[self.times[15]] = (100, 102, 99, 102)
        options = dict.fromkeys(self.times, (40, 42, 38, 40))
        args = self.spot, options, options, 30
        self.assertEqual(simulate(*args, 10, 0).latest["planned_loss"], 250)
        self.assertIn("planned loss", simulate(*args, 10, .05).latest["status"])
        self.assertIn("planned loss", simulate(*args, 11, 0).latest["status"])

    def test_trail_uses_closed_candles_and_allows_gaps(self):
        self.spot[self.times[15]] = (100, 102, 99, 102)
        self.option[self.times[16]] = (100, 111, 96, 110)
        self.assertEqual(self.replay(as_of=self.times[16])["active_stop"], 92)
        self.assertEqual(self.replay(as_of=self.times[17])["active_stop"], 102)
        self.option[self.times[17]] = (109, 110, 103, 104)
        self.assertEqual(self.replay(as_of=self.times[18])["active_stop"], 102)
        self.option[self.times[18]] = (105, 106, 90, 91)
        result = self.replay()
        self.assertEqual(result["reason"], "trailing")
        self.assertEqual(result["net_inr"], 15)
        self.assertEqual(self.replay(guarded=False)["net_inr"], -85)
        self.option[self.times[18]] = (75, 106, 70, 91)
        self.assertEqual(self.replay()["exit"], 75)

    def test_trail_can_exit_before_later_target(self):
        self.spot[self.times[15]] = (100, 102, 99, 102)
        self.option[self.times[16]] = (100, 109, 98, 108)
        self.option[self.times[17]] = (107, 109, 100, 106)
        self.option[self.times[18]] = (106, 119, 105, 118)
        self.assertEqual(self.replay()["net_inr"], 0)
        self.assertEqual(self.replay(guarded=False)["net_inr"], 175)

    def test_falling_premium_rejected_for_both_sides(self):
        self.option[self.times[15]] = (100, 102, 98, 99)
        for close in (102, 98):
            self.spot[self.times[15]] = (100, 102, 98, close)
            self.assertIn("prior five-close", self.replay()["status"])
            self.assertIn("entry", self.replay(momentum=False))

    def test_target_extension_only_before_a_touch(self):
        self.spot[self.times[15]] = (100, 102, 98, 102)
        self.option[self.times[16]] = (100, 116, 99, 115)
        self.option[self.times[17]] = (115, 117, 112, 116)
        self.option[self.times[18]] = (116, 123, 112, 123)
        trade = self.replay()
        self.assertEqual(trade["target_changes"], [(self.times[17], 122)])
        self.assertEqual(trade["exit"], 122)
        self.option[self.times[16]] = (100, 118, 99, 117)
        self.assertEqual(self.replay()["exit"], 118)
        self.assertEqual(self.replay()["target_changes"], [])
