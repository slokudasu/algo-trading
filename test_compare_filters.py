import unittest
from datetime import datetime
from compare_filters import Filters
from nifty import IST, MINUTE, simulate_indices


class FilterReplayTests(unittest.TestCase):
    def test_experiment_cannot_run_live(self):
        with self.assertRaisesRegex(ValueError, "offline"):
            simulate_indices({}, 40, .05, rolling=True, paced=True,
                             research=Filters(), as_of=datetime.now(IST))

    def test_range_rejection_uses_completed_bars_only(self):
        start = datetime(2026, 12, 24, 9, 15, tzinfo=IST)
        spot = {start+k*MINUTE: (100, 102, 98, 100) for k in range(17)}
        for bar, side in [((98, 101, 97, 100), "CE"), ((102, 103, 99, 100), "PE")]:
            spot[start+15*MINUTE] = bar
            result = Filters.fade(spot, start, 15)
            self.assertEqual(result[0][0], side)
            spot[start+16*MINUTE] = (0, 999, 0, 999)
            self.assertEqual(Filters.fade(spot, start, 15), result)
        for bar in [(100, 103, 97, 101), (100, 104, 99, 103)]:
            spot[start+15*MINUTE] = bar
            self.assertFalse(Filters.fade(spot, start, 15))
        del spot[start]
        self.assertFalse(Filters.fade(spot, start, 15))
