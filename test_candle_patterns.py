import unittest
from candle_patterns import PATTERNS, analyze, annotations, detect, evidence


def series(n=30):
    return [(f"{(555+i)//60:02}:{(555+i)%60:02}", i+1, i+2, i+1, i+2) for i in range(n)]


def mirror(rows):
    return [(t, 100-o, 100-l, 100-h, 100-c) for t,o,h,l,c in rows]


class PatternTests(unittest.TestCase):
    def test_shapes_and_bearish_mirrors(self):
        examples = [
            ("Bullish Engulfing", "Bearish Engulfing", [(9,10,7,8),(7,11,6,10)]),
            ("Bullish Harami", "Bearish Harami", [(10,11,5,6),(7,9,6,8)]),
            ("Hammer", "Shooting Star", [(11,12,9,10),(10,11,8,9),(8,9,5,9)]),
            ("Inverted Hammer", "Hanging Man", [(11,12,9,10),(10,11,8,9),(8,12,8,9)]),
            ("Morning Star", "Evening Star", [(12,12,8,8),(8,9,7,8),(8,11,8,11)]),
            ("Three White Soldiers", "Three Black Crows", [(5,7,5,7),(6,8,6,8),(7,9,7,9)]),
            ("Bullish Marubozu", "Bearish Marubozu", [(5,7,5,7)])]
        for bull,bear,bars in examples:
            self.assertIn((bull,1), detect(bars))
            self.assertIn((bear,-1), detect([(30-o,30-l,30-h,30-c) for o,h,l,c in bars]))
        self.assertEqual(set(PATTERNS), {"Doji", *(name for pair in examples for name in pair[:2])})
        self.assertEqual(detect([(5,6,4,5)]), [("Doji",0)])
        self.assertEqual(detect([(5,5,5,5)]), [])

    def test_completed_buckets_only(self):
        rows = series()
        for prices,side in [(rows,"CE"), (mirror(rows),"PE")]:
            frames = analyze(prices)
            self.assertFalse(evidence(frames,569)[2])
            self.assertEqual(evidence(frames,570)[2],side)
            self.assertEqual(evidence(frames,570),evidence(analyze(prices[:15]),570))
            self.assertNotIn("09:29",annotations(prices,569)["states"])
            self.assertFalse(annotations(prices,569)["labels"][15])
            self.assertIn("09:15",annotations(prices,570)["labels"][15])

    def test_missing_minutes_and_disagreement(self):
        rows = series()
        del rows[3]
        self.assertFalse(evidence(analyze(rows),570)[2])
        self.assertEqual(evidence(analyze(rows),585)[2],"CE")
        rows[-1] = ("09:44",31,31,30,30)
        self.assertFalse(evidence(analyze(rows),585)[2])
        self.assertNotIn("09:15",annotations(rows)["labels"][5])

    def test_grid_only_uses_pre_entry_evidence(self):
        from datetime import datetime
        from types import SimpleNamespace
        from nifty import IST, MINUTE
        from upstox_dashboard import signal_grid
        start = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
        rows = series()
        bars = {start+i*MINUTE: (o,h,l,c) for i,(_,o,h,l,c) in enumerate(rows)}
        trade = dict(side="CE", entry_bar=start+15*MINUTE, entry=10)
        sessions = {"NIFTY": SimpleNamespace(trades=[trade])}
        def render():
            return signal_grid(sessions, charts={"NIFTY":bars})
        self.assertIn("Pattern: Confirmed", render())
        bars[trade["entry_bar"]] = (99,99,1,1)
        self.assertIn("Pattern: Confirmed", render())
        trade["side"] = "PE"
        self.assertIn("Pattern: Unconfirmed", render())

    def test_replay_filters(self):
        from datetime import datetime
        from backtest_patterns import Confirmation
        start = datetime(2026,12,28,9,15)
        spot = {}
        frames = {id(spot):analyze(series())}
        def rejected(case, side):
            return Confirmation(case, frames).screen(spot,None,None,start,14,side,None,{})
        self.assertFalse(rejected("All aligned","CE"))
        self.assertFalse(rejected("Bullish Marubozu","CE"))
        self.assertTrue(rejected("All aligned","PE"))
        self.assertTrue(rejected("Hammer","CE"))
        rows = series()
        rows[14] = ("09:29",15,16,14,15)
        frames[id(spot)] = analyze(rows)
        self.assertTrue(rejected("Doji","CE"))

    def test_one_vote_per_frame_and_neutral_doji(self):
        from candle_patterns import pattern_priority
        rows = series()
        frames = analyze(rows)
        self.assertEqual(pattern_priority(frames, "CE", 570)[0], 3)
        self.assertEqual(pattern_priority(frames, "PE", 570)[0], -3)
        rows[0] = ("09:15",2,3,1,2)
        rows[1] = ("09:16",2,5,2,4)
        frames = analyze(rows)
        self.assertEqual(pattern_priority(frames, "CE", 556)[0], 0)
        score, labels, _ = pattern_priority(frames, "CE", 557)
        self.assertEqual(score, 1)
        self.assertIn("Doji breakout",labels[0])
        self.assertEqual(pattern_priority(analyze(mirror(rows)), "PE", 557)[0], 1)

    def test_competing_candidates_and_shared_cap(self):
        from nifty import candidate_rank
        from test_rolling import RollingTests
        def key(votes,score):
            return candidate_rank(("NIFTY","CE",None,65,dict(pattern_score=votes,score=score)),True)
        self.assertLess(key(2,80),key(1,90))
        self.assertLess(key(0,80),key(-1,90))
        self.assertLess(key(1,90),key(1,80))
        case = RollingTests()
        case.make_session()
        trades = case.replay(paced=True,pattern_entries="rank")
        self.assertEqual(len(trades),10)
        self.assertTrue(all(0 < t["pattern_score"] <= 3 for t in trades))

    def test_rank_fallback_and_strict_veto(self):
        from unittest.mock import patch
        from test_rolling import RollingTests
        case = RollingTests()
        case.make_session(count=1)
        with patch("nifty.pattern_priority",return_value=(0,[],[])):
            self.assertTrue(case.replay(paced=True,pattern_entries="rank"))
            self.assertFalse(case.replay(paced=True,pattern_entries="require"))
