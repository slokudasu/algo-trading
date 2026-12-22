import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from compare_exits import compare, report
from io import StringIO
from contextlib import redirect_stdout
from dashboard import demo
from nifty import simulate


class ComparisonTest(unittest.TestCase):
    def test_confirmation_uses_signal_bar_before_entry(self):
        spot, ce, pe = demo(1)
        signal, entry = sorted(ce)[20:22]
        rejected = simulate(spot, ce, pe, 50, 40, .05, confirmed=True)
        self.assertFalse(rejected.trades)
        self.assertIn("unconfirmed", rejected.skipped[0]["status"])
        ce[signal] = (24, 27, 23.9, 26)
        accepted = simulate(spot, ce, pe, 50, 40, .05, confirmed=True)
        self.assertEqual(accepted.trades[0]["entry_bar"], entry)

    def test_includes_losses_skips_and_costs(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "sessions.csv"
            rows = ["spot,ce,pe,lot,fees,slip"]
            for day, direction in enumerate([1, -1, 0]):
                paths = []
                for name, bars in zip(("spot", "ce", "pe"), demo(direction)):
                    candles = [[(t+timedelta(days=day)).isoformat(), *bar] for t, bar in bars.items()]
                    path = manifest.parent / f"{day}-{name}.json"
                    path.write_text(json.dumps({"data": {"candles": candles}}))
                    paths.append(path.name)
                rows.append(",".join(paths) + ",50,40,0.05")
            manifest.write_text("\n".join(rows))
            count, results = compare(manifest)
            self.assertEqual(count, 3)
            for pnl in results.values():
                self.assertEqual(len(pnl), 2)
                self.assertGreater(pnl[0], 0)
                self.assertLess(pnl[1], 0)
            self.assertAlmostEqual(results["Adaptive"][1], -242.50)
            paired = [rows[0]+",sensex_spot,sensex_ce,sensex_pe,sensex_lot"]
            for row in rows[1:]:
                paired.append(row + "," + ",".join(row.split(",")[:4]))
            manifest.write_text("\n".join(paired))
            count, sessions = compare(manifest, daily=True)
            self.assertEqual([len(s.trades) for s in sessions["Adaptive"]], [1,1,0])
            with redirect_stdout(StringIO()) as out:
                report(count, sessions)
            self.assertIn("Confirmed option breakout", out.getvalue())
            self.assertIn("Target first 0/0 (unknown)", out.getvalue())
            self.assertIn("Target first 1/2 (50.0%)", out.getvalue())
            self.assertIn("Mean per day INR 137.50", out.getvalue())
            self.assertIn("Mean per trade INR 206.25", out.getvalue())
            self.assertIn("Initial stops 1 | Raised stops 0 | Any stop hit 50.0%", out.getvalue())
            self.assertIn("No-trade days 1", out.getvalue())
            self.assertIn("Losing stop exits 1 (50.0% of trades)", out.getvalue())
            self.assertIn("Days with 10 trades 0/3", out.getvalue())
            manifest.write_text("\n".join(rows + [rows[1]]))
            with self.assertRaisesRegex(ValueError, "Duplicate session"):
                compare(manifest)
