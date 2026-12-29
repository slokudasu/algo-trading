"""Closed-candle annotations and directional evidence. No order or alert writes."""
from functools import lru_cache

PATTERNS = ("Bullish Engulfing", "Bearish Engulfing", "Hammer", "Inverted Hammer",
            "Shooting Star", "Hanging Man", "Morning Star", "Evening Star", "Doji",
            "Three White Soldiers", "Three Black Crows", "Bullish Harami",
            "Bearish Harami", "Bullish Marubozu", "Bearish Marubozu")


def detect(bars):
    """Return (name, direction) pairs. Bars are consecutive OHLC tuples, oldest first."""
    o, h, l, c = bars[-1]
    body, span = abs(c-o), h-l
    if span <= 0:
        return []
    if body <= .1*span:
        return [("Doji", 0)]
    sign = 1 if c > o else -1
    prefix = "Bullish " if sign == 1 else "Bearish "
    found = []
    if body >= .9*span:
        found.append((prefix+"Marubozu", sign))
    if len(bars) < 2:
        return found
    a, high, low, b = bars[-2]
    if sign*(a-b) > .1*(high-low):
        if sign*(o-b) <= 0 and sign*(c-a) >= 0 and body > abs(a-b):
            found.append((prefix+"Engulfing", sign))
        if sign*(o-b) > 0 and sign*(c-a) < 0 and body <= .6*abs(a-b):
            found.append((prefix+"Harami", sign))
    if len(bars) < 3:
        return found
    x, top, bottom, z = bars[-3]
    # Intraday stars allow adjacent bodies without an overnight price gap.
    if (sign*(x-z) > .5*(top-bottom) and abs(a-b) <= .35*abs(x-z)
            and sign*((a+b)/2-z) <= .25*abs(x-z)
            and sign*(c-(x+z)/2) > 0 and body >= .5*span):
        found.append(("Morning Star" if sign > 0 else "Evening Star", sign))
    if (all(sign*(end-start) > .5*(hi-lo) for start,hi,lo,end in bars[-3:])
            and sign*(c-b) > 0 and sign*(b-z) > 0
            and min(x,z) <= a <= max(x,z) and min(a,b) <= o <= max(a,b)):
        found.append(("Three White Soldiers" if sign > 0 else "Three Black Crows", sign))
    upper, lower = h-max(o,c), min(o,c)-l
    if b != z and body <= .35*span:
        falling = b < z
        if lower >= 2*body and upper <= .1*span:
            found.append(("Hammer", 1) if falling else ("Hanging Man", -1))
        if upper >= 2*body and lower <= .1*span:
            found.append(("Inverted Hammer", 1) if falling else ("Shooting Star", -1))
    return found


def minute(time):
    return int(time[:2])*60 + int(time[3:5])


def analyze(rows, cutoff=1440, opening=555):
    # Cache only completed prices. A forming quote cannot change the last closed pattern.
    return _analyze(tuple((minute(t),o,h,l,c) for t,o,h,l,c,*_ in rows
                          if opening <= minute(t) < cutoff), opening)


@lru_cache(maxsize=64)
def _analyze(prices, opening):
    frames = {}
    for size in (1, 5, 15):
        history, events = [], {}
        for i, (t,o,h,l,c) in enumerate(prices):
            if (t-opening+1) % size:
                continue
            start = t-size+1
            if i+1 < size or prices[i+1-size][0] != start:
                continue
            if start not in events:
                history.clear()
            block = prices[i+1-size:i+1]
            first = block[0][1]
            bar = first, max(r[2] for r in block), min(r[3] for r in block), c
            history.append(bar)
            patterns = detect(history)
            if len(history) > 1 and ("Doji", 0) in events[start][1] and ("Doji", 0) not in patterns:
                if c > history[-2][1]:
                    patterns.append(("Doji breakout", 1))
                elif c < history[-2][2]:
                    patterns.append(("Doji breakdown", -1))
            direction = 0 if abs(c-first) <= .1*(bar[1]-bar[2]) else (1 if c > first else -1)
            events[t+1] = (direction, patterns)
        frames[size] = events
    return frames


def evidence(frames, end, opening=555):
    """At the exclusive close time use only the latest completed aligned buckets."""
    directions = [frames[k].get(end-(end-opening)%k, (0,()))[0] for k in (1,5,15)]
    patterns = frames[1].get(end, (0,()))[1]
    sign = directions[0]
    side = ""
    if sign and all(d == sign for d in directions) and any(s == sign and name in PATTERNS for name,s in patterns):
        side = "CE" if sign > 0 else "PE"
    return directions, patterns, side


def annotations(rows, cutoff=1440, opening=555):
    frames = analyze(rows, cutoff, opening)
    labels = {}
    for size, events in frames.items():
        labels[size] = {f"{(end-size)//60:02}:{(end-size)%60:02}": patterns
                        for end, (_,patterns) in events.items() if patterns}
    states = {}
    for end in frames[1]:
        directions, _, side = evidence(frames, end, opening)
        score, _, _ = pattern_priority(frames, "CE", end, opening)
        states[f"{(end-1)//60:02}:{(end-1)%60:02}"] = [*directions, side, score]
    return dict(labels=labels, states=states)

def pattern_priority(frames, side, end, opening=555):
    """One vote per completed timeframe. Doji needs a subsequent range break."""
    wanted = 1 if side == "CE" else -1
    support, opposed = [], []
    for size in (1, 5, 15):
        stamp = end - (end-opening) % size
        _, events = frames[size].get(stamp, (0, ()))
        votes = [(name, sign) for name, sign in events if sign and name != "Hanging Man"]
        if not votes:
            continue
        signs = {sign for _, sign in votes}
        if len(signs) != 1:
            continue
        labels = " / ".join(name for name, _ in votes)
        (support if wanted in signs else opposed).append(f"{size}m {labels}")
    return len(support)-len(opposed), support, opposed
