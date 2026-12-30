"""Windows sound alerts for the local live paper monitor."""
import io
import math
import threading
import wave
from array import array
from functools import lru_cache
import time

try:
    import winsound
except ImportError:
    winsound = None


def exit_warning(trade, now):
    elapsed = (now - trade["entry_bar"]).total_seconds()
    remaining = trade.get("hold_seconds", 600) - elapsed
    if elapsed < 0:
        return
    if trade.get("pending_exit"):
        return "reversal", f'{trade["pending_exit"].capitalize()} EMA reversal | Paper exit pending'
    price = trade.get("alert_price")
    if price and "stop" in trade and "target" in trade:
        stop = trade.get("active_stop", trade["stop"])
        target = trade["target"]
        # Use the original risk distance even after a trailing stop moves.
        if price <= stop + .2 * (trade["entry"] - trade["stop"]):
            return "stop", f"Near active stop {stop:.2f}"
        if target is not None and price >= target - .2 * (target - trade["entry"]):
            return "target", f"Near target {target:.2f}"
    if 0 < remaining <= 30:
        return "timeout", "Timed exit within 30 seconds"


def live_alerts(sessions, now):
    events = []
    for name, session in sessions.items():
        if session.watch:
            side, stamp = session.watch
            contract = (f"{name} {session.watch_strike:,.0f} {side} (candidate)"
                        if session.watch_strike is not None else f"{name} {side} | Rechecking eligibility")
            events.append(dict(kind="watch", key=f"{stamp.isoformat()}-{name}-{side}-watch",
                               text=f"Watch only | {contract} | {stamp:%H:%M} IST | {session.watch_note}".strip()))
        for trade in session.trades:
            if "exit" in trade:
                closed = trade.get("exit_bar")
                # Stop and target bars are stamped at their start, then confirmed at close.
                if closed and 0 <= (now-closed).total_seconds() < 120:
                    strike = f' {trade["strike"]:,.0f}' if "strike" in trade else ""
                    reason = {"timeout": "Time exit", "reversal": "Momentum reversal",
                              "stop": "Stop hit", "target": "Target hit",
                              "trailing": "Trailing stop hit"}.get(trade.get("reason"), "Closed")
                    if trade.get("reason") == "reversal" and "ema" in trade:
                        reason = "EMA reversal"
                    if trade.get("session_close"):
                        reason = "Session close"
                    events.insert(0, dict(kind="exit",
                        key=f'{trade["entry_bar"].isoformat()}-{name}-{trade["side"]}-exit',
                        text=f'PAPER EXIT | {name}{strike} {trade["side"]} | {reason} | '
                             f'Exit INR {trade["exit"]:.2f} | {closed:%H:%M} IST'))
                continue
            stamp = trade["entry_bar"]
            side = trade["side"]
            contract = f' - {trade["strike"]:,.0f}' if "strike" in trade else ""
            levels = ""
            if "stop" in trade and "target" in trade:
                levels = f' | SL - {trade["stop"]:.2f}' + (' | Dynamic trail' if trade.get('dynamic_exit') else f' | TR - {trade["target"]:.2f}')
                if trade.get("active_stop", trade["stop"]) > trade["stop"]:
                    levels += f' | Trailing SL {trade["active_stop"]:.2f}'
            changes = trade.get("stop_changes")
            if trade.get("dynamic_exit") and changes and not trade.get("replay"):
                bar, raised = changes[-1]
                previous = changes[-2][1] if len(changes)>1 else trade["stop"]
                # A one-minute candle is stamped at its open. Its new SL starts at close.
                if raised > previous and 60 <= (now-bar).total_seconds() < 120:
                    events.append(dict(kind="raised",
                        key=f"{stamp.isoformat()}-{name}-{side}-raised-{bar.isoformat()}",
                        text=f"Active SL raised | {name} {side}{contract} | {previous:.2f} to {raised:.2f}"))
            warning = exit_warning(trade, now)
            if warning:
                cause, message = warning
                events.insert(0, dict(kind="danger", key=f"{stamp.isoformat()}-{name}-{side}-{cause}",
                                      text=f"Exit warning | {name} {side}{contract} | {message}"))
            headline = f'{name} {side}{contract} | Buy - {trade["entry"]:.2f}{levels}'
            message = [f'PAPER ENTRY #{trade["signal_no"]} | {stamp:%d %b %Y %H:%M} IST',
                       f'{name}{contract} {side} | Entry INR {trade["entry"]:.2f}']
            if "stop" in trade and "target" in trade:
                message.append(f'SL INR {trade.get("active_stop", trade["stop"]):.2f}' + (' | Dynamic trail' if trade.get('dynamic_exit') else f' | Target INR {trade["target"]:.2f}'))
            if trade.get("setup"):
                message.append(f'Setup: {trade["setup"]}')
            if trade.get("pattern_support"):
                message.append("Patterns: " + ", ".join(trade["pattern_support"]))
            age = (now-stamp).total_seconds() - (60 if "ema" in trade else 0)
            events.append(dict(kind="entry", headline=headline, whatsapp=" | ".join(message), key=f"{stamp.isoformat()}-{name}-{side}-entry",
                               fresh=0 <= age < 60,
                               text=f'{headline} | Paper #{trade["signal_no"]} | {stamp:%H:%M} IST'))
    return events


