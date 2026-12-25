"""Competing one-minute strategies sharing the daily signal budget.

Every strategy reads only candles closed at the current minute, so an
offline replay and a live stream produce identical entries. Entries still
pass the shared index, premium and quality filters in nifty.simulate_indices;
this module only decides when a strategy has an idea and how it exits.

orb, momentum and pullback follow the marketfeedtelugu example configs
(orb_15m_intraday, marketfeed_momentum, ema_pullback), retimed from daily
stock bars to one-minute NIFTY/SENSEX candles. Their swing-only siblings
(hourly_trend_pullback, breakout_52w_weekly) need months of daily and
weekly history this single-session engine does not have.
"""
from math import fsum

from scalping import ema_pair, triggers
from strategy import MINUTE

ORB_END = 90       # 10:45 IST; the example's "before 10:45" cutoff
GAP = 5            # quiet minutes required between two signals of one strategy
SCALP = ("ema", "vwap", "burst", "sweep")
TRIGGERED = SCALP + ("momentum", "pullback")

# loss/target in INR per lot, hold in minutes before the timed exit,
# extend allows the one-time momentum target extension, trail enables
# tightening the stop as the option improves.
LEGACY_PROFILES = {
    "rolling": dict(label="Rolling 5/10/15m", hold=10, extend=True, trail=True,
                    loss=500, gain=700, max_gain=1000),
    "orb": dict(label="Opening range breakout", hold=10, extend=True, trail=True,
                loss=500, gain=750, max_gain=1000),   # 1.5R like the example
    "ema": dict(label="EMA 9/21 cross", hold=5, extend=False, trail=True,
                loss=450, gain=650, max_gain=900),
    "sweep": dict(label="Liquidity sweep", hold=5, extend=False, trail=True,
                  loss=450, gain=650, max_gain=900),
    "burst": dict(label="Momentum burst", hold=3, extend=False, trail=False,
                  loss=350, gain=550, max_gain=750),
    "vwap": dict(label="VWAP reclaim", hold=3, extend=False, trail=False,
                 loss=350, gain=550, max_gain=750),
    "momentum": dict(label="RSI 60 momentum", hold=10, extend=False, trail=False,
                     loss=500, gain=1000, max_gain=1000),  # 2R target, no trail
    "pullback": dict(label="EMA20 pullback", hold=10, extend=True, trail=True,
                     loss=500, gain=700, max_gain=1000),   # no fixed target: ride
}
# New paper entries keep the original timing rules and use these INR limits.
# Historical chain snapshots without this version retain their original exits.
RISK_PLAN = "index-timed-v4"
MIN_RISK, MAX_RISK = 700, 1000
MIN_GAIN, MAX_GAIN = 700, 1200
LIMITS = {
    "rolling": (850, 1000),
    "orb": (MAX_RISK, 1150),
    "ema": (850, 1100),
    "sweep": (850, 1100),
    "burst": (MIN_RISK, MIN_GAIN),
    "vwap": (MIN_RISK, MIN_GAIN),
    "momentum": (MAX_RISK, MAX_GAIN),
    "pullback": (850, 1100),
}
PROFILES = {name: dict(LEGACY_PROFILES[name], loss=loss, gain=gain, max_gain=None, extend=False)
            for name, (loss, gain) in LIMITS.items()}
NAMES = tuple(PROFILES)
RESEARCH = ("channel20", "sma5x20")

# The rolling setup keeps its own 5/10/15-minute label; the rest use a
# fixed lookback so the journal column stays an integer.
LOOKBACKS = {"orb": 15, "ema": 21, "sweep": 10, "burst": 2, "vwap": 0,
             "momentum": 14, "pullback": 20}
REASONS = {
    "orb": "Opening range {side} break at {boundary:,.2f}",
    "ema": "EMA 9/21 cross to {side}",
    "sweep": "10-minute extreme swept, {side} reclaimed",
    "burst": "Momentum burst {side}",
    "vwap": "Option VWAP reclaim {side}",
    "momentum": "RSI momentum {side} cross",
    "pullback": "20 EMA pullback {side} reclaim",
}


def meta_for(strategy, side, boundary):
    """Trade metadata: attribution plus the per-strategy exit profile."""
    profile = PROFILES[strategy]
    return dict(strategy_version=f"{strategy}-v1", setup=strategy,
                lookback=LOOKBACKS[strategy], breakout_level=boundary,
                entry_reason=REASONS[strategy].format(side=side, boundary=boundary),
                hold=profile["hold"], extend=profile["extend"], trail=profile["trail"],
                loss_inr=profile["loss"], target_inr=profile["gain"],
                max_target_inr=profile["max_gain"])


def session_vwap(spot, times):
    """Regular-session VWAP of the index; cash indices carry no volume, so
    each typical price counts once."""
    return fsum(sum(spot[t][1:4]) / 3 for t in times) / len(times)


def above_average_volume(option, times):
    """The example's ``volume > 1.5 * avg_volume(20)`` on the contract we buy."""
    volume = getattr(option, "volume", {})
    window = [volume.get(t) for t in times[-21:-1]]
    current = volume.get(times[-1])
    if current is None or not window or any(v is None for v in window):
        return True
    return current > 1.5 * fsum(window) / len(window)


