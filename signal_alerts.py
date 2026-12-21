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


def live_alerts(sessions, now):
    events = []
    for name, session in sessions.items():
        if session.watch:
            side, stamp = session.watch
            contract = (f"{name} {session.watch_strike:,.0f} {side} (candidate)"
                        if session.watch_strike is not None else f"{name} {side} | No eligible strike")
            events.append(dict(kind="watch", key=f"{stamp.isoformat()}-{name}-{side}-watch",
                               text=f"Watch only | {contract} | {stamp:%H:%M} IST | {session.watch_note}".strip()))
        for trade in session.trades:
            if "exit" in trade:
                continue
            stamp = trade["entry_bar"]
            side = trade["side"]
            contract = f' {trade["strike"]:,.0f}' if "strike" in trade else ""
            levels = ""
            if "stop" in trade and "target" in trade:
                levels = f' | SL {trade["stop"]:.2f} | TR {trade["target"]:.2f}'
                if trade.get("active_stop", trade["stop"]) > trade["stop"]:
                    levels += f' | Trailing SL {trade["active_stop"]:.2f}'
            events.append(dict(kind="entry", key=f"{stamp.isoformat()}-{name}-{side}-entry",
                               fresh=0 <= (now-stamp).total_seconds() < 60,
                               text=f'Paper signal #{trade["signal_no"]} | {name}{contract} {side} | '
                                    f'{stamp:%H:%M} IST | Buy INR {trade["entry"]:.2f}{levels}'))
    return events


PATTERNS = {"watch": (523,), "entry": (659, 784), "test": (523, 659, 784)}


@lru_cache(maxsize=3)
def bell(frequency):
    """Generate a 1.2-second bell with a gentle attack and fading harmonics."""
    rate = 22050
    frames = array("h")
    for i in range(rate * 12 // 10):
        t = i / rate
        phase = math.tau * frequency * t
        envelope = min(1, t / .018, (1.2-t) / .12) * math.exp(-1.65*t)
        tone = math.sin(phase) + .28*math.sin(2.01*phase)*math.exp(-3*t) + .14*math.sin(3*phase)
        frames.append(round(19500 * envelope * tone))
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "none"))
        stream.writeframes(frames.tobytes())
    return out.getvalue()


class SoundAlerts:
    def __init__(self):
        self.error = False
        self.seen = set()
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
                    for index, tone in enumerate(PATTERNS[kind]):
                        if index:
                            time.sleep(1.1 if kind == "test" and index == 1 else .35)
                        if winsound is None:
                            return
                        winsound.PlaySound(bell(tone), winsound.SND_MEMORY)
                    self.error = False
                except (RuntimeError, OSError):
                    self.error = True
        threading.Thread(target=chime, daemon=True).start()

    def update(self, day, events):
        if self.day != day:
            self.day = day
            self.seen.clear()
        fresh = [e for e in events if e["key"] not in self.seen and e.get("fresh", True)]
        self.seen.update(e["key"] for e in events)
        if winsound is not None and fresh:
            self.play("entry" if any(e["kind"] == "entry" for e in fresh) else "watch")
