import json
import unittest
from datetime import datetime
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

import upstox_dashboard as app
from ema_strategy import simulate
from nifty import IST, MINUTE, CandleSeries
from signal_alerts import live_alerts


class EmaTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026,12,30,9,15,tzinfo=IST)
        self.bars = [CandleSeries() for _ in range(3)]
        self.seeds = [[v,v,375] for v in [25000,100,100]]
        for i in range(375):
            for data,price in zip(self.bars,[25000+3*i,100+i*.2,100-i*.1]):
                data[self.start+i*MINUTE] = (price,price+.1,price-.1,price)
        self.bars[1][self.start+20*MINUTE] = (104,104.1,100,104)

    def replay(self, minutes):
        return simulate({'NIFTY':(*self.bars,50)}, {'NIFTY':25000}, {'NIFTY':self.seeds},
                        self.start+minutes*MINUTE,40,.05)['NIFTY']

    def experiment(self, mode, length, bias=26000, protected=True):
        return simulate({'NIFTY':(*self.bars,50)}, {'NIFTY':25000}, {'NIFTY':self.seeds},
                        self.start+length*MINUTE,40,.05,mode,
                        higher={'NIFTY':[bias,bias,375]},protected=protected)['NIFTY']

    def test_legacy_index_signals_and_next_open(self):
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        self.bars[0][self.start+20*MINUTE] = (25060,25061,24999,25060)
        self.bars[1][self.start+20*MINUTE] = (99,99,99,99)
        self.assertFalse(self.experiment('index_cross',20,protected=False).trades[-1].get('side')=='CE')
        cross = self.experiment('index_cross',21,protected=False).trades[-1]
        self.assertEqual((cross['entry'],cross['side'],cross['five_minute']),(99.05,'CE','opposed'))
        self.assertEqual(cross['signal_bar']+MINUTE,cross['entry_bar'])
        self.assertNotIn('exit',cross)
        retest, = self.experiment('index_retest',22,protected=False).trades
        self.assertEqual(retest['entry_bar'],self.start+21*MINUTE)

    def test_confirmation_requires_completed_higher_bar(self):
        self.bars[1][self.start+18*MINUTE] = (99,)*4
        self.assertFalse(self.experiment('premium_confirm',22).trades)
        confirmed, = self.experiment('premium_confirm',22,24000).trades
        self.assertEqual(confirmed['entry_bar'],self.start+21*MINUTE)
        self.assertEqual(confirmed['five_minute'],'aligned')

    def test_two_closes_and_opposite_premium(self):
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        self.assertFalse(self.experiment('index_cross',21).trades)
        trade, = self.experiment('index_cross',22).trades
        self.assertEqual(trade['entry_bar'],self.start+21*MINUTE)
        self.assertEqual(trade['five_minute'],'opposed')
        self.assertEqual(trade['stop_changes'],[])
        stamp = self.start+20*MINUTE
        self.bars[2][stamp] = (110,)*4
        self.assertFalse(self.experiment('index_cross',22).trades)
        self.bars[2][stamp] = (98,)*4
        self.bars[1][stamp] = (99,)*4
        self.assertFalse(self.experiment('index_cross',22).trades)

    def test_profit_gate_uses_close_then_protects_costs(self):
        self.bars[1][self.start+18*MINUTE] = (99,)*4
        trade, = self.experiment('premium_confirm',22,24000).trades
        self.assertFalse(trade['stop_changes'])
        a = self.start+22*MINUTE
        threshold = trade['trail_trigger']
        self.bars[1][a] = (105,threshold+1,104,threshold-.05)
        self.assertFalse(self.experiment('premium_confirm',23,24000).trades[0]['stop_changes'])
        self.bars[1][a] = (105,threshold+1,104,threshold)
        self.bars[1][a+MINUTE] = (threshold,threshold+1,103,104)
        closed, = self.experiment('premium_confirm',24,24000).trades
        self.assertEqual(closed['reason'],'trailing')
        self.assertGreaterEqual(closed['net_inr'],0)
        self.assertEqual(closed['exit_bar'],a+MINUTE)

    def test_late_cross_is_excluded(self):
        self.bars[0][self.start+370*MINUTE] = (24999,)*4
        self.assertFalse(self.experiment('index_cross',375).trades)

    def test_distinct_replay_keeps_strategy_results_and_different_exits(self):
        from ema_comparison import distinct_entries
        b = dict(mode='break_next',entry_bar=self.start,setup='B',strike=25350,side='PE',exit=125.5)
        c = dict(b,mode='reject_retest',setup='C',signal_no=2)
        rows = distinct_entries([('NIFTY',b),('NIFTY',c)])
        self.assertEqual(len(rows),1)
        self.assertIn('B + C',rows[0][1]['setup'])
        self.assertEqual((b['setup'],c['setup']),('B','C'))
        for change in [dict(exit=124),dict(strike=25300),dict(side='CE'),dict(entry_bar=self.start+MINUTE)]:
            self.assertEqual(len(distinct_entries([('NIFTY',b),('NIFTY',dict(c,**change))])),2)
        self.assertEqual(len(distinct_entries([('NIFTY',b),('SENSEX',c)])),2)

    def test_dated_replay_is_separate_and_idempotent(self):
        import ema_comparison
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        with TemporaryDirectory() as tmp, patch.object(app.paper_history, 'ROOT', Path(tmp)):
            folder = Path(tmp)/'ema200'/str(self.start.date())
            folder.mkdir(parents=True)
            live = folder/'trades.json'
            live.write_text('{"trades":[]}',encoding='utf8')
            def run(path,mode):
                return {'NIFTY':self.experiment(mode,375)}
            with patch('backtest_ema.replay',side_effect=run):
                count = ema_comparison.insert_replay(folder)
                self.assertGreater(count,0)
                self.assertEqual(count,ema_comparison.insert_replay(folder))
            self.assertEqual(live.read_text(),'{"trades":[]}')
            html = app.daily_breakdown(None,self.start.date())['html']
            self.assertEqual(html.count('data-replay='),count)
            self.assertIn('data-replay-grid',html)
            self.assertIn('2026-12-30/NIFTY',html)

    def test_confirmation_and_alert(self):
        pending = self.replay(21)
        self.assertFalse(pending.trades)
        self.assertEqual(pending.watch[0],'CE')
        day = self.replay(22)
        trade, = day.trades
        self.assertEqual(trade['setup'],'EMA 200 Bounce')
        self.assertEqual(trade['entry'],104.25)
        self.assertTrue(trade['stop_changes'])
        alert, = live_alerts({'NIFTY':day}, self.start+22*MINUTE)
        self.assertTrue(alert['fresh'])
        self.assertIn('EMA 200',alert['whatsapp'])
        self.assertFalse(live_alerts({'NIFTY':day}, self.start+23*MINUTE)[0]['fresh'])
        closed, = self.replay(375).trades
        self.assertEqual(closed['reason'],'timeout')
        self.assertAlmostEqual(closed['net_inr'],45)

    def test_gap_and_stop_first(self):
        self.bars[1][self.start+22*MINUTE] = (95,130,94,120)
        trade, = self.replay(23).trades
        self.assertEqual(trade['reason'],'trailing')
        self.assertTrue(trade['ambiguous'])
        self.assertEqual(trade['exit'],94.95)

    def test_expired_trigger(self):
        self.bars[1][self.start+21*MINUTE] = (104,104.1,103,104)
        self.assertFalse(self.replay(375).trades)

    def test_flat_and_conflicting(self):
        original = self.bars[0]
        self.bars[0] = {k:(25000,)*4 for k in original}
        self.assertFalse(self.replay(375).trades)
        self.bars[0] = original
        self.bars[2] = self.bars[1]
        self.assertFalse(self.replay(375).trades)

    def test_missing_seed_and_chop(self):
        self.seeds[1] = None
        self.assertFalse(self.replay(22).trades)
        self.seeds[1] = [100,100,375]
        for k in (13,15,17):
            self.bars[1][self.start+k*MINUTE] = (98,)*4
        self.assertFalse(self.replay(22).trades)

    def test_live_dashboard_ledger_and_replay(self):
        from backtest_ema import replay
        from unittest.mock import Mock
        self.bars[1][self.start+18*MINUTE] = (99,99,99,99)
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        market = Mock(flow=None)
        market.contracts.return_value = (self.start.date(),[
            dict(instrument_key=f"{side}{strike}",instrument_type=side,strike_price=strike,lot_size=50)
            for strike in range(24900,25101,50) for side in ('CE','PE')])
        market.chain.return_value = [dict(strike_price=25000,underlying_spot_price=25000)]
        def pos(key):
            return {'CE':1,'PE':2}.get(key[:2],0)
        def candles(key,*args,**kwargs):
            if key.startswith('CE') and key != 'CE25100':
                return self.bars[2]
            return self.bars[pos(key)]
        market.candles.side_effect = candles
        market.wing_candles.side_effect = candles
        market.ema_seed.side_effect = lambda key,day,interval=1:self.seeds[pos(key)]
        with TemporaryDirectory() as d, patch.object(app.paper_history,'ROOT',Path(d)), patch.object(
                app,'simulate_indices',side_effect=AssertionError('Legacy engine invoked')):
            data = app.snapshot_data(market,self.start+375*MINUTE,40,.05,ema_only=True,ema_history=True)
            self.assertIn('1 confirmed entry',data['total'])
            directory = Path(d)/'ema200'/str(self.start.date())
            ledger = json.loads((directory/'trades.json').read_text())
            self.assertEqual(ledger['net'],3485)
            self.assertEqual(ledger['trades'][0]['strike'],25100)
            self.assertEqual(market.wing_candles.call_count,16)
            replayed = replay(directory,'break_next')['NIFTY']
            self.assertEqual(replayed.net,3485)
            self.assertTrue(replayed.trades[0]['session_close'])
            self.assertIsNone(replayed.trades[0]['target'])
            self.assertEqual(replayed.trades[0]['strike'],25100)
            self.assertIn('EMA 200 B - Next candle break',app.daily_breakdown(None,self.start.date())['html'])

    def test_index_only_primary_and_independent_retest(self):
        # A premium cross alone cannot trigger either strategy.
        self.bars[1][self.start+18*MINUTE] = (99,)*4
        for mode in ('break_next','reject_retest'):
            self.assertFalse(self.experiment(mode,30).trades)
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        self.assertFalse(self.experiment('break_next',21).trades)
        b, = self.experiment('break_next',24).trades
        self.assertEqual(b['cross_bar'],self.start+19*MINUTE)
        self.assertEqual(b['entry_bar'],self.start+21*MINUTE)
        self.assertEqual(b['five_minute'],'opposed')
        self.assertFalse(self.experiment('reject_retest',24).trades)
        self.bars[0][self.start+20*MINUTE] = (25055,25056,25050,25055)
        self.bars[0][self.start+22*MINUTE] = (25060,25067,24990,25066)
        self.assertFalse(self.experiment('break_next',30).trades)
        c, = self.experiment('reject_retest',30).trades
        self.assertEqual(c['entry_bar'],self.start+23*MINUTE)
        self.bars[0][self.start+22*MINUTE] = (25066,)*4
        self.bars[0][self.start+23*MINUTE] = (25066,25070,24990,25069)
        self.assertFalse(self.experiment('reject_retest',30).trades)

    def test_no_delayed_entry_if_opposite_premium_disagrees(self):
        self.bars[0][self.start+18*MINUTE] = (24999,)*4
        self.bars[0][self.start+20*MINUTE] = (25055,25070,24995,25060)
        self.bars[2][self.start+20*MINUTE] = (110,)*4
        for mode in ('break_next','reject_retest'):
            self.assertTrue(self.experiment(mode,30,protected=False).trades)
            self.assertFalse(self.experiment(mode,30).trades)

    def test_bearish_cross_both_setups_no_duplicate(self):
        for i in range(19,40):
            self.bars[0][self.start+i*MINUTE] = (24980,24990,24970,24980)
        self.bars[0][self.start+20*MINUTE] = (24975,25010,24960,24985)
        for mode in ('break_next','reject_retest'):
            self.assertFalse(self.experiment(mode,40).trades)
            previous, = self.experiment(mode,40,protected=False).trades
            self.assertFalse(previous['premium_confirmed'])
        self.bars[1], self.bars[2] = self.bars[2], self.bars[1]
        for mode in ('break_next','reject_retest'):
            t, = self.experiment(mode,40).trades
            self.assertEqual(t['side'],'PE')
            self.assertTrue(t['premium_confirmed'])
            self.assertEqual(t['entry_bar'],self.start+21*MINUTE)
        self.bars[0][self.start+20*MINUTE] = (24975,25010,24970,24985)
        self.assertFalse(self.experiment('break_next',40).trades)

    def test_mtf_needs_prior_breakout_and_completed_five_minute_bias(self):
        def run(seed):
            return simulate({'NIFTY':(*self.bars,50)}, {'NIFTY':25000}, {'NIFTY':self.seeds},
                            self.start+22*MINUTE,40,.05,'mtf',higher={'NIFTY':seed})['NIFTY']
        positive = [25000,25000,375]
        self.assertFalse(run(positive).trades)  # bounce alone
        self.bars[1][self.start+18*MINUTE] = (99,99,99,99)
        self.assertEqual(len(run(positive).trades),1)
        self.assertFalse(run(None).trades)
        self.assertFalse(run([25100,25100,375]).trades)
        # The 09:35 bar is still part of an unfinished five-minute bucket.
        self.bars[0][self.start+20*MINUTE] = (25200,)*4
        self.assertFalse(run([25100,25100,375]).trades)

    def test_band_uses_listed_levels(self):
        contracts = [dict(strike_price=k, instrument_type=side)
                     for k in [100,110,130,140,150,170,180] for side in ('CE','PE')]
        self.assertEqual([k for k,_ in app.strike_band(contracts,140)],[140,130,150,110,170])

    def test_cross_then_retest(self):
        ce = self.bars[1]
        ce[self.start+18*MINUTE] = (99,99,99,99)
        ce[self.start+19*MINUTE] = (104,105,104,104)
        self.assertEqual(self.replay(20).watch[0], "CE")
        self.assertFalse(self.replay(21).trades)
        self.assertEqual(self.replay(22).trades[0]["setup"], "EMA 200 Retest")

    def test_entry_cap_and_purchase_limit(self):
        for i in range(20,300,14):
            stamp = self.start+i*MINUTE
            o,h,l,c = self.bars[1][stamp]
            self.bars[1][stamp] = o,h,99,c
        self.assertEqual(len(self.replay(375).trades),10)
        with patch("ema_strategy.MAX_PURCHASE", 100):
            self.assertFalse(self.replay(375).trades)

    def test_default_body_trail_uses_completed_bars(self):
        from ema_strategy import manage, candle_stop
        from types import SimpleNamespace
        bars = [(194.1,198.6,192,195.95)]*4 + [(203.05,207,200,200.15),
                (200.75,208,196.3,200.8),(200.35,203.25,193.15,193.8)]
        self.assertIsNone(candle_stop(bars,3))
        self.assertIsNone(candle_stop(bars,4))
        self.assertEqual(candle_stop(bars,5),197.35)
        self.assertIsNone(candle_stop([(210,212,193,195)]+bars[1:],5))
        t = dict(dynamic_exit=True,side='PE',lot=65,entry=157.55,stop=150.55,
                 active_stop=188.50,target=None,stop_changes=[])
        leg = SimpleNamespace(bars=bars,ema=[150]*7)
        index = SimpleNamespace(bars=[(0,0,0,99)]*7,ema=[100]*7)
        self.assertFalse(manage(t,leg,5,self.start+5*MINUTE,40,.05,index))
        self.assertEqual(t['active_stop'],197.35)
        self.assertTrue(manage(t,leg,6,self.start+6*MINUTE,40,.05,index))
        self.assertEqual((t['exit'],t['net_inr']),(197.30,2543.75))

    def test_dynamic_exit_sequence(self):
        from ema_strategy import manage, swing_stop
        from types import SimpleNamespace
        bars = [(198,202,low,200) for low in (192,190.95,192.55) for _ in range(5)]
        self.assertIsNone(swing_stop(bars,13))
        self.assertIsNone(swing_stop(bars[:14]+[bars[5]],14))  # equal lows
        self.assertEqual(swing_stop(bars,14),190.90)
        t = dict(dynamic_exit=True,swing_trail=True,side='PE',lot=65,entry=157.55,stop=150.55,
                 active_stop=150.55,target=None,stop_changes=[],entry_bar=self.start+6*MINUTE)
        index = SimpleNamespace(bars=[(0,0,0,99)]*30,ema=[100]*30)
        def step(rows):
            leg = SimpleNamespace(bars=rows,ema=[150]*len(rows))
            i = len(rows)-1
            return manage(t,leg,i,self.start+i*MINUTE,40,.05,index)
        self.assertFalse(step(bars))
        self.assertEqual(t['active_stop'],150.55)  # pivot began before entry
        t['entry_bar'] = self.start+5*MINUTE
        self.assertFalse(step(bars[:-1]))
        self.assertEqual(t['active_stop'],150.55)
        self.assertFalse(step(bars))
        self.assertEqual(t['active_stop'],190.90)
        before = t.copy()
        self.assertTrue(step(bars+[(197.95,200.2,187,192.5)]))
        self.assertEqual((t['reason'],t['net_inr']),('trailing',2124.5))
        t = before.copy()
        self.assertTrue(step(bars+[(190,200,185,189)]))
        self.assertEqual(t['exit'],189.95)
        t = before.copy()
        rows = bars+[(199,202,198,201)]
        self.assertFalse(step(rows))
        self.assertEqual(t['active_stop'],190.90)
        index.ema = [98]*30
        self.assertFalse(step(rows))
        self.assertTrue(step(rows+[(200,210,175,180)]))
        self.assertEqual((t['reason'],t['exit']),('reversal',199.95))

    def test_ema_entries_can_exceed_ten_both_sides(self):
        with patch('ema_strategy.MAX_SETUPS', 1):
            page = app.preview(40,.05,ema_only=True)
        self.assertIn('12 confirmed entries',page)
        self.assertNotIn('/10 entry signals',page)
        self.assertIn('Simulated BUY PE',page)
        self.assertIn('Simulated BUY CE',page)
        self.assertEqual(page.count('data-markers='),2)
        self.assertIn('SYNTHETIC DATA',page)


if __name__ == '__main__':
    unittest.main()
