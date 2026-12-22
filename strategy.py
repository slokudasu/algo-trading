"""Experimental paper strategy. All gate inputs precede the simulated fill."""
import math
from statistics import median
from datetime import timedelta

VERSION = "retest-v2"
MINUTE = timedelta(minutes=1)


def loss_controls(streak, trade, *, count_timeouts=False):
    loss = trade["net_inr"] < 0 and (count_timeouts or trade["reason"] in ("stop", "trailing"))
    streak = streak + 1 if loss else 0
    return streak, (30 if streak >= 2 else 5 if loss else 0)


def assess(inputs, name, side, signal, boundary, lot, indicators, *, option=None):
    spot, ce, pe, _ = inputs[name]
    if option is None:
        option = ce if side == "CE" else pe
    sign = 1 if side == "CE" else -1
    bars = [spot[signal - k*MINUTE] for k in range(15, -1, -1)]
    price = bars[-1][3]
    if any(sign * (price - bars[-1-k][3]) <= 0 for k in (1, 5, 15)):
        return "1/5/15 minute trends disagree"
    for peer, (other, *_) in inputs.items():
        if peer != name and sign * (other[signal][3] - other[signal-5*MINUTE][3]) <= 0:
            return "other index does not confirm"
    previous = getattr(spot, "previous_close", None)
    if not previous:
        return "previous close unavailable"
    opening = spot[signal.replace(hour=9, minute=15, second=0, microsecond=0)][0]
    gap = opening / previous - 1
    if abs(gap) >= .01 and signal + MINUTE < signal.replace(hour=10, minute=0):
        return "large opening gap before 10:00"
    typical = median(b[1]-b[2] for b in bars[:-1])
    # Opposing swing levels from the prior hour and the previous close.
    history = [spot[signal-k*MINUTE] for k in range(60, 0, -1) if signal-k*MINUTE in spot]
    levels = [previous] + [b[1 if sign == 1 else 2] for b in history]
    headroom = min((sign*(x-price) for x in levels if sign*(x-price) > 0), default=math.inf)
    if headroom < typical:
        return "near support or resistance"
    bid, ask = getattr(option, "quotes", {}).get(signal, (0, 0))
    if not (0 < bid <= ask and math.isfinite(ask)) or (ask-bid)/bid > .01:
        return "missing or wide bid/ask spread"
    if option.volume[signal] < 5 * lot:
        return "thin option volume"
    strength = sign * (price-boundary)
    parts = dict(trend=20, retest=20 if strength >= typical else 15,
                 volume=15 if indicators["relative_volume"] >= 1.5 else 10,
                 vwap=10, rsi=10 if 60 <= indicators["rsi"] <= 75 else 5,
                 direction=15 if sign*(price-bars[-6][3]) >= 3*typical else 10,
                 clearance=10 if headroom >= 2*typical else 5)
    score = sum(parts.values())
    if 75 <= score < 85:
        return f"Waiting for stronger confirmation ({score}/100)"
    if score < 75:
        return f"quality {score}/100 below 85"
    return dict(strategy_version=VERSION, score=score, score_parts=parts,
                market_condition="bullish" if sign == 1 else "bearish",
                entry_reason="Opening range retest, trend and premium confirmed",
                gap_pct=round(100*gap, 4), bid=bid, ask=ask, **indicators)
