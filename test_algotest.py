import unittest
from datetime import datetime, time

from algotest import (
    DELTA, PERCENT, POINTS, UNDERLYING_PERCENT, UNDERLYING_POINTS,
    breakeven_stops, check_times, entry_allowed, exit_due, momentum, mtm,
    overall_level, overall_stop, premium_direction, profit_floor, reenter,
    stop_hit, stop_level, target_hit, target_level, total_premium, trail_stop,
    underlying_direction,
)

# Worked examples copied from docs.algotest.in, so a divergence fails loudly.
ENTRY = 200.0
SPOT = 43700.0
DELTA_AT_ENTRY = 25.0


class LevelTests(unittest.TestCase):
    """Stop and target levels, one assertion per documented example."""

    def test_stop_points(self):
        self.assertEqual(stop_level(ENTRY, POINTS, 30, position="buy", option_type="CE"), 170)

    def test_stop_percent_is_on_entry_price(self):
        self.assertEqual(stop_level(ENTRY, PERCENT, 40, position="buy", option_type="CE"), 120)

    def test_stop_underlying_points(self):
        level = stop_level(ENTRY, UNDERLYING_POINTS, 80, position="buy", option_type="CE", spot=SPOT)
        self.assertEqual(level, 43620)

    def test_stop_underlying_percent(self):
        level = stop_level(ENTRY, UNDERLYING_PERCENT, 1, position="buy", option_type="CE", spot=SPOT)
        self.assertEqual(level, 43263)

    def test_stop_delta_buy_and_sell(self):
        self.assertEqual(stop_level(ENTRY, DELTA, 10, position="buy", option_type="CE", delta=DELTA_AT_ENTRY), 15)
        self.assertEqual(stop_level(ENTRY, DELTA, 15, position="sell", option_type="CE", delta=DELTA_AT_ENTRY), 40)

    def test_target_points(self):
        self.assertEqual(target_level(ENTRY, POINTS, 25, position="buy", option_type="CE"), 225)

    def test_target_percent(self):
        self.assertEqual(target_level(ENTRY, PERCENT, 30, position="buy", option_type="CE"), 260)

    def test_target_underlying_points(self):
        level = target_level(ENTRY, UNDERLYING_POINTS, 50, position="buy", option_type="CE", spot=SPOT)
        self.assertEqual(level, 43750)

    def test_target_underlying_percent(self):
        level = target_level(ENTRY, UNDERLYING_PERCENT, 1, position="buy", option_type="CE", spot=SPOT)
        self.assertEqual(level, 44137)

    def test_target_delta_buy_and_sell(self):
        self.assertEqual(target_level(ENTRY, DELTA, 25, position="buy", option_type="CE", delta=DELTA_AT_ENTRY), 50)
        self.assertEqual(target_level(ENTRY, DELTA, 15, position="sell", option_type="CE", delta=DELTA_AT_ENTRY), 10)

    def test_index_stop_sits_against_the_loss_direction(self):
        # A long put loses as the index rises, so its index stop sits above entry.
        above = stop_level(ENTRY, UNDERLYING_POINTS, 80, position="buy", option_type="PE", spot=SPOT)
        self.assertEqual(above, 43780)
        # A short put loses as the index falls, so its stop sits below entry.
        below = stop_level(ENTRY, UNDERLYING_POINTS, 80, position="sell", option_type="PE", spot=SPOT)
        self.assertEqual(below, 43620)

    def test_hit_direction_follows_position(self):
        self.assertTrue(stop_hit(170, 168, "buy"))
        self.assertFalse(stop_hit(170, 171, "buy"))
        self.assertTrue(stop_hit(230, 232, "sell"))
        self.assertTrue(target_hit(225, 230, "buy"))
        self.assertTrue(target_hit(175, 170, "sell"))

    def test_underlying_rule_needs_spot_and_delta_rule_needs_delta(self):
        with self.assertRaises(ValueError):
            stop_level(ENTRY, UNDERLYING_POINTS, 80, position="buy", option_type="CE")
        with self.assertRaises(ValueError):
            stop_level(ENTRY, DELTA, 10, position="buy", option_type="CE")

    def test_rejects_unknown_inputs(self):
        with self.assertRaises(ValueError):
            stop_level(ENTRY, "shock", 10, position="buy", option_type="CE")
        with self.assertRaises(ValueError):
            stop_level(ENTRY, POINTS, -1, position="buy", option_type="CE")
        with self.assertRaises(ValueError):
            premium_direction("hold")
        with self.assertRaises(ValueError):
            underlying_direction("buy", "CE1")


