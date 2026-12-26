"""Competing strategies share one daily budget and keep their own exits."""
import unittest
from datetime import datetime

import test_filters
from nifty import (IST, CandleSeries, MAX_SETUPS, MINUTE, Session,
                   rupee_levels, simulate_indices)
from signal_strategies import NAMES, PROFILES, TRIGGERED, events
from upstox_dashboard import STRATEGIES, signal_grid


def rolling_inputs():
    """The rolling fixture: prior close, quotes and volume at each setup."""
    fixture = test_filters.FilterTests()
    fixture.setUp()
    inputs = fixture.full_session(["win"])
    for name, (spot, ce, pe, _) in inputs.items():
        index = CandleSeries()
        index.update(spot)
        index.previous_close = 99
        for i in range(10):
            stamp = fixture.start + (36*i + 15)*MINUTE
            ce.quotes[stamp] = (25.95, 26)
            ce.volume[stamp] = 500
            if index[stamp][3] != 120:
                index[stamp] = (111, 113, 110, 112)
        inputs[name] = index, ce, pe, 65
    return fixture.start, inputs


def trades_of(days):
    return sorted((t for d in days.values() for t in d.trades),
                  key=lambda t: t["signal_no"])


class SharedBudgetTests(unittest.TestCase):
    def test_default_and_explicit_rolling_are_identical(self):
        _, inputs = rolling_inputs()
        default = trades_of(simulate_indices(inputs, 40, .05, rolling=True))
        explicit = trades_of(simulate_indices(inputs, 40, .05, rolling=True,
                                              strategies=("rolling",)))
        # The fixture gaps below the trailing stop after crossing the milestone.
        self.assertEqual(len(default), MAX_SETUPS)
        self.assertTrue(all(t["reason"] == "trailing" and t["net_inr"] < 0 for t in default))
        self.assertEqual([t["signal_no"] for t in default],
                         [t["signal_no"] for t in explicit])
        self.assertEqual([t["entry"] for t in default], [t["entry"] for t in explicit])

    def test_orb_entry_uses_its_own_profile(self):
        _, inputs = rolling_inputs()
        trades = trades_of(simulate_indices(inputs, 40, .05, rolling=True,
                                            strategies=("orb",)))
        self.assertTrue(trades)
        first = trades[0]
        self.assertEqual(first["strategy_version"], "orb-v1")
        self.assertEqual(first["setup"], "orb")
        self.assertEqual(first["lookback"], 15)
        self.assertEqual(first["hold"], 10)
        self.assertEqual(first["loss_inr"], 1000)
        self.assertEqual(first["target_inr"], 1150)
        self.assertIn("Opening range CE break", first["entry_reason"])
        self.assertLessEqual(len(trades), MAX_SETUPS)

    def test_every_algo_competes_for_the_same_ten_slots(self):
        _, inputs = rolling_inputs()
        days = simulate_indices(inputs, 40, .05, rolling=True, strategies=STRATEGIES)
        trades = trades_of(days)
        self.assertLessEqual(len(trades), MAX_SETUPS)
        self.assertEqual([t["signal_no"] for t in trades],
                         list(range(1, len(trades) + 1)))
        versions = {f"{name}-v1" for name in STRATEGIES}
        self.assertTrue(all(t["strategy_version"] in versions for t in trades))
        if len(trades) == MAX_SETUPS:
            self.assertTrue(all(d.status == "Daily setup limit reached"
                                for d in days.values()))

    def test_strategies_need_rolling_mode_and_known_names(self):
        _, inputs = rolling_inputs()
        with self.assertRaises(ValueError):
            simulate_indices(inputs, 40, .05, strategies=("orb",))
        with self.assertRaises(ValueError):
            simulate_indices(inputs, 40, .05, rolling=True, strategies=("nope",))

    def test_profiles_cover_the_dashboard_algos(self):
        self.assertTrue(set(STRATEGIES) <= set(NAMES))
        for name in STRATEGIES:
            profile = PROFILES[name]
            self.assertEqual(set(profile), {"label", "hold", "extend", "trail",
                                            "loss", "gain", "max_gain"})
            self.assertGreater(profile["hold"], 0)
            self.assertLessEqual(profile["loss"], profile["gain"])
            self.assertIsNone(profile["max_gain"])

    def test_net_risk_and_targets_after_costs_and_tick_rounding(self):
        for name, profile in PROFILES.items():
            for lot in (20, 65):
                with self.subTest(name=name, lot=lot):
                    entry = 136.25
                    stop, target = rupee_levels(entry, lot, 40, .05, banded=True,
                        loss=profile["loss"], gain=profile["gain"], max_gain=profile["max_gain"])
                    risk = round((entry-stop+.05)*lot+40, 2)
                    gain = round((target-entry-.05)*lot-40, 2)
                    self.assertTrue(700 <= risk <= 1000)
                    self.assertTrue(700 <= gain <= 1200)
                    self.assertFalse(profile["extend"])

    def test_tighter_profile_moves_both_exits(self):
        default_stop, default_target = rupee_levels(26, 65, 40, .05)
        stop, target = rupee_levels(26, 65, 40, .05, loss=350, gain=550)
        _, default_extended = rupee_levels(26, 65, 40, .05, extended=True)
        _, extended = rupee_levels(26, 65, 40, .05, loss=350, gain=550,
                                   max_gain=750)
        self.assertGreater(stop, default_stop)    # smaller loss stops closer
        self.assertLess(target, default_target)
        self.assertLess(extended, default_extended)

    def test_signal_grid_keeps_strategy_details_out_of_display(self):
        start = datetime(2026, 1, 5, 9, 30, tzinfo=IST)
        quick = dict(side="CE", entry_bar=start, entry=25, setup="vwap", lookback=0)
        ranged = dict(side="PE", entry_bar=start, entry=30, setup="orb", lookback=15)
        html = signal_grid({"NIFTY": Session(trades=[quick, ranged])})
        self.assertIn("<td>NIFTY CE</td>", html)
        self.assertIn("<td>NIFTY PE</td>", html)
        self.assertNotIn("vwap", html)
        self.assertNotIn("15m orb", html)
        self.assertEqual((ranged["lookback"], ranged["setup"]), (15, "orb"))


