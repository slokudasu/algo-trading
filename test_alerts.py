from unittest import TestCase
from unittest.mock import Mock, patch
from datetime import datetime
from nifty import IST, MINUTE, Session
from signal_alerts import SoundAlerts, live_alerts
import test_strategy


class AlertTests(TestCase):
    def setUp(self):
        audio = patch("signal_alerts.winsound")
        audio.start()
        self.addCleanup(audio.stop)
        self.sound = SoundAlerts()
        self.sound.play = Mock()
        self.start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)

    def test_live_retest_and_confirmation(self):
        case = test_strategy.RetestTests()
        case.setUp()
        for minute, expected in [(15, []), (16, ["watch"]), (17, ["entry"]), (18, ["exit"])]:
            now = case.start + minute*MINUTE
            events = live_alerts(case.run_day(minute), now)
            self.assertEqual([e["kind"] for e in events], expected)
            for _ in range(3):
                self.sound.update(now.date(), events)
        self.assertEqual([c.args[0] for c in self.sound.play.call_args_list], ["watch", "entry", "exit"])

    def test_all_five_signals_and_both_indices(self):
        for i in range(5):
            when = self.start + (16 + i*60)*MINUTE
            name, side = ("SENSEX", "PE") if i%2 else ("NIFTY", "CE")
            trade = dict(signal_no=i+1, side=side, entry_bar=when+MINUTE, entry=24)
            for session in [Session(watch=(side, when)), Session(trades=[trade])]:
                events = live_alerts({name: session}, when+MINUTE)
                self.assertIn(name+" "+side, events[0]["text"])
                self.sound.update(when.date(), events)
                self.sound.update(when.date(), events)
        self.assertEqual(self.sound.play.call_count, 10)

    def test_stale_ignored_and_fresh_watch_always_enabled(self):
        session = Session(trades=[dict(entry_bar=self.start, entry=22, signal_no=1, side="PE")])
        self.sound.update("today", live_alerts({"NIFTY": session}, self.start+2*MINUTE))
        self.sound.play.assert_not_called()
        self.assertEqual(self.sound.status(), "On")
        watch = live_alerts({"NIFTY": Session(watch=("PE", self.start))}, self.start)
        self.sound.update("today", watch)
        self.sound.update("today", watch)
        self.sound.play.assert_called_once_with("watch")

    @patch("signal_alerts.time.monotonic")
    def test_watch_reminder_once_and_cancel_on_expiry(self, clock):
        watch = [{"kind": "watch", "key": "sensex-pe"}]
        for second, count in [(0, 1), (14, 1), (15, 2), (45, 2)]:
            clock.return_value = second
            self.sound.update("today", watch)
            self.assertEqual(self.sound.play.call_count, count)
        self.sound.update("tomorrow", watch)
        self.sound.update("tomorrow", [])
        clock.return_value = 65
        self.sound.update("tomorrow", watch)
        self.assertEqual(self.sound.play.call_count, 3)

    def test_expired_watch(self):
        case = test_strategy.RetestTests()
        case.setUp()
        for i in range(16, 22):
            case.inputs["NIFTY"][0][case.start+i*MINUTE] = (119,121,118,120)
        self.assertFalse(case.run_day(21)["NIFTY"].watch)

    @patch("signal_alerts.time.sleep")
    @patch("signal_alerts.winsound")
    def test_chime_patterns(self, audio, sleep):
        import io, wave
        from signal_alerts import bell
        with patch("signal_alerts.threading.Thread") as worker:
            for kind, tones in (("watch", [523]), ("danger", [988, 740, 494]),
                                ("exit", [1175, 587]*9), ("test", [523, 659, 784])):
                audio.reset_mock()
                SoundAlerts().play(kind)
                worker.call_args.kwargs["target"]()
                duration = .32 if kind == "exit" else 1.2
                self.assertEqual([c.args[0] for c in audio.PlaySound.call_args_list],
                                 [bell(t, duration) for t in tones])
                for tone in tones:
                    with wave.open(io.BytesIO(bell(tone, duration))) as wav:
                        self.assertEqual(wav.getnframes()/wav.getframerate(), duration)

    def test_close_repeats_three_times(self):
        import io, wave
        from signal_alerts import alert_sequence, preview_wav
        pauses = [pause for pause, _ in alert_sequence("exit")]
        self.assertEqual(pauses, [0, .06, .25, .06, .25, .06] +
                         [.4, .06, .25, .06, .25, .06]*2)
        with wave.open(io.BytesIO(preview_wav("exit"))) as clip:
            self.assertAlmostEqual(clip.getnframes()/clip.getframerate(), 8.6, delta=.001)

    def test_entry_confirmation(self):
        import io, wave
        from signal_alerts import alert_sequence, bell, preview_wav
        self.assertEqual(list(alert_sequence("entry")), [
            (0, bell(830, .18)), (.06, bell(830, .18)), (.14, bell(1320, .90)),
            (.4, bell(830, .18)), (.06, bell(830, .18)), (.14, bell(1320, .90))])
        with wave.open(io.BytesIO(preview_wav("entry"))) as clip:
            self.assertAlmostEqual(clip.getnframes()/clip.getframerate(), 3.32)

    def test_confirmed_exit_plays_once(self):
        closed = self.start + 10*MINUTE
        trade = dict(entry_bar=self.start, side="CE", strike=25300, exit=52.8,
                     reason="target", exit_bar=closed)
        sessions = {"NIFTY": Session(trades=[trade])}
        events = live_alerts(sessions, closed+MINUTE)
        self.assertIn("Target hit | Exit INR 52.80", events[0]["text"])
        for _ in range(3):
            self.sound.update("today", events)
        self.sound.play.assert_called_once_with("exit")
        self.assertFalse(live_alerts(sessions, closed+2*MINUTE))

    def test_exit_warnings_once_per_reason_and_market(self):
        for name in ("NIFTY", "SENSEX", "CRUDEOILM"):
            trade = dict(signal_no=1, entry_bar=self.start, side="CE", entry=100, stop=90,
                         active_stop=95, target=120)
            sessions = {name: Session(trades=[trade])}
            for mark, seconds, reason in [(97, 90, "stop"), (116, 120, "target"), (100, 570, "Timed")]:
                trade["alert_price"] = mark
                events = live_alerts(sessions, self.start+MINUTE*seconds/60)
                self.assertIn(reason, events[0]["text"])
                self.sound.update("today", events)
                self.sound.update("today", events)
            trade["exit"] = 100
            self.assertEqual(live_alerts(sessions, self.start+10*MINUTE), [])
        self.assertEqual([c.args[0] for c in self.sound.play.call_args_list], ["danger"]*9)

    def test_active_stop_double_beep_once_per_completed_raise(self):
        from signal_alerts import alert_sequence
        self.assertEqual([pause for pause, _ in alert_sequence("raised")], [0,.09])
        t = dict(signal_no=1, entry_bar=self.start, side="PE", entry=157.55,
                 stop=150.55, active_stop=153.95, target=None, dynamic_exit=True,
                 ema=150, stop_changes=[(self.start+2*MINUTE,153.95)])
        def refresh(minute):
            events = live_alerts({"NIFTY":Session(trades=[t])},self.start+minute*MINUTE)
            self.sound.update("today",events)
        refresh(2)
        self.sound.play.assert_not_called()
        refresh(3)
        refresh(3)
        self.sound.play.assert_called_once_with("raised")
        t.update(active_stop=155,alert_price=156)
        t["stop_changes"].append((self.start+3*MINUTE,155))
        refresh(4)
        refresh(4)
        self.assertEqual([c.args[0] for c in self.sound.play.call_args_list],
                         ["raised","raised","danger"])
        self.sound.seen.clear()
        self.sound.play.reset_mock()
        t.pop("alert_price")
        refresh(5)
        t["replay"] = True
        refresh(4)
        self.sound.play.assert_not_called()

    def test_pending_ema_exit_warns_once(self):
        trade = dict(signal_no=1, entry_bar=self.start, side="PE", entry=100,
                     stop=93, active_stop=103, target=None, pending_exit="index",
                     dynamic_exit=True, ema=95, alert_price=110)
        events = live_alerts({"NIFTY": Session(trades=[trade])}, self.start+5*MINUTE)
        self.assertIn("Index EMA reversal", events[0]["text"])
        self.sound.update("today",events)
        self.sound.update("today",events)
        self.sound.play.assert_called_once_with("danger")

    def test_confirmed_entry_banner(self):
        trade = dict(entry_bar=self.start, entry=166.15, signal_no=3, side="CE",
                     strike=25300, stop=153.75, target=182.20)
        for minutes in (0, 2):
            entry, = live_alerts({"NIFTY": Session(trades=[trade])}, self.start+minutes*MINUTE)
            self.assertTrue(entry["text"].startswith(
                "NIFTY CE - 25,300 | Buy - 166.15 | SL - 153.75 | TR - 182.20"))

    def test_watch_has_retest_and_entry_has_prices(self):
        case = test_strategy.RetestTests()
        case.setUp()
        watch = live_alerts(case.run_day(16), case.start + 16*MINUTE)[0]["text"]
        self.assertIn("Watch only", watch)
        self.assertIn("close above", watch)
        self.assertIn("09:36 IST", watch)
        self.assertNotIn("Buy INR", watch)
        entry = live_alerts(case.run_day(17), case.start + 17*MINUTE)[0]["text"]
        self.assertIn("Buy - 26.05 | SL - 22.05 | TR - 39.05", entry)
