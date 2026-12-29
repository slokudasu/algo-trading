import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_rolling
from live_quotes import reconnect_delay
from market_flow import LiveFlow
from mysql_journal import Journal, JournalError, breakdown_rows, write_signals
from nifty import MINUTE, Session
from strike_scan import StrikeScan


class LiveRecoveryTests(unittest.TestCase):
    @patch("upstox_dashboard.datetime")
    def test_live_cache_reuses_closed_minutes_but_retries_gaps(self, clock):
        from upstox_dashboard import Market
        market = Market("test")
        market.flow = LiveFlow(market)
        start = self.case.start
        day = start.date()
        def row(i, price):
            return [(start+i*MINUTE).isoformat(), price, price, price, price, 45]
        market._get = Mock(side_effect=[
            {"candles":[row(0,10), row(1,11)]},
            {"candles":[row(0,10), row(2,12)]},
            {"candles":[row(1,14), row(2,12)]}])
        clock.now.return_value = start + MINUTE
        market.begin_snapshot(day)
        first = market.candles("CE", day)
        first.quotes[start] = (9, 10)
        market.begin_snapshot(day)
        cached = market.candles("CE", day)
        self.assertEqual(cached.volume[start], 45)
        self.assertFalse(cached.quotes)
        self.assertNotIn(start+MINUTE, cached)
        market._get.assert_called_once()
        clock.now.return_value = start + 3*MINUTE
        market.begin_snapshot(day)
        self.assertNotIn(start+MINUTE, market.candles("CE", day))
        market.begin_snapshot(day)
        self.assertEqual(market.candles("CE", day)[start+MINUTE][3], 14)
        self.assertEqual(market._get.call_count, 3)

    def test_previous_close_skips_repeat_holiday_lookups(self):
        from upstox_dashboard import Market
        from datetime import timedelta
        market = Market("test")
        day = self.now.date()
        previous = day - timedelta(days=1)
        market.last_session = Mock(return_value=({self.now:(1,2,1,2)}, previous))
        for _ in range(6):
            market.begin_snapshot(day)
            self.assertEqual(market._last_close("index", previous), 2)
        market.last_session.assert_called_once()
        market.begin_snapshot(day+timedelta(days=1))
        self.assertFalse(market._previous_closes)

    def setUp(self):
        self.case = test_rolling.RollingTests()
        self.case.make_session(count=1)
        self.now = self.case.start + 40*MINUTE

    def test_checkpoint_keeps_closed_trade_and_rewinds(self):
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder), SimpleNamespace(flow=None), self.now.date())
            for name, inputs in self.case.inputs.items():
                scan.sources[name] = self.now.date(), 25000, inputs
            scan.choices = Mock(side_effect=lambda n,t,s: [(25000,self.case.inputs[n][1],65)])
            scan.watch_strike = lambda *args: 25000
            cache = {}
            def run(now):
                return self.case.replay(as_of=now, scan=scan, replay_cache=cache)
            first = run(self.now)
            self.assertIn("exit", first[0])
            self.assertTrue(cache)
            scan.choices.reset_mock()
            self.assertEqual(run(self.now+MINUTE), first)
            scan.choices.assert_not_called()
            self.assertFalse(run(self.case.start+15*MINUTE))

    def test_sql_noise_and_real_change(self):
        day = Session()
        trade = dict(signal_no=1, entry_bar=self.now, side="PE", strike=81600,
                     entry=48.449999999999996, stop=25.5, active_stop=25.5,
                     initial_target=85.5, stop_changes=[], target_changes=[])
        day.trades.append(trade)
        args = ("paper", self.now, {"NIFTY":Session(),"SENSEX":day}, {"NIFTY":(self.now.date(),25000,65),"SENSEX":(self.now.date(),81600,20)})
        row, = breakdown_rows(*args)
        cur = Mock()
        prior = dict(json.loads(row[-2])[0], entry=48.45)
        for value in (48.45, 48.50):
            prior["entry"] = value
            cur.fetchall.return_value = [(1,1,*row[2:7],json.dumps([prior]),row[-1])]
            if value == 48.45:
                write_signals(cur,[row])
            else:
                with self.assertRaises(JournalError):
                    write_signals(cur,[row])
        journal = Journal.__new__(Journal)
        journal._run = Mock(side_effect=[JournalError(),None])
        with self.assertRaises(JournalError):
            journal.save(*args)
        journal.save(*args)
        journal.save(*args)
        self.assertEqual(journal._run.call_count,2)

    @patch("market_flow.connect")
    def test_disconnect_resubscribes(self, connect):
        flow = LiveFlow(Mock())
        flow.market._get.return_value = {"authorized_redirect_uri":"wss://feed.upstox.com"}
        flow.keys.add("index")
        flow.stop = Mock()
        flow.stop.is_set.return_value = False
        flow.stop.wait.side_effect = lambda delay: setattr(flow.stop.is_set,"return_value", delay == 2)
        socket = connect.return_value.__enter__.return_value
        socket.recv.side_effect = TimeoutError
        flow.run()
        self.assertEqual(flow.market._get.call_count,2)
        self.assertEqual(socket.send.call_count,2)
        self.assertEqual([reconnect_delay(n) for n in range(6)], [1,2,4,8,15,15])

    @patch("upstox_dashboard.datetime")
    def test_comparison_quotes_once_per_session(self, clock):
        from upstox_dashboard import Market, INDICES
        market = Market("test")
        market._get = Mock(return_value={k.replace("|",":"):dict(last_price=110,net_change=10)
                                        for k in INDICES.values()})
        clock.now.return_value = self.now
        market.begin_snapshot(self.now.date())
        expected = {k:100 for k in INDICES.values()}
        self.assertEqual(market.index_closes(), expected)
        market.begin_snapshot(self.now.date())
        self.assertEqual(market.index_closes(), expected)
        market._get.assert_called_once()
        clock.now.return_value += 1440*MINUTE
        market.begin_snapshot(clock.now.return_value.date())
        market.index_closes()
        self.assertEqual(market._get.call_count,2)

    @patch("upstox_dashboard.datetime")
    def test_idle_refresh_restarts_on_open(self, clock):
        from upstox_dashboard import SnapshotCache
        cache = SnapshotCache(lambda: "ready", session_aware=True)
        clock.now.return_value = self.now.replace(hour=7)
        with patch("upstox_dashboard.time.monotonic", return_value=100), patch("upstox_dashboard.threading.Thread"):
            cache.get(viewer=True)
            cache._update(100)
            self.assertEqual(cache.refresh,160)
            self.assertEqual(cache.viewer_until,175)
            with patch("upstox_dashboard.time.monotonic", return_value=160):
                self.assertFalse(cache.get()[1])
                self.assertTrue(cache.running)
                cache._update(160)
                self.assertEqual(cache.viewer_until,175)
            with patch("upstox_dashboard.time.monotonic", return_value=170):
                self.assertFalse(cache.get(viewer=True)[1])
                self.assertEqual(cache.viewer_until,245)
            clock.now.return_value = self.now
            cache.get()
            self.assertTrue(cache.running)
            cache._update(100)
            self.assertEqual(cache.refresh,110)
