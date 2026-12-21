import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from mysql_journal import COLUMNS, Journal, JournalError, breakdown_rows, local_journal
from upstox_dashboard import preview, saved_report


class BreakdownTests(unittest.TestCase):
    def setUp(self):
        writer = Mock()
        self.page = preview(40, .05, journal=writer)
        self.snapshot = writer.save.call_args.args
        self.rows = breakdown_rows(*self.snapshot)

    def test_demo_matches_table(self):
        self.assertIn("MySQL · saved", self.page)
        self.assertEqual(len(self.rows), 4)
        self.assertEqual({row[:2] for row in self.rows}, {("demo", date(2026, 1, 5))})
        nifty, no_put, no_call, sensex = [dict(zip(COLUMNS, row)) for row in self.rows]
        self.assertEqual(nifty["option_side"], "CE")
        self.assertEqual(nifty["time_exits"], 1)
        self.assertEqual(nifty["time_points"], Decimal("13.90"))
        self.assertEqual(json.loads(nifty["trades_json"])[0]["entry"], 24.05)
        self.assertEqual(sensex["option_side"], "PE")
        self.assertEqual(sensex["initial_sl_hits"], 1)
        self.assertEqual(sensex["initial_sl_points"], Decimal("-4.05"))
        self.assertEqual(nifty["net_inr"] + sensex["net_inr"], 534)
        self.assertEqual(no_put["entry_count"] + no_call["entry_count"], 0)

    def test_open_trade_and_distinct_exit_types(self):
        feed, now, sessions, contracts = self.snapshot
        sessions["NIFTY"].trades = [
            dict(side="CE", entry=8),
            dict(side="CE", entry=10, exit=12, reason="trailing", net_inr=60),
            dict(side="CE", entry=20, exit=32, reason="target", net_inr=560)]
        row = dict(zip(COLUMNS, breakdown_rows(feed, now, sessions, contracts)[0]))
        self.assertEqual(row["entry_count"], 3)
        self.assertEqual((row["trailing_sl_hits"], row["trailing_sl_points"]), (1, 2))
        self.assertEqual((row["target_hits"], row["target_points"]), (1, 12))
        self.assertEqual(row["initial_sl_hits"] + row["time_exits"], 0)
        self.assertEqual(row["net_inr"], 620)

    def test_round_trip_report(self):
        feed, now, sessions, _ = self.snapshot
        reader = Journal.__new__(Journal)
        reader._run = Mock(return_value=[(row[2], row[5], row[-2]) for row in self.rows])
        loaded, _ = reader.load(feed, now.date())
        for index in sessions:
            self.assertEqual(loaded[index].trades, sessions[index].trades)
        html = saved_report(reader, feed, now.date())
        self.assertIn("₹+534.00", html)
        self.assertIn("₹64.05", html)
        self.assertIn("09:36", html)
        self.assertNotIn("http-equiv", html)
        reader._run.return_value = []
        with self.assertRaisesRegex(JournalError, "No paper breakdown"):
            saved_report(reader, "paper", now.date())

    def test_failure_rolls_back_whole_day(self):
        journal = Journal.__new__(Journal)
        journal.config = {}
        journal.connector = MagicMock()
        journal.connector.Error = OSError
        connection = journal.connector.connect.return_value.__enter__.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, None, OSError(1, "private details")]
        with self.assertRaises(JournalError) as error:
            journal.save(*self.snapshot)
        self.assertNotIn("private details", str(error.exception))
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    @patch("mysql_journal.Journal")
    def test_fixed_credentials_used_without_prompts(self, journal):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "mysql.local.json"
            with (patch("mysql_journal.CONFIG", config),
                  patch("builtins.input", side_effect=AssertionError("must not prompt")),
                  patch("builtins.print")):
                local_journal()
                journal.assert_called_with({"host": "127.0.0.1", "port": 3306,
                                            "database": "algo_trading", "user": "root",
                                            "password": ""})
                journal.return_value.prepare.assert_called_once()
                local_journal(read_only=True)
                journal.return_value.prepare.assert_called_once()
                self.assertFalse(config.exists())

    @patch.dict(os.environ, {"MYSQL_DATABASE": "other", "MYSQL_USER": "u", "MYSQL_PASSWORD": "p"},
                clear=True)
    @patch("mysql_journal.Journal")
    def test_environment_overrides_fixed_credentials(self, journal):
        local_journal(read_only=True)
        journal.assert_called_with({"host": "127.0.0.1", "port": 3306,
                                    "database": "other", "user": "u", "password": "p"})

class PaperEntryTests(unittest.TestCase):
    def test_no_trade_no_connection(self):
        from nifty import Session, datetime, IST
        j = Journal.__new__(Journal)
        j._run = Mock()
        now = datetime(2026, 12, 21, 10, tzinfo=IST)
        days = {name: Session() for name in ("NIFTY", "SENSEX")}
        j.save("paper", now, days, {name: (now.date(), 100, 65) for name in days})
        j._run.assert_not_called()

    def test_same_side_has_separate_rows_and_sparse_reports(self):
        from nifty import Session, datetime, IST, MINUTE
        now = datetime(2026, 12, 21, 10, tzinfo=IST)
        days = {name: Session() for name in ("NIFTY", "SENSEX")}
        for n in (1,2):
            days["NIFTY"].trades.append(dict(signal_no=n, entry_bar=now+n*MINUTE, side="PE",
                strike=100*n,entry=10,stop_changes=[],target_changes=[]))
        rows = breakdown_rows("paper", now, days, {name:(now.date(),100,65) for name in days})
        self.assertEqual([(r[5],r[7]) for r in rows],[(100,1),(200,1)])
        j = Journal.__new__(Journal)
        j._run = Mock(return_value=[(r[2], r[5], r[-2]) for r in rows])
        loaded, _ = j.load("paper", now.date())
        self.assertEqual(loaded["NIFTY"].trades, days["NIFTY"].trades)
        self.assertFalse(loaded["SENSEX"].trades)
