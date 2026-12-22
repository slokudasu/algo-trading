from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from mini_signals import scan, IST, MINUTE, premium_check
from nifty import MAX_SETUPS
from upstox_dashboard import INDICES, signal_grid


class MiniSignals(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime(2026, 12, 22, 16, 0, tzinfo=IST)
        self.m = Mock()
        self.m._get.return_value = [dict(exchange="MCX",
            start_time=self.now.replace(hour=9).timestamp()*1000,
            end_time=self.now.replace(hour=23).timestamp()*1000)]
        self.contracts = [dict(instrument_type=s, instrument_key="opt",
                               strike_price=7500, underlying_key="future", lot_size=10)
                          for s in ("CE", "PE")]

    def run_scan(self, bid=300, stale=False, direction=1):
        now = self.now
        bars = {now-i*MINUTE: (7500,7501,7499,7500) for i in range(2,22)}
        close = 7500+direction*10
        bars[now-MINUTE] = (7500,max(close,7500),min(close,7500),close)
        options = {now-i*MINUTE: (p-12,p,p-12,p)
                   for i in range(1,21) for p in [300-12*i]}
        self.m.candles.side_effect = lambda key, day: bars if key == "future" else options
        q = dict(timestamp=now.isoformat(), last_trade_time=now.timestamp()*1000,
                 last_price=close)
        opt = dict(q, depth=dict(buy=[dict(price=bid,quantity=1)],
                                 sell=[dict(price=bid+1,quantity=1)]))
        if stale:
            opt["timestamp"] = (now-MINUTE).isoformat()
        with patch("crude_mini.quotes", return_value={"opt":opt}):
            return scan(self.m, now, "future", q, self.contracts, 40, .05, self.root)

    def test_premium_filter_rejects_spikes_gaps_and_unconfirmed_bids(self):
        bars = {self.now-i*MINUTE: (200,390,195,210) for i in range(1,21)}
        bars[self.now] = (200,400,200,399)
        check = lambda bid: premium_check(bars, self.now, self.now-30*MINUTE, bid, 74.05)
        self.assertIn("need 74.05", check(220))
        bars[self.now-MINUTE] = (250,280,250,275)
        self.assertIn("closing high", check(270))
        self.assertEqual(check(276), "")
        del bars[self.now-10*MINUTE]
        self.assertIn("Waiting", check(276))

    def test_independent_ten_after_equity_close(self):
        for i in range(10):
            session = self.run_scan()
            self.assertEqual(len(session.trades), i+1)
            self.assertEqual(len(self.run_scan().trades), i+1)
            self.now += MINUTE
            self.assertEqual(self.run_scan(410).latest["reason"], "target")
            self.now += MINUTE
        self.assertEqual(len(self.run_scan().trades), 10)
        self.assertIn("trade-target", signal_grid({"CRUDEOILM": self.run_scan()}))
        self.assertEqual(MAX_SETUPS, 10)
        self.assertEqual(set(INDICES), {"NIFTY", "SENSEX"})

    def test_stale_and_loss_pause(self):
        self.assertFalse(self.run_scan(stale=True).trades)
        self.now += MINUTE
        self.assertEqual(self.run_scan(direction=-1).latest["side"], "PE")
        self.now += MINUTE
        self.assertNotIn("exit", self.run_scan(250, stale=True).latest)
        self.assertEqual(self.run_scan(250).latest["reason"], "stop")
        self.assertIn("cooldown", self.run_scan().status)

    def test_closed_and_timeout(self):
        self.run_scan()
        self.now += 10*MINUTE
        self.assertEqual(self.run_scan().latest["reason"], "timeout")
        self.now = self.now.replace(hour=23)
        self.assertEqual(self.run_scan().status, "Session closed")

    def test_mysql_archive_retries_and_updates_same_key(self):
        from mysql_journal import MiniArchive, JournalError
        cursor = Mock()
        journal = Mock()
        journal._run.side_effect = lambda operation: operation(cursor)
        archive = MiniArchive(self.root, journal)
        self.run_scan()
        cursor.executemany.side_effect = [JournalError("offline"), None, None]
        with self.assertRaises(JournalError):
            archive.sync(self.now.date())
        archive.sync(self.now.date())
        archive.sync(self.now.date())
        self.assertEqual(cursor.executemany.call_count, 2)
        opened = cursor.executemany.call_args.args[1][0]
        self.assertEqual(opened[:2], (self.now.date(), 1))
        self.assertEqual(opened[8], self.now.replace(tzinfo=None))
        self.assertIsNone(opened[-1])
        self.now += MINUTE
        trade = self.run_scan(410).latest
        archive.sync(self.now.date())
        closed = cursor.executemany.call_args.args[1][0]
        self.assertEqual(closed[:2], opened[:2])
        self.assertEqual(closed[-2:], ("target", trade["net_inr"]))

    def test_mini_trade_labels(self):
        from upstox_dashboard import mini_trade_table
        session = self.run_scan()
        session.latest.update(lookback=10, setup="reversal")
        table = mini_trade_table(session)
        self.assertIn("Buy 7,500 Call (CE)", table)
        self.assertIn("Bullish reversal", table)
        self.assertIn("10-min high broken", table)
        session.latest.update(side="PE")
        table = mini_trade_table(session)
        self.assertIn("Buy 7,500 Put (PE)", table)
        self.assertIn("Bearish reversal", table)
        self.assertIn("10-min low broken", table)

    def test_forming_break_warns_without_filling(self):
        self.run_scan(stale=True)
        self.now = self.now.replace(second=45)
        q = dict(timestamp=self.now.isoformat(), last_trade_time=self.now.timestamp()*1000,
                 last_price=7511)
        session = scan(self.m, self.now, "future", q, self.contracts, 40, .05, self.root)
        self.assertEqual(session.watch[0], "CE")
        self.assertFalse(session.trades)