def rsi(closes, end):
    """The session's 14-change RSI, ending at ``closes[end]`` (nifty's rule)."""
    if end < 14:
        return None
    moves = [closes[k] - closes[k - 1] for k in range(end - 13, end + 1)]
    change = fsum(abs(x) for x in moves)
    if not change:
        return None
    return 100 * fsum(max(x, 0) for x in moves) / change


def rsi_break(closes, side):
    """RSI(14) crossing above 60 (CE) or below 40 (PE), beside the 20-EMA."""
    now, prev = rsi(closes, len(closes) - 1), rsi(closes, len(closes) - 2)
    if now is None or prev is None:
        return False
    _, ema = ema_pair(closes, 20)
    if side == "CE":
        return prev <= 60 < now and closes[-1] > ema
    return prev >= 40 > now and closes[-1] < ema


def ema_series(values, period):
    """EMA after a simple-average seed, aligned so [-1] is the last bar."""
    value = sum(values[:period]) / period
    out = [value]
    for price in values[period:]:
        value += 2 * (price - value) / (period + 1)
        out.append(value)
    return out


def pullback_reclaim(bars, side):
    """A dip to a trending 20-EMA, reclaimed across the prior bar's extreme."""
    closes = [b[3] for b in bars]
    if len(closes) < 26:            # seeded EMA plus five bars of trend
        return False
    ema = ema_series(closes, 20)
    now, earlier = ema[-1], ema[-6]
    last, prior = bars[-1], bars[-2]
    if side == "CE":
        return (now > earlier and any(b[2] <= now * 1.005 for b in bars[-3:])
                and last[3] > last[0] and last[3] > prior[1])
    return (now < earlier and any(b[1] >= now * 0.995 for b in bars[-3:])
            and last[3] < last[0] and last[3] < prior[2])


def orb_ideas(spot, ce, pe, name, start, i, ranges, orb_done):
    """Opening-range break, once per index, before 10:45 IST."""
    if i >= ORB_END or name in orb_done:
        return []
    high, low, buffer = ranges[name]
    times = [start + k * MINUTE for k in range(i + 1)]
    if any(t not in spot for t in times):
        return []
    close = spot[times[-1]][3]
    if close > high + buffer:
        side, boundary = "CE", high + buffer
    elif close < low - buffer:
        side, boundary = "PE", low - buffer
    else:
        return []
    # The example also wants price on the right side of regular-session VWAP
    # and volume above its recent average before honouring the break.
    if (close > session_vwap(spot, times)) != (side == "CE"):
        return []
    if not above_average_volume(ce if side == "CE" else pe, times):
        return []
    orb_done.add(name)
    return [dict(side=side, boundary=boundary, meta=meta_for("orb", side, boundary))]


def events(strategy, instruments, name, start, i, ranges, orb_done, last_fire):
    """Closed-candle ideas for one strategy, index and minute."""
    spot, ce, pe, _ = instruments[name]
    if strategy == "orb":
        return orb_ideas(spot, ce, pe, name, start, i, ranges, orb_done)
    if strategy not in TRIGGERED + RESEARCH:
        raise ValueError(f"Unknown strategy {strategy}")
    if i < 21 or last_fire.get((name, strategy), -GAP) > i - GAP:
        return []
    times = [start + k * MINUTE for k in range(i + 1)]
    # A short saved session may end before scan_end; never crash on its tail.
    if any(t not in spot for t in times):
        return []
    for option in (ce, pe):
        volume = getattr(option, "volume", {})
        if any(t not in option or t not in volume for t in times):
            return []
    ideas = []
    closes = [spot[t][3] for t in times]
    bars = [spot[t] for t in times]
    for side, option in (("CE", ce), ("PE", pe)):
        if strategy in RESEARCH:
            sign = 1 if side == "CE" else -1
            if strategy == "channel20":
                boundary = (max(b[1] for b in bars[-21:-1]) if sign == 1
                            else min(b[2] for b in bars[-21:-1]))
                if sign*(closes[-1]-boundary) <= 0:
                    continue
            else:
                boundary = fsum(closes[-20:])/20
                previous = fsum(closes[-6:-1])/5 - fsum(closes[-21:-1])/20
                if sign*previous > 0 or sign*(fsum(closes[-5:])/5-boundary) <= 0:
                    continue
            # Compare entry rules with the same momentum risk and exit profile.
            meta = meta_for("momentum", side, boundary)
            meta.update(setup=strategy, lookback=20, entry_reason=strategy)
            ideas.append(dict(side=side, boundary=boundary, meta=meta))
            continue
        if strategy in SCALP:
            if strategy not in triggers(spot, option, times, side):
                continue
        elif strategy == "momentum":
            if not rsi_break(closes, side) or not above_average_volume(option, times):
                continue
        elif not pullback_reclaim(bars, side):
            continue
        edge = 1 if side == "CE" else 2
        boundary = (max if side == "CE" else min)(spot[t][edge] for t in times[-11:-1])
        ideas.append(dict(side=side, boundary=boundary, meta=meta_for(strategy, side, boundary)))
    if ideas:
        last_fire[(name, strategy)] = i
    return ideas
