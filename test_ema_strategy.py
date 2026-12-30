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
            self.assertIn('1/10',data['total'])
            directory = Path(d)/'ema200'/str(self.start.date())
            ledger = json.loads((directory/'trades.json').read_text())
            self.assertEqual(ledger['net'],45)
            self.assertEqual(ledger['trades'][0]['strike'],25100)
            self.assertEqual(market.wing_candles.call_count,16)
            replayed = replay(directory,'mtf')['NIFTY']
            self.assertEqual(replayed.net,45)
            self.assertEqual(replayed.trades[0]['strike'],25100)
            self.assertIn('EMA 200 Breakout + retest',app.daily_breakdown(None,self.start.date())['html'])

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

    def test_synthetic_ten_both_sides(self):
        page = app.preview(40,.05,ema_only=True)
        self.assertIn('10/10 entry signals',page)
        self.assertIn('Simulated BUY PE',page)
        self.assertIn('Simulated BUY CE',page)
        self.assertEqual(page.count('data-markers='),2)
        self.assertIn('SYNTHETIC DATA',page)


if __name__ == '__main__':
    unittest.main()
