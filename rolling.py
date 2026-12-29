"""Causal rolling index levels for the paper scanner."""
from dataclasses import dataclass
from datetime import timedelta
from statistics import median

MINUTE = timedelta(minutes=1)
LOOKBACKS = (15, 10, 5)


@dataclass(frozen=True)
class Setup:
    side: str
    level: float
    period: int
    kind: str
    minute: int


def levels(history):
    return [(k, max(b[1] for b in history[-k:]), min(b[2] for b in history[-k:]))
            for k in LOOKBACKS]


def classify(history, candle, minute, pending=None):
    """Return the raw break, actionable setup and pending retest for this minute."""
    o, high, low, close = candle
    typical = median(b[1] - b[2] for b in history)
    raw = None
    for period, top, bottom in levels(history):
        if close > top or close < bottom:
            raw = Setup("CE" if close > top else "PE", top if close > top else bottom,
                        period, "breakout", minute)
            break
    retest = None
    if pending:
        sign = 1 if pending.side == "CE" else -1
        if minute - pending.minute > 5 or sign * (close - pending.level) <= 0:
            pending = None
        elif low <= pending.level <= high and sign * (close - o) > 0:
            retest = Setup(pending.side, pending.level, pending.period, "retest", pending.minute)
    if not raw:
        return None, retest, None if retest else pending
    sign = 1 if raw.side == "CE" else -1
    width = high - low
    body = sign * (close - o)
    push = sign * (close - history[-5][3])
    prior = sign * (history[-5][3] - history[-15][3])
    strong = (width > 0 and body >= .6 * width and body >= .5 * typical
              and sign * (close - (high + low)/2) >= .25 * width)
    pullback = any(sign * (b[3] - a[3]) < 0 for a, b in zip(history[-5:-1], history[-4:]))
    # A stronger fresh break takes priority over a touch of an older level.
    if strong and push >= typical and sign * (close - history[-1][3]) > 0:
        if prior <= -typical and sign * (history[-1][3] - history[-2][3]) > 0:
            kind = "reversal"
        elif prior > 0 and pullback:
            kind = "continuation"
        elif prior >= 0 or sign * (close - history[-15][3]) > 0:
            kind = "momentum"
        else:
            return raw, retest, None if retest else raw
        return raw, Setup(raw.side, raw.level, raw.period, kind, minute), None
    return raw, retest, None if retest else raw


def scan_windows(spot, start, windows, limit, day, active_from=None):
    """Use only completed candles. Carry price history but never pending orders across slots."""
    signals, watches = {}, {}
    for slot, (left, right) in enumerate(windows):
        pending = None
        for i in range(max(15, left), min(right, limit)):
            stamp = start + i * MINUTE
            if active_from is not None and stamp < active_from:
                continue
            history = [spot.get(stamp - k*MINUTE) for k in range(15, -1, -1)]
            if None in history:
                day.incomplete_windows.add(slot)
                pending = None
                continue
            prior = pending
            raw, signal, pending = classify(history[:-1], history[-1], i, pending)
            if prior and not signal and pending != prior:
                reason = "Retest expired" if i - prior.minute > 5 else "Level failed or superseded"
                day.retest_notes[slot] = reason
            if raw and raw.period >= 10:
                day.ten_minute_breaks.append((slot, raw.side))
            if raw:
                day.breakouts.append((slot, raw.side))
            auction = getattr(spot, "preopen_range", None)
            candidate = signal or pending
            if candidate and slot == 0 and auction:
                close = history[-1][3]
                if ((candidate.side == "CE" and close <= auction[1]) or
                        (candidate.side == "PE" and close >= auction[0])):
                    signals[i] = (candidate, "pre-open range not cleared")
                    pending = None
                    continue
            if signal:
                signals[i] = (signal, None)
            if pending:
                if i + 1 < right and i - pending.minute < 5:
                    watches[i+1] = pending
                else:
                    day.retest_notes[slot] = "Retest expired"
                    pending = None
    return signals, watches

def recheck(signals, spot, start, minute, floor):
    """One or two closes after an unfilled setup, within the same risk window."""
    for prior in (minute-1, minute-2):
        if prior < floor:
            break
        if prior not in signals:
            continue
        setup, blocked = signals[prior]
        if blocked or setup.minute < floor:
            return None
        bars = [spot.get(start + j*MINUTE) for j in range(prior, minute+1)]
        if not all(bars):
            return None
        sign = 1 if setup.side == "CE" else -1
        if any(sign*(c-setup.level) <= 0 for _,_,_,c in bars):
            return None
        o,h,l,c = bars[-1]
        if h > l and sign*(c-o) >= .5*(h-l) and sign*(c-bars[-2][3]) > 0:
            return Setup(setup.side, setup.level, setup.period, "recheck", prior)
        return None
    return None
