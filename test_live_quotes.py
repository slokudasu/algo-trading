import struct
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

from live_quotes import choose, packets, quote
from market_flow import Book
from nifty import IST
from strike_scan import StrikeScan
from test_market_flow import tick
from test_strike_scan import row, contract
from upstox_dashboard import Market


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.stamp = datetime(2026, 12, 22, 11, 30, 10, tzinfo=IST)
        self.ms = int(self.stamp.timestamp()*1000)
        self.q = quote(self.ms, 25, 25.05, 65, 130, 25, self.ms, 500)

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