class TrailTests(unittest.TestCase):
    def test_points_trail_ratchets_in_whole_steps(self):
        # 20-10 points: 175 -> 195 at 240 -> 215 at 280, exactly as documented.
        self.assertEqual(trail_stop(175, 200, 240, POINTS, 20, 10, position="buy"), 195)
        self.assertEqual(trail_stop(175, 200, 280, POINTS, 20, 10, position="buy"), 215)

    def test_partial_step_does_not_move_the_stop(self):
        self.assertEqual(trail_stop(175, 200, 219, POINTS, 20, 10, position="buy"), 175)
        self.assertEqual(trail_stop(175, 200, 180, POINTS, 20, 10, position="buy"), 175)

    def test_percent_trail_uses_entry_price_and_stays_fixed(self):
        # 20% of 200 = 40 point steps, 10% of 200 = 20 points trailed per step.
        self.assertEqual(trail_stop(175, 200, 240, PERCENT, 20, 10, position="buy"), 195)
        self.assertEqual(trail_stop(175, 200, 280, PERCENT, 20, 10, position="buy"), 215)
        self.assertEqual(trail_stop(175, 200, 220, PERCENT, 20, 10, position="buy"), 175)

    def test_delta_trail_on_a_short_tightens_as_delta_falls(self):
        # 5-5 Delta from an entry delta of 25: 40 -> 35 -> 30 -> 25.
        for delta, expected in ((25, 40), (20, 35), (15, 30), (10, 25)):
            self.assertEqual(
                trail_stop(40, ENTRY, delta, DELTA, 5, 5, position="sell", delta_entry=25),
                expected)

    def test_trail_never_moves_against_the_position(self):
        # A short's stop starts above entry and tightens only as the premium falls.
        self.assertEqual(trail_stop(230, 200, 170, POINTS, 20, 10, position="sell"), 220)
        # A premium rise is unfavourable, so the stop stays where it was.
        self.assertEqual(trail_stop(230, 200, 240, POINTS, 20, 10, position="sell"), 230)

    def test_trail_validates_its_step(self):
        with self.assertRaises(ValueError):
            trail_stop(175, 200, 240, POINTS, 0, 10, position="buy")
        with self.assertRaises(ValueError):
            trail_stop(175, 200, 240, "shock", 20, 10, position="buy")
        with self.assertRaises(ValueError):
            trail_stop(40, ENTRY, 20, DELTA, 5, 5, position="sell")


