import unittest
from backtest import simulate


class SimulationTests(unittest.TestCase):
    def test_next_open_and_round_trip_fees(self):
        bars = [(1, 10, 10), (2, 10, 12), (3, 20, 8), (4, 15, 14)]
        result = simulate(bars, 1, 2, 100, 100, 1)
        self.assertEqual(result["trades"], [(3, "BUY", 4, 20, .8), (4, "SELL", 4, 15, .6)])
        self.assertAlmostEqual(result["equity"], 78.6)
        self.assertAlmostEqual(result["drawdown"], .488)

    def test_open_position_marked_at_close(self):
        result = simulate([(1, 1, 1), (2, 2, 2), (3, 10, 12)], 1, 2, 100, 0)
        self.assertEqual(result["shares"], 2)
        self.assertEqual(result["equity"], 104)

    def test_bad_data(self):
        for row in [(2, 1, 1), (3, 0, 1), (3, 1, float("nan"))]:
            with self.assertRaises(ValueError):
                simulate([(1, 1, 1), (2, 2, 2), row], 1, 2)


if __name__ == "__main__":
    unittest.main()
