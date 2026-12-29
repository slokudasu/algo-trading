import gzip
import json
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from dashboard import demo
from mysql_journal import JournalError
from nifty import MINUTE, Session, simulate
from upstox_dashboard import (INDEX, INDICES, AuthError, DataError, Market, index_chart,
                              preview, render_hits, render_windows, snapshot)


def records(series):
    return {"candles": [[t.isoformat(), *bar, 1, 1] for t, bar in reversed(list(series.items()))]}


class UpstoxTest(unittest.TestCase):
    def setUp(self):
        self.market = Market("dummy")
        self.spot, self.ce, self.pe = demo(1)
        self.start = min(self.spot)
        base = dict(underlying_key=INDEX, expiry="2026-01-06", strike_price=25000)
        self.contracts = [dict(base, instrument_type=side, lot_size=50, instrument_key=key)
                          for side, key in [('CE','NSE_FO|1'),('PE','NSE_FO|2')]]
        self.chain = [dict(base, underlying_spot_price=25020,
                           call_options={"market_data":{"ltp":28.5}}, put_options=None)]
        sensex = dict(base, underlying_key=INDICES["SENSEX"], expiry="2026-01-08", strike_price=82000)
        self.bse = [[dict(sensex, instrument_type=side, lot_size=20, instrument_key=key)
                     for side, key in [('CE','BSE_FO|1'),('PE','BSE_FO|2')]],
                    [dict(sensex, underlying_spot_price=82012, call_options=None, put_options=None)]]
        self.bse_spot = {t: tuple(p+57000 for p in bar) for t,bar in self.spot.items()}

    def test_main_chart_uses_newest_regular_session_before_open(self):
        from upstox_dashboard import snapshot_data
        market = Mock()
        market.contracts.return_value = (self.start.date(), self.contracts)
        market.chain.return_value = self.chain
        older = self.start - 4*1440*MINUTE
        market.last_session.return_value = ({older: (1, 2, 1, 2)}, older.date())
        friday = self.start - 3*1440*MINUTE
        now = self.start - MINUTE
        with tempfile.TemporaryDirectory() as root, patch("upstox_dashboard.paper_history.ROOT", Path(root)):
            folder = Path(root) / friday.date().isoformat()
            folder.mkdir()
            (folder / "spot.json").write_text(json.dumps({"data": records({friday: (3, 4, 3, 4)})}))
            data = snapshot_data(market, now, 40, .05, auction_bars={"NIFTY": {now: (5, 6, 5, 6)}})
        self.assertIn('data-session="2026-01-02"', data["indices"]["NIFTY"]["chart"])
        self.assertIn('data-session="2026-01-01"', data["indices"]["SENSEX"]["chart"])
        self.assertIn("Last session", data["indices"]["NIFTY"]["chart"])

    def test_preopen_monitoring_only(self):
        from upstox_dashboard import snapshot_data
        market = Mock()
        market.contracts.return_value = (self.start.date(), self.contracts)
        market.chain.return_value = self.chain
        market.last_session.return_value = ({}, self.start.date())
        with tempfile.TemporaryDirectory() as folder, patch("upstox_dashboard.paper_history.ROOT", Path(folder)), \
                patch("upstox_dashboard.StrikeScan") as scanner, patch("upstox_dashboard.simulate_indices") as simulate_day:
            scan = scanner.return_value
            scan.record.return_value = {"CE": [], "PE": []}
            scan.breaks = {"NIFTY": set(), "SENSEX": set()}
            for offset in (-16, -15, -1):
                scan.record.reset_mock()
                data = snapshot_data(market, self.start + offset*MINUTE, 40, .05, filtered=True)
                self.assertIn("09:00<span>–09:51", data["windows"])
                self.assertIn("09:51<span>–10:28", data["windows"])
                self.assertEqual(scan.record.call_count, 0 if offset == -16 else 2)
                self.assertEqual(data["windows"].count("<b>WATCH</b>"), int(offset >= -15))
                self.assertFalse(data["hits"] or data["alerts"])
            simulate_day.assert_not_called()
        for minute in (0, 1, 15):
            self.assertFalse(simulate(self.spot, self.ce, self.pe, 50, 40, .05,
                                      as_of=self.start + minute*MINUTE).trades)

    def test_snapshot(self):
        responses = [self.contracts, self.chain, records(self.spot), records(self.ce), records(self.pe)]
        responses += self.bse + [records(self.bse_spot), records(self.ce), records(self.pe)]
        with patch.object(self.market, "_get", side_effect=responses) as get:
            page = snapshot(self.market, self.start + 45*MINUTE, 40, .05)
        for item in ['25,020.00', '28.50', 'Simulated BUY CE', 'Simulated SELL CE', 'Paper trade closed']:
            self.assertIn(item, page)
        self.assertNotIn('dummy', page)
        self.assertIn('SL ₹14.90', page)
        self.assertIn('Initial Target ₹38.90, last target ₹44.90', page)
        self.assertIn('data-stop="9.15" data-target="20.85"', page)
        self.assertIn('expiry_date=2026-01-06', get.call_args_list[1].args[0])
        self.assertIn('historical-candle/NSE_FO%7C1/minutes/1/2026-01-05/2026-01-05',
                      get.call_args_list[3].args[0])
        self.assertIn('BSE_INDEX%7CSENSEX', get.call_args_list[5].args[0])
        self.assertIn('expiry_date=2026-01-08', get.call_args_list[6].args[0])
        self.assertIn('historical-candle/BSE_FO%7C2/minutes/1/2026-01-05/2026-01-05',
                      get.call_args_list[9].args[0])
        self.assertIn('82,012.00', page)
        self.assertEqual(page.count('Simulated BUY'), 1)
        self.assertIn('Combined · 1/10', page)
        # Both panels chart the session they just loaded.
        self.assertEqual(page.count('Index · 1 min candles'), 2)
        self.assertEqual(page.count('Today\'s session · Mon 05 Jan 2026'), 2)
        self.assertEqual(page.count('aria-label="One-minute candles for the session"'), 2)

    def test_switchable_demo(self):
        page = preview(40, .05)
        self.assertNotIn('<body data-live>', page)
        self.assertNotIn('http-equiv="refresh"', page)
        self.assertEqual(page.count('<button type="button" aria-controls='), 2)
        nifty, sensex = page.split('<main id="SENSEX" hidden ')
        self.assertIn('Simulated BUY CE', nifty)
        self.assertIn('Simulated BUY PE', sensex)
        self.assertIn('Initial SL<b>₹20.05</b>', nifty)
        self.assertIn('Trailing SL<b>₹34.00</b><span>Raised 09:44', nifty)
        self.assertIn('Initial SL<b>₹60.05</b>', sensex)
        self.assertIn('Trailing SL<b>—</b><span>Not raised', sensex)
        self.assertIn('Combined · 2/10', page)
        windows = page.split('id="monitor-windows"', 1)[1].split('</ol>', 1)[0]
        self.assertEqual(windows.count('<li class="filled">'), 2)
        self.assertEqual(page.count('<b>SKIP</b>'), 8)
        self.assertEqual(page.count('<strong>1 signal</strong>'), 2)
        self.assertEqual(page.count('<strong>0 signals</strong>'), 8)
        self.assertEqual(page.count('<span>1 breakout</span>'), 2)
        self.assertIn("SENSEX · 0 CE / 1 PE", page)
        self.assertIn('SL hits <b>1</b> <span class="loss">-4.05 pts', page)
        self.assertIn('TR hits <b>0</b>', page)
        self.assertIn('Time exits <b>1</b> <span class="profit">+13.90 pts', page)
        self.assertIn('Buy price · IST', page)
        self.assertIn('Strike 25,000', page)
        self.assertIn('₹24.05</strong> <time>09:36', page)
        self.assertIn('₹64.05</strong> <time>10:41', page)
        self.assertEqual(page.count('<td class="buy-price">—</td>'), 2)

    def test_exit_counts_and_signed_points(self):
        nifty = Session(trades=[dict(side="CE", reason="stop", entry=50, exit=41.95),
                                dict(side="PE", reason="trailing", entry=20, exit=24),
                                dict(side="CE", entry=30, entry_bar=self.start)])
        sensex = Session(trades=[dict(side="CE", reason="target", entry=30, exit=46.95),
                                 dict(side="PE", reason="target", entry=21, exit=34)])
        html = render_hits({"NIFTY": nifty, "SENSEX": sensex})
        self.assertIn('Call / Put</th>', html)
        rows = html.split('<tbody>')[1].split('</tr>')[:4]
        self.assertIn('₹50.00</strong>', rows[0])
        self.assertIn('₹30.00</strong> <time>09:15 · Open', rows[0])
        self.assertNotIn('₹30.00</strong>', rows[1])
        for row, index, side, points in zip(rows, ["NIFTY","NIFTY","SENSEX","SENSEX"],
                                            ["CE", "PE"]*2,
                                            ["-8.05", "+4.00", "+16.95", "+13.00"]):
            self.assertIn(index, row)
            self.assertIn(f'<td class="side-{side}">{side}</td>', row)
            self.assertIn(points + " pts", row)
            self.assertEqual(row.count("<b>1</b>"), 1)
        self.assertIn('SL hits <b>2</b> <span class="loss">-4.05 pts', html)
        self.assertIn('TR hits <b>2</b> <span class="profit">+29.95 pts', html)
        self.assertIn('Time exits <b>0</b>', html)
        self.assertIn('+4.00 pts', html)
        self.assertIn('-8.05 pts', html)

    def test_dashboard_demo_outcomes(self):
        page = preview(40, .05, minutes=152, paper_plan=True)
        self.assertNotIn("<body data-live>", page)
        banner = page.split('id="alert-message"', 1)[1].split("</strong>", 1)[0]
        self.assertIn('data-example="NIFTY">', banner)
        self.assertIn('data-example="SENSEX" hidden>', banner)
        self.assertIn('NIFTY CE - 25,000 | Buy - 38.05 | SL - 28.90 | TR - 52.90', banner)
        self.assertIn('SENSEX PE - 82,000 | Buy - 64.05 | SL - 41.10 | TR - 101.10', banner)
        self.assertEqual(banner.count("Test data"), 2)
        grid = page.split('<div class="signal-grid">')[1].split("</table>")[0]
        numbers = [row.split("<td>")[1].split("</td>")[0] for row in grid.split('<tr class="trade-')[1:]]
        self.assertEqual(numbers, ["3", "2", "1"])
        for state, net in (("target", "+700.00"), ("stop", "-500.00"), ("partial", "+255.00")):
            marker = f'<tr class="trade-{state}">'
            self.assertEqual(grid.count(marker), 1)
            self.assertIn(net, grid.split(marker)[1].split("</tr>")[0])

    def test_breakout_row_colours(self):
        from upstox_dashboard import signal_grid
        for reason, state in (("target", "target"), ("stop", "stop"), ("trailing", "stop"),
                              ("timeout", "partial"), (None, "open")):
            trade = dict(side="PE", entry_bar=self.start, entry=50)
            if reason:
                trade.update(reason=reason, exit=51)
            html = signal_grid({"SENSEX": Session(trades=[trade])})
            self.assertIn(f'<tr class="trade-{state}">', html)
            self.assertIn("<th>Exit price</th><th>Exit IST</th>", html)
            self.assertNotIn("Score / 100", html)
            self.assertNotIn("Outcome", html)
            self.assertEqual(html.split("<td>")[9].split("</td>")[0], "51.00" if reason else "-")

    def test_hide_empty_breakdown_until_first_entry(self):
        self.assertEqual(render_hits({}), "")
        self.assertEqual(render_hits({"NIFTY": Session()}), "")
        trade = dict(side="CE", entry=30, entry_bar=self.start)
        self.assertIn("30.00", render_hits({"NIFTY": Session(trades=[trade])}))

    def test_repeated_candidates_one_entry(self):
        self.spot[self.start+32*MINUTE] = (25000,25001,24999,25000)
        def counts(at):
            now = self.start + at*MINUTE
            day = simulate(self.spot, self.ce, self.pe, 50, 40, .05, as_of=now)
            return render_windows({"NIFTY": day}, now)
        self.assertIn('<strong>1 signal</strong><span>1 breakout</span>', counts(33))
        self.assertIn('<strong>1 signal</strong><span>2 breakouts</span>', counts(34))
        self.assertIn('NIFTY · 2 CE / 0 PE', counts(90))
        self.assertIn('<strong>0 signals</strong><span>0 breakouts</span>', counts(90))
        del self.spot[self.start+25*MINUTE]
        self.assertIn('Breakouts —', counts(34))

    def test_scheduled_wait_and_skip(self):
        now = self.start + 32*MINUTE
        day = simulate(self.spot, self.ce, self.pe, 100, 40, .05, as_of=now)
        first = render_windows({"NIFTY": day}, now)
        self.assertEqual(first.count('<b>NEXT</b>'), 9)
        self.assertEqual(first.count('Signals —'), 9)
        self.assertIn('<strong>0 signals</strong><span>1 breakout</span>', first)
        self.assertEqual(first.count('<b>WATCH</b>'), 1)
        later = render_windows({"NIFTY": day}, self.start + 40*MINUTE)
        self.assertEqual(later.count('<b>SKIP</b>'), 1)
        self.assertIn("daily loss limit", later)

    def test_feed_failure_pauses_both(self):
        replies = [self.contracts, self.chain, records(self.spot), records(self.ce), records(self.pe),
                   DataError("Feed unavailable")]
        journal = Mock()
        with patch.object(self.market, "_get", side_effect=replies):
            page = snapshot(self.market, self.start + 45*MINUTE, 40, .05, journal=journal)
        journal.save.assert_not_called()
        self.assertIn("SENSEX: Feed unavailable", page)
        self.assertNotIn("Simulated BUY", page)

    def test_save_failure_keeps_signals_and_retries(self):
        responses = [self.contracts, self.chain, records(self.spot), records(self.ce), records(self.pe)]
        responses += self.bse + [records(self.bse_spot), records(self.ce), records(self.pe)]
        journal = Mock()
        journal.save.side_effect = [JournalError("Database unavailable"), None]
        # Contract lists are cached for the second request.
        refresh = responses[1:5] + responses[6:]
        with patch.object(self.market, "_get", side_effect=responses + refresh), patch("sys.stderr"):
            failed = snapshot(self.market, self.start + 45*MINUTE, 40, .05, journal=journal)
            retry = snapshot(self.market, self.start + 46*MINUTE, 40, .05, journal=journal)
        self.assertIn("MySQL save failed", failed)
        self.assertIn("Simulated BUY CE", failed)
        self.assertIn("MySQL · saved", retry)
        self.assertEqual(journal.save.call_args.args[0], "paper")

    def test_in_progress(self):
        args = self.spot, self.ce, self.pe, 50, 40, .05
        def state(minutes):
            return simulate(*args, as_of=self.start + minutes*MINUTE).latest
        self.assertIn('Waiting', state(20.9)['status'])
        self.assertEqual(state(21)['status'], 'Open simulation')
        self.assertNotIn('exit', state(28.9))
        self.assertEqual(state(26.9)['target'], 37.05)
        self.assertEqual(state(27)['target'], 39.05)
        self.assertNotIn("exit", state(29))
        self.assertEqual(state(31)['reason'], 'timeout')
        self.assertEqual(simulate(*args, momentum=False).latest["reason"], "target")
        self.assertEqual(state(45), simulate(*args).latest)

    def test_missing_bar(self):
        del self.spot[self.start + MINUTE]
        responses = [self.contracts, self.chain, records(self.spot)] + self.bse + [records(self.bse_spot)]
        with patch.object(self.market, "_get", side_effect=responses):
            page = snapshot(self.market, self.start + 15*MINUTE, 40, .05)
        self.assertIn("Signal paused", page)
        self.assertNotIn('Simulated BUY', page)

    def test_weekend(self):
        friday = {t - 3*1440*MINUTE: bar for t, bar in self.spot.items()}
        bse_friday = {t - 3*1440*MINUTE: bar for t, bar in self.bse_spot.items()}
        empty = {"candles": []}
        replies = [self.contracts, self.chain, empty, empty, records(friday),
                   self.bse[0], self.bse[1], empty, empty, records(bse_friday)]
        with patch.object(self.market, "_get", side_effect=replies) as get:
            page = snapshot(self.market, self.start - 1440*MINUTE, 40, .05)
        self.assertEqual(get.call_count, 10)
        self.assertIn('Waiting for a regular session', page)
        # The chart walks back to the most recent session instead of showing nothing.
        self.assertIn('Last session · Fri 02 Jan 2026', page)
        self.assertEqual(page.count('aria-label="One-minute candles for the session"'), 2)

    def test_index_chart_draws_candles(self):
        svg = index_chart(self.spot)
        self.assertIn('viewBox="0 0 900 300"', svg)
        self.assertEqual(svg.count("<rect"), len(self.spot))  # one body per minute
        self.assertIn('aria-label="One-minute candles for the session"', svg)
        self.assertEqual(svg.count('class="tick'), 9)
        self.assertIn(f'>{min(self.spot):%H:%M}</text>', svg)
        self.assertIn(f'>{max(self.spot):%H:%M}</text>', svg)
        self.assertEqual(index_chart({}), "")

    def test_intraday_candles_use_live_feed_during_session(self):
        day = date(2026, 1, 5)
        series = {self.start + i*MINUTE: (25000., 25001., 24999., 25000.) for i in range(3)}
        with patch.object(self.market, "_get", side_effect=[records(series)]) as get:
            bars = self.market.candles(INDEX, day, historical=False)
        self.assertEqual(bars, series)
        get.assert_called_once()
        self.assertIn("intraday", get.call_args.args[0])

    def test_intraday_candles_fall_back_to_dated_feed_after_close(self):
        """A weekday evening: the intraday feed is empty but the dated feed still has the day."""
        day = date(2026, 1, 6)  # Tuesday
        series = {self.start + 1440*MINUTE + i*MINUTE: (25000., 25001., 24999., 25000.)
                  for i in range(3)}
        with patch.object(self.market, "_get",
                          side_effect=[{"candles": []}, records(series)]) as get:
            bars = self.market.candles(INDEX, day, historical=False)
        self.assertEqual(bars, series)
        self.assertEqual(get.call_count, 2)
        self.assertIn("intraday", get.call_args_list[0].args[0])
        self.assertIn("/minutes/1/2026-01-06/2026-01-06", get.call_args_list[1].args[0])

    def test_intraday_candles_do_not_retry_dated_feed_on_weekend(self):
        with patch.object(self.market, "_get", side_effect=[{"candles": []}]) as get:
            bars = self.market.candles(INDEX, date(2026, 1, 3), historical=False)
        self.assertEqual(bars, {})
        get.assert_called_once()

    def test_holiday_weekday_waits_instead_of_pausing(self):
        """A weekday with no session keeps the real quotes and shows the waiting state."""
        now = self.start + 1440*MINUTE + 45*MINUTE  # Tuesday 10:00, exchange closed
        empty = {"candles": []}
        replies = [self.contracts, self.chain, empty, empty, records(self.spot),
                   self.bse[0], self.bse[1], empty, empty, records(self.bse_spot)]
        journal = Mock()
        with patch.object(self.market, "_get", side_effect=replies) as get:
            page = snapshot(self.market, now, 40, .05, journal=journal)
        self.assertEqual(get.call_count, 10)
        self.assertIn('Waiting for a regular session', page)
        self.assertNotIn('Signal paused', page)
        self.assertIn('No session', page)             # window note, not a feed failure
        self.assertNotIn('No qualifying signal', page)  # never claim a checked empty day
        self.assertIn('25,020.00', page)              # quotes still shown
        self.assertIn('82,012.00', page)
        self.assertIn('Last session · Mon 05 Jan 2026', page)  # chart from the previous session
        journal.save.assert_not_called()

    @patch("upstox_dashboard.HTTPSConnection")
    def test_history(self, https):
        response = https.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"status":"success","data":records(self.spot)}).encode()
        bars = self.market.candles(INDEX, date(2026,1,5), historical=True)
        self.assertEqual(bars, self.spot)
        https.assert_called_once_with("api.upstox.com", timeout=8, context=self.market._tls)
        self.assertEqual(https.return_value.request.call_args.args,
                         ("GET","/v3/historical-candle/NSE_INDEX%7CNifty%2050/minutes/1/2026-01-05/2026-01-05"))

    @patch("upstox_dashboard.HTTPSConnection")
    def test_no_redirect_or_secret_output(self, https):
        response = https.return_value.getresponse.return_value
        for status in [302,401,403,429]:
            response.status = status
            with tempfile.TemporaryDirectory() as folder:
                with patch("upstox_dashboard.INSTRUMENT_CACHE", Path(folder) / "instruments.json"):
                    with self.assertRaisesRegex(DataError, str(status)) as err:
                        self.market.contracts(self.start.date())
            self.assertNotIn('dummy', str(err.exception))
        # 302 and 429 stop at the API; 401 and 403 also try the public contract file.
        self.assertEqual(https.return_value.request.call_count, 6)
        response.read.assert_not_called()

    @patch("upstox_dashboard.HTTPSConnection")
    @patch("upstox_dashboard.time.monotonic")
    def test_shared_rate_limit_and_recovery(self, clock, https):
        clock.return_value = 1000
        response = https.return_value.getresponse.return_value
        response.status = 429
        response.getheader.return_value = "25"
        other = Market("dummy", self.market.budget)
        with self.assertRaisesRegex(DataError, "429"):
            self.market._get("/candles")
        clock.return_value = 1024
        with self.assertRaisesRegex(DataError, "Retry in 1s"):
            other._get("/chart")
        self.assertEqual(https.call_count, 1)
        clock.return_value = 1025
        response.status = 200
        response.read.return_value = b'{"status":"success","data":[1]}'
        self.assertEqual(other._get("/chart"), [1])

    def test_rolling_request_budget(self):
        budget = self.market.budget
        with patch("upstox_dashboard.time.monotonic") as clock:
            for i in range(1900):
                clock.return_value = i / 2
                budget.acquire()
            with self.assertRaisesRegex(DataError, "rate limit"):
                budget.acquire()
            clock.return_value = 1800
            budget.acquire()

    def _instrument_file(self, folder, index=INDEX, expiry="2026-01-06", strikes=(25000,)):
        rows = [dict(underlying_key=index, expiry=expiry, strike_price=strike,
                     instrument_type=side, instrument_key=f"{index}|{strike}|{side}",
                     lot_size=50)
                for strike in strikes for side in ("CE", "PE")]
        cache = Path(folder) / "instruments.local.json"
        cache.write_text(json.dumps({"fetched": time.time(), "rows": {index: rows}}),
                         encoding="utf-8")
        return cache, rows

    @patch("upstox_dashboard.HTTPSConnection")
    def test_public_contract_file_is_filtered_and_converted(self, https):
        """The BOD file is a flat list; only index options survive, with ISO expiries."""
        response = https.return_value.getresponse.return_value
        response.status = 200
        stamp = datetime(2026, 12, 22, tzinfo=timezone.utc).timestamp() * 1000
        payload = [
            dict(underlying_key=INDEX, instrument_type="CE", expiry=stamp,
                 strike_price=25000, instrument_key="NSE_FO|1", lot_size=65),
            dict(underlying_key=INDEX, instrument_type="FUT", expiry=stamp,
                 strike_price=0, instrument_key="NSE_FO|9", lot_size=65),
            dict(underlying_key="NSE_COM|X", instrument_type="PE", expiry=stamp,
                 strike_price=1, instrument_key="NSE_COM|1", lot_size=1),
            dict(underlying_key="BSE_INDEX|SENSEX", instrument_type="PE", expiry=stamp,
                 strike_price=83700, instrument_key="BSE_FO|2", lot_size=20),
        ]
        response.read.return_value = gzip.compress(json.dumps(payload).encode())
        rows = self.market._download_instruments()
        self.assertEqual(sorted(rows), sorted(INDICES.values()))
        self.assertEqual([r["instrument_key"] for r in rows[INDEX]], ["NSE_FO|1"])
        self.assertEqual([r["expiry"] for r in rows[INDEX]], ["2026-12-22"])
        self.assertEqual(rows[INDEX][0]["lot_size"], 65)
        https.return_value.request.assert_called_once()
        self.assertEqual(https.return_value.request.call_args.args[0], "GET")

    @patch("upstox_dashboard.HTTPSConnection")
    def test_contract_file_needs_a_user_agent(self, https):
        response = https.return_value.getresponse.return_value
        response.status = 403
        with self.assertRaisesRegex(DataError, "403"):
            self.market._download_instruments()
        self.assertIn("User-Agent", https.return_value.request.call_args.kwargs["headers"])
        response.read.assert_not_called()

    def test_refused_contract_api_reads_public_file(self):
        with tempfile.TemporaryDirectory() as folder:
            cache, rows = self._instrument_file(folder)
            payload = json.loads(cache.read_text(encoding="utf-8"))
            # A contract that expired before the requested day must be ignored.
            payload["rows"][INDEX].append(dict(rows[0], expiry="2026-01-05", strike_price=24950))
            cache.write_text(json.dumps(payload), encoding="utf-8")
            with (patch("upstox_dashboard.INSTRUMENT_CACHE", cache),
                  patch.object(self.market, "_get",
                               side_effect=AuthError("Upstox HTTP 401. Check your token."))):
                expiry, found = self.market.contracts(date(2026, 1, 6))
                self.market.contracts(date(2026, 1, 6))  # cached, no extra read
        self.assertEqual(expiry, date(2026, 1, 6))
        self.assertEqual({r["instrument_key"] for r in found}, {r["instrument_key"] for r in rows})
        self.assertEqual({r["strike_price"] for r in found}, {25000})
        self.assertEqual({r["lot_size"] for r in found}, {50})

    def test_refused_chain_api_builds_chain_from_candles(self):
        bars = {self.start + i * MINUTE: (25000 + i, 25001 + i, 24999 + i, 25000 + i)
                for i in range(3)}
        premium = {t: (100.0, 101.0, 99.0, 100.5) for t in bars}
        def candles(key, day, historical=False):
            return bars if key == INDEX else premium
        with tempfile.TemporaryDirectory() as folder:
            cache, _ = self._instrument_file(folder, strikes=(25000, 24950))
            with (patch("upstox_dashboard.INSTRUMENT_CACHE", cache),
                  patch.object(self.market, "_get",
                               side_effect=AuthError("Upstox HTTP 401. Check your token.")),
                  patch.object(self.market, "candles", side_effect=candles)):
                rows = self.market.chain(date(2026, 1, 6), INDEX, self.start.date())
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["underlying_spot_price"] == 25002 for r in rows))
        nearest = min(rows, key=lambda r: abs(r["strike_price"] - 25002))
        self.assertEqual(nearest["call_options"]["market_data"]["ltp"], 100.5)
        self.assertEqual(nearest["put_options"]["market_data"]["ltp"], 100.5)
        self.assertEqual({r["strike_price"] for r in rows}, {25000, 24950})

    def test_snapshot_runs_when_market_data_api_refuses_the_token(self):
        """The live path: contract and chain APIs answer 401, candles still work."""
        def candles(key, day, historical=False):
            if key == INDEX:
                return self.spot
            if key == INDICES["SENSEX"]:
                return self.bse_spot
            return self.ce if key.endswith("|CE") else self.pe
        with tempfile.TemporaryDirectory() as folder:
            cache, _ = self._instrument_file(folder, expiry="2026-01-06", strikes=(25000,))
            payload = json.loads(cache.read_text(encoding="utf-8"))
            payload["rows"][INDICES["SENSEX"]] = [
                dict(underlying_key=INDICES["SENSEX"], expiry="2026-01-08",
                     strike_price=82000, instrument_type=side,
                     instrument_key=f"SENSEX|{side}", lot_size=20)
                for side in ("CE", "PE")]
            cache.write_text(json.dumps(payload), encoding="utf-8")
            with (patch("upstox_dashboard.INSTRUMENT_CACHE", cache),
                  patch.object(self.market, "_get",
                               side_effect=AuthError("Upstox HTTP 401. Check your token.")),
                  patch.object(self.market, "candles", side_effect=candles)):
                page = snapshot(self.market, self.start + 45 * MINUTE, 40, .05)
        self.assertIn("Simulated BUY CE", page)
        self.assertNotIn("Signal paused", page)
        self.assertNotIn("Feed unavailable", page)
        self.assertNotIn("Check your token", page)   # the auth error never reaches the page
