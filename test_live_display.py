from copy import deepcopy
from datetime import datetime, timedelta
import unittest
import json

from market_flow import Book, LiveFlow
from upstox_dashboard import IST, INDEX, live_display, dashboard_response
from upstox_flow_pb2 import FeedResponse


class DisplayTests(unittest.TestCase):
    def test_index_trend_requires_closed_consecutive_bars(self):
        from upstox_dashboard import index_trend
        end = self.now.replace(second=0)
        for step, expected in ((10, "Uptrend"), (-10, "Downtrend"), (0, "Sideways")):
            bars = {end-timedelta(minutes=i): (1000-step*i,)*4 for i in range(1,12)}
            bars[end] = (5000,)*4
            self.assertEqual(index_trend(bars, self.now), expected)
            del bars[end-timedelta(minutes=4)]
            self.assertEqual(index_trend(bars, self.now), "")

    def setUp(self):
        self.now = datetime(2026, 12, 23, 10, 15, 10, tzinfo=IST)
        self.ms = int(self.now.timestamp()*1000)
        self.flow = LiveFlow(None)
        self.flow.day = self.now.date()
        self.flow.books = {INDEX:Book(), "opt":Book()}
        self.frame = FeedResponse(currentTs=self.ms, type=1)
        self.index = self.frame.feeds[INDEX].fullFeed.indexFF
        self.index.ltpc.ltp = 25001
        self.index.marketOHLC.ohlc.add(interval="I1", ts=self.ms-10000,
                                      open=25000, low=24999, high=25002)
        opt = self.frame.feeds["opt"].fullFeed.marketFF
        opt.ltpc.ltp = 26.75
        opt.oi = 250
        self.flow.ingest(FeedResponse.FromString(self.frame.SerializeToString()))
        self.data = {"indices":{"NIFTY":dict(signal="Confirmed", price="old", chart="old")}}
        rows = [dict(strike_price=25000, call_options=dict(market_data=dict(ltp=25)))]
        prev = self.now.replace(second=0)-timedelta(minutes=1)
        self.seeds = {"NIFTY":(rows, {(25000,"CE"):"opt"}, 25000, 24980, (),
                               {prev:(25000,25001,24998,24999)}, (25000,"CE"), {prev:(25,26,24,25)})}

    def test_shared_dashboard_cannot_accumulate_overlays(self):
        snapshot = dict(self.data, time="cached", live_quotes={"upstox": "starting"},
                        alerts=[{"kind": "entry"}])
        original = deepcopy(snapshot)
        expected = dashboard_response(json.dumps(snapshot), self.seeds, self.flow, self.now)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(lambda _: dashboard_response(
                snapshot, self.seeds, self.flow, self.now), range(8)))
        self.assertEqual(replies, [expected]*8)
        self.assertEqual(snapshot, original)

    def test_chart_reuses_only_unchanged_history(self):
        from upstox_dashboard import index_chart, _completed_candles
        first, last = self.now-timedelta(minutes=1), self.now
        bars = {first: [10, 15, 9, 11], last: [11, 13, 10, 12]}
        initial = index_chart(bars)
        before = _completed_candles.cache_info().hits
        bars[last][-1] = 12.5
        current = index_chart(bars)
        self.assertNotEqual(current, initial)
        self.assertGreater(_completed_candles.cache_info().hits, before)
        bars[first][-1] = 10.25
        corrected = index_chart(bars)
        self.assertNotEqual(corrected, current)
        bars[last][1] = 20
        scaled = index_chart(bars)
        _completed_candles.cache_clear()
        self.assertEqual(scaled, index_chart(bars))

    def test_checks_refresh_independently_of_signal_snapshot(self):
        body = json.dumps(dict(self.data, time="cached"))
        def check(now):
            return json.loads(dashboard_response(body, self.seeds, self.flow, now))
        first = check(self.now)
        self.index.ltpc.ltp = 25005
        self.frame.currentTs += 1000
        self.flow.ingest(self.frame)
        second = check(self.now+timedelta(seconds=1))
        self.assertNotEqual(first["time"], second["time"])
        self.assertEqual(second["signal_time"], "cached")
        self.assertEqual(second["quote_status"], "Streaming")
        self.assertEqual(second["poll_seconds"], 1)
        self.assertEqual(check(self.now.replace(hour=7))["poll_seconds"], 60)
        self.assertEqual(check(self.now.replace(hour=16))["poll_seconds"], 60)
        self.assertEqual(check(self.now.replace(hour=9, minute=5))["poll_seconds"], 5)
        self.assertEqual(check(self.now+timedelta(seconds=8))["poll_seconds"], 5)
        self.assertEqual(second["indices"]["NIFTY"]["price"], "25,005.00")
        self.assertEqual(check(self.now.replace(hour=7))["quote_status"], "Before market")
        self.assertEqual(check(self.now+timedelta(seconds=8))["quote_status"], "Awaiting fresh quotes")

    def test_slow_analysis_keeps_prices_live_without_replaying_alerts(self):
        body = json.dumps(dict(self.data, time="cached", alerts=[{"kind":"entry"}]))
        result = json.loads(dashboard_response(body, self.seeds, self.flow, self.now, stale=True))
        self.assertEqual(result["poll_seconds"], 1)
        self.assertEqual(result["indices"]["NIFTY"]["price"], "25,001.00")
        self.assertEqual(result["signal_status"], "Previous signals only")
        self.assertFalse(result["alerts"])
        recovered = json.loads(dashboard_response(body, self.seeds, self.flow, self.now))
        self.assertEqual(recovered["signal_status"], "")
        self.assertTrue(recovered["alerts"])

    def test_render_without_mutating_history(self):
        original = deepcopy(self.seeds)
        live_display(self.data, self.seeds, self.flow, self.now)
        item = self.data["indices"]["NIFTY"]
        self.assertEqual(item["price"], "25,001.00")
        self.assertIn("26.75", item["chain"])
        self.assertEqual(item["live"]["minute"], "10:15")
        self.assertEqual(item["live"]["option_bars"]["25000:CE"][3], 26.75)
        self.assertIn("Streaming quote", item["chain"])
        self.assertIn("Confirmed", item["signal"])
        self.assertIn("CE premium", item["signal"])
        self.assertIn("forming", item["chart"])
        self.assertEqual(self.seeds, original)

    def test_display_tolerates_clock_skew_but_not_next_minute(self):
        for lead, expected in ((760, True), (2001, False), (50000, False)):
            self.frame.currentTs = self.ms + lead
            self.flow.ingest(self.frame)
            data = deepcopy(self.data)
            now = self.now.replace(second=59) if lead == 50000 else self.now
            live_display(data, self.seeds, self.flow, now)
            item = data["indices"]["NIFTY"]
            self.assertEqual("forming" in item["chart"], expected)
            self.assertEqual(bool(item["live"]["option_bars"]), expected)
            self.assertEqual(bool(item["live"]["fresh_options"]), expected)

    def test_expired_ticks(self):
        live_display(self.data, self.seeds, self.flow, self.now+timedelta(seconds=6))
        item = self.data["indices"]["NIFTY"]
        self.assertEqual(item["chart"], "old")
        self.assertEqual(item["live"]["fresh_options"], 0)
        self.assertEqual(item["live"]["option_bars"], {})
        self.assertNotIn("Streaming quote", item["chain"])

    def test_rollover_and_out_of_order(self):
        self.index.ltpc.ltp = 25004
        self.frame.currentTs += 1000
        self.flow.ingest(self.frame)
        self.assertEqual(self.flow.indices[INDEX][1], (25000,25004,24999,25004))
        self.frame.currentTs += 60000
        self.flow.ingest(self.frame)
        self.frame.currentTs -= 3000
        self.index.ltpc.ltp = 23000
        self.flow.ingest(self.frame)
        self.assertEqual(self.flow.indices[INDEX][1], (25004,)*4)
