import unittest
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

from crude_mini import option_rows, quotes, select_contracts
from upstox_dashboard import INDICES, IST, loading_snapshot, render_page


class MiniTests(unittest.TestCase):
    def test_nearest_active_mini_expiry_and_matching_future(self):
        def contract(day, symbol="CRUDEOILM"):
            stamp = datetime(2026, 1, day, tzinfo=timezone.utc)
            return dict(segment="MCX_FO", underlying_symbol=symbol, instrument_type="CE",
                        expiry=stamp.timestamp()*1000, underlying_key=f"MCX_FO|{day}")
        rows = [contract(1), contract(3, "CRUDEOIL"), contract(7), contract(5)]
        self.assertEqual(select_contracts(rows, date(2026, 1, 2)),
                         (date(2026, 1, 5), "MCX_FO|5", [rows[-1]]))

    def test_quote_batches_and_pairing(self):
        market = Mock()
        market._get.side_effect = [{"a": dict(instrument_token="call", last_price=25, net_change=2)},
                                    {"b": dict(instrument_token="put", last_price=15, net_change=-2)}]
        values = quotes(market, list(map(str, range(101))))
        self.assertEqual(market._get.call_count, 2)
        rows = option_rows([dict(instrument_key=key, strike_price=7400, instrument_type=kind)
                            for key, kind in [("call","CE"), ("put","PE")]], values)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["call_options"]["market_data"]["close_price"], 23)
        self.assertEqual(rows[0]["put_options"]["market_data"]["close_price"], 17)

    def test_mini_panel_separate_from_signal_indices(self):
        page = render_page(loading_snapshot(datetime.now(IST)), 40, .05)
        self.assertNotIn('<button type="button" aria-controls="CRUDEOILM"', page)
        self.assertNotIn('<main id="CRUDEOILM"', page)
        with patch("upstox_dashboard.MINI_ENABLED", True):
            page = render_page(loading_snapshot(datetime.now(IST)), 40, .05)
        self.assertIn('aria-controls="CRUDEOILM"', page)
        self.assertIn('<main id="CRUDEOILM" hidden>', page)
        self.assertEqual(set(INDICES), {"NIFTY","SENSEX"})
