import unittest
from datetime import date, datetime
from unittest.mock import Mock

from upstox_dashboard import INDICES, IST, chain_chart, chain_table


class OptionChartTests(unittest.TestCase):
    def test_side_and_expiry(self):
        client = Mock()
        expiry = date(2026, 12, 29)
        day = date(2026, 12, 24)
        client.contracts.return_value = expiry, [
            dict(strike_price=25300, instrument_type=side, instrument_key=side)
            for side in ("CE", "PE")]
        stamp = datetime(2026, 12, 24, 9, 15, tzinfo=IST)
        client.last_session.return_value = {stamp: (11, 12, 10, 11)}, day
        for side in ("CE", "PE"):
            client.ema_seed.return_value = [10, 9, 375] if side == "CE" else [12, 13, 375]
            result = chain_chart(f"NIFTY/{side}/25300/{expiry}", client)
            self.assertEqual(client.contracts.call_args.args[1], INDICES["NIFTY"])
            self.assertEqual(client.last_session.call_args.args[0], side)
            self.assertEqual(result["rows"], [["09:15", 11, 12, 10, 11, None]])
            self.assertEqual(result["day"], day.isoformat())
            client.ema_seed.assert_called_with(side, day)
            self.assertEqual(result["seed"], client.ema_seed.return_value)
        with self.assertRaises(ValueError):
            chain_chart("NIFTY/PE/25300/2027-01-01", client)
        with self.assertRaises(ValueError):
            chain_chart("NIFTY/PE/25350/2026-12-29", client)
        self.assertEqual(client.last_session.call_count, 2)

    def test_chain_has_separate_click_targets(self):
        html = chain_table([dict(strike_price=25300)], 25301)
        self.assertIn('data-strike="25300"', html)
        for side in ("CE", "PE"):
            self.assertIn(f'data-side="{side}"', html)