class TriggerDetection(unittest.TestCase):
    """Raw detection by each algo, before the shared entry and quality gates."""

    def setUp(self):
        self.start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        self.ranges = {"NIFTY": (114.0, 100.0, 1.4)}
        self.orb_done, self.last_fire = set(), {}

    def build(self, minutes, spot_candle, option_candle=(20, 21, 19, 20),
              volumes=None, option_candles=None):
        spot, ce, pe = CandleSeries(), CandleSeries(), CandleSeries()
        for k in range(minutes):
            stamp = self.start + k * MINUTE
            spot[stamp] = spot_candle(k) if callable(spot_candle) else spot_candle
            bar = option_candles(k) if option_candles else option_candle
            ce[stamp] = pe[stamp] = bar
            volume = (volumes or {}).get(k, 10)
            ce.volume[stamp] = pe.volume[stamp] = volume
        return {"NIFTY": (spot, ce, pe, 65)}

    def fire(self, strategy, inputs, minute):
        return events(strategy, inputs, "NIFTY", self.start, minute,
                      self.ranges, self.orb_done, self.last_fire)

    def test_ema_cross_fires_once_and_respects_the_gap(self):
        # Flat, then one sharp rise: the 9/21 average crosses up at minute 25.
        inputs = self.build(31, lambda k: (100, 100, 100, 100) if k < 25
                            else (100, 110, 100, 110))
        ideas = self.fire("ema", inputs, 25)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        meta = ideas[0]["meta"]
        self.assertEqual(meta["strategy_version"], "ema-v1")
        self.assertEqual(meta["hold"], 5)
        self.assertFalse(meta["extend"])
        self.assertTrue(meta["trail"])
        self.assertEqual(meta["loss_inr"], 850)
        # A new cross inside five quiet minutes is suppressed.
        for minute in (26, 27, 28, 29):
            self.assertEqual(self.fire("ema", inputs, minute), [])

    def test_momentum_burst_needs_range_and_volume(self):
        inputs = self.build(
            31, lambda k: (100, 101, 99, 100) if k < 25 else
            ((100, 105, 100, 104) if k == 25 else
             ((104, 109, 104, 108) if k == 26 else
              ((108, 113, 108, 112) if k == 30 else (100, 101, 99, 100)))),
            volumes={25: 25, 26: 25, 30: 40})
        ideas = self.fire("burst", inputs, 25)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        self.assertEqual(ideas[0]["meta"]["lookback"], 2)
        self.assertFalse(ideas[0]["meta"]["trail"])
        # Minute 26 qualifies but is inside the strategy gap.
        self.assertEqual(self.fire("burst", inputs, 26), [])
        # Minute 30 is exactly GAP minutes after the last fired signal.
        self.assertEqual([i["side"] for i in self.fire("burst", inputs, 30)], ["CE"])

    def test_liquidity_sweep_reclaim(self):
        # Minute 24 wicks below the 15-minute floor and closes back inside.
        inputs = self.build(
            26, lambda k: (100, 101, 99, 100) if k < 24 else
            ((100.2, 100.5, 98.8, 100.4) if k == 24 else (100.6, 100.9, 100.4, 100.7)))
        ideas = self.fire("sweep", inputs, 25)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        self.assertEqual(ideas[0]["meta"]["setup"], "sweep")
        self.assertEqual(ideas[0]["meta"]["lookback"], 10)

    def test_option_vwap_reclaim(self):
        # The option straddles its VWAP then closes above the prior high.
        inputs = self.build(
            26, (100, 100, 100, 100),
            option_candles=lambda k: (19.9, 21, 19.8, 20.1) if k == 24 else
            ((20.5, 21.5, 20.4, 21.2) if k == 25 else
             ((20, 21, 19, 20.2) if k == 23 else (20, 21, 19, 20))))
        ideas = self.fire("vwap", inputs, 25)
        self.assertEqual([i["side"] for i in ideas], ["CE", "PE"])
        self.assertEqual(ideas[0]["meta"]["hold"], 3)
        self.assertEqual(ideas[0]["meta"]["setup"], "vwap")

    def test_orb_breaks_once_per_index_until_the_range_expires(self):
        inputs = self.build(16, lambda k: (110, 111, 109, 110) if k < 15
                            else (110, 117, 110, 116))
        # Flat volume is not 1.5x the recent average, so the break does not count.
        self.assertEqual(self.fire("orb", inputs, 15), [])
        stamp = self.start + 15 * MINUTE
        inputs["NIFTY"][1].volume[stamp] = 25
        ideas = self.fire("orb", inputs, 15)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        self.assertEqual(ideas[0]["meta"]["setup"], "orb")
        # One attempt per index, and none at or after 10:45 IST.
        self.assertEqual(self.fire("orb", inputs, 16), [])
        self.orb_done.clear()
        self.assertEqual(self.fire("orb", inputs, 90), [])

    def test_orb_wants_the_close_above_session_vwap(self):
        # A spike wick drags session VWAP above any plausible breakout close.
        inputs = self.build(16, lambda k: (110, 111, 109, 110) if k < 15
                            else (110, 400, 110, 112))
        inputs["NIFTY"][1].volume[self.start + 15 * MINUTE] = 25
        self.assertEqual(self.fire("orb", inputs, 15), [])

    def test_orb_puts_the_low_break_on_the_other_side(self):
        inputs = self.build(16, lambda k: (110, 111, 109, 110) if k < 15
                            else (110, 110, 98, 98.5))
        inputs["NIFTY"][2].volume[self.start + 15 * MINUTE] = 25
        ideas = self.fire("orb", inputs, 15)
        self.assertEqual([i["side"] for i in ideas], ["PE"])
        self.assertLess(ideas[0]["boundary"], 100)

    def test_rsi_momentum_cross_fires_above_sixty(self):
        # A slow drift keeps RSI pinned low; one strong bar crosses it up through 60.
        inputs = self.build(
            31, lambda k: (100 - .01*k, 100.03 - .01*k, 99.97 - .01*k, 100 - .01*k)
            if k < 25 else (99.76, 105.5, 99.7, 104.76),
            volumes={25: 25})
        ideas = self.fire("momentum", inputs, 25)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        meta = ideas[0]["meta"]
        self.assertEqual(meta["strategy_version"], "momentum-v1")
        self.assertEqual(meta["lookback"], 14)
        self.assertEqual(meta["hold"], 10)
        self.assertFalse(meta["extend"])
        self.assertFalse(meta["trail"])
        self.assertEqual((meta["loss_inr"], meta["target_inr"]), (1000, 1200))
        # Without above-average volume the example's funnel says no.
        self.last_fire.clear()
        inputs["NIFTY"][1].volume[self.start + 25 * MINUTE] = 12
        self.assertEqual(self.fire("momentum", inputs, 25), [])

    def test_pullback_reclaim_waits_for_the_trend(self):
        # Flat first: no rising EMA, so the same shape means nothing.
        flat = self.build(31, lambda k: (106, 107, 105, 106))
        self.assertEqual(self.fire("pullback", flat, 25), [])
        # Rise, dip to the 20-EMA, then close back across the prior bar's high.
        closes = ([100.0] * 10 + [101.0 + k for k in range(15)]
                  + [110.0, 106.0, 110.5])
        bars = {25: (115, 115.5, 109.8, 110.0), 26: (110, 110.2, 105.8, 106.0),
                27: (106.1, 110.6, 105.9, 110.5)}
        inputs = self.build(28, lambda k: bars.get(
            k, (closes[k] - .1, closes[k] + .4, closes[k] - .4, closes[k])))
        ideas = self.fire("pullback", inputs, 27)
        self.assertEqual([i["side"] for i in ideas], ["CE"])
        self.assertEqual(ideas[0]["meta"]["strategy_version"], "pullback-v1")
        self.assertEqual(ideas[0]["meta"]["lookback"], 20)
        self.assertFalse(ideas[0]["meta"]["extend"])

        def mirror(series):
            out = CandleSeries()
            out.update({t: (300 - o, 300 - l, 300 - h, 300 - c)
                        for t, (o, h, l, c) in series.items()})
            out.volume.update(series.volume)
            return out

        # The same shape mirrored puts the reclaim on the put side.
        self.last_fire.clear()
        mirrored = {n: (mirror(s), mirror(c), mirror(p), lot)
                    for n, (s, c, p, lot) in inputs.items()}
        ideas = self.fire("pullback", mirrored, 27)
        self.assertEqual([i["side"] for i in ideas], ["PE"])

    def test_unknown_strategy_is_rejected(self):
        inputs = self.build(26, (100, 100, 100, 100))
        with self.assertRaises(ValueError):
            self.fire("nope", inputs, 25)

    def test_short_sessions_never_crash_detection(self):
        # Saved sessions may end before the scan does.
        inputs = self.build(20, (100, 100, 100, 100))
        for strategy in TRIGGERED + ("orb",):
            self.assertEqual(self.fire(strategy, inputs, 25), [])


if __name__ == "__main__":
    unittest.main()
