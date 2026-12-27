import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_strategy
from mysql_journal import breakdown_rows
from nifty import MINUTE, simulate_indices
from strike_scan import StrikeScan, eligible_quotes
from upstox_dashboard import chain_table, signal_grid


def row(strike, bid=25.95, ask=26, ltp=26):
    quote = dict(market_data=dict(ltp=ltp, bid_price=bid, ask_price=ask))
    return dict(strike_price=strike, call_options=quote, put_options=quote)


def contract(strike, side="CE"):
    return dict(strike_price=strike, instrument_type=side, instrument_key=f"{strike}-{side}", lot_size=65)


class ChainTests(unittest.TestCase):
    def test_purchase_cap_includes_fees_and_slippage(self):
        from datetime import datetime
        stamp = datetime(2026,12,23,12,20)
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder), None, stamp.date())
            contracts = [contract(k) for k in (25350,25400)]
            for ask, count in [(100,1),(153.20,1),(183.95,1),(184.00,0)]:
                picks = scan.record("NIFTY",stamp.date(),25400,(),
                                    [row(25350,ask-.05,ask)],contracts,stamp,40,.05,spot=25400)
                self.assertEqual(len(picks["CE"]),count)

    def test_call_below_put_above_atm_with_no_distant_fallback(self):
        from datetime import datetime
        stamp = datetime(2026,12,23,10,0)
        strikes = [24850,24900,24950,25000,25050]
        contracts = [contract(k,s) for k in strikes for s in ("CE","PE")]
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder), None, stamp.date())
            def select(t, spot, rows):
                return scan.record("NIFTY",stamp.date(),24850,(),rows,contracts,t,40,.05,spot=spot)
            rows = [row(k) for k in strikes]
            first = select(stamp,25010,rows)
            self.assertEqual([q[0] for q in first["CE"]], [24950])
            self.assertEqual([q[0] for q in first["PE"]], [25050])
            second = select(stamp+MINUTE,25040,rows)
            self.assertEqual([q[0] for q in second["CE"]], [25000])
            self.assertEqual(second["PE"], [])
            self.assertEqual(select(stamp+2*MINUTE,25010,[row(24850),row(25000)]),
                             {"CE": [], "PE": []})
            self.assertEqual(scan.choices("NIFTY",stamp+3*MINUTE,"CE"), [])

    def test_index_move(self):
        from unittest.mock import Mock
        from upstox_dashboard import Market, INDEX, INDICES
        market = Mock()
        market._get.return_value = {
            "NSE_INDEX:Nifty 50": dict(last_price=25562.55, net_change=-166),
            "BSE_INDEX:SENSEX": dict(last_price=83277.82, net_change=-376.58)}
        closes = Market.index_closes(market)
        for key, price, expected in [(INDEX, 25562.55, "25,562.55  -166.00 (0.65%)"),
                                     (INDICES["SENSEX"], 83277.82, "83,277.82  -376.58 (0.45%)")]:
            self.assertIn(expected, chain_table([row(price)], price, previous_close=closes[key]))

    def test_full_chain_screen(self):
        rows = [row(k) for k in range(101)]
        contracts = [contract(k, side) for k in range(101) for side in ("CE","PE")]
        rows[5] = row(5, 20, 26)
        rows[6] = row(6, 90, 90.05)
        rows[7] = row(7, 0, 0)
        picks = eligible_quotes(rows, contracts, 40, .05, 2000)
        self.assertEqual([len(picks[side]) for side in ("CE", "PE")], [98, 98])
        html = chain_table(rows, 50.25, previous_close=50)
        self.assertEqual(html.count('scope="row"'), 101)
        before, after = html.split('class="spot-line"')
        self.assertEqual(before.count('scope="row"'), 51)
        self.assertIn("50.25  +0.25 (0.50%)", after)

    def test_historical_quote_and_exit_stay_with_selected_contract(self):
        case = test_strategy.RetestTests()
        case.setUp()
        stamp = case.start + 16*MINUTE
        base = case.inputs["NIFTY"][1]
        bars = {f"{k}-CE":copy.deepcopy(base) for k in (100, 150)}
        for option in bars.values():
            option.volume[stamp] = 500
        bars["150-CE"][stamp+MINUTE] = (26, 45, 25, 40)
        market = SimpleNamespace(scan_history={}, candles=lambda key,day: bars[key])
        def replay(i):
            return simulate_indices(case.inputs, 40, .05, enhanced=True, rupee_exits=True,
                                    scan=scan, as_of=stamp+i*MINUTE)
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder), market, stamp.date())
            def record(t, rows):
                scan.record("NIFTY",stamp.date(),100,case.inputs["NIFTY"],rows,
                            [contract(100),contract(150)],t,40,.05)
            record(stamp,[row(100,25.8),row(150)])
            first = replay(1)["NIFTY"].trades[0]
            self.assertEqual(first["strike"],150)
            self.assertNotIn("exit",first)
            record(stamp+MINUTE,[row(100)])
            days = replay(2)
            closed = days["NIFTY"].trades[0]
            self.assertEqual(closed["strike"],150)
            self.assertEqual(closed["reason"],"target")
            grid = signal_grid(days)
            self.assertIn('NIFTY CE</td><td><button', grid)
            self.assertIn('data-trade="2026-01-05/NIFTY/CE/150/0932"', grid)
            self.assertIn('>150</button></td>', grid)
            contracts = {key:(stamp.date(),100,65) for key in days}
            saved = breakdown_rows("paper",stamp,days,contracts)[0]
            self.assertEqual(saved[5],150)
            self.assertEqual(json.loads(saved[-2])[0]["strike"],150)
            for k in range(2,6):
                record(stamp+k*MINUTE,[row(100,ltp=27 if k==5 else 26)])
            self.assertEqual(scan.breaks["NIFTY"],{(100,"CE"),(100,"PE")})

    def test_watch_uses_signal_minute_strike(self):
        from signal_alerts import live_alerts
        case = test_strategy.RetestTests()
        case.setUp()
        stamp = case.start + 15*MINUTE
        with tempfile.TemporaryDirectory() as folder:
            scan = StrikeScan(Path(folder), None, stamp.date())
            for t, strike in [(stamp,100),(stamp+MINUTE,150)]:
                scan.record("NIFTY",stamp.date(),100,case.inputs["NIFTY"],[row(strike)],
                            [contract(strike)],t,40,.05)
            days = simulate_indices(case.inputs,40,.05,enhanced=True,rupee_exits=True,
                                    scan=scan,as_of=stamp+MINUTE)
            self.assertIn("NIFTY 100 CE (candidate)", live_alerts(days,stamp+MINUTE)[0]["text"])
            self.assertFalse(days["NIFTY"].trades)
            self.assertIsNone(scan.watch_strike("NIFTY",stamp+MINUTE,"PE",2000,40,.05))
