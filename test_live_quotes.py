import struct
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from live_quotes import choose, packets, quote
from market_flow import Book
from nifty import IST
from strike_scan import StrikeScan, await_quote_clock
from test_market_flow import tick
from test_strike_scan import row, contract
from upstox_dashboard import Market


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.stamp = datetime(2026, 12, 22, 11, 30, 10, tzinfo=IST)
        self.ms = int(self.stamp.timestamp()*1000)
        self.q = quote(self.ms, 25, 25.05, 65, 130, 25, self.ms, 500)

    @patch("strike_scan.time.sleep")
    def test_stream_recovers_before_second_rest_request(self, wait):
        with tempfile.TemporaryDirectory() as folder:
            market = Mock()
            feed = market.flow
            feed.keys, feed.sources = set(), {}
            feed.kite.snapshot.return_value = {}
            feed.checkpoint.return_value = {}
            market.verified_quotes.return_value = {}
            feed.snapshot.side_effect = [(self.ms, {}), (self.ms, {}),
                                         (self.ms+150, {"100-CE":{"quote":self.q}})]
            day = self.stamp.date()
            scan = StrikeScan(Path(folder), market, day, require_verified=True)
            picks = scan.record("NIFTY", day, 150, (), [row(150)],
                                [contract(100), contract(150)], self.stamp, 40, .05, spot=150)
            self.assertEqual(picks["CE"][0][0], 100)
            market.verified_quotes.assert_called_once_with(["100-CE"])
            wait.assert_called_once()
            market.scan_history = {}
            market.candles.return_value.quotes = {}
            self.assertEqual(scan.choices("NIFTY", self.stamp, "CE")[0][0], 100)

    def test_priority_and_divergence(self):
        q = self.q
        self.assertEqual(choose(q, q, q, self.ms)[0], "Upstox WS")
        self.assertEqual(choose(None, q, q, self.ms)[0], "Kite WS")
        self.assertEqual(choose(None, None, q, self.ms)[0], "Upstox REST")
        other = dict(q, bid_price=26, ask_price=26.05)
        self.assertEqual(choose(q, other, q, self.ms), ("disagreement", None))

    def test_invalid_quotes(self):
        for change in (dict(ms=self.ms-5001), dict(ms=self.ms+1), dict(bid_qty=0),
                       dict(traded=self.ms-15001), dict(ask_price=24)):
            q = dict(self.q, **change)
            self.assertIsNone(choose(q, q, q, self.ms)[1])

    def test_kite_binary(self):
        packet = bytearray(184)
        struct.pack_into(">II", packet, 0, 42, 2500)
        struct.pack_into(">II", packet, 44, self.ms//1000, 500)
        struct.pack_into(">I", packet, 60, self.ms//1000)
        struct.pack_into(">II", packet, 64, 65, 2500)
        struct.pack_into(">II", packet, 124, 130, 2505)
        self.assertEqual(list(packets(struct.pack(">HH", 1, 184)+packet)), [(42, self.q)])
        self.assertFalse(list(packets(b"0")))

    def test_rest_timestamp_formats(self):
        market = Mock()
        for stamp in (str(self.ms), self.stamp.isoformat()):
            market._get.return_value = {"a":dict(instrument_token="k", timestamp=stamp,
                depth=dict(buy=[dict(price=25,quantity=65)],sell=[dict(price=25.05,quantity=130)]),
                last_price=25,last_trade_time=str(self.ms),oi=500)}
            self.assertEqual(Market.verified_quotes(market, ["k"]), {"k":self.q})

    def test_book(self):
        b = Book()
        b.push(self.ms, tick(self.ms, 100, 50))
        self.assertEqual(b.snapshot(self.ms)["quote"]["ask_price"], 101)

    def test_rest_errors_are_diagnostic_only(self):
        market = Mock()
        market._get.return_value = {"a":{"instrument_token":"k","depth":{"buy":[]}}}
        result = Market.verified_quotes(market, ["k","absent"])
        self.assertIn("missing bid/ask", result["k"]["issue"])
        self.assertIn("absent", result["absent"]["issue"])
        market._get.side_effect = OSError()
        failed = Market.verified_quotes(market, ["k"])["k"]
        self.assertEqual(choose(None,None,failed,self.ms), ("unverified",None))

    def test_small_clock_lead_waits_without_bypassing_freshness(self):
        future = dict(self.q, ms=self.ms+180)
        with patch("strike_scan.time.sleep") as wait, patch("strike_scan.time.time",
                side_effect=[self.ms/1000, (self.ms+182)/1000]):
            now = await_quote_clock(self.ms, self.ms//60000, [future])
            wait.assert_called_once()
            self.assertEqual(choose(None,None,future,now)[0], "Upstox REST")
            self.assertEqual(choose(None,None,future,self.ms)[0], "unverified")
            self.assertEqual(await_quote_clock(self.ms,self.ms//60000,
                             [dict(self.q,ms=self.ms+2001)]),self.ms)
            boundary = (self.ms//60000+1)*60000
            self.assertEqual(await_quote_clock(boundary-50,self.ms//60000,
                             [dict(self.q,ms=boundary)]),boundary-50)

    def test_broker_lead_waits_for_frozen_depth_outside_lock(self):
        from market_flow import LiveFlow
        feed = LiveFlow(None)
        book = feed.books["k"] = Book()
        book.push(self.ms+760, tick(self.ms+760, 100, 10))
        def advance(delay):
            self.assertFalse(feed.lock.locked())
            book.push(self.ms+1500, tick(self.ms+1500, 101, 20))
        with patch("market_flow.time.sleep", side_effect=advance), patch("market_flow.time.time",
                side_effect=[self.ms/1000, self.ms/1000, (self.ms+762)/1000]):
            now, stream = feed.snapshot(["k"])
        self.assertEqual(stream["k"]["quote"]["ltp"],100)
        self.assertEqual(choose(stream["k"]["quote"],None,None,now)[0],"Upstox WS")
        for final in (self.ms+100, self.ms+60000):
            with patch("market_flow.time.sleep"), patch("market_flow.time.time",
                    side_effect=[self.ms/1000, self.ms/1000, final/1000]):
                self.assertFalse(feed.snapshot(["k"])[1].get("k"))

    def test_scan_uses_stream_and_skips_rollover(self):
        with tempfile.TemporaryDirectory() as temp:
            market = Mock()
            flow = market.flow
            flow.keys = set()
            flow.sources = {}
            flow.kite.snapshot.return_value = {}
            flow.checkpoint.return_value = {}
            market.verified_quotes.return_value = {}
            frame = self.ms, {"100-CE":{"quote":self.q}}
            flow.snapshot.return_value = frame
            day = self.stamp.date()
            scan = StrikeScan(Path(temp), market, day)
            def record():
                return scan.record("NIFTY", day, 100, (), [row(100)], [contract(100)],
                                   self.stamp, 0, 0)
            self.assertEqual(record()["CE"][0][-2:], [25,25.05])
            flow.snapshot.return_value = self.ms, {}
            self.assertEqual(record()["CE"], [])
            flow.snapshot.side_effect = [frame, (self.ms+60000, {})]
            self.assertEqual(record()["CE"], [])
            self.assertIn("NIFTY", scan.skipped)

    def test_retry_adjacent_even_when_chain_is_missing_and_record_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            market = Mock()
            flow = market.flow
            flow.keys = set()
            flow.sources = {}
            flow.kite.snapshot.return_value = {}
            flow.snapshot.return_value = self.ms, {}
            day = self.stamp.date()
            scan = StrikeScan(Path(temp), market, day)
            def record():
                return scan.record("NIFTY", day, 150, (), [row(150)],
                                   [contract(100), contract(150), contract(200,"PE")],
                                   self.stamp, 40, .05, spot=150)
            market.verified_quotes.side_effect = [{"200-PE":self.q},{"100-CE":self.q}]
            picks = record()
            self.assertEqual([c.args[0] for c in market.verified_quotes.call_args_list],
                             [["100-CE","200-PE"],["100-CE"]])
            self.assertEqual(picks["CE"][0][0],100)
            self.assertEqual(picks["PE"][0][0],200)
            stale = dict(self.q, traded=self.ms-20000)
            wide = dict(self.q, ask_price=26)
            market.verified_quotes.side_effect = [{"100-CE":stale,"200-PE":wide},{}]
            self.assertEqual(record(),{"CE":[],"PE":[]})
            minute = self.stamp.replace(second=0)
            self.assertIn("last trade older",scan.rejection("NIFTY",minute,"CE"))
            self.assertIn("spread",scan.rejection("NIFTY",minute,"PE"))
            scan.rejections.clear()
            self.assertEqual(scan.choices("NIFTY",minute,"CE"),[])
            self.assertIn("last trade older",scan.rejection("NIFTY",minute,"CE"))
