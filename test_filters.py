from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from nifty import IST, MINUTE, entry_filter, parse_candles, simulate
from upstox_dashboard import Market


class FilterTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        self.times = [self.start + i * MINUTE for i in range(31)]
        self.spot = {}
        rows = []
        for i, t in enumerate(self.times):
            x = 100 + i if i < 15 else 120
            self.spot[t] = (x-1, x+.1, x-1, x)
            price = 20 + i % 2 + i * .2 if i < 15 else 26
            rows.append([t.isoformat(), price-.5, price+.1, price-.6, price, 20 if i == 15 else 10])
        self.option = parse_candles(rows)

    def reason(self):
        return entry_filter(self.spot, self.option, self.start, 15, "CE")

    def test_forward_signal_and_replay_match(self):
        self.assertIsNone(self.reason())
        def run(now):
            return simulate(self.spot, self.option, self.option, 10, 0, 0,
                            filtered=True, as_of=now)
        self.assertFalse(run(self.times[15]).trades)
        live = run(self.times[16]).trades[0]
        self.assertNotIn("exit", live)
        replay = run(self.times[30]).trades[0]
        self.assertEqual(live["entry_bar"], replay["entry_bar"])
        self.assertEqual(live["entry"], replay["entry"])

    def test_volume_required_and_above_recent_mean(self):
        self.option.volume[self.times[15]] = 10
        self.assertIn("weak option volume", self.reason())
        del self.option.volume[self.times[1]]
        self.assertIn("missing", self.reason())

    def test_vwap_and_rsi(self):
        self.option[self.start] = (500, 501, 499, 500)
        self.assertIn("VWAP", self.reason())
        for i,t in enumerate(self.times[:16]):
            self.option[t] = (10+i, 11+i, 10+i, 11+i)
        self.assertIn("RSI", self.reason())

    def test_trend_and_weak_breakout(self):
        self.spot[self.times[15]] = (119, 130, 119, 120)
        self.assertIn("weak breakout", self.reason())
        self.spot[self.times[15]] = (114, 115, 112, 113)
        self.assertIn("trends", self.reason())

    def test_put_needs_falling_index_and_rising_premium(self):
        down = {t: (300-o, 300-l, 300-h, 300-c) for t,(o,h,l,c) in self.spot.items()}
        self.assertIsNone(entry_filter(down, self.option, self.start, 15, "PE"))

    def test_sideways(self):
        self.spot[self.times[8]] = (60, 61, 59, 60)
        self.assertIn("sideways", self.reason())

    def test_recent_chop_after_a_strong_trend(self):
        for moves in ([0, 5, 0, 5, 0, 5], [0, 5, 0, 5, 0, 8], [0, 1, 2, 3, 4, 5]):
            for side, sign in (("CE", 1), ("PE", -1)):
                spot = dict(self.spot)
                for i, delta in enumerate(moves, 10):
                    close = 110 + sign * (30 + delta)
                    spot[self.times[i]] = (close-sign, close+1, close-1, close)
                self.assertIn("sideways", entry_filter(spot, self.option, self.start, 15, side))

    def test_cache_expires_current_bars_and_preserves_volume(self):
        m = Market("dummy")
        day = self.start.date()
        m.begin_snapshot(day)
        with patch.object(m, "_get", return_value={"candles":[[self.start.isoformat(),1,1,1,1,42]]}) as get:
            for _ in range(2):
                self.assertEqual(m.candles("a", day).volume[self.start], 42)
            self.assertEqual(get.call_count, 1)
            m.begin_snapshot(day)
            m.candles("a", day)
            self.assertEqual(get.call_count, 2)

    def test_five_minute_down_despite_one_minute_up(self):
        self.spot[self.times[9]] = (115, 117, 114, 116)
        self.assertIn("trends", self.reason())

    def test_false_option_breakout(self):
        self.option[self.times[12]] = (22, 27, 21, 22.4)
        self.assertIsNone(self.reason())
        day = simulate(self.spot, self.option, self.option, 10, 0, 0,
                       filtered=True, as_of=self.times[16])
        self.assertFalse(day.trades)
        self.assertIn("unconfirmed", day.skipped[0]["status"])

    def full_session(self, outcomes, interval=36):
        # Repeat a qualifying setup in alternating indices with controlled exit bars.
        indices = [{}, {}]
        rows = []
        for i in range(356):
            t = self.start + i * MINUTE
            cycle, k = divmod(i, interval)
            for n, spot in enumerate(indices):
                spot[t] = (106, 107, 105, 106)
                if k < 15 or (k == 15 and n == cycle % 2):
                    spot[t] = self.spot[self.times[k]]
            bar = self.option[self.times[min(k, 15)]] if k <= 15 else (21, 22, 20, 21)
            if k == 16:
                bar = {"win": (26, 50, 25, 45), "loss": (26, 27, 10, 15),
                       "both": (26, 50, 10, 26)}[outcomes[cycle % len(outcomes)]]
            rows.append([t.isoformat(), *bar, 20 if k == 15 else 10])
        option = parse_candles(rows)
        return {n: (s, option, option, 10) for n, s in zip(("NIFTY", "SENSEX"), indices)}

    def test_filtered_shared_cap_after_consecutive_losses(self):
        from nifty import simulate_indices
        for outcomes, expected in [
            (["win"] * 6, ["target"] * 10),
            (["loss"] * 6, ["stop"] * 10),
            (["both", "win", "loss", "loss", "win", "win"], ["stop", "target", "stop", "stop", "target", "target", "stop", "target", "stop", "stop"]),
        ]:
            with self.subTest(outcomes=outcomes):
                inputs = self.full_session(outcomes)
                days = simulate_indices(inputs, 5, .05, filtered=True)
                trades = sorted((t for d in days.values() for t in d.trades), key=lambda t:t["entry_bar"])
                self.assertEqual([t["reason"] for t in trades], expected)
                self.assertEqual([t["window"] for t in trades], list(range(len(expected))))
                self.assertTrue(all(d.trades for d in days.values()))
                self.assertTrue(all(d.status == "Daily setup limit reached" for d in days.values()))

    def test_streamed_entries_and_exits_match_full_replay(self):
        from nifty import CandleSeries, simulate_indices
        inputs = self.full_session(["loss", "loss", "win", "loss", "win", "loss"])
        expected = simulate_indices(inputs, 5, .05, filtered=True)
        stream = {n: ({}, CandleSeries(), CandleSeries(), v[-1]) for n,v in inputs.items()}
        for i in range(356):
            now = self.start + i * MINUTE
            for name, series in inputs.items():
                for src, dst in zip(series[:3], stream[name][:3]):
                    # Finish the last bar and disclose only the open of this minute.
                    if i:
                        t = now - MINUTE
                        dst[t] = src[t]
                        if isinstance(dst, CandleSeries):
                            dst.volume[t] = src.volume[t]
                    dst[now] = (src[now][0],) * 4
            live = simulate_indices(stream, 5, .05, as_of=now, filtered=True)
            for name, session in live.items():
                visible = [t for t in expected[name].trades if t["entry_bar"] <= now]
                self.assertEqual(len(session.trades), len(visible))
                for actual, trade in zip(session.trades, visible):
                    self.assertEqual(actual["entry_bar"], trade["entry_bar"])
                    self.assertEqual(actual["entry"], trade["entry"])
                    if trade["exit_bar"] < now:
                        self.assertEqual(actual, trade)
                    else:
                        self.assertNotIn("exit", actual)

    def test_breakout_body_and_relative_volume(self):
        t = self.times[15]
        self.option.volume[t] = 12
        self.assertEqual(self.reason(), "weak option volume")
        self.option.volume[t] = 20
        self.spot[t] = (119.9, 120, 118, 120)
        self.assertEqual(self.reason(), "small breakout body")

    def test_daily_signal_grid_and_uncertain_exit(self):
        from nifty import simulate_indices
        from upstox_dashboard import signal_grid
        days = simulate_indices(self.full_session(["both"] + ["win"] * 5), 5, .05, filtered=True)
        trades = sorted((t for d in days.values() for t in d.trades), key=lambda t: t["entry_bar"])
        self.assertEqual([t["signal_no"] for t in trades], list(range(1, 11)))
        html = signal_grid(days)
        self.assertIn("both touched, SL assumed", html)
        for trade in trades:
            self.assertIn(f'<td>{trade["signal_no"]}</td><td>{trade["entry_bar"]:%Y-%m-%d %H:%M}</td>', html)

    def test_sideways_across_times_directions_and_scales(self):
        from nifty import sideways_market
        for sign in (1, -1):
            for scale in (1, 5, 20):
                def blocked(moves, clock, width=1):
                    price = 40000
                    bars = []
                    for move in [0] + moves:
                        price += sign * scale * move
                        bars.append((price, price + scale * width, price - scale * width, price))
                    return sideways_market(bars, sign, self.start.replace(hour=clock//100, minute=clock%100))
                for clock in (930, 1029, 1030, 1059, 1100, 1200, 1259, 1300, 1359, 1400, 1459):
                    self.assertTrue(blocked([0]*10, clock))
                    self.assertTrue(blocked([-12, 13]*5, clock))
                    self.assertTrue(blocked([0]*9 + [100], clock))
                    self.assertTrue(blocked([4]*10, clock, width=12))
                    self.assertTrue(blocked([25,-25,25,-25,-25]+[6]*5, clock))
                    self.assertFalse(blocked([6]*10, clock))
                    # Four advances and a pullback, 60% directional progress.
                    self.assertEqual(blocked([10]*5+[10,10,-10,10,10], clock), 1030 <= clock < 1400)
                    # A milder pullback passes except during the core midday period.
                    self.assertEqual(blocked([10]*5+[10,10,-7,10,10], clock), 1100 <= clock < 1300)

    def test_recent_wick_blocks_a_breakout_inside_the_range(self):
        self.spot[self.times[12]] = (111, 121, 110, 112)
        self.assertEqual(self.reason(), "inside recent index range")

    def test_full_day_chop_and_ten_dashboard_cards(self):
        from nifty import simulate_indices
        from upstox_dashboard import render_windows
        inputs = self.full_session(["win"] * 6)
        days = simulate_indices(inputs, 5, .05, filtered=True)
        html = render_windows(days, self.start + 355*MINUTE)
        for day in days.values():
            for trade in day.trades:
                self.assertIn(f'#{trade["signal_no"]} ', html)
                self.assertIn(f'{trade["entry_bar"]:%d %b %Y %H:%M} IST', html)
        self.assertEqual(html.count('class="filled"'), 10)
        for spot, *_ in inputs.values():
            for i in range(15, 356):
                price = 106 if i % 2 else 120
                spot[self.start + i*MINUTE] = (price-1, price+.1, price-1, price)
        days = simulate_indices(inputs, 5, .05, filtered=True)
        self.assertTrue(all(d.skipped and not d.trades for d in days.values()))