PATTERNS = {"raised": (1450, 1450), "watch": (523,), "entry": (830, 830, 1320), "danger": (988, 740, 494),
            "exit": (1175, 587, 1175, 587, 1175, 587),
            "test": (523, 659, 784)}


@lru_cache(maxsize=10)
def bell(frequency, duration=1.2):
    """Generate a bell with a gentle attack and fading harmonics."""
    rate = 22050
    frames = array("h")
    for i in range(round(rate * duration)):
        t = i / rate
        phase = math.tau * frequency * t
        envelope = min(1, t / .018, (duration-t) / .12) * math.exp(-1.65*t)
        tone = math.sin(phase) + .28*math.sin(2.01*phase)*math.exp(-3*t) + .14*math.sin(3*phase)
        frames.append(round(19500 * envelope * tone))
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "none"))
        stream.writeframes(frames.tobytes())
    return out.getvalue()


def alert_sequence(kind):
    if kind == "raised":
        for pause, tone in zip((0, .09), PATTERNS[kind]):
            yield pause, bell(tone, .16)
        return
    if kind == "entry":
        # Repeat the complete confirmation with a pause between the two groups.
        for first_pause in (0, .4):
            for tone, pause, duration in zip(PATTERNS[kind], (first_pause, .06, .14), (.18, .18, .90)):
                yield pause, bell(tone, duration)
        return
    if kind == "exit":
        for first_pause in (0, .4, .4):
            for index, tone in enumerate(PATTERNS[kind]):
                pause = first_pause if not index else (.06 if index % 2 else .25)
                yield pause, bell(tone, .32)
        return
    for index, tone in enumerate(PATTERNS[kind]):
        pause = 0 if not index else (1.1 if kind == "test" and index == 1 else .35)
        yield pause, bell(tone)


@lru_cache(maxsize=5)
def preview_wav(kind):
    """Join the monitor's bells and pauses into a single browser clip."""
    out = io.BytesIO()
    with wave.open(out, "wb") as clip:
        clip.setparams((1, 2, 22050, 0, "NONE", "none"))
        for pause, sound in alert_sequence(kind):
            clip.writeframesraw(bytes(2 * round(pause * 22050)))
            with wave.open(io.BytesIO(sound), "rb") as source:
                clip.writeframesraw(source.readframes(source.getnframes()))
    return out.getvalue()


class SoundAlerts:
    def __init__(self):
        self.error = False
        self.seen = set()
        self.watch_due = {}
        self.day = None
        self.lock = threading.Lock()

    def status(self):
        if winsound is None:
            return "Unavailable"
        if self.error:
            return "Audio failed"
        return "On"

    def play(self, kind):
        def chime():
            with self.lock:
                try:
                    for pause, sound in alert_sequence(kind):
                        if pause:
                            time.sleep(pause)
                        if winsound is None:
                            return
                        winsound.PlaySound(sound, winsound.SND_MEMORY)
                    self.error = False
                except (RuntimeError, OSError):
                    self.error = True
        threading.Thread(target=chime, daemon=True).start()

    def update(self, day, events):
        if self.day != day:
            self.day = day
            self.seen.clear()
            self.watch_due.clear()
        fresh = [e for e in events if e["key"] not in self.seen and e.get("fresh", True)]
        now = time.monotonic()
        active = {e["key"] for e in events if e["kind"] == "watch" and e.get("fresh", True)}
        self.watch_due = {key: due for key, due in self.watch_due.items() if key in active}
        for key in active - self.seen:
            self.watch_due[key] = now + 15
        self.seen.update(e["key"] for e in events)
        if winsound is None:
            return
        kinds = {e["kind"] for e in fresh}
        if "raised" in kinds:
            self.play("raised")
        for kind in ("exit", "danger", "entry"):
            if kind in kinds:
                self.play(kind)
                return
        due = [key for key, deadline in self.watch_due.items() if now >= deadline]
        if "watch" in kinds or due:
            self.play("watch")
            for key in due:
                del self.watch_due[key]