class OverallTests(unittest.TestCase):
    def test_overall_levels(self):
        self.assertEqual(overall_level(5000, "mtm"), 5000)
        self.assertEqual(overall_level(30, "total_premium_percent", total_premium=300), 90)

    def test_combined_premium_is_the_sum_of_legs(self):
        self.assertEqual(total_premium([170, 130], [1, 1]), 300)

    def test_mtm_sums_both_sides(self):
        result = mtm([170, 130], [180, 120], ["buy", "sell"], [1, 1])
        self.assertEqual(result, 20)

    def test_lock_stays_flat_once_reached(self):
        self.assertIsNone(profit_floor(3999, 4000, 1000))
        self.assertEqual(profit_floor(4000, 4000, 1000), 1000)
        self.assertEqual(profit_floor(9000, 4000, 1000), 1000)

    def test_lock_and_trail_follows_the_profit_up(self):
        self.assertIsNone(profit_floor(1999, 2000, 1000, step=200, per=100))
        self.assertEqual(profit_floor(2000, 2000, 1000, step=200, per=100), 1000)
        self.assertEqual(profit_floor(2200, 2000, 1000, step=200, per=100), 1100)
        self.assertEqual(profit_floor(2400, 2000, 1000, step=200, per=100), 1200)
        self.assertEqual(profit_floor(9000, 2000, 1000, step=200, per=100), 4500)

    def test_overall_trail_sl_tightens_the_loss_limit(self):
        self.assertEqual(overall_stop(10000, 0, step=3000, per=1500), 10000)
        self.assertEqual(overall_stop(10000, 3000, step=3000, per=1500), 8500)
        self.assertEqual(overall_stop(10000, 6000, step=3000, per=1500), 7000)

    def test_overall_validation(self):
        with self.assertRaises(ValueError):
            overall_level(-1, "mtm")
        with self.assertRaises(ValueError):
            overall_level(30, "total_premium_percent")
        with self.assertRaises(ValueError):
            overall_level(110, "total_premium_percent", total_premium=300)
        with self.assertRaises(ValueError):
            overall_stop(-1, 0, step=1, per=1)

    def test_reentry_stops_after_five(self):
        self.assertTrue(all(reenter(n) for n in range(5)))
        self.assertFalse(reenter(5))
        with self.assertRaises(ValueError):
            reenter(-1)


class TimingTests(unittest.TestCase):
    def test_session_bounds(self):
        check_times(time(9, 20), time(15, 20))
        with self.assertRaises(ValueError):
            check_times(time(9, 15), time(15, 20))
        with self.assertRaises(ValueError):
            check_times(time(9, 20), time(15, 45))
        with self.assertRaises(ValueError):
            check_times(time(15, 20), time(9, 20))

    def test_entry_window_and_stop_monitoring(self):
        entry = time(9, 20)
        self.assertFalse(entry_allowed(datetime(2026, 1, 5, 9, 19), entry))
        self.assertTrue(entry_allowed(datetime(2026, 1, 5, 9, 20), entry))
        self.assertFalse(entry_allowed(datetime(2026, 1, 5, 15, 0), entry, time(14, 30)))
        self.assertTrue(entry_allowed(datetime(2026, 1, 5, 15, 0), entry, time(15, 30)))

    def test_exit_time_closes_the_day(self):
        self.assertFalse(exit_due(datetime(2026, 1, 5, 15, 19), time(15, 20)))
        self.assertTrue(exit_due(datetime(2026, 1, 5, 15, 20), time(15, 20)))


class EntryAndBreakevenTests(unittest.TestCase):
    def test_simple_momentum_in_points_and_percent(self):
        self.assertTrue(momentum(200, 220, 20, POINTS, position="buy"))
        self.assertFalse(momentum(200, 219, 20, POINTS, position="buy"))
        self.assertTrue(momentum(200, 220, 10, PERCENT, position="buy"))
        self.assertFalse(momentum(200, 219, 10, PERCENT, position="buy"))

    def test_short_needs_the_premium_to_fall(self):
        self.assertTrue(momentum(200, 180, 20, POINTS, position="sell"))
        self.assertFalse(momentum(200, 220, 20, POINTS, position="sell"))

    def test_momentum_validates_unit_and_amount(self):
        with self.assertRaises(ValueError):
            momentum(200, 220, 20, DELTA, position="buy")
        with self.assertRaises(ValueError):
            momentum(200, 220, 0, POINTS, position="buy")

    def test_breakeven_leaves_legs_without_a_stop_alone(self):
        stops, entries = {"a": 175, "b": None}, {"a": 200, "b": 130}
        self.assertEqual(breakeven_stops(stops, entries), {"a": 200, "b": None})
        self.assertEqual(breakeven_stops(stops, entries, scope="all"), {"a": 200, "b": 130})

    def test_breakeven_rejects_unknown_scope_and_orphans(self):
        with self.assertRaises(ValueError):
            breakeven_stops({"a": 175}, {"a": 200}, scope="some")
        with self.assertRaises(ValueError):
            breakeven_stops({"ghost": 1}, {"a": 200})


if __name__ == "__main__":
    unittest.main()
