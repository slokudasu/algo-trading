import unittest
import test_rolling
from nifty import MINUTE, PAPER_SESSIONS, candidate_rank, entry_budget
from upstox_dashboard import session_targets


class SessionTargetTests(unittest.TestCase):
    def setUp(self):
        self.case = test_rolling.RollingTests()

    def distribution(self, interval):
        self.case.make_session(interval=interval, count=360//interval)
        for index, *_ in self.case.inputs.values():
            for stamp, candle in index.items():
                shift = 2*((stamp-self.case.start)//MINUTE//interval)
                index[stamp] = tuple(x+shift for x in candle)
        trades = self.case.replay(paced=True)
        for t in trades:
            self.assertLessEqual(t["exposure_inr"], 12000)
            self.assertTrue(700 <= t["planned_loss"] <= 1000)
            self.assertTrue(1000 <= t["planned_gain"] <= 1200)
        minutes = [(t["entry_bar"]-self.case.start)//MINUTE for t in trades]
        return [sum(left <= m < right for m in minutes) for left,right,_ in PAPER_SESSIONS]

    def test_schedule_and_carry(self):
        self.assertEqual(self.distribution(20), [3,2,1,2,2])
        self.assertEqual(self.distribution(30), [2,3,1,2,1])
        markup = session_targets({}, self.case.start+75*MINUTE)
        self.assertIn("3 carried in", markup)
        self.assertEqual(markup.count("<li"), 5)

    def test_boundaries(self):
        minutes = [-1,0,74,75,149,150,224,225,299,300,364,365]
        self.assertEqual(list(map(entry_budget, minutes)), [0,3,3,5,5,6,6,8,8,10,10,0])

    def test_rank(self):
        def rank(score, flow, bid, ask):
            return candidate_rank(("NIFTY","CE",None,65,dict(score=score,
                                  flow_score=flow,bid=bid,ask=ask)),True)
        self.assertLess(rank(95,0,100,100.5), rank(90,10,100,100.1))
        self.assertLess(rank(90,5,100,100.5), rank(90,0,100,100.1))
        self.assertLess(rank(90,0,100,100.5), rank(90,0,25,25.2))

    def test_research_stays_offline(self):
        self.case.make_session()
        with self.assertRaises(ValueError):
            self.case.replay(paced=True, strategies=("channel20",), as_of=self.case.start)
