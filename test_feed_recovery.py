import unittest
from unittest.mock import Mock
from upstox_dashboard import Market, AuthError, DataError, completed_through, datetime, IST, MINUTE
from paper_history import capture
from pathlib import Path
import tempfile
import test_strategy


class FeedRecovery(unittest.TestCase):
    def setUp(self):
        self.fixture = test_strategy.RetestTests()
        self.fixture.setUp()
        self.market = Market("dummy")
        self.contracts = [dict(instrument_key=side, strike_price=100, instrument_type=side)
                          for side in ("CE", "PE")]

    def test_late_minute_and_internal_hole(self):
        inputs = self.fixture.inputs
        now = self.fixture.start + 60*MINUTE
        for series in inputs.values():
            for bars in series[:3]:
                for stamp in list(bars):
                    if stamp >= now:
                        del bars[stamp]
        spot = inputs["NIFTY"][0]
        last = spot.pop(now-MINUTE)
        self.assertEqual(completed_through(inputs, now), now-MINUTE)
        spot[now-MINUTE] = last
        self.assertEqual(completed_through(inputs, now), now)
        del spot[now-3*MINUTE]
        with self.assertRaisesRegex(DataError, "NIFTY index missing"):
            completed_through(inputs, now)

    def test_quote_source_and_rejection(self):
        rows = []
        self.market._get = Mock(side_effect=AuthError("401"))
        self.assertIn("denied", self.market.fill_depth(self.contracts, rows, 100))
        self.assertNotIn("call_options", rows[0])
        now = datetime.now(IST)
        self.market._get = Mock(return_value={
            key: dict(instrument_token=key, timestamp=int(now.timestamp()*1000),
                      depth={"buy":[{"price":25}], "sell":[{"price":25.1}]})
            for key in ("CE","PE")})
        self.market.fill_depth(self.contracts, rows, 100)
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(capture(Path(folder), "NIFTY", "expiry", 100,
                                    self.fixture.inputs["NIFTY"], rows, now))
        self.assertEqual(rows[0]["call_options"]["market_data"]["bid_price"], 25)

    def test_stale_depth_does_not_fill(self):
        rows = []
        self.market._get = Mock(return_value={"x":dict(instrument_token="CE",timestamp=1,
                                  depth={"buy":[{"price":25}], "sell":[{"price":25.1}]})})
        self.market.fill_depth(self.contracts, rows, 100)
        self.assertNotIn("call_options", rows[0])

    def test_closed_cache_recovers_only_observed_candles(self):
        day = self.fixture.start.date()
        rows = [[(self.fixture.start+k*MINUTE).isoformat(), 10, 11, 9, 10, 40+k] for k in range(3)]
        self.market._get = Mock(side_effect=[{"candles":rows}, {"candles":rows[::2]}, {"candles":rows[::2]}])
        self.market.begin_snapshot(day)
        self.market.candles("CE", day)
        self.market.begin_snapshot(day)
        self.assertEqual(self.market.candles("CE", day).volume[self.fixture.start+MINUTE], 41)
        self.assertNotIn(self.fixture.start+MINUTE, self.market.candles("PE", day))

    def test_separate_quote_token_reload_and_candle_isolation(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"UPSTOX_TOKEN":"base","UPSTOX_QUOTE_TOKEN":""}):
            file = Path(folder) / "quotes"
            with patch("upstox_dashboard.QUOTE_TOKEN_FILE",file):
                self.market.reload_credentials()
                self.market._request = Mock(side_effect=AuthError("401"))
                for _ in range(2):
                    with self.assertRaises(AuthError):
                        self.market._get("/v2/option/chain?one")
                self.assertEqual(self.market._request.call_count, 1)
                file.write_text("Bearer quotes-only",encoding="utf-8-sig")
                self.market.reload_credentials()
                self.market._request = Mock(return_value={})
                for endpoint in ["/v2/option/chain","/v2/market-quote/quotes","/v2/option/contract"]:
                    self.market._get(endpoint)
                    self.market._request.assert_called_with(endpoint,"quotes-only")
                self.market._get("/v3/historical-candle/x")
                self.market._request.assert_called_with("/v3/historical-candle/x","base")
                self.market._request.side_effect = [AuthError("401"),{"ok":True}]
                self.assertEqual(self.market._get("/v2/market-quote/quotes"), {"ok":True})
                self.market._request.assert_called_with("/v2/market-quote/quotes","base")

    def test_validated_quote_file(self):
        from setup_quotes import verify_and_save
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"UPSTOX_QUOTE_TOKEN":""}):
            destination = Path(folder)/"upstox.quotes.token.local"
            destination.write_text("existing")
            with patch("setup_quotes.DEFAULT_TOKEN","base"), patch("setup_quotes.Market") as market:
                with self.assertRaises(DataError):
                    verify_and_save("base", destination)
                mock = market.return_value
                mock.contracts.return_value = (self.fixture.start.date(),self.contracts)
                mock._get.side_effect = AuthError("401")
                with self.assertRaises(AuthError):
                    verify_and_save("rejected", destination)
                self.assertEqual(destination.read_text(), "existing")
                mock._get.side_effect = [[dict(underlying_spot_price=100)],
                                         {k:dict(instrument_token=k) for k in ("CE","PE")}] * 2
                verify_and_save("accepted",destination)
                self.assertEqual(destination.read_text(),"accepted")

class MonitorPowerTests(unittest.TestCase):
    def test_display_may_sleep_and_prior_state_restored_on_error(self):
        from upstox_dashboard import prevent_idle_sleep
        from unittest.mock import call
        api = Mock(return_value=0x80000000)
        with self.assertRaises(RuntimeError):
            with prevent_idle_sleep(api) as active:
                self.assertTrue(active)
                raise RuntimeError("monitor interrupted")
        self.assertEqual(api.call_args_list, [call(0x80000001), call(0x80000000)])

    def test_failed_power_request_is_visible(self):
        from upstox_dashboard import prevent_idle_sleep
        api = Mock(return_value=0)
        with prevent_idle_sleep(api) as active:
            self.assertFalse(active)
        api.assert_called_once_with(0x80000001)
