import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from live_quotes import quote
from market_flow import Book, LiveFlow
from nifty import CandleSeries, DAILY_SESSIONS, IST, MINUTE, entry_budget
from rolling import Setup, recheck
from strike_scan import MinuteRecorder, StrikeScan
from test_strike_scan import contract, row
from upstox_dashboard import session_targets
from upstox_flow_pb2 import FeedResponse


class ExpandedSelectionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 30, 9, 50, 12, tzinfo=IST)
        self.minute = self.now.replace(second=0)
        self.ms = int(self.now.timestamp()*1000)
        self.contracts = [contract(k,s) for k in (50,100,150,200,250) for s in ("CE","PE")]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        market = self.market = Mock()
        market.scan_history = {}
        market.candles.side_effect = lambda *_: CandleSeries()
        self.feed = feed = market.flow
        feed.keys, feed.sources = set(), {}
        feed.kite.snapshot.return_value = {}
        feed.checkpoint.return_value = {}
        feed.display.return_value = ({"index": (self.ms,(150,151,149,150))}, {})
        self.stream = {c["instrument_key"]: dict(quote=quote(self.ms,25,25.05,65,65,25,self.ms,1))
                       for c in self.contracts}
        feed.snapshot.return_value = self.ms,self.stream
        market.verified_quotes.return_value = {}
        self.scan = StrikeScan(self.root,market,self.now.date(),require_verified=True,expanded=True)
        self.scan.sources["NIFTY"] = self.now.date(),150,()

    def test_ladder_and_verified_choices(self):
        self.stream["100-CE"]["quote"]["ask_price"] = 40
        self.stream["150-PE"]["quote"]["ms"] -= 6000
        self.scan.record("NIFTY",self.now.date(),150,(),[row(150)],self.contracts,self.now,40,.05,spot=150)
        for side,expected in [("CE",[150,200]),("PE",[100,200])]:
            choices = self.scan.choices("NIFTY",self.minute,side)
            self.assertEqual(sorted(k for k,_,_ in choices),expected)
        self.assertEqual(self.scan.ladders["NIFTY"],[100,150,200])
        self.assertEqual(self.scan.choices("NIFTY",self.minute+MINUTE,"CE"),[])

    def test_backup_only_for_matching_minute_and_missing_primary(self):
        recorder = MinuteRecorder(self.feed,self.root,40,.05)
        recorder.capture("NIFTY","index",self.now.date(),self.contracts,self.now)
        self.assertEqual(len(self.scan.choices("NIFTY", self.minute,"CE")),3)
        self.market.verified_quotes.assert_not_called()
        path = self.scan.path("NIFTY",self.minute)
        path.write_text(json.dumps({"CE":[],"PE":[]}))
        self.assertFalse(self.scan.choices("NIFTY",self.minute,"CE"))
        self.assertFalse(self.scan.choices("NIFTY",self.minute+MINUTE,"PE"))

    def test_no_backup_for_stale_or_wrong_minute(self):
        recorder = MinuteRecorder(self.feed,self.root,40,.05)
        for ms in (self.ms+6100,self.ms+60000):
            self.feed.snapshot.return_value = ms,self.stream
            recorder.capture("NIFTY","index",self.now.date(),self.contracts,self.now)
        self.assertFalse(recorder.folder.exists())

    def test_explicit_open_only(self):
        flow = LiveFlow(None)
        flow.books["opt"] = Book()
        frame = FeedResponse(type=1,currentTs=self.ms)
        data = frame.feeds["opt"].fullFeed.marketFF
        data.ltpc.ltp = 27
        flow.ingest(frame)
        self.assertIsNone(flow.reported_open("opt",self.minute,self.now))
        data.marketOHLC.ohlc.add(interval="I1",ts=self.ms-12000,open=25,low=24,high=28)
        flow.ingest(frame)
        self.assertEqual(flow.reported_open("opt",self.minute,self.now),25)
        self.assertIsNone(flow.reported_open("opt",self.minute,self.now-timedelta(seconds=1)))
        self.assertIsNone(flow.reported_open("opt",self.minute+MINUTE,self.now+MINUTE))

    def test_retry_expires_on_range_failure_cooldown_or_window(self):
        bars = {self.minute+k*MINUTE:(101+k,103+k,100+k,103+k) for k in range(4)}
        signals = {0:(Setup("CE",100,15,"momentum",0),None)}
        def retry(i,floor=0):
            return recheck(signals,bars,self.minute,i,floor)
        self.assertEqual(retry(1).kind,"recheck")
        self.assertEqual(retry(2).level,100)
        self.assertIsNone(retry(3))
        self.assertIsNone(retry(1,1))
        bars[self.minute+MINUTE]=(101,102,99,99)
        self.assertIsNone(retry(2))

    def test_pacing_and_combined_cap(self):
        from test_rolling import RollingTests
        self.assertEqual([entry_budget(m,DAILY_SESSIONS) for m in (0,74,75,150,225,300,365)],
                         [3,3,5,6,8,10,0])
        self.assertIn("Target 3",session_targets({},self.now))
        case=RollingTests()
        case.make_session(interval=20,count=18)
        # Distinct rising levels provide enough independent breakouts for the cap.
        for index,*_ in case.inputs.values():
            for stamp,candle in index.items():
                shift = 2*((stamp-case.start)//MINUTE//20)
                index[stamp] = tuple(x+shift for x in candle)
        trades=case.replay(paced=True,pattern_entries="rank",new_schedule=True,
                           recheck_breakouts=True,confirm_rechecks=True)
        self.assertEqual([t["signal_no"] for t in trades],list(range(1,11)))
        self.assertTrue(all(a["exit_bar"] < b["entry_bar"] for a,b in zip(trades,trades[1:])))
        for t in trades:
            i=(t["entry_bar"]-case.start)//MINUTE
            self.assertLessEqual(t["signal_no"],entry_budget(i,DAILY_SESSIONS))
            self.assertLessEqual(t["exposure_inr"],12000)
            self.assertLessEqual(t["planned_loss"],1000)

    def test_tomorrow_dashboard_with_live_selection(self):
        from unittest.mock import patch
        from upstox_dashboard import snapshot_data, INDICES
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return stamp
        stamp = self.now
        self.feed.status = "Live"
        self.feed.sources = {}
        self.market.contracts.return_value = (stamp.date(),self.contracts)
        self.market.chain.side_effect = lambda *args: [dict(row(150),underlying_spot_price=150)]
        self.market._last_close.return_value = 150
        def candles(key, *args, **kwargs):
            series = CandleSeries()
            price = 150 if key in INDICES.values() else 25
            for i in range(35):
                t = stamp.replace(hour=9,minute=15,second=0) + i*MINUTE
                series[t] = price,price+1,price-1,price
                series.volume[t] = 100
            return series
        self.market.candles.side_effect = candles
        with patch("upstox_dashboard.datetime",Clock), patch("upstox_dashboard.paper_history.ROOT",self.root):
            data = snapshot_data(self.market,stamp,40,.05,filtered=True)
        self.assertTrue(data["signals_ready"],data["total"])
        self.assertFalse(data["alerts"])
        self.assertIn("Target 3",data["targets"])
        for item in data["indices"].values():
            self.assertIn("CE + PE around ATM: 100 / 150 / 200",item["signal"])
            self.assertIn("3 CE / 3 PE",item["signal"])
