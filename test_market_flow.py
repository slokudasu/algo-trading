import unittest
from unittest.mock import Mock
from market_flow import Book, imbalance, quote_flow, sweep, latest_sweep, flow_score
from upstox_flow_pb2 import Market
from nifty import IST, MINUTE, datetime, simulate_indices
from mysql_journal import Journal
import test_strategy


def tick(ms, price, volume, qty=5, bid=20, ask=10):
    x = Market(vtt=volume)
    x.ltpc.ltp, x.ltpc.ltt, x.ltpc.ltq = price, ms, qty
    x.marketLevel.bidAskQuote.add(bidP=99, askP=101, bidQ=bid, askQ=ask)
    return x


class FlowTests(unittest.TestCase):
    def test_reversal_wicks_and_direction(self):
        t = datetime(2026,12,21,10,0,tzinfo=IST)
        spot = {t-k*MINUTE:(100,102,98,100) for k in range(1,16)}
        spot[t] = (100,101,96,101)
        self.assertEqual(sweep(spot,t)["side"],"CE")
        self.assertEqual(latest_sweep(spot,t+4*MINUTE)["level"],98)
        self.assertIsNone(latest_sweep(spot,t+5*MINUTE))
        spot[t] = (100,104,99,99)
        self.assertEqual(sweep(spot,t)["side"],"PE")
        for candle in [(100,104,99,103),(100,104,95,99),(100,102,98,101)]:
            spot[t] = candle
            self.assertIsNone(sweep(spot,t))

    def test_depth_and_order_events(self):
        self.assertEqual(imbalance(30,10),50)
        self.assertIsNone(imbalance(0,0))
        self.assertEqual(quote_flow((99,20,101,10),(99,25,101,7)),(8,8))
        self.assertEqual(quote_flow((99,20,101,10),(98,25,100,7)),(-27,27))
        b = Book()
        event = tick(1000,100,500)
        event.marketLevel.bidAskQuote.add(bidP=98,askP=102,bidQ=10,askQ=20)
        b.push(1000,event,True)
        self.assertEqual(b.snapshot(1000)["book_pct"],0)
        self.assertFalse(b.snapshot(17000))

    def test_cvd_deduplicates_batched_and_replayed_prints(self):
        b = Book()
        b.push(1000,tick(1000,100,500),True)
        b.push(2000,tick(2000,101,520))
        b.push(2000,tick(2000,101,520))
        b.push(3000,tick(3000,99,523))
        v=b.snapshot(3000)
        self.assertEqual(v["estimated_cvd"],2)
        self.assertEqual(v["classified_60s"],8)
        self.assertEqual(v["unclassified_60s"],15)
        b.push(4000,tick(4000,101,900),True)
        self.assertEqual(b.snapshot(4000)["estimated_cvd"],2)
        self.assertEqual(b.snapshot(4000)["est_delta_60s"],0)
        b.push(5000,tick(5000,101,10))
        self.assertEqual(b.snapshot(5000)["estimated_cvd"],2)

    def test_sweep_and_flow_guards(self):
        self.assertTrue(flow_score({}, "PE", {"side":"CE"})[1])
        self.assertEqual(flow_score({}, "CE", None), (0,None))
        data=dict(book_pct=25, flow_pct=15, classified_60s=50, est_delta_60s=25,
                  estimated_cvd=100, oi_change=30, coverage_pct=50)
        self.assertEqual(flow_score(data,"PE",None),(5,None))
        data["oi_change"]=-100
        self.assertEqual(flow_score(data,"PE",None),(4,None))
        data.update(book_pct=-25,flow_pct=-15,est_delta_60s=-25,estimated_cvd=-100)
        self.assertTrue(flow_score(data,"CE",None)[1])
        data["coverage_pct"]=1
        self.assertIsNone(flow_score(data,"CE",None)[1])

    def test_confirmed_metrics_and_rejected_trade_no_write(self):
        case=test_strategy.RetestTests()
        case.setUp()
        t=case.start+16*MINUTE
        scan=Mock()
        scan.choices.return_value=[(100,case.inputs["NIFTY"][1],10)]
        flow=dict(book_pct=-50,flow_pct=-50,estimated_cvd=-10,est_delta_60s=-10,
                  classified_60s=10,coverage_pct=50,oi_change=5)
        scan.decisions={("NIFTY",t,"CE",100):flow}
        def run():
            return simulate_indices(case.inputs,5,.05,enhanced=True,scan=scan,as_of=t+MINUTE)
        days=run()
        self.assertIn("sell pressure",days["NIFTY"].skipped[-1]["status"])
        j=Journal.__new__(Journal)
        j._run=Mock()
        j.save("paper",t,days,{n:(t.date(),100,10) for n in days})
        j._run.assert_not_called()
        flow.update(book_pct=40,flow_pct=40,estimated_cvd=10,est_delta_60s=10)
        trade=run()["NIFTY"].trades[0]
        self.assertEqual(trade["flow"]["oi_change"],5)
        self.assertEqual(trade["flow_score"],5)
